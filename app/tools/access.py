"""Account diagnosis: the 15 / 60-day inactivity rules, applied in code."""

import datetime as dt
from dataclasses import dataclass
from typing import Any

from app.policy import load_policy


@dataclass(frozen=True)
class Diagnosis:
    status: str  # actif | suspendu | desaccredite | non_accredite
    days_without_sale: int | None
    reference_date: dt.date | None  # last sale, or the quiz date for a seller who never sold
    threshold: int | None


def diagnose(acces: dict[str, Any], today: dt.date) -> Diagnosis:
    rules = load_policy()["access"]
    suspension, deaccreditation = rules["suspension_days"], rules["deaccreditation_days"]
    quiz = dt.date.fromisoformat(acces["date_quiz"]) if acces.get("date_quiz") else None
    last_sale = dt.date.fromisoformat(acces["derniere_vente"]) if acces.get("derniere_vente") else None
    if quiz is None:
        return Diagnosis("non_accredite", None, None, None)
    reference = last_sale or quiz
    days = (today - reference).days
    if days > deaccreditation:
        return Diagnosis("desaccredite", days, reference, deaccreditation)
    if days > suspension:
        return Diagnosis("suspendu", days, reference, suspension)
    return Diagnosis("actif", days, reference, None)
