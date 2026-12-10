from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.users import get_user_by_email, get_user_by_username
from app.deps import get_async_session, get_current_user_optional
from app.models import User
from app.ratelimit import RateLimiter

router = APIRouter(prefix="/api/v1/users", tags=["Users"])

availability_limiter = RateLimiter(lambda: settings.availability_rate_limit_per_minute)


async def availability_access(
    request: Request, user: Optional[User] = Depends(get_current_user_optional)
) -> None:
    """Who may check whether a username or email is taken.

    The registration form needs this before anyone is logged in, so it is
    public (and rate limited) while self-registration is on. Otherwise only
    logged-in users may call it (the profile page checks a new email), so
    nobody else can probe for existing usernames such as the admin's.
    """
    if user is not None:
        return
    if not settings.allow_self_register:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    availability_limiter.check(request)


@router.get("/available", dependencies=[Depends(availability_access)])
async def check_user_availability(
    username: Optional[str] = Query(None, min_length=3, max_length=30),
    email: Optional[str] = Query(None),
    session: AsyncSession = Depends(get_async_session),
):
    if not username and not email:
        raise HTTPException(
            status_code=400, detail="Either username or email must be provided"
        )

    if username:
        user = await get_user_by_username(session, username)
    elif email:
        user = await get_user_by_email(session, email)
    else:
        user = None  # This won't be reached, but makes type checkers happy

    return {"available": user is None}
