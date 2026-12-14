"""Turn the period a seller describes into exact dates, in code.

The LLM only extracts *what* was said ("novembre", "le mois dernier", "2026"); the
calendar arithmetic (month lengths, year boundaries, "last month" in January) is here,
where it is tested, never in the model.
"""

import calendar
import datetime as dt
from dataclasses import dataclass

MONTHS_FR = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet",
             "août", "septembre", "octobre", "novembre", "décembre"]
RELATIVE = ("today", "this_week", "last_7_days", "last_30_days", "this_month", "last_month", "this_year", "last_year")


@dataclass(frozen=True)
class Period:
    du: dt.date
    au: dt.date
    label: str  # "en novembre 2026", "du 01/01/2026 au 15/01/2026"


def fr(d: dt.date) -> str:
    return d.strftime("%d/%m/%Y")


def month_period(year: int, month: int) -> Period:
    last = calendar.monthrange(year, month)[1]
    return Period(dt.date(year, month, 1), dt.date(year, month, last), f"en {MONTHS_FR[month - 1]} {year}")


def resolve_period(today: dt.date, *, year: int | None = None, month: int | None = None,
                   du: str | None = None, au: str | None = None, relative: str | None = None) -> Period:
    """Precedence: explicit dates > month (+ year) > year > relative > current month."""
    if du or au:
        start = dt.date.fromisoformat(du) if du else dt.date(today.year, 1, 1)
        end = dt.date.fromisoformat(au) if au else today
        if start > end:
            start, end = end, start
        return Period(start, end, f"du {fr(start)} au {fr(end)}")
    if month:
        if year is None:
            # "en novembre" said in March means last November, never a future month
            year = today.year if month <= today.month else today.year - 1
        return month_period(year, month)
    if year:
        return Period(dt.date(year, 1, 1), dt.date(year, 12, 31), f"en {year}")
    if relative == "today":
        return Period(today, today, "aujourd'hui")
    if relative == "this_week":
        start = today - dt.timedelta(days=today.weekday())
        return Period(start, today, "cette semaine")
    if relative in ("last_7_days", "last_30_days"):
        days = 7 if relative == "last_7_days" else 30
        return Period(today - dt.timedelta(days=days - 1), today, f"sur les {days} derniers jours")
    if relative == "last_month":
        first_this = today.replace(day=1)
        last_prev = first_this - dt.timedelta(days=1)
        return month_period(last_prev.year, last_prev.month)
    if relative == "this_year":
        return Period(dt.date(today.year, 1, 1), today, f"depuis le début de l'année {today.year}")
    if relative == "last_year":
        return Period(dt.date(today.year - 1, 1, 1), dt.date(today.year - 1, 12, 31), f"en {today.year - 1}")
    return month_period(today.year, today.month)  # "this_month" and nothing said
