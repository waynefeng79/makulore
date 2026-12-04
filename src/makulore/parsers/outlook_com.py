"""Windows Classic Outlook COM bridge to export the active/selected email as .msg."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

_OUTLOOK_EXPORT_PS = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$outDir = $env:MAKULORE_OUT_DIR
if (-not $outDir) {
    throw "MAKULORE_OUT_DIR environment variable is not set."
}

try {
    $outlook = [Runtime.InteropServices.Marshal]::GetActiveObject("Outlook.Application")
} catch {
    throw "Classic Outlook desktop is not running (COM Outlook.Application unavailable)."
}

$item = $null
try {
    $inspector = $outlook.ActiveInspector()
    if ($null -ne $inspector -and $null -ne $inspector.CurrentItem) {
        $item = $inspector.CurrentItem
    }
} catch {}

if ($null -eq $item) {
    try {
        $explorer = $outlook.ActiveExplorer()
        if ($null -ne $explorer -and $null -ne $explorer.Selection -and $explorer.Selection.Count -ge 1) {
            $item = $explorer.Selection.Item(1)
        }
    } catch {}
}

if ($null -eq $item) {
    throw "No open or selected Outlook item found."
}

# 43 = olMail
if ($item.Class -ne 43) {
    throw ("Selected Outlook item is not an email message (Class=" + $item.Class + ").")
}

$subj = [string]$item.Subject
if ([string]::IsNullOrWhiteSpace($subj)) {
    $subj = "outlook_email"
}
$safe = ($subj -replace '[\\/:*?"<>|\x00-\x1f]', '_').Trim(' .')
if ([string]::IsNullOrWhiteSpace($safe)) {
    $safe = "outlook_email"
}
if ($safe.Length -gt 80) {
    $safe = $safe.Substring(0, 80).TrimEnd(' .')
}
if (($safe -split '\.', 2)[0] -match '^(?i)(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])$') {
    $safe = "email_" + $safe
}
$dest = Join-Path $outDir ($safe + ".msg")

# 9 = olMSGUnicode, fallback to 3 = olMSG
try {
    $item.SaveAs($dest, 9)
} catch {
    $item.SaveAs($dest, 3)
}

Write-Output $dest
""".strip()


def export_current_outlook_email(staging_dir: Path) -> Path:
    """Save the currently opened or selected Classic Outlook email into staging_dir as a .msg file."""
    if os.name != "nt":
        raise RuntimeError("Outlook COM current-email capture is only supported on Windows.")

    staging_dir.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "MAKULORE_OUT_DIR": str(staging_dir.resolve())}
    try:
        proc = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                _OUTLOOK_EXPORT_PS,
            ],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("Timed out exporting current Outlook email via COM") from exc
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"Failed to export current Outlook email via COM: {err}")

    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    if not lines:
        raise RuntimeError("Outlook COM export did not return a saved .msg path.")
    saved_path = Path(lines[-1])
    if not saved_path.is_file():
        raise FileNotFoundError(f"Outlook COM saved file not found: {saved_path}")
    return saved_path
