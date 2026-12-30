"""Request-level helpers shared by the routers."""
from fastapi import HTTPException, Request


def current_user(request: Request) -> dict:
    """Claims of the authenticated user, set by the authentication middleware."""
    return request.state.user


def require_admin(request: Request) -> None:
    if request.state.user.get('role') != 'admin': raise HTTPException(403, 'Administrator permission required')
