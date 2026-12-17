"""Pluggable agent runner protocol (minimal API loop now, Codex CLI later)."""

from __future__ import annotations

from typing import Protocol

from agent_db_lab.db.base import DatabaseAdapter
from agent_db_lab.models import Incident, RunTrace


class AgentRunner(Protocol):
    """Minimal interface for executing one agent investigation against a database."""

    def run(
        self,
        *,
        incident: Incident,
        db: DatabaseAdapter,
        experiment_name: str,
        schema_variant: str,
        prompt_variant: str,
        seed: int,
    ) -> RunTrace:
        """Run one end-to-end investigation and return the annotated ``RunTrace``."""
        ...
