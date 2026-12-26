"""Password hashing, JWT issuance, and current-user dependencies."""

from datetime import datetime, timedelta, timezone
from typing import Annotated

import jwt
from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pwdlib import PasswordHash
from sqlalchemy.orm import Session

from app.auth.schemas import Role
from app.core.config import get_settings
from app.core.database import get_db
from app.core.errors import AppError
from app.models.user import User

password_hash = PasswordHash.recommended()
bearer_scheme = HTTPBearer(auto_error=False)


def hash_password(password: str) -> str:
    return password_hash.hash(password)


def verify_password(password: str, hashed_password: str) -> bool:
    return password_hash.verify(password, hashed_password)


def create_access_token(user: User) -> tuple[str, int]:
    settings = get_settings()
    lifetime = settings.jwt_access_token_minutes * 60
    now = datetime.now(timezone.utc)
    token = jwt.encode(
        {
            "sub": user.id,
            "role": user.role,
            "iat": now,
            "exp": now + timedelta(seconds=lifetime),
        },
        settings.jwt_secret_key,
        algorithm="HS256",
    )
    return token, lifetime


def get_user_from_access_token(token: str, db: Session) -> User:
    """Validate a signed access token and load its active user record."""

    try:
        payload = jwt.decode(
            token,
            get_settings().jwt_secret_key,
            algorithms=["HS256"],
            options={"require": ["sub", "exp"]},
        )
        user_id = payload.get("sub")
    except jwt.InvalidTokenError as exc:
        raise AppError("Invalid or expired access token", 401) from exc

    user = db.query(User).filter_by(id=user_id).one_or_none()
    if user is None:
        raise AppError("Invalid or expired access token", 401)
    return user


def get_current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
    db: Annotated[Session, Depends(get_db)],
) -> User:
    if credentials is None:
        raise AppError("Authentication required", 401)
    return get_user_from_access_token(credentials.credentials, db)


CurrentUser = Annotated[User, Depends(get_current_user)]


def require_roles(*allowed_roles: Role):
    def check_role(user: CurrentUser) -> User:
        if user.role not in {role.value for role in allowed_roles}:
            raise AppError("You do not have permission to perform this operation", 403)
        return user

    return check_role
