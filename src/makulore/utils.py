"""Shared pure helper utilities used across Makulore modules."""

from __future__ import annotations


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
