"""Install and uninstall Makulore MCP server configurations across coding agents."""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import tempfile
import tomllib
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

SERVER_NAME = "makulore"
SUPPORTED_MCP_AGENTS = ("all", "antigravity", "copilot", "vscode", "claude", "cursor", "codex")
_ALL_MCP_AGENTS = ("antigravity", "copilot", "claude", "cursor", "codex")

McpConfigVariant = Literal["json_mcp_servers", "json_vscode", "toml_codex"]


class McpInstallResult(BaseModel):
    """Outcome of installing or uninstalling one MCP config entry for one agent target."""

    server: str = SERVER_NAME
    agent: str
    path: str
    format: Literal["json", "toml"]
    status: Literal["installed", "updated", "unchanged", "skipped", "removed", "not_found"]


def _copilot_user_mcp_path(home_dir: Path | None) -> Path:
    """Resolve Copilot's native global mcp-config.json path."""
    if home_dir is None:
        copilot_home = os.environ.get("COPILOT_HOME", "").strip()
        if copilot_home:
            return Path(copilot_home).expanduser() / "mcp-config.json"
    return (home_dir or Path.home()) / ".copilot" / "mcp-config.json"


def _vscode_user_mcp_path(home_dir: Path | None) -> Path:
    """Resolve VS Code's global user mcp.json path for the current OS."""
    base = home_dir or Path.home()
    if sys.platform == "win32":
        if home_dir is None:
            appdata = os.environ.get("APPDATA", "").strip()
            if appdata:
                return Path(appdata) / "Code" / "User" / "mcp.json"
        return base / "AppData" / "Roaming" / "Code" / "User" / "mcp.json"
    if sys.platform == "darwin":
        return base / "Library" / "Application Support" / "Code" / "User" / "mcp.json"
    return base / ".config" / "Code" / "User" / "mcp.json"


def resolve_mcp_targets(
    agents: Sequence[str],
    *,
    scope: Literal["global", "project"] = "global",
    home_dir: Path | None = None,
    project_dir: Path | None = None,
) -> list[tuple[str, Path, McpConfigVariant]]:
    """Resolve and deduplicate MCP config targets and formats for requested agents."""
    if scope not in {"global", "project"}:
        raise ValueError(f"Invalid scope {scope!r}; expected 'global' or 'project'.")

    normalized = [a.strip().lower() for a in agents if a.strip()]
    if not normalized:
        normalized = ["all"]

    invalid = [a for a in normalized if a not in SUPPORTED_MCP_AGENTS]
    if invalid:
        valid_list = ", ".join(SUPPORTED_MCP_AGENTS)
        raise ValueError(f"Unknown agent(s): {', '.join(invalid)}. Choose from: {valid_list}.")

    expanded: list[str] = []
    for agent in normalized:
        if agent == "all":
            expanded.extend(_ALL_MCP_AGENTS)
        else:
            expanded.append(agent)

    if scope == "global":
        base = home_dir or Path.home()
        path_map: dict[str, tuple[Path, McpConfigVariant]] = {
            "antigravity": (base / ".gemini" / "config" / "mcp_config.json", "json_mcp_servers"),
            "copilot": (_copilot_user_mcp_path(home_dir), "json_mcp_servers"),
            "vscode": (_vscode_user_mcp_path(home_dir), "json_vscode"),
            "claude": (base / ".claude.json", "json_mcp_servers"),
            "cursor": (base / ".cursor" / "mcp.json", "json_mcp_servers"),
            "codex": (base / ".codex" / "config.toml", "toml_codex"),
        }
    else:
        proj = (project_dir or Path.cwd()).resolve()
        path_map = {
            "antigravity": (proj / ".agents" / "mcp_config.json", "json_mcp_servers"),
            "copilot": (proj / ".mcp.json", "json_mcp_servers"),
            "vscode": (proj / ".vscode" / "mcp.json", "json_vscode"),
            "claude": (proj / ".mcp.json", "json_mcp_servers"),
            "cursor": (proj / ".cursor" / "mcp.json", "json_mcp_servers"),
            "codex": (proj / ".codex" / "config.toml", "toml_codex"),
        }

    targets: list[tuple[str, Path, McpConfigVariant]] = []
    seen: set[str] = set()
    for agent in expanded:
        dst, variant = path_map[agent]
        key = os.path.normcase(str(dst))
        if key in seen:
            continue
        seen.add(key)
        targets.append((agent, dst, variant))
    return targets


def _atomic_write_text(path: Path, text: str) -> None:
    """Safely write text via temp file + atomic replace, preserving symlinks and file mode."""
    target = path.resolve() if path.is_symlink() else path
    target.parent.mkdir(parents=True, exist_ok=True)
    orig_mode: int | None = None
    if target.exists():
        try:
            orig_mode = stat.S_IMODE(target.stat().st_mode)
        except OSError:
            orig_mode = None

    fd, tmp_name = tempfile.mkstemp(prefix=".makulore-mcp-", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        if orig_mode is not None:
            try:
                os.chmod(tmp_path, orig_mode)
            except OSError:
                pass
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _load_json_root(path: Path) -> dict[str, object]:
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8-sig")
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in {path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected a JSON object at root of {path}.")
    return parsed


def _json_desired_entry(
    variant: Literal["json_mcp_servers", "json_vscode"],
    command: str,
    args: Sequence[str],
) -> tuple[str, dict[str, object]]:
    if variant == "json_vscode":
        return "servers", {"type": "stdio", "command": command, "args": list(args)}
    return "mcpServers", {"command": command, "args": list(args)}


def _plan_json_install(
    path: Path,
    variant: Literal["json_mcp_servers", "json_vscode"],
    *,
    server_name: str,
    command: str,
    args: Sequence[str],
    force: bool,
) -> tuple[Literal["installed", "updated", "unchanged", "skipped"], str | None]:
    root = _load_json_root(path)
    container_key, desired = _json_desired_entry(variant, command, args)

    existing_container = root.get(container_key)
    if existing_container is None:
        servers: dict[str, object] = {}
        root[container_key] = servers
    elif isinstance(existing_container, dict):
        servers = existing_container
    else:
        raise ValueError(f"Expected '{container_key}' to be a JSON object in {path}.")

    if server_name in servers:
        if servers[server_name] == desired:
            return "unchanged", None
        if not force:
            return "skipped", None
        servers[server_name] = desired
        return "updated", json.dumps(root, indent=2, ensure_ascii=False) + "\n"

    servers[server_name] = desired
    return "installed", json.dumps(root, indent=2, ensure_ascii=False) + "\n"


def _plan_json_uninstall(
    path: Path,
    variant: Literal["json_mcp_servers", "json_vscode"],
    *,
    server_name: str,
) -> tuple[Literal["removed", "not_found"], str | None]:
    if not path.exists():
        return "not_found", None
    root = _load_json_root(path)
    container_key = "servers" if variant == "json_vscode" else "mcpServers"
    existing_container = root.get(container_key)
    if existing_container is None:
        return "not_found", None
    if not isinstance(existing_container, dict):
        raise ValueError(f"Expected '{container_key}' to be a JSON object in {path}.")
    if server_name not in existing_container:
        return "not_found", None

    del existing_container[server_name]
    return "removed", json.dumps(root, indent=2, ensure_ascii=False) + "\n"


def _parse_toml_dotted_keys(inner: str) -> list[str] | None:
    """Parse TOML dotted key segments inside a `[...]` header."""
    keys: list[str] = []
    i = 0
    n = len(inner)
    while i < n:
        while i < n and inner[i] in " \t":
            i += 1
        if i >= n:
            return None
        ch = inner[i]
        if ch == '"':
            j = i + 1
            while j < n:
                if inner[j] == "\\":
                    j += 2
                    continue
                if inner[j] == '"':
                    break
                j += 1
            if j >= n:
                return None
            try:
                seg = tomllib.loads(f"k = {inner[i : j + 1]}")["k"]
            except tomllib.TOMLDecodeError:
                return None
            keys.append(str(seg))
            i = j + 1
        elif ch == "'":
            j = inner.find("'", i + 1)
            if j == -1:
                return None
            keys.append(inner[i + 1 : j])
            i = j + 1
        else:
            m = re.match(r"[A-Za-z0-9_-]+", inner[i:])
            if not m:
                return None
            keys.append(m.group(0))
            i += len(m.group(0))

        while i < n and inner[i] in " \t":
            i += 1
        if i == n:
            break
        if inner[i] != ".":
            return None
        i += 1
    return keys or None


def _parse_toml_header_line(stripped_line: str) -> tuple[bool, list[str] | None]:
    """Return `(is_table_header, dotted_keys)` for a top-level TOML line."""
    if not stripped_line.startswith("["):
        return False, None
    is_array = stripped_line.startswith("[[")
    start = 2 if is_array else 1
    i = start
    n = len(stripped_line)
    in_dq = False
    in_sq = False
    while i < n:
        ch = stripped_line[i]
        if in_dq:
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                in_dq = False
            i += 1
            continue
        if in_sq:
            if ch == "'":
                in_sq = False
            i += 1
            continue
        if ch == '"':
            in_dq = True
            i += 1
            continue
        if ch == "'":
            in_sq = True
            i += 1
            continue
        if ch == "]":
            if is_array:
                if i + 1 >= n or stripped_line[i + 1] != "]":
                    return False, None
                end_idx = i + 2
            else:
                end_idx = i + 1
            rest = stripped_line[end_idx:].strip()
            if rest and not rest.startswith("#"):
                return False, None
            return True, _parse_toml_dotted_keys(stripped_line[start:i])
        i += 1
    return False, None


def _scan_toml_line_state(
    line: str, multiline_delim: str | None, bracket_depth: int
) -> tuple[str | None, int]:
    """Track multiline string and bracket state across one TOML line."""
    i = 0
    n = len(line)
    while i < n:
        if multiline_delim is not None:
            if line.startswith(multiline_delim, i):
                i += 3
                while i < n and line[i] == multiline_delim[0]:
                    i += 1
                multiline_delim = None
                continue
            if multiline_delim == '"""' and line[i] == "\\":
                i += 2
                continue
            i += 1
            continue

        ch = line[i]
        if ch == "#":
            break
        if line.startswith('"""', i) or line.startswith("'''", i):
            multiline_delim = line[i : i + 3]
            i += 3
            continue
        if ch == '"':
            i += 1
            while i < n:
                if line[i] == "\\":
                    i += 2
                    continue
                if line[i] == '"':
                    i += 1
                    break
                i += 1
            continue
        if ch == "'":
            end_sq = line.find("'", i + 1)
            i = n if end_sq == -1 else end_sq + 1
            continue
        if ch in "[{":
            bracket_depth += 1
        elif ch in "]}":
            bracket_depth = max(0, bracket_depth - 1)
        i += 1
    return multiline_delim, bracket_depth


def _trim_join_blank_lines(
    kept: list[str], trailing: list[str] | None = None
) -> None:
    """Normalize blank lines only at a stripped-section join boundary."""
    while kept and not kept[-1].strip():
        kept.pop()
    rest = list(trailing or ())
    while rest and not rest[0].strip():
        rest.pop(0)
    if kept and rest:
        kept.append("\n")
    kept.extend(rest)


def _strip_toml_server_sections(raw: str, server_name: str) -> tuple[str, bool]:
    """Remove `[mcp_servers.<name>]`, subtables, and `[[mcp_servers.<name>.*]]` sections safely."""
    lines = raw.splitlines(keepends=True)
    kept: list[str] = []
    pending_comments: list[str] = []
    skipping = False
    removed_any = False
    just_exited_skip = False
    multiline_delim: str | None = None
    bracket_depth = 0

    for line in lines:
        if multiline_delim is None and bracket_depth == 0:
            is_header, keys = _parse_toml_header_line(line.strip())
            if is_header:
                is_target = (
                    keys is not None
                    and len(keys) >= 2
                    and keys[0] == "mcp_servers"
                    and keys[1] == server_name
                )
                if is_target:
                    skipping = True
                    removed_any = True
                    just_exited_skip = False
                    pending_comments.clear()
                    multiline_delim, bracket_depth = _scan_toml_line_state(
                        line, multiline_delim, bracket_depth
                    )
                    continue
                if skipping:
                    _trim_join_blank_lines(kept, pending_comments)
                    just_exited_skip = not pending_comments
                pending_comments.clear()
                skipping = False
            elif skipping:
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    pending_comments.append(line)
                else:
                    pending_comments.clear()

        if not skipping:
            if just_exited_skip and not line.strip():
                multiline_delim, bracket_depth = _scan_toml_line_state(
                    line, multiline_delim, bracket_depth
                )
                continue
            if just_exited_skip and kept:
                kept.append("\n")
            just_exited_skip = False
            kept.append(line)

        multiline_delim, bracket_depth = _scan_toml_line_state(
            line, multiline_delim, bracket_depth
        )

    if not removed_any:
        return raw, False

    if skipping:
        _trim_join_blank_lines(kept)

    new_text = "".join(kept)
    if new_text and not new_text.endswith("\n"):
        new_text += "\n"
    return new_text, True


def _format_toml_server_block(server_name: str, command: str, args: Sequence[str]) -> str:
    key_part = (
        server_name
        if re.fullmatch(r"[A-Za-z0-9_-]+", server_name)
        else json.dumps(server_name, ensure_ascii=False)
    )
    args_toml = ", ".join(json.dumps(a, ensure_ascii=False) for a in args)
    cmd_toml = json.dumps(command, ensure_ascii=False)
    return f"[mcp_servers.{key_part}]\ncommand = {cmd_toml}\nargs = [{args_toml}]\n"


def _load_toml_root(path: Path) -> tuple[str, dict[str, object]]:
    if not path.exists():
        return "", {}
    raw = path.read_text(encoding="utf-8-sig")
    if not raw.strip():
        return raw, {}
    try:
        parsed = tomllib.loads(raw)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"Invalid TOML in {path}: {exc}") from exc
    return raw, parsed


def _assert_toml_invariants(
    path: Path,
    old_parsed: dict[str, object],
    new_text: str,
    *,
    server_name: str,
    expected_entry: dict[str, object] | None,
) -> None:
    try:
        new_parsed = tomllib.loads(new_text) if new_text.strip() else {}
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"Generated invalid TOML for {path}: {exc}") from exc

    old_top = {k: v for k, v in old_parsed.items() if k != "mcp_servers"}
    new_top = {k: v for k, v in new_parsed.items() if k != "mcp_servers"}
    if new_top != old_top:
        raise ValueError(f"Refusing TOML update that would alter unrelated keys in {path}.")

    old_mcp_raw = old_parsed.get("mcp_servers")
    old_mcp = old_mcp_raw if isinstance(old_mcp_raw, dict) else {}
    new_mcp_raw = new_parsed.get("mcp_servers")
    new_mcp = new_mcp_raw if isinstance(new_mcp_raw, dict) else {}

    old_siblings = {k: v for k, v in old_mcp.items() if k != server_name}
    new_siblings = {k: v for k, v in new_mcp.items() if k != server_name}
    if new_siblings != old_siblings:
        raise ValueError(f"Refusing TOML update that would alter sibling servers in {path}.")

    if expected_entry is None:
        if server_name in new_mcp:
            raise ValueError(f"Failed to completely remove 'mcp_servers.{server_name}' in {path}.")
    elif new_mcp.get(server_name) != expected_entry:
        raise ValueError(f"Failed to safely write 'mcp_servers.{server_name}' in {path}.")


def _plan_toml_install(
    path: Path,
    *,
    server_name: str,
    command: str,
    args: Sequence[str],
    force: bool,
) -> tuple[Literal["installed", "updated", "unchanged", "skipped"], str | None]:
    raw, parsed = _load_toml_root(path)
    mcp_servers = parsed.get("mcp_servers")
    if mcp_servers is not None and not isinstance(mcp_servers, dict):
        raise ValueError(f"Expected '[mcp_servers]' to be a TOML table in {path}.")

    desired: dict[str, object] = {"command": command, "args": list(args)}
    existing_entry = mcp_servers.get(server_name) if isinstance(mcp_servers, dict) else None
    if existing_entry is not None:
        if existing_entry == desired:
            return "unchanged", None
        if not force:
            return "skipped", None
        base_text, stripped = _strip_toml_server_sections(raw, server_name)
        if not stripped:
            raise ValueError(
                f"Cannot safely update non-section entry 'mcp_servers.{server_name}' in {path}."
            )
    else:
        base_text = raw

    block = _format_toml_server_block(server_name, command, args)
    new_text = (base_text.rstrip() + "\n\n" + block) if base_text.strip() else block
    _assert_toml_invariants(path, parsed, new_text, server_name=server_name, expected_entry=desired)
    return ("updated" if existing_entry is not None else "installed"), new_text


def _plan_toml_uninstall(
    path: Path, *, server_name: str
) -> tuple[Literal["removed", "not_found"], str | None]:
    if not path.exists():
        return "not_found", None
    raw, parsed = _load_toml_root(path)
    mcp_servers = parsed.get("mcp_servers")
    if mcp_servers is None:
        return "not_found", None
    if not isinstance(mcp_servers, dict):
        raise ValueError(f"Expected '[mcp_servers]' to be a TOML table in {path}.")
    if server_name not in mcp_servers:
        return "not_found", None

    new_text, stripped = _strip_toml_server_sections(raw, server_name)
    if not stripped:
        raise ValueError(
            f"Cannot safely remove non-section entry 'mcp_servers.{server_name}' in {path}."
        )
    _assert_toml_invariants(path, parsed, new_text, server_name=server_name, expected_entry=None)
    return "removed", new_text


def install_mcp(
    agents: Sequence[str] | None = None,
    *,
    scope: Literal["global", "project"] = "global",
    force: bool = False,
    command: str = "makulore",
    args: Sequence[str] = ("mcp",),
    server_name: str = SERVER_NAME,
    home_dir: Path | None = None,
    project_dir: Path | None = None,
) -> list[McpInstallResult]:
    """Install the Makulore MCP server config into one or more coding-agent config files."""
    clean_server = server_name.strip()
    clean_command = command.strip()
    if not clean_server:
        raise ValueError("Server name cannot be blank.")
    if not clean_command:
        raise ValueError("Command cannot be blank.")

    targets = resolve_mcp_targets(
        agents or ("all",),
        scope=scope,
        home_dir=home_dir,
        project_dir=project_dir,
    )
    planned: list[tuple[Path, str | None, McpInstallResult]] = []
    for agent, dst, variant in targets:
        if variant == "toml_codex":
            status, new_text = _plan_toml_install(
                dst,
                server_name=clean_server,
                command=clean_command,
                args=args,
                force=force,
            )
            fmt: Literal["json", "toml"] = "toml"
        else:
            status, new_text = _plan_json_install(
                dst,
                variant,
                server_name=clean_server,
                command=clean_command,
                args=args,
                force=force,
            )
            fmt = "json"
        planned.append(
            (
                dst,
                new_text,
                McpInstallResult(
                    server=clean_server,
                    agent=agent,
                    path=str(dst),
                    format=fmt,
                    status=status,
                ),
            )
        )

    for dst, new_text, _ in planned:
        if new_text is not None:
            _atomic_write_text(dst, new_text)
    return [result for _, _, result in planned]


def uninstall_mcp(
    agents: Sequence[str] | None = None,
    *,
    scope: Literal["global", "project"] = "global",
    server_name: str = SERVER_NAME,
    home_dir: Path | None = None,
    project_dir: Path | None = None,
) -> list[McpInstallResult]:
    """Remove the Makulore MCP server entry from coding-agent config files without touching other entries."""
    clean_server = server_name.strip()
    if not clean_server:
        raise ValueError("Server name cannot be blank.")

    targets = resolve_mcp_targets(
        agents or ("all",),
        scope=scope,
        home_dir=home_dir,
        project_dir=project_dir,
    )
    planned: list[tuple[Path, str | None, McpInstallResult]] = []
    for agent, dst, variant in targets:
        if variant == "toml_codex":
            status, new_text = _plan_toml_uninstall(dst, server_name=clean_server)
            fmt: Literal["json", "toml"] = "toml"
        else:
            status, new_text = _plan_json_uninstall(dst, variant, server_name=clean_server)
            fmt = "json"
        planned.append(
            (
                dst,
                new_text,
                McpInstallResult(
                    server=clean_server,
                    agent=agent,
                    path=str(dst),
                    format=fmt,
                    status=status,
                ),
            )
        )

    for dst, new_text, _ in planned:
        if new_text is not None:
            _atomic_write_text(dst, new_text)
    return [result for _, _, result in planned]
