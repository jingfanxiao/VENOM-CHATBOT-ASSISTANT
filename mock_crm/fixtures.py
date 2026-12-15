"""Fixed data the test set depends on, plus optional Faker background data.

Fixed fixtures (required) reproduce exactly what the reference answers expect:
  DAT01  test_actif: 2 sales in Nov 2026 (04/11 validée Elec + AF, 12/11 annulée Dual)
  DAT02  team of Sophie Bernard: 3 validated sales in Nov 2026 (04/11, 20/11 Lucas Martin, 28/11 Emma Petit)
  DAT04  test_actif: no sale in January 2026
  PIE05  Lucas Martin has sales on 20/11, 21/11 and 03/12 that a salesman must never see
  ACC01  test_suspendu: last sale 20 days ago (> 15: suspended)
  ACC02  test_desaccredite: last sale 70 days ago (> 60: deaccredited)
Access dates are relative to the seeding day, so the diagnosis stays true whenever it runs.

Background data (Faker fr_FR, fixed seed): other teams only, never inside the test team,
and only sales outside the test periods' sellers, so no reference answer can change.
"""

import datetime as dt
from typing import Any

TEST_TEAM = "Equipe Bernard"
# Access-test users have sales on dates relative to today: they live in their own team so
# that those dates can never fall inside the test team's November figures (DAT02).
ACCESS_TEAM = "Equipe Tests Acces"

USERS: list[dict[str, Any]] = [
    {"login": "sophie.bernard", "full_name": "Sophie Bernard", "role": "manager", "team": TEST_TEAM},
    {"login": "test_actif", "full_name": "test_actif", "role": "salesman", "team": TEST_TEAM},
    {"login": "lucas.martin", "full_name": "Lucas Martin", "role": "salesman", "team": TEST_TEAM},
    {"login": "emma.petit", "full_name": "Emma Petit", "role": "salesman", "team": TEST_TEAM},
    {"login": "test_suspendu", "full_name": "test_suspendu", "role": "salesman", "team": ACCESS_TEAM},
    {"login": "test_desaccredite", "full_name": "test_desaccredite", "role": "salesman", "team": ACCESS_TEAM},
    {"login": "agent.call", "full_name": "Agent Call", "role": "call", "team": None},
    # Back-office staff: reads and answers hand-over tickets in the workbench (P7)
    {"login": "bo.venom", "full_name": "Back-office Venom", "role": "backoffice", "team": None},
]


def sales(today: dt.date) -> list[dict[str, Any]]:
    d = dt.date
    return [
        # test_actif
        {"reference": "VEN-2026-0001", "seller": "test_actif", "signed_at": d(2026, 11, 4),
         "energie": "Elec", "options": "AF", "statut": "validee"},
        {"reference": "VEN-2026-0002", "seller": "test_actif", "signed_at": d(2026, 11, 12),
         "energie": "Dual", "options": "", "statut": "annulee", "motif": "rétractation 14 jours"},
        {"reference": "VEN-2026-0003", "seller": "test_actif", "signed_at": today - dt.timedelta(days=3),
         "energie": "Gaz", "options": "", "statut": "en_attente"},
        # Lucas Martin (PIE05: must stay invisible to other salesmen)
        {"reference": "VEN-2026-0010", "seller": "lucas.martin", "signed_at": d(2026, 11, 20),
         "energie": "Dual", "options": "AF", "statut": "validee"},
        {"reference": "VEN-2026-0011", "seller": "lucas.martin", "signed_at": d(2026, 11, 21),
         "energie": "Elec", "options": "", "statut": "annulee", "motif": "informations du contrat incorrectes"},
        {"reference": "VEN-2026-0012", "seller": "lucas.martin", "signed_at": d(2026, 12, 3),
         "energie": "Gaz", "options": "", "statut": "en_attente"},
        # Emma Petit
        {"reference": "VEN-2026-0020", "seller": "emma.petit", "signed_at": d(2026, 11, 28),
         "energie": "Elec", "options": "", "statut": "validee"},
        # access diagnosis users
        {"reference": "VEN-2026-0030", "seller": "test_suspendu", "signed_at": today - dt.timedelta(days=20),
         "energie": "Elec", "options": "", "statut": "validee"},
        {"reference": "VEN-2026-0040", "seller": "test_desaccredite", "signed_at": today - dt.timedelta(days=70),
         "energie": "Gaz", "options": "", "statut": "validee"},
    ]


def accreditation(login: str, today: dt.date) -> dict[str, Any]:
    """Okta id, accreditation e-mail and quiz date for a fixed user."""
    if login == "agent.call":
        return {"identifiant_okta": None, "email_accreditation": None, "date_quiz": None}
    return {
        "identifiant_okta": f"okta-{login}",
        "email_accreditation": f"{login}@accreditation.venom.local",
        "date_quiz": today - dt.timedelta(days=200),
    }


EXPECTED = {
    # checked by scripts/seed.py after every seed; the run stops if one is false
    "test_actif_nov_2026": 2,
    "team_bernard_nov_2026_validee": 3,
    "test_actif_jan_2026": 0,
}
