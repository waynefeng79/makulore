"""Shared pure helper utilities used across Makulore modules."""

from __future__ import annotations

import os
import re
import stat
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

_FENCE_LINE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
ASSET_IMAGE_MD_RE = re.compile(r"(!\[(?:\\.|[^\]\\])*\]\()asset://([A-Za-z0-9_-]+)(\))")
LOCAL_IMAGE_MD_RE = re.compile(r"!\[((?:\\.|[^\]\\])*)\]\(/sources/([0-9a-fA-F-]+)/raw\)")
LOCAL_SOURCE_RAW_IMAGE_RE = re.compile(r"^/sources/([0-9a-fA-F-]+)/raw$")


@contextmanager
def atomic_temp_path(
    target_path: Path | str,
    *,
    prefix: str = ".tmp_",
    suffix: str = ".tmp",
    mode: int | None = None,
    preserve_mode: bool = False,
    follow_symlinks: bool = False,
) -> Iterator[Path]:
    """Yield a same-directory temporary path that atomically replaces `target_path` on exit."""
    raw_target = Path(target_path)
    dest = raw_target.resolve() if (follow_symlinks and raw_target.is_symlink()) else raw_target
    dest.parent.mkdir(parents=True, exist_ok=True)

    effective_mode = mode
    if effective_mode is None and preserve_mode and dest.exists():
        try:
            effective_mode = stat.S_IMODE(dest.stat().st_mode)
        except OSError:
            effective_mode = None

    fd, tmp_name = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=str(dest.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        yield tmp_path
        if effective_mode is not None:
            try:
                os.chmod(tmp_path, effective_mode)
            except OSError:
                pass
        os.replace(tmp_path, dest)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def atomic_write_text(
    target_path: Path | str,
    text: str,
    *,
    encoding: str = "utf-8",
    newline: str | None = "\n",
    prefix: str = ".tmp_",
    suffix: str = ".tmp",
    mode: int | None = None,
    preserve_mode: bool = False,
    follow_symlinks: bool = False,
) -> Path:
    """Atomically write `text` to `target_path` and return the resolved destination Path."""
    raw_target = Path(target_path)
    dest = raw_target.resolve() if (follow_symlinks and raw_target.is_symlink()) else raw_target
    with atomic_temp_path(
        dest,
        prefix=prefix,
        suffix=suffix,
        mode=mode,
        preserve_mode=preserve_mode,
        follow_symlinks=follow_symlinks,
    ) as tmp_path:
        with tmp_path.open("w", encoding=encoding, newline=newline) as handle:
            handle.write(text)
    return dest


def atomic_write_bytes(
    target_path: Path | str,
    data: bytes,
    *,
    prefix: str = ".tmp_",
    suffix: str = ".tmp",
    mode: int | None = None,
    preserve_mode: bool = False,
    follow_symlinks: bool = False,
) -> Path:
    """Atomically write binary `data` to `target_path` and return the destination Path."""
    raw_target = Path(target_path)
    dest = raw_target.resolve() if (follow_symlinks and raw_target.is_symlink()) else raw_target
    with atomic_temp_path(
        dest,
        prefix=prefix,
        suffix=suffix,
        mode=mode,
        preserve_mode=preserve_mode,
        follow_symlinks=follow_symlinks,
    ) as tmp_path:
        with tmp_path.open("wb") as handle:
            handle.write(data)
    return dest


class FenceTracker:
    """CommonMark-compliant backtick/tilde code-fence tracker."""

    def __init__(self) -> None:
        self.open_fence: tuple[str, int] | None = None

    @property
    def in_fence(self) -> bool:
        return self.open_fence is not None

    def step(self, line: str) -> bool:
        """Advance fence state for `line`; returns True if `line` opened or closed the fence."""
        clean = line.rstrip("\r\n")
        m = _FENCE_LINE_RE.match(clean)
        if not m:
            return False
        marker_char = m.group(1)[0]
        marker_len = len(m.group(1))
        rest = m.group(2)
        if self.open_fence is None:
            if marker_char == "`" and "`" in rest:
                return False
            self.open_fence = (marker_char, marker_len)
            return True
        if marker_char == self.open_fence[0] and marker_len >= self.open_fence[1] and not rest.strip():
            self.open_fence = None
            return True
        return False


def close_unclosed_fences(md_text: str) -> str:
    """Close an unclosed fenced code block so trailing metadata stays outside the fence."""
    tracker = FenceTracker()
    for line in md_text.splitlines():
        tracker.step(line)
    if tracker.open_fence is not None:
        return md_text.rstrip() + "\n" + (tracker.open_fence[0] * tracker.open_fence[1])
    return md_text


def escape_md_link_label(text: str) -> str:
    """Escape characters inside a Markdown link label `[...]`."""
    return text.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")


def escape_md_url(url: str) -> str:
    """Escape unsafe delimiter characters in an inline Markdown link URL."""
    return (
        url.strip()
        .replace(" ", "%20")
        .replace("<", "%3C")
        .replace(">", "%3E")
        .replace("(", "%28")
        .replace(")", "%29")
    )


def allocate_elastic_quota(
    primary_count: int,
    secondary_count: int,
    total_quota: int,
    *,
    primary_ratio: float = 0.85,
) -> tuple[int, int]:
    """Allocate a two-channel quota with elastic spillover across channels."""
    if total_quota <= 0:
        return (0, 0)
    primary_avail = max(0, primary_count)
    secondary_avail = max(0, secondary_count)
    primary_reserve = round(total_quota * primary_ratio)
    secondary_reserve = total_quota - primary_reserve

    take_primary = min(primary_avail, primary_reserve)
    take_secondary = min(secondary_avail, secondary_reserve)
    leftover = total_quota - take_primary - take_secondary
    if leftover > 0:
        add_primary = min(primary_avail - take_primary, leftover)
        take_primary += add_primary
        leftover -= add_primary
    if leftover > 0:
        add_secondary = min(secondary_avail - take_secondary, leftover)
        take_secondary += add_secondary
    return (take_primary, take_secondary)


def truncate_text(text: str, max_len: int) -> str:
    """Collapse whitespace and truncate text cleanly within `max_len` characters."""
    clean = " ".join(text.split())
    if max_len <= 0:
        return ""
    if len(clean) <= max_len:
        return clean
    if max_len <= 3:
        return clean[:max_len]
    return clean[: max_len - 3].rstrip() + "..."


def _iter_non_fenced_lines(md_text: str) -> Iterator[tuple[str, bool]]:
    """Yield `(line, outside_fence)` preserving line endings for each line of `md_text`."""
    tracker = FenceTracker()
    for line in md_text.splitlines(keepends=True):
        toggled = tracker.step(line)
        yield line, (not toggled and not tracker.in_fence)


def extract_asset_refs(md_text: str) -> set[str]:
    """Return unique `![...](asset://<ref_id>)` identifiers outside fenced code blocks."""
    if not md_text or "asset://" not in md_text:
        return set()
    refs: set[str] = set()
    for line, outside in _iter_non_fenced_lines(md_text):
        if outside and "asset://" in line:
            for match in ASSET_IMAGE_MD_RE.finditer(line):
                refs.add(match.group(2))
    return refs


def rewrite_asset_refs(md_text: str, uuid_map: Mapping[str, str]) -> str:
    """Rewrite `![...](asset://<ref_id>)` outside fences to `/sources/<uuid>/raw` URLs."""
    if not md_text or "asset://" not in md_text:
        return md_text

    def _repl(match: re.Match[str]) -> str:
        ref = match.group(2)
        uid = uuid_map.get(ref)
        return f"{match.group(1)}/sources/{uid}/raw{match.group(3)}" if uid else match.group(0)

    out: list[str] = []
    for line, outside in _iter_non_fenced_lines(md_text):
        if outside and "asset://" in line:
            out.append(ASSET_IMAGE_MD_RE.sub(_repl, line))
        else:
            out.append(line)
    return "".join(out)


def remap_asset_refs(md_text: str, ref_map: Mapping[str, str | None]) -> str:
    """Remap `![...](asset://<old_ref>)` outside fences (or drop when mapped to `None`)."""
    if not md_text or not ref_map or "asset://" not in md_text:
        return md_text

    def _repl(match: re.Match[str]) -> str:
        old_ref = match.group(2)
        if old_ref not in ref_map:
            return match.group(0)
        new_ref = ref_map[old_ref]
        if not new_ref:
            return ""
        return f"{match.group(1)}asset://{new_ref}{match.group(3)}"

    out: list[str] = []
    for line, outside in _iter_non_fenced_lines(md_text):
        if outside and "asset://" in line:
            out.append(ASSET_IMAGE_MD_RE.sub(_repl, line))
        else:
            out.append(line)
    return "".join(out)


def extract_local_image_uuids(md_text: str) -> list[str]:
    """Return ordered unique source UUIDs from `![...](/sources/<uuid>/raw)` outside fences."""
    if not md_text or "/sources/" not in md_text:
        return []
    seen: dict[str, None] = {}
    for line, outside in _iter_non_fenced_lines(md_text):
        if outside and "/sources/" in line:
            for match in LOCAL_IMAGE_MD_RE.finditer(line):
                seen.setdefault(match.group(2), None)
    return list(seen.keys())


def rewrite_local_image_md(md_text: str, replacer: Callable[[str, str], str]) -> str:
    """Rewrite `![alt](/sources/<uuid>/raw)` outside fences using `replacer(alt, uuid)`."""
    if not md_text or "/sources/" not in md_text:
        return md_text

    def _repl(match: re.Match[str]) -> str:
        return replacer(match.group(1), match.group(2))

    out: list[str] = []
    for line, outside in _iter_non_fenced_lines(md_text):
        if outside and "/sources/" in line:
            out.append(LOCAL_IMAGE_MD_RE.sub(_repl, line))
        else:
            out.append(line)
    return "".join(out)
