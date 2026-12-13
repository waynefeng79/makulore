"""Authentication, session cookies, and first-boot admin bootstrap."""

from __future__ import annotations

import hmac
import logging
import re
import secrets

from fastapi import Depends, HTTPException, Request, status
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from makulore.config import ServerConfig
from makulore.db.repository import ConflictError, MakuloreRepository
from makulore.models import UserPublic

logger = logging.getLogger("makulore.auth")

SESSION_COOKIE_NAME = "makulore_session"
FLASH_TOKEN_COOKIE_NAME = "makulore_flash_token"
SESSION_MAX_AGE = 60 * 60 * 24 * 14
_FLASH_TOKEN_MAX_AGE = 120
_TRUSTED_ACTOR_RE = re.compile(r"[^a-zA-Z0-9._@-]+")


def is_trusted_user(user: UserPublic | None) -> bool:
    return bool(user and user.id.startswith("trusted:"))


def sanitize_trusted_actor(raw: str | None) -> str:
    cleaned = _TRUSTED_ACTOR_RE.sub("-", (raw or "").strip()).strip("-")
    return (cleaned[:64] if cleaned else "") or "local-user"


class AuthService:
    """Handles token auth, browser session cookies, and trusted-LAN mode."""

    def __init__(self, config: ServerConfig, repo: MakuloreRepository) -> None:
        self.config = config
        self.repo = repo
        secret_key = config.resolved_secret_key()
        self.serializer = URLSafeTimedSerializer(secret_key, salt="makulore-session-v1")
        self.flash_serializer = URLSafeTimedSerializer(
            secret_key, salt="makulore-flash-token-v1"
        )
        self.bootstrap_info: dict[str, str] = {}

    def bootstrap_admin_if_needed(self) -> None:
        if self.config.auth_mode != "token":
            return
        if self.repo.count_users() > 0:
            return
        password = self.config.admin_password or secrets.token_urlsafe(12)
        try:
            admin = self.repo.create_user(
                username=self.config.admin_user,
                display_name="Administrator",
                role="admin",
                password=password,
            )
        except ConflictError:
            return
        raw_token = self.config.admin_token or None
        tok = self.repo.create_api_token(
            admin.id, name="bootstrap-admin", raw_token=raw_token
        )
        self.bootstrap_info = {
            "username": admin.username,
            "password": password,
            "token": tok.token,
        }
        logger.warning(
            "Bootstrapped initial Makulore admin user=%r password=%r token=%r",
            admin.username,
            password,
            tok.token,
        )

    def sign_session(
        self,
        user_id: str,
        password_fingerprint: str | None = None,
        *,
        token_id: str | None = None,
    ) -> str:
        pfp = (
            self.repo.get_user_password_fingerprint(user_id)
            if password_fingerprint is None
            else password_fingerprint
        )
        payload: dict[str, str] = {"uid": user_id, "pfp": pfp}
        if token_id:
            payload["tid"] = token_id
        return self.serializer.dumps(payload)

    def verify_session(self, cookie_value: str) -> UserPublic | None:
        if not cookie_value:
            return None
        try:
            data = self.serializer.loads(cookie_value, max_age=SESSION_MAX_AGE)
            uid = data.get("uid")
            if not uid:
                return None
            res = self.repo.get_user_with_password_fingerprint(uid)
            if res is None:
                return None
            user, expected_pfp = res
            token_pfp = str(data.get("pfp") or "")
            if not token_pfp or not hmac.compare_digest(token_pfp, expected_pfp):
                return None
            tok_id = str(data.get("tid") or "")
            if tok_id and not self.repo.token_exists(tok_id, str(uid)):
                return None
            return user
        except (BadSignature, SignatureExpired, LookupError):
            return None

    def sign_flash_token(self, raw_token: str, *, user_id: str, token_id: str) -> str:
        return self.flash_serializer.dumps({"ft": raw_token, "uid": user_id, "tid": token_id})

    def verify_flash_token(
        self,
        cookie_value: str,
        *,
        expected_user_id: str,
        expected_token_id: str = "",
    ) -> tuple[str | None, bool]:
        """Verify scoped flash token cookie. Returns (raw_token, should_clear_cookie)."""
        if not cookie_value:
            return None, False
        try:
            data = self.flash_serializer.loads(cookie_value, max_age=_FLASH_TOKEN_MAX_AGE)
        except (BadSignature, SignatureExpired):
            return None, True
        if not isinstance(data, dict):
            return None, True
        ft = str(data.get("ft") or "")
        uid = str(data.get("uid") or "")
        tid = str(data.get("tid") or "")
        if not ft:
            return None, True
        if uid != expected_user_id:
            return None, False
        if expected_token_id and tid and tid != expected_token_id:
            return None, False
        return ft, True

    def resolve_user(self, request: Request) -> UserPublic | None:
        if self.config.auth_mode == "trusted":
            actor = sanitize_trusted_actor(request.headers.get("X-Makulore-User"))
            return UserPublic(
                id=f"trusted:{actor}",
                username=actor,
                display_name=actor,
                email="",
                role="admin",
                created_at="",
            )

        auth_header = request.headers.get("Authorization", "")
        if auth_header.lower().startswith("bearer "):
            raw_token = auth_header[7:].strip()
            return self.repo.authenticate_token(raw_token)

        cookie_val = request.cookies.get(SESSION_COOKIE_NAME)
        if cookie_val:
            return self.verify_session(cookie_val)
        return None


def get_auth_service(request: Request) -> AuthService:
    return request.app.state.auth


def get_current_user_optional(
    request: Request,
    auth: AuthService = Depends(get_auth_service),
) -> UserPublic | None:
    return auth.resolve_user(request)


def require_read_user(
    auth: AuthService = Depends(get_auth_service),
    user: UserPublic | None = Depends(get_current_user_optional),
) -> UserPublic | None:
    if user is not None:
        return user
    if auth.config.allow_anon_read:
        return None
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication required",
        headers={"WWW-Authenticate": "Bearer"},
    )


def require_user(
    user: UserPublic | None = Depends(get_current_user_optional),
) -> UserPublic:
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


def require_author(user: UserPublic = Depends(require_user)) -> UserPublic:
    if user.role not in {"author", "admin"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Author or admin role required",
        )
    return user


def require_admin(user: UserPublic = Depends(require_user)) -> UserPublic:
    if user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin role required",
        )
    return user
