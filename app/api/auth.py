import uuid
from datetime import datetime, timedelta, timezone

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Request,
    Response,
    status,
)
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.auth import Token, authenticate_user, create_access_jwt
from app.config import settings
from app.db.auth import (
    create_refresh_token,
    delete_expired_refresh_tokens,
    new_refresh_token,
    revoke_refresh_token,
    rotate_refresh_token,
)
from app.db.users import create_user
from app.deps import get_async_session
from app.mailer import email_configured
from app.models import PasswordResetToken, User
from app.schemas import ForgotPasswordSchema, RegisterUserSchema, ResetPasswordSchema
from app.utils import cast_uuid, get_password_hash, send_reset_email

# Always registered: login, refresh, logout and the public features endpoint.
router = APIRouter(prefix="/api/v1/auth", tags=["Auth"])

# Registered only when enabled (see enabled_routers()). A feature that is off
# has no route at all: it returns 404 and doesn't appear in /docs.
register_router = APIRouter(prefix="/api/v1/auth", tags=["Auth"])
password_reset_router = APIRouter(prefix="/api/v1/auth", tags=["Auth"])


def self_register_enabled() -> bool:
    return settings.allow_self_register


def password_reset_enabled() -> bool:
    """Reset needs both the setting and a way to deliver the reset email."""
    return settings.allow_password_reset and email_configured()


def enabled_routers() -> list[APIRouter]:
    """The auth routers to register, according to the current settings.

    Called once when the app is built, so changing these settings takes a
    restart, like any other setting.
    """
    routers = [router]
    if self_register_enabled():
        routers.append(register_router)
    if password_reset_enabled():
        routers.append(password_reset_router)
    return routers


@router.get("/features")
async def auth_features() -> dict[str, bool]:
    """Which optional auth features are available, for the login screen.

    Public, and returns booleans only: never setting values such as hosts or
    sender addresses.
    """
    return {
        "self_register": self_register_enabled(),
        "password_reset": password_reset_enabled(),
    }


@register_router.post("/register", status_code=201)
async def register_user(
    user: RegisterUserSchema, session: AsyncSession = Depends(get_async_session)
):
    result = await session.execute(select(User).where(User.username == user.username))

    existing_user = result.scalar_one_or_none()

    if existing_user:
        raise HTTPException(status_code=400, detail="Username already registered")

    # New accounts get the "user" role. Without a role, every authenticated
    # endpoint refuses them ("User has no roles assigned").
    new_user = await create_user(
        session,
        username=user.username,
        full_name=user.full_name,
        email=user.email or "",
        hashed_password=get_password_hash(user.password),
        roles="user",
    )
    return {
        "username": new_user.username,
        "full_name": new_user.full_name,
        "email": new_user.email,
    }


def _set_refresh_cookie(response: Response, token: str, expires_at: datetime) -> None:
    """Send the refresh token as an HttpOnly cookie, never in the body."""
    max_age = max(0, int((expires_at - datetime.now(timezone.utc)).total_seconds()))
    response.set_cookie(
        key="refresh_token",
        value=token,
        httponly=True,
        max_age=max_age,
        samesite="strict",
        secure=(settings.environment == "Production"),
        path="/",
    )


def _refused(detail: str) -> HTTPException:
    """A 401 that also clears the refresh cookie.

    Headers set on the endpoint's Response are dropped when an exception is
    raised, so the Set-Cookie travels on the exception itself.
    """
    clear = Response()
    clear.delete_cookie("refresh_token", path="/")
    return HTTPException(
        status_code=401,
        detail=detail,
        headers={"set-cookie": clear.headers["set-cookie"]},
    )


def _access_token_for(user: User) -> str:
    return create_access_jwt(
        data={"sub": user.username, "roles": [role.name for role in user.roles]},
        expires_delta=timedelta(minutes=settings.access_token_expire_minutes),
    )


@router.post("/token", response_model=Token)
async def login_for_access_token(
    response: Response,
    form_data: OAuth2PasswordRequestForm = Depends(),
    session: AsyncSession = Depends(get_async_session),
):
    user = await authenticate_user(session, form_data.username, form_data.password)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Each login starts a session of its own; other devices stay signed in.
    await delete_expired_refresh_tokens(session, user.id)
    refresh_token = new_refresh_token()
    expires_at = datetime.now(timezone.utc) + timedelta(
        days=settings.refresh_token_expire_days
    )
    await create_refresh_token(session, refresh_token, user.id, expires_at)
    _set_refresh_cookie(response, refresh_token, expires_at)

    return {"access_token": _access_token_for(user), "token_type": "bearer"}


@router.post("/refresh", response_model=Token)
async def refresh_access_token(
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_async_session),
):
    """Exchange the refresh cookie for a new access token and a new cookie.

    The user and their roles are read from the database each time, so role
    changes and disabled accounts take effect at the next refresh. The
    session still ends REFRESH_TOKEN_EXPIRE_DAYS after login.
    """
    refresh_token = request.cookies.get("refresh_token")
    if not refresh_token:
        raise HTTPException(status_code=401, detail="Refresh token missing")

    rotation = await rotate_refresh_token(session, refresh_token)
    if rotation.error:
        raise _refused(rotation.error)

    user = await session.scalar(
        select(User)
        .options(selectinload(User.roles))
        .where(User.id == rotation.user_id)
        .execution_options(populate_existing=True)
    )
    if user is None or user.disabled:
        await revoke_refresh_token(session, user_id=rotation.user_id)
        raise _refused("User is disabled or no longer exists")

    assert rotation.token is not None and rotation.expires_at is not None
    _set_refresh_cookie(response, rotation.token, rotation.expires_at)
    return {"access_token": _access_token_for(user), "token_type": "bearer"}


@router.post("/logout")
async def logout(
    response: Response,
    request: Request,
    session: AsyncSession = Depends(get_async_session),
):
    refresh_token = request.cookies.get("refresh_token")
    if refresh_token:
        await revoke_refresh_token(session, refresh_token)

    # Clear refresh token cookie
    response.delete_cookie("refresh_token", path="/")

    return {"msg": "Successfully logged out"}


@password_reset_router.post("/forgot-password")
async def forgot_password(
    form_data: ForgotPasswordSchema,
    background_tasks: BackgroundTasks,
    session: AsyncSession = Depends(get_async_session),
):
    result = await session.execute(select(User).where(User.email == form_data.email))
    user = result.scalar_one_or_none()

    # Always respond with 200 for security
    if not user:
        return {"message": "If this email exists, a reset link has been sent."}

    # Generate reset token
    token = str(uuid.uuid4())
    reset_token = PasswordResetToken(
        token=token,
        user_id=user.id,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=30),
    )
    session.add(reset_token)
    await session.commit()

    # Send email in background
    background_tasks.add_task(send_reset_email, user.email, token)

    return {"message": "If this email exists, a reset link has been sent."}


@password_reset_router.post("/reset-password")
async def reset_password(
    data: ResetPasswordSchema, session: AsyncSession = Depends(get_async_session)
):
    result = await session.execute(
        select(PasswordResetToken).where(PasswordResetToken.token == data.token)
    )
    token_obj = result.scalar_one_or_none()

    if (
        not token_obj
        or token_obj.used
        or (
            token_obj.expires_at
            if token_obj.expires_at.tzinfo
            else token_obj.expires_at.replace(tzinfo=timezone.utc)
        )
        < datetime.now(timezone.utc)
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or expired token."
        )

    user_result = await session.execute(
        select(User).where(User.id == cast_uuid(token_obj.user_id))
    )
    user = user_result.scalar_one()

    # Update password
    user.hashed_password = get_password_hash(data.new_password)
    token_obj.used = True

    await session.commit()

    return {"message": "Password successfully updated."}
