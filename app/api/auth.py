"""Who is calling: the seller's short-lived JWT, verified here.

In production the company portal signs this token when the seller opens the chat; the
assistant verifies it and uses the same token, unchanged, for its CRM calls. The user
and role always come from the verified token, never from the request body.
"""

from dataclasses import dataclass

import jwt
from fastapi import Header, HTTPException

from app.config import get_settings


@dataclass(frozen=True)
class Seller:
    login: str
    role: str
    token: str
    email: str | None = None  # signed by the portal like the rest; used for offline delivery (P8)


def current_seller(authorization: str | None = Header(default=None)) -> Seller:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="missing token")
    token = authorization.removeprefix("Bearer ")
    try:
        claims = jwt.decode(token, get_settings().crm_jwt_secret, algorithms=["HS256"])
    except jwt.ExpiredSignatureError as exc:
        raise HTTPException(status_code=401, detail="token expired") from exc
    except jwt.InvalidTokenError as exc:
        raise HTTPException(status_code=401, detail="invalid token") from exc
    return Seller(login=claims["sub"], role=claims["role"], token=token, email=claims.get("email"))
