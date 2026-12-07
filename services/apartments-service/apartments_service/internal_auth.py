"""Authentication for service-to-service endpoints."""

import hmac
from typing import Optional

from fastapi import Header, HTTPException, status

from apartments_service.config import get_settings


def require_internal_token(x_internal_token: Optional[str] = Header(default=None)) -> None:
    """Require the shared internal token; fail closed if it is not configured."""
    expected = get_settings().internal_api_token
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Internal API is not configured.",
        )
    if not x_internal_token or not hmac.compare_digest(x_internal_token, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid internal API token.",
        )
