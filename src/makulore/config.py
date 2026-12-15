"""Configuration loading for Makulore server and client."""

from __future__ import annotations

import os
import secrets
import ssl
import tempfile
import time
import tomllib
from pathlib import Path
from typing import Literal

import tomli_w
from pydantic import BaseModel, Field, field_validator

from makulore.utils import atomic_write_text


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


class ServerConfig(BaseModel):
    """Configuration for the Makulore server."""

    data_dir: Path = Field(default_factory=lambda: Path("./data"))
    auth_mode: Literal["token", "trusted"] = "token"
    allow_anon_read: bool = False
    secret_key: str = ""
    admin_user: str = "admin"
    admin_password: str = ""
    admin_token: str = ""
    host: str = "127.0.0.1"
    port: int = 8000
    trust_proxy_headers: bool = False
    ask_hit_quota: int = Field(default=20, ge=1, le=100)
    ask_record_quota: int = Field(default=40, ge=1, le=500)
    lint_bloated_heading: int = Field(default=15, ge=2, le=500)
    lint_bloated_title: int = Field(default=40, ge=2, le=2000)
    lint_stale_days: int = Field(default=180, ge=1, le=3650)
    lint_duplicate_similarity: float = Field(default=0.65, ge=0.2, le=1.0)

    @field_validator("port")
    @classmethod
    def _validate_port(cls, value: int) -> int:
        if not 1 <= value <= 65535:
            raise ValueError("port must be between 1 and 65535")
        return value

    @property
    def db_path(self) -> Path:
        return self.data_dir / "makulore.sqlite3"

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def kb_dir(self) -> Path:
        return self.data_dir / "kb"

    def ensure_directories(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        self.kb_dir.mkdir(parents=True, exist_ok=True)

    def resolved_secret_key(self) -> str:
        if self.secret_key:
            return self.secret_key
        key_file = self.data_dir / ".secret_key"
        self.ensure_directories()
        if key_file.exists():
            stored = key_file.read_text(encoding="utf-8").strip()
            if stored:
                self.secret_key = stored
                return stored
        generated = secrets.token_urlsafe(32)
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(self.data_dir),
                prefix=".secret_tmp_",
                delete=False,
            ) as tmp:
                tmp_path = tmp.name
                tmp.write(generated)
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            try:
                os.link(tmp_path, str(key_file))
                self.secret_key = generated
                return generated
            except FileExistsError:
                for _ in range(10):
                    stored = key_file.read_text(encoding="utf-8").strip()
                    if stored:
                        self.secret_key = stored
                        return stored
                    time.sleep(0.02)
                raise RuntimeError(f"Secret key file {key_file} exists but is empty") from None
        finally:
            if tmp_path is not None and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    @classmethod
    def from_env(cls, **overrides: object) -> ServerConfig:
        raw_mode = (os.environ.get("MAKULORE_AUTH_MODE") or "token").strip().lower()
        if raw_mode not in {"token", "trusted"} and overrides.get("auth_mode") is None:
            raise ValueError(
                f"Invalid MAKULORE_AUTH_MODE={raw_mode!r}; expected 'token' or 'trusted'"
            )
        auth_mode: Literal["token", "trusted"] = (
            "trusted" if raw_mode == "trusted" else "token"
        )
        if overrides.get("port") is not None:
            resolved_port = overrides["port"]
        else:
            raw_port = os.environ.get("MAKULORE_PORT", "").strip()
            resolved_port = int(raw_port) if raw_port else 8000
        data: dict[str, object] = {
            "data_dir": Path(os.environ.get("MAKULORE_DATA_DIR") or "./data"),
            "auth_mode": auth_mode,
            "allow_anon_read": _env_bool("MAKULORE_ALLOW_ANON_READ", False),
            "secret_key": os.environ.get("MAKULORE_SECRET_KEY", ""),
            "admin_user": os.environ.get("MAKULORE_ADMIN_USER") or "admin",
            "admin_password": os.environ.get("MAKULORE_ADMIN_PASSWORD", ""),
            "admin_token": os.environ.get("MAKULORE_ADMIN_TOKEN", ""),
            "host": os.environ.get("MAKULORE_HOST") or "127.0.0.1",
            "port": resolved_port,
            "trust_proxy_headers": _env_bool("MAKULORE_TRUST_PROXY_HEADERS", False),
        }
        for env_name, cfg_key in (
            ("MAKULORE_ASK_HIT_QUOTA", "ask_hit_quota"),
            ("MAKULORE_ASK_RECORD_QUOTA", "ask_record_quota"),
            ("MAKULORE_LINT_BLOATED_HEADING", "lint_bloated_heading"),
            ("MAKULORE_LINT_BLOATED_TITLE", "lint_bloated_title"),
            ("MAKULORE_LINT_STALE_DAYS", "lint_stale_days"),
        ):
            if overrides.get(cfg_key) is None:
                raw_q = os.environ.get(env_name, "").strip()
                if raw_q:
                    data[cfg_key] = int(raw_q)
        if overrides.get("lint_duplicate_similarity") is None:
            raw_sim = os.environ.get("MAKULORE_LINT_DUPLICATE_SIMILARITY", "").strip()
            if raw_sim:
                data["lint_duplicate_similarity"] = float(raw_sim)
        for key, value in overrides.items():
            if value is not None:
                data[key] = value
        return cls.model_validate(data)


def build_ca_ssl_context(ca_cert: str | Path) -> ssl.SSLContext:
    """Validate a PEM CA certificate file and build an `ssl.SSLContext` for HTTPS verification."""
    ca_path = Path(ca_cert).expanduser().resolve()
    if not ca_path.is_file():
        raise ValueError(f"CA certificate file not found: {ca_path}")
    try:
        return ssl.create_default_context(cafile=str(ca_path))
    except (ssl.SSLError, OSError) as exc:
        raise ValueError(f"Invalid CA certificate file {ca_path}: {exc}") from exc


def default_client_config_path() -> Path:
    custom = os.environ.get("MAKULORE_CONFIG_PATH")
    if custom:
        return Path(custom).expanduser()
    return Path.home() / ".makulore" / "config.toml"


DecisionProvider = Literal["none", "jev", "google"]


class ClientConfig(BaseModel):
    """Configuration for the Makulore CLI and MCP client."""

    server_url: str = "http://127.0.0.1:8000"
    token: str = ""
    user_name: str = ""
    jira_url: str = ""
    jira_email: str = ""
    jira_api_token: str = ""
    jira_personal_token: str = ""
    confluence_url: str = ""
    confluence_email: str = ""
    confluence_api_token: str = ""
    confluence_personal_token: str = ""
    decision_provider: DecisionProvider = "none"
    decision_api_key: str = ""
    decision_model: str = ""
    decision_base_url: str = ""
    decision_threshold: float = Field(default=0.3, ge=0.05, le=0.99)
    decision_timeout: float = Field(default=30.0, ge=1.0, le=120.0)
    temp_dir: str = ""
    ca_cert: str = ""

    def decision_enabled(self) -> bool:
        return self.decision_provider != "none" and bool(self.decision_api_key.strip())

    def resolved_temp_dir(self) -> Path | None:
        cleaned = self.temp_dir.strip()
        if not cleaned:
            return None
        return Path(cleaned).expanduser().resolve()

    def resolved_ca_cert(self) -> Path | None:
        cleaned = self.ca_cert.strip()
        if not cleaned:
            return None
        return Path(cleaned).expanduser().resolve()

    @classmethod
    def load(cls, path: Path | None = None, *, include_env: bool = True) -> ClientConfig:
        cfg_path = path or default_client_config_path()
        file_data: dict[str, object] = {}
        if cfg_path.exists():
            with cfg_path.open("rb") as f:
                file_data = tomllib.load(f)

        merged = dict(file_data)
        raw_file_dp = merged.get("decision_provider")
        file_provider = (
            str(raw_file_dp).strip().lower() if raw_file_dp is not None else "none"
        )
        if "decision_provider" in merged and raw_file_dp is not None:
            merged["decision_provider"] = file_provider or "none"

        if include_env:
            env_overrides: dict[str, object] = {
                "server_url": os.environ.get("MAKULORE_SERVER_URL"),
                "token": os.environ.get("MAKULORE_TOKEN"),
                "user_name": os.environ.get("MAKULORE_USER"),
                "jira_url": os.environ.get("JIRA_URL"),
                "jira_email": os.environ.get("JIRA_EMAIL"),
                "jira_api_token": os.environ.get("JIRA_API_TOKEN"),
                "jira_personal_token": os.environ.get("JIRA_PERSONAL_TOKEN"),
                "confluence_url": os.environ.get("CONFLUENCE_URL"),
                "confluence_email": os.environ.get("CONFLUENCE_EMAIL"),
                "confluence_api_token": os.environ.get("CONFLUENCE_API_TOKEN"),
                "confluence_personal_token": os.environ.get("CONFLUENCE_PERSONAL_TOKEN"),
                "decision_model": os.environ.get("MAKULORE_DECISION_MODEL"),
                "decision_base_url": os.environ.get("MAKULORE_DECISION_BASE_URL"),
                "decision_api_key": os.environ.get("MAKULORE_DECISION_API_KEY"),
                "temp_dir": (os.environ.get("MAKULORE_TEMP_DIR") or "").strip() or None,
                "ca_cert": (os.environ.get("MAKULORE_CA_CERT") or "").strip() or None,
            }
            raw_dp = os.environ.get("MAKULORE_DECISION_PROVIDER", "").strip().lower()
            if raw_dp:
                env_overrides["decision_provider"] = raw_dp
                if raw_dp != file_provider:
                    # Avoid leaking file-sourced key/model/base_url across providers.
                    for field in ("decision_api_key", "decision_model", "decision_base_url"):
                        merged.pop(field, None)
            raw_thresh = os.environ.get("MAKULORE_DECISION_THRESHOLD", "").strip()
            if raw_thresh:
                env_overrides["decision_threshold"] = float(raw_thresh)
            raw_timeout = os.environ.get("MAKULORE_DECISION_TIMEOUT", "").strip()
            if raw_timeout:
                env_overrides["decision_timeout"] = float(raw_timeout)
            for key, val in env_overrides.items():
                if val is not None and val != "":
                    merged[key] = val

            resolved_provider = str(merged.get("decision_provider", "none")).strip().lower()
            if resolved_provider:
                merged["decision_provider"] = resolved_provider
            if not str(merged.get("decision_api_key", "")).strip():
                if resolved_provider == "jev":
                    fallback_key = os.environ.get("TYPESAFE_API_KEY", "").strip()
                    if fallback_key:
                        merged["decision_api_key"] = fallback_key
                elif resolved_provider == "google":
                    fallback_key = (
                        os.environ.get("GEMINI_API_KEY", "").strip()
                        or os.environ.get("GOOGLE_API_KEY", "").strip()
                    )
                    if fallback_key:
                        merged["decision_api_key"] = fallback_key
        return cls.model_validate(merged)

    def save(self, path: Path | None = None) -> Path:
        cfg_path = path or default_client_config_path()
        payload = self.model_dump(exclude_none=True)
        content = tomli_w.dumps(payload)
        return atomic_write_text(
            cfg_path,
            content,
            prefix=".tmp_",
            suffix=".toml",
            mode=0o600,
        )


def find_skill_path(skill_name: str = "makulore-ingest") -> Path:
    """Return the path to a bundled SKILL.md (default: makulore-ingest)."""
    pkg_skill = Path(__file__).resolve().parent / "skills" / skill_name / "SKILL.md"
    if pkg_skill.exists():
        return pkg_skill
    repo_skill = Path(__file__).resolve().parents[2] / "skills" / skill_name / "SKILL.md"
    if repo_skill.exists():
        return repo_skill
    return pkg_skill
