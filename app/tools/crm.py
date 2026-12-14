"""CRM client used by the assistant: GET only, through the company HTTP contract.

The assistant holds no database credential for the CRM and has no method that writes.
tests/test_p4_crm.py asserts that every request this client sends is a GET.
"""

from typing import Any

import httpx

from app.config import get_settings


class CRMError(Exception):
    """Base class; ``kind`` maps to a fixed reply."""

    kind = "crm_unavailable"

    def __init__(self, status: int | None, detail: str = "") -> None:
        super().__init__(f"CRM {status}: {detail}")
        self.status = status


class CRMForbidden(CRMError):
    kind = "forbidden"


class CRMAuthError(CRMError):
    kind = "session_expired"


class CRMUnavailable(CRMError):
    kind = "crm_unavailable"


class CRMClient:
    def __init__(self, http: httpx.Client | None = None) -> None:
        settings = get_settings()
        self._http = http or httpx.Client(base_url=settings.crm_base_url, timeout=settings.crm_timeout_seconds)
        self._key = settings.crm_chatbot_key

    def _get(self, path: str, token: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        headers = {"X-Chatbot-Key": self._key, "Authorization": f"Bearer {token}"}
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        try:
            response = self._http.get(path, params=clean, headers=headers)
        except httpx.HTTPError as exc:  # timeout, connection refused
            raise CRMUnavailable(None, type(exc).__name__) from exc
        if response.status_code == 200:
            return response.json()
        detail = response.text[:200]
        if response.status_code == 401:
            raise CRMAuthError(401, detail)
        if response.status_code == 403:
            raise CRMForbidden(403, detail)
        raise CRMUnavailable(response.status_code, detail)  # 400, 404, 429, 5xx

    def get_sales(self, token: str, du: str, au: str, perimetre: str = "moi",
                  vendeur: str | None = None, statut: str | None = None) -> dict[str, Any]:
        return self._get("/api/chatbot/ventes", token,
                         {"du": du, "au": au, "perimetre": perimetre, "vendeur": vendeur, "statut": statut})

    def get_access(self, token: str) -> dict[str, Any]:
        return self._get("/api/chatbot/moi/acces", token)


_client: CRMClient | None = None


def get_crm() -> CRMClient:
    global _client
    if _client is None:
        _client = CRMClient()
    return _client
