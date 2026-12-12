"""LLM failure types, apart from client.py and budget.py so neither imports the other."""


class LLMUnavailable(Exception):
    """All models/retries failed — callers degrade to deterministic output."""


class BudgetExhausted(LLMUnavailable):
    """The daily generation budget is spent (ADR-007). Callers degrade as for any outage."""
