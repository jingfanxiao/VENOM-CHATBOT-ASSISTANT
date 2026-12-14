"""Conversation memory: LangGraph checkpointer backed by the existing PostgreSQL.

One conversation = one LangGraph thread (thread_id = conversation_id). The state is
saved after every node, so a conversation survives a restart, and a later step (the
back-office reply, P8) can write into the same thread.
"""

from functools import lru_cache

from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from app.config import get_settings


def postgres_url() -> str:
    """SQLAlchemy URL (postgresql+psycopg://) -> libpq URL (postgresql://)."""
    return get_settings().database_url.replace("postgresql+psycopg://", "postgresql://", 1)


@lru_cache
def get_checkpointer() -> PostgresSaver:
    """Process-wide checkpointer on a small connection pool; creates its tables once."""
    pool = ConnectionPool(
        conninfo=postgres_url(),
        max_size=10,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        open=True,
    )
    saver = PostgresSaver(pool)
    saver.setup()
    return saver
