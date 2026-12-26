"""Registration and login endpoints."""

from typing import Annotated

from fastapi import APIRouter, Depends, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.schemas import LoginRequest, RegisterRequest, Role, TokenResponse, UserResponse
from app.auth.security import create_access_token, hash_password, verify_password
from app.core.config import get_settings
from app.core.database import get_db
from app.core.errors import AppError
from app.models.user import User

router = APIRouter(prefix="/api/auth", tags=["authentication"])
DbSession = Annotated[Session, Depends(get_db)]


@router.post("/register", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
def register(data: RegisterRequest, db: DbSession) -> User:
    if data.role == Role.ADMIN:
        raise AppError("Admin accounts must be provisioned by an operator", 403)
    user = User(
        email=str(data.email).lower(),
        password_hash=hash_password(data.password),
        role=data.role.value,
        latitude=data.latitude,
        longitude=data.longitude,
        rider_capacity=get_settings().rider_capacity,
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise AppError("An account with this email already exists", 409) from exc
    db.refresh(user)
    return user


@router.post("/login", response_model=TokenResponse)
def login(data: LoginRequest, db: DbSession) -> dict:
    user = db.query(User).filter_by(email=str(data.email).lower()).one_or_none()
    if user is None or not verify_password(data.password, user.password_hash):
        raise AppError("Invalid email or password", 401)
    token, lifetime = create_access_token(user)
    return {"access_token": token, "token_type": "bearer", "expires_in": lifetime}
