"""Mock CRM data model (its own PostgreSQL schema "crm").

The assistant never connects to this schema: it only calls the CRM's read-only HTTP API,
exactly like the production assistant calls the company CRM.
"""

import datetime as dt

from sqlalchemy import Date, ForeignKey, Integer, MetaData, String, create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from app.config import get_settings

SCHEMA = "crm"


class Base(DeclarativeBase):
    metadata = MetaData(schema=SCHEMA)


class Team(Base):
    __tablename__ = "teams"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(80))
    members: Mapped[list["User"]] = relationship(back_populates="team")


class User(Base):
    __tablename__ = "users"
    login: Mapped[str] = mapped_column(String(60), primary_key=True)
    full_name: Mapped[str] = mapped_column(String(120), unique=True)
    role: Mapped[str] = mapped_column(String(20))  # salesman | manager | call | backoffice
    team_id: Mapped[int | None] = mapped_column(ForeignKey(f"{SCHEMA}.teams.id"))
    email: Mapped[str] = mapped_column(String(160))  # delivery of back-office replies (P8)
    identifiant_okta: Mapped[str | None] = mapped_column(String(60))
    email_accreditation: Mapped[str | None] = mapped_column(String(160))
    date_quiz: Mapped[dt.date | None] = mapped_column(Date)
    team: Mapped[Team | None] = relationship(back_populates="members")


class Sale(Base):
    __tablename__ = "sales"
    reference: Mapped[str] = mapped_column(String(20), primary_key=True)
    seller_login: Mapped[str] = mapped_column(ForeignKey(f"{SCHEMA}.users.login"), index=True)
    signed_at: Mapped[dt.date] = mapped_column(Date, index=True)
    energie: Mapped[str] = mapped_column(String(10))  # Elec | Gaz | Dual
    options: Mapped[str] = mapped_column(String(40), default="")  # "AF" (assurance facture), comma separated
    statut: Mapped[str] = mapped_column(String(20))  # validee | annulee | en_attente
    motif_annulation: Mapped[str | None] = mapped_column(String(80))
    seller: Mapped[User] = relationship()


def get_engine() -> Engine:
    return create_engine(get_settings().crm_database_url)
