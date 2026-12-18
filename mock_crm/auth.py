"""Authentication of the mock CRM, as in the company contract.

Every call carries two credentials:
  X-Chatbot-Key           proves the caller is the assistant (a shared service key);
  Authorization: Bearer   a short-lived JWT for the seller the assistant acts for.
User, role and team are read from the token only, never from query parameters, so the
assistant cannot ask for more than the seller is allowed to see.
"""

import datetime as dt
import hmac
from dataclasses import dataclass

import jwt
from fastapi import Header, HTTPException

from app.config import get_settings

ALGORITHM = "HS256"


@dataclass(frozen=True)
class Caller:
    login: str
    role: str  # salesman | manager | call | backoffice
    team_id: int | None


def issue_token(login: str, role: str, team_id: int | None, minutes: int | None = None,
                email: str | None = None) -> str:
    settings = get_settings()
    now = dt.datetime.now(dt.UTC)
    payload = {
        "sub": login,
        "role": role,
        "team": team_id,
        "email": email,  # where the assistant sends a back-office reply when the seller is offline
        "iat": now,
        "exp": now + dt.timedelta(minutes=minutes or settings.crm_token_minutes),
    }
    return jwt.encode(payload, settings.crm_jwt_secret, algorithm=ALGORITHM)


def authenticate(
    authorization: str | None = Header(default=None),
    x_chatbot_key: str | None = Header(default=None),
) -> Caller:
    """FastAPI dependency: 401 on any missing or invalid credential."""
    settings = get_settings()
    if not x_chatbot_key or not hmac.compare_digest(x_chatbot_key, settings.crm_chatbot_key):
        raise HTTPException(status_code=401, detail="invalid chatbot key")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="missing user token")
    try:
        claims = jwt.decode(authorization.removeprefix("Bearer "), settings.crm_jwt_secret, algorithms=[ALGORITHM])
    except jwt.ExpiredSignatureError as exc:
        raise HTTPException(status_code=401, detail="user token expired") from exc
    except jwt.InvalidTokenError as exc:
        raise HTTPException(status_code=401, detail="invalid user token") from exc
    return Caller(login=claims["sub"], role=claims["role"], team_id=claims.get("team"))
