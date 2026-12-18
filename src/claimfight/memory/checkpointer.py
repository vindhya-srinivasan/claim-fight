"""LangGraph checkpointer factory — durable graph state.

Every super-step of every research run is checkpointed to the same database as the
long-term memory. Consequences that the demo shows:
  * a run paused at a human-approval interrupt survives `docker compose restart app`
    and resumes on approval;
  * a run that was mid-research when the process died is resumed on startup
    (web/runner.py::recover_interrupted_runs).
An in-process MemorySaver is never used outside unit tests.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from langgraph.checkpoint.base import BaseCheckpointSaver


def make_checkpointer(database_url: str) -> BaseCheckpointSaver:
    if database_url.startswith("postgresql"):
        from langgraph.checkpoint.postgres import PostgresSaver
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool

        conninfo = database_url.replace("postgresql+psycopg://", "postgresql://")
        pool = ConnectionPool(conninfo=conninfo, max_size=8, open=True,
                              kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row})
        saver = PostgresSaver(pool)
        saver.setup()  # idempotent migrations
        return saver
    if database_url.startswith("sqlite:///"):
        from langgraph.checkpoint.sqlite import SqliteSaver

        path = Path(database_url[len("sqlite:///"):]).with_suffix(".checkpoints.db")
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), check_same_thread=False, timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")
        saver = SqliteSaver(conn)
        saver.setup()
        return saver
    raise ValueError(f"unsupported database_url for checkpointer: {database_url}")
