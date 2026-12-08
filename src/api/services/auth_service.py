"""
Authentication token provider and security dependencies.
"""
from __future__ import annotations

import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from sqlalchemy.orm import Session

from src.config.settings import get_settings
from src.db.crud import get_user_by_id
from src.db.models import User
from src.db.session import get_db

AUTH_ALGO = "HS256"
ACCESS_EXP_MINUTES = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "60"))
REFRESH_EXP_DAYS = int(os.getenv("REFRESH_TOKEN_EXPIRE_DAYS", "7"))
_EPHEMERAL_DEV_SECRET = secrets.token_urlsafe(32)


def get_auth_secret() -> str:
    """Resolve JWT signing secret, failing closed in production when unset."""
    settings = get_settings()
    secret = (settings.jwt_secret_key or os.getenv("JWT_SECRET_KEY", "")).strip()
    if not secret:
        if settings.is_production:
            raise RuntimeError("JWT_SECRET_KEY must be set when APP_ENV=production.")
        return _EPHEMERAL_DEV_SECRET
    return secret


def validate_security_settings() -> None:
    """Validate mandatory security settings at application startup."""
    get_auth_secret()

bearer_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/login", auto_error=False)


def issue_token(subject: str, token_kind: str, lifetime: timedelta) -> str:
    expires = datetime.now(timezone.utc) + lifetime
    claims = {
        "sub": subject,
        "type": token_kind,
        "exp": expires,
        "iat": datetime.now(timezone.utc),
    }
    return jwt.encode(claims, get_auth_secret(), algorithm=AUTH_ALGO)


def create_access_token(data: Dict[str, Any]) -> str:
    return issue_token(
        subject=str(data.get("sub", "")),
        token_kind="access",
        lifetime=timedelta(minutes=ACCESS_EXP_MINUTES),
    )


def create_refresh_token(data: Dict[str, Any]) -> str:
    return issue_token(
        subject=str(data.get("sub", "")),
        token_kind="refresh",
        lifetime=timedelta(days=REFRESH_EXP_DAYS),
    )


def parse_token(raw_token: str, required_kind: str = "access") -> Dict[str, Any]:
    unauthorized_exc = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid credentials or session expired",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        secret = get_auth_secret()
    except RuntimeError as err:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(err),
        )
    try:
        decoded = jwt.decode(raw_token, secret, algorithms=[AUTH_ALGO])
        if decoded.get("type") != required_kind or not decoded.get("sub"):
            raise unauthorized_exc
        return decoded
    except JWTError:
        raise unauthorized_exc


async def get_current_user(
    token: Optional[str] = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session token missing",
        )
    claims = parse_token(token, required_kind="access")
    uid = claims["sub"]
    user_record = get_user_by_id(db, uid)
    if not user_record or not user_record.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User unavailable or deactivated",
        )
    return user_record


async def get_tenant_id(
    token: Optional[str] = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> str:
    """
    Resolve authenticated tenant_id from Bearer JWT.
    Never trusts client-supplied tenant_id in request bodies.
    Falls back to 'default' only when no Bearer token is provided and ALLOW_ANON_DEV is enabled.
    """
    if not token:
        if get_settings().effective_allow_anon:
            return "default"
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    user = await get_current_user(token=token, db=db)
    return f"user_{user.id}"
