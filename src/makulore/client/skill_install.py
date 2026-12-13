"""Install the bundled Makulore skill into coding-agent skill directories."""

from __future__ import annotations

import os
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from makulore.config import find_skill_path

SKILL_NAME = "makulore-ingest"
BUNDLED_SKILLS = ("makulore-ingest", "makulore-ask", "makulore-lint")
_SKILL_ALIASES = {
    "ingest": "makulore-ingest",
    "makulore-ingest": "makulore-ingest",
    "ask": "makulore-ask",
    "makulore-ask": "makulore-ask",
    "lint": "makulore-lint",
    "makulore-lint": "makulore-lint",
}
SUPPORTED_AGENTS = ("all", "antigravity", "claude", "copilot", "codex", "cursor", "agents")

_GLOBAL_ALL_AGENTS = ("antigravity", "claude", "agents")
_PROJECT_ALL_AGENTS = ("agents", "claude")


class SkillInstallResult(BaseModel):
    """Outcome of installing one bundled skill for one coding agent target."""

    skill: str = SKILL_NAME
    agent: str
    path: str
    mode: Literal["copy", "link"]
    status: Literal["installed", "updated", "skipped"]


def resolve_skill_names(skills: Sequence[str] | None = None) -> list[str]:
    """Normalize skill names/aliases ('all', 'ingest', 'ask', 'lint', 'makulore-*') into bundled skill folder names."""
    normalized = [s.strip().lower() for s in (skills or ()) if s.strip()]
    if not normalized:
        normalized = ["all"]
    resolved: list[str] = []
    seen: set[str] = set()
    for item in normalized:
        if item == "all":
            for b in BUNDLED_SKILLS:
                if b not in seen:
                    seen.add(b)
                    resolved.append(b)
        elif item in _SKILL_ALIASES:
            canonical = _SKILL_ALIASES[item]
            if canonical not in seen:
                seen.add(canonical)
                resolved.append(canonical)
        else:
            valid = ", ".join(["all", *BUNDLED_SKILLS])
            raise ValueError(f"Unknown skill {item!r}. Choose from: {valid}.")
    return resolved


def _is_link_or_junction(path: Path) -> bool:
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _validate_skill_name(skill_name: str) -> str:
    cleaned = (skill_name or "").strip()
    if (
        not cleaned
        or cleaned in {".", ".."}
        or "/" in cleaned
        or "\\" in cleaned
        or Path(cleaned).name != cleaned
    ):
        raise ValueError(f"Invalid skill name: {skill_name!r}")
    return cleaned


def resolve_skill_targets(
    agents: Sequence[str],
    *,
    scope: Literal["global", "project"] = "global",
    home_dir: Path | None = None,
    project_dir: Path | None = None,
    skill_name: str = SKILL_NAME,
) -> list[tuple[str, Path]]:
    """Resolve and deduplicate target installation directories for the requested agents."""
    if scope not in {"global", "project"}:
        raise ValueError(f"Invalid scope {scope!r}; expected 'global' or 'project'.")
    skill_name = _validate_skill_name(skill_name)

    normalized = [a.strip().lower() for a in agents if a.strip()]
    if not normalized:
        normalized = ["all"]

    invalid = [a for a in normalized if a not in SUPPORTED_AGENTS]
    if invalid:
        valid_list = ", ".join(SUPPORTED_AGENTS)
        raise ValueError(f"Unknown agent(s): {', '.join(invalid)}. Choose from: {valid_list}.")

    expanded: list[str] = []
    for agent in normalized:
        if agent == "all":
            expanded.extend(_GLOBAL_ALL_AGENTS if scope == "global" else _PROJECT_ALL_AGENTS)
        else:
            expanded.append(agent)

    if scope == "global":
        base = home_dir or Path.home()
        copilot_home = (
            Path(os.environ["COPILOT_HOME"]).expanduser()
            if (home_dir is None and os.environ.get("COPILOT_HOME"))
            else base / ".copilot"
        )
        path_map: dict[str, Path] = {
            "antigravity": base / ".gemini" / "config" / "skills" / skill_name,
            "claude": base / ".claude" / "skills" / skill_name,
            "copilot": copilot_home / "skills" / skill_name,
            "codex": base / ".codex" / "skills" / skill_name,
            "cursor": base / ".cursor" / "skills" / skill_name,
            "agents": base / ".agents" / "skills" / skill_name,
        }
    else:
        proj = (project_dir or Path.cwd()).resolve()
        agents_dir = proj / ".agents" / "skills" / skill_name
        path_map = {
            "antigravity": agents_dir,
            "codex": agents_dir,
            "cursor": agents_dir,
            "agents": agents_dir,
            "claude": proj / ".claude" / "skills" / skill_name,
            "copilot": proj / ".github" / "skills" / skill_name,
        }

    targets: list[tuple[str, Path]] = []
    seen: set[str] = set()
    for agent in expanded:
        dst = path_map[agent]
        key = os.path.normcase(str(dst))
        if key in seen:
            continue
        seen.add(key)
        targets.append((agent, dst))
    return targets


def _remove_existing_target(dst: Path) -> None:
    """Safely remove an existing directory, symlink, junction, or file."""
    if dst.is_symlink():
        dst.unlink()
    elif hasattr(dst, "is_junction") and dst.is_junction():
        # Removing a Windows junction via rmdir detaches only the reparse point.
        dst.rmdir()
    elif dst.is_dir():
        shutil.rmtree(dst)
    elif dst.exists():
        dst.unlink()


def _create_directory_link(src: Path, dst: Path) -> None:
    """Create a directory symlink (POSIX) or NTFS junction (Windows)."""
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(src), str(dst))
    else:
        os.symlink(src, dst, target_is_directory=True)


def install_skill(
    agents: Sequence[str] | None = None,
    *,
    scope: Literal["global", "project"] = "global",
    link: bool = False,
    force: bool = False,
    home_dir: Path | None = None,
    project_dir: Path | None = None,
    source_skill_file: Path | None = None,
    skills: Sequence[str] | None = None,
) -> list[SkillInstallResult]:
    """Install one or all bundled Makulore skills to coding-agent directories."""
    if source_skill_file is not None and skills is None:
        selected_skills = [_validate_skill_name(source_skill_file.resolve().parent.name)]
    else:
        selected_skills = resolve_skill_names(skills)
        if source_skill_file is not None and len(selected_skills) > 1:
            raise ValueError("source_skill_file cannot be used when installing multiple skills.")
    mode: Literal["copy", "link"] = "link" if link else "copy"
    results: list[SkillInstallResult] = []

    for skill_name in selected_skills:
        skill_file = source_skill_file or find_skill_path(skill_name)
        if not skill_file.is_file():
            raise FileNotFoundError(f"Bundled skill file not found at {skill_file}")

        src_dir = skill_file.parent.resolve()
        targets = resolve_skill_targets(
            agents or (),
            scope=scope,
            home_dir=home_dir,
            project_dir=project_dir,
            skill_name=skill_name,
        )

        for agent, dst in targets:
            dst.parent.mkdir(parents=True, exist_ok=True)
            is_link = _is_link_or_junction(dst)
            existed = dst.exists() or is_link

            # Never delete or overwrite the bundled source directory itself.
            if existed and not is_link and dst.resolve() == src_dir:
                results.append(
                    SkillInstallResult(
                        skill=skill_name, agent=agent, path=str(dst), mode=mode, status="skipped"
                    )
                )
                continue

            if existed and not force:
                results.append(
                    SkillInstallResult(
                        skill=skill_name, agent=agent, path=str(dst), mode=mode, status="skipped"
                    )
                )
                continue

            backup_dst: Path | None = None
            if existed:
                backup_dst = dst.with_name(f".{dst.name}.bak-{os.getpid()}")
                if backup_dst.exists() or _is_link_or_junction(backup_dst):
                    _remove_existing_target(backup_dst)
                os.replace(dst, backup_dst)

            try:
                if link:
                    _create_directory_link(src_dir, dst)
                else:
                    shutil.copytree(src_dir, dst)
            except BaseException:
                if dst.exists() or _is_link_or_junction(dst):
                    _remove_existing_target(dst)
                if backup_dst is not None and (backup_dst.exists() or _is_link_or_junction(backup_dst)):
                    os.replace(backup_dst, dst)
                raise
            if backup_dst is not None and (backup_dst.exists() or _is_link_or_junction(backup_dst)):
                _remove_existing_target(backup_dst)

            results.append(
                SkillInstallResult(
                    skill=skill_name,
                    agent=agent,
                    path=str(dst),
                    mode=mode,
                    status="updated" if existed else "installed",
                )
            )
    return results
