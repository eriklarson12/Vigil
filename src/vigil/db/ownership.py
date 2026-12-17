"""The one inventory of what an incident owns.

Scheduled retention (PRUNE_SQL in graph/runner.py) and on-demand delete
(db/purge.py) both read it, so the two cannot drift apart. Checkpoint rows have
no foreign key: they are reachable only through the thread ids derived here.
"""

CHECKPOINT_TABLES = ("checkpoints", "checkpoint_writes", "checkpoint_blobs")

# Children first, parent last. commit_candidates and incident_events would
# cascade on their own; they are listed so this is a complete inventory of what
# an incident owns, independent of how the FKs happen to be declared.
CHILD_TABLES = ("postmortems", "commit_candidates", "incident_events", "alerts")

# The LangGraph thread ids Runner gives an incident's triage and postmortem graphs.
THREAD_PREFIXES = ("triage:", "pm:")


def thread_ids(incident_id: str) -> list[str]:
    return [prefix + incident_id for prefix in THREAD_PREFIXES]


def thread_ids_sql(where: str) -> str:
    """A SELECT of every thread id owned by the incidents matching `where`.

    `where` is spliced in as SQL, so it MUST be a module constant, never request data.
    """
    exprs = ", ".join(f"'{prefix}' || id::text" for prefix in THREAD_PREFIXES)
    return f"SELECT unnest(ARRAY[{exprs}]) FROM incidents WHERE {where}"
