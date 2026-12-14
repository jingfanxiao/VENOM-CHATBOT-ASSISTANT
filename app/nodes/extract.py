"""Extract the parameters of a sales-data question (small model, strict JSON schema)."""

import json
import logging
from pathlib import Path
from typing import Literal

from mistralai.client import Mistral
from pydantic import BaseModel, Field, ValidationError

from app.config import get_settings
from app.llm import message_text, strict_json_format

logger = logging.getLogger(__name__)
PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "extract.txt"
_mistral_client: Mistral | None = None

Relative = Literal["today", "this_week", "last_7_days", "last_30_days",
                   "this_month", "last_month", "this_year", "last_year"]


class DataQuery(BaseModel):
    reason: str = ""
    month: int | None = Field(None, ge=1, le=12)
    year: int | None = Field(None, ge=2000, le=2100)
    du: str | None = None
    au: str | None = None
    relative: Relative | None = None
    perimetre: Literal["moi", "equipe"] = "moi"
    vendeur: str | None = None
    statut: Literal["validee", "annulee", "en_attente"] | None = None
    energie: Literal["elec", "gaz", "dual"] | None = None
    # a filter the fields above cannot express: the reply must say it was not applied
    non_gere: str | None = None


RESPONSE_FORMAT = strict_json_format(DataQuery, "data_query")


def _get_client() -> Mistral:
    global _mistral_client
    if _mistral_client is None:
        _mistral_client = Mistral(api_key=get_settings().mistral_api_key)
    return _mistral_client


def extract_data_query(text: str, client: Mistral | None = None) -> DataQuery:
    response = (client or _get_client()).chat.complete(
        model=get_settings().mistral_model_fast,
        messages=[
            {"role": "system", "content": PROMPT_PATH.read_text(encoding="utf-8")},
            {"role": "user", "content": text},
        ],
        temperature=0.0,
        response_format=RESPONSE_FORMAT,
    )
    raw = message_text(response.choices[0].message)
    try:
        return DataQuery.model_validate(json.loads(raw))
    except (json.JSONDecodeError, ValidationError) as exc:
        logger.warning("data query rejected: %s | %s", str(exc)[:120], raw[:200])
        # never guess a period: the data skill asks the seller to restate it
        return DataQuery(reason="fallback:invalid_output")
