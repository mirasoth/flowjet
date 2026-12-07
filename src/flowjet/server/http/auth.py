"""Bearer auth dependency."""

from __future__ import annotations

import hmac
from typing import Annotated

from fastapi import Header, Request

from flowjet.server.openai_compat.errors import OpenAIError


def verify_bearer(authorization: str | None, expected: str | None) -> bool:
    """Check a bearer token against the configured API key.

    With no configured key every caller is allowed. Otherwise the header must
    carry the ``Bearer `` prefix and its token must match in constant time: a
    plain ``!=`` short-circuits on the first differing byte, which leaks how
    much of the key the caller got right.
    """
    if not expected:
        return True
    if not authorization or not authorization.startswith("Bearer "):
        return False
    token = authorization.removeprefix("Bearer ").strip()
    return hmac.compare_digest(token.encode(), str(expected).encode())


async def require_api_key(
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
) -> None:
    expected = getattr(request.app.state, "api_key", None)
    if verify_bearer(authorization, expected):
        return
    message = (
        "Missing bearer token."
        if not authorization or not authorization.startswith("Bearer ")
        else "Incorrect API key provided."
    )
    raise OpenAIError(
        message,
        type="authentication_error",
        code="invalid_api_key",
        status_code=401,
    )
