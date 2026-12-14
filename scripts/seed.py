"""Rebuild the mock CRM database: fixed fixtures + Faker background, then self-check.

    python -m scripts.seed                 # fixtures + background data
    python -m scripts.seed --no-background # fixtures only

Run it before every evaluation: access dates are relative to today.
"""

import argparse
import datetime as dt
import random
import sys

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from mock_crm import fixtures
from mock_crm.models import SCHEMA, Base, Sale, Team, User, get_engine

BACKGROUND_SEED = 42


def _background(session: Session, rng: random.Random) -> int:
    """Two other teams with Faker sellers; never touches the test team."""
    from faker import Faker

    fake = Faker("fr_FR")
    fake.seed_instance(BACKGROUND_SEED)
    count = 0
    for team_name in ("Equipe Lyon", "Equipe Lille"):
        team = Team(name=team_name)
        session.add(team)
        session.flush()
        logins = []
        for i in range(5):
            first, last = fake.first_name(), fake.last_name()
            login = f"{first}.{last}".lower().replace(" ", "")
            role = "manager" if i == 0 else "salesman"
            session.add(User(
                login=login, full_name=f"{first} {last}", role=role, team_id=team.id,
                email=f"{login}@venom.local", identifiant_okta=f"okta-{login}",
                email_accreditation=f"{login}@accreditation.venom.local",
                date_quiz=dt.date(2026, 1, 15) + dt.timedelta(days=rng.randint(0, 60)),
            ))
            if role == "salesman":
                logins.append(login)
        session.flush()
        for _ in range(120):
            count += 1
            statut = rng.choices(["validee", "annulee", "en_attente"], weights=[7, 2, 1])[0]
            session.add(Sale(
                reference=f"BG-2026-{count:04d}", seller_login=rng.choice(logins),
                signed_at=dt.date(2026, 1, 1) + dt.timedelta(days=rng.randint(0, 340)),
                energie=rng.choice(["Elec", "Gaz", "Dual"]), options=rng.choice(["", "", "AF"]),
                statut=statut, motif_annulation="rétractation 14 jours" if statut == "annulee" else None,
            ))
    return count


def seed(background: bool = True, today: dt.date | None = None) -> dict[str, int]:
    today = today or dt.date.today()
    engine = get_engine()
    with engine.begin() as conn:
        conn.execute(text(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))
        conn.execute(text(f"CREATE SCHEMA {SCHEMA}"))
    Base.metadata.create_all(engine)

    with Session(engine) as session, session.begin():
        teams = {name: Team(name=name) for name in (fixtures.TEST_TEAM, fixtures.ACCESS_TEAM)}
        session.add_all(teams.values())
        session.flush()
        for u in fixtures.USERS:
            session.add(User(
                login=u["login"], full_name=u["full_name"], role=u["role"],
                team_id=teams[u["team"]].id if u["team"] else None,
                email=f"{u['login']}@venom.local", **fixtures.accreditation(u["login"], today),
            ))
        session.flush()
        for s in fixtures.sales(today):
            session.add(Sale(
                reference=s["reference"], seller_login=s["seller"], signed_at=s["signed_at"],
                energie=s["energie"], options=s["options"], statut=s["statut"],
                motif_annulation=s.get("motif"),
            ))
        background_count = _background(session, random.Random(BACKGROUND_SEED)) if background else 0

    checks = self_check(engine)
    return {"background_sales": background_count, **checks}


def self_check(engine) -> dict[str, int]:
    """Recompute what the reference answers expect; stop if the data drifted."""
    def count(*conditions) -> int:
        with Session(engine) as session:
            return session.scalar(select(func.count()).select_from(Sale).join(User).where(*conditions))

    nov = (Sale.signed_at >= dt.date(2026, 11, 1), Sale.signed_at <= dt.date(2026, 11, 30))
    jan = (Sale.signed_at >= dt.date(2026, 1, 1), Sale.signed_at <= dt.date(2026, 1, 31))
    with Session(engine) as session:
        team_id = session.scalar(select(Team.id).where(Team.name == fixtures.TEST_TEAM))
    actual = {
        "test_actif_nov_2026": count(Sale.seller_login == "test_actif", *nov),
        "team_bernard_nov_2026_validee": count(User.team_id == team_id, Sale.statut == "validee", *nov),
        "test_actif_jan_2026": count(Sale.seller_login == "test_actif", *jan),
    }
    wrong = {k: (v, fixtures.EXPECTED[k]) for k, v in actual.items() if v != fixtures.EXPECTED[k]}
    if wrong:
        raise SystemExit(f"seed self-check failed (actual, expected): {wrong}")
    return actual


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-background", action="store_true")
    args = parser.parse_args()
    result = seed(background=not args.no_background)
    print(f"mock CRM seeded: {result}")


if __name__ == "__main__":
    sys.exit(main())
