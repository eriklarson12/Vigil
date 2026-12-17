"""Retention and delete read one inventory of what an incident owns (roadmap R39)."""

from vigil.db import ownership, purge
from vigil.graph import runner


def test_purge_uses_the_ownership_tables():
    assert purge.CHILD_TABLES is ownership.CHILD_TABLES
    assert purge.CHECKPOINT_TABLES is ownership.CHECKPOINT_TABLES


def test_prune_sql_names_the_ownership_checkpoint_tables():
    assert runner.CHECKPOINT_TABLES is ownership.CHECKPOINT_TABLES
    checkpoint_steps = [sql for sql in runner.PRUNE_SQL if "thread_id" in sql]
    assert checkpoint_steps == [
        f"DELETE FROM {table} WHERE thread_id IN ({runner._EXPIRED_THREADS})"
        for table in ownership.CHECKPOINT_TABLES
    ]


def test_thread_ids_and_their_sql_share_the_prefixes():
    assert ownership.thread_ids("abc") == ["triage:abc", "pm:abc"]
    sql = ownership.thread_ids_sql("true")
    for prefix in ownership.THREAD_PREFIXES:
        assert f"'{prefix}' || id::text" in sql
