"""Core dataclasses for incidents, queries, turns, and full run traces.

All models are plain stdlib dataclasses with explicit JSON serialization so
every field recorded during an experiment is transparent and easy to audit.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class Incident:
    """Single stitched SRE incident stored strictly outside agent sandboxes.

    Attributes:
        incident_id: Opaque identifier (e.g. ``inc_001``) with no label leakage.
        suite: Source benchmark suite (``re2tt`` or ``re3tt``).
        source_case: Original RCAEval folder name (never exposed to the agent).
        ground_truth_service: True root-cause microservice name.
        ground_truth_fault: True injected fault type (e.g. ``delay``, ``code``).
        alert_time_utc: Synthetic UTC timestamp passed to the agent (``inject_time + 120s``).
        inject_time_epoch: Shifted fault injection timestamp (Unix seconds).
        window_start_epoch: Start of the case's shifted telemetry slice (Unix seconds).
        window_end_epoch: End of the case's shifted telemetry slice (Unix seconds).
        observable_in_logs_traces: Whether Phase 0 audit detected signal in logs or traces.
        audit_notes: Human-readable summary of the Phase 0 signal check.
    """

    incident_id: str
    suite: str
    source_case: str
    ground_truth_service: str
    ground_truth_fault: str
    alert_time_utc: str
    inject_time_epoch: int
    window_start_epoch: int
    window_end_epoch: int
    observable_in_logs_traces: bool
    audit_notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize incident metadata to a JSON-compatible dictionary."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Incident:
        """Deserialize an incident from a dictionary."""
        return cls(
            incident_id=str(data["incident_id"]),
            suite=str(data["suite"]),
            source_case=str(data["source_case"]),
            ground_truth_service=str(data["ground_truth_service"]),
            ground_truth_fault=str(data["ground_truth_fault"]),
            alert_time_utc=str(data["alert_time_utc"]),
            inject_time_epoch=int(data["inject_time_epoch"]),
            window_start_epoch=int(data["window_start_epoch"]),
            window_end_epoch=int(data["window_end_epoch"]),
            observable_in_logs_traces=bool(data["observable_in_logs_traces"]),
            audit_notes=str(data.get("audit_notes", "")),
        )


@dataclass(frozen=True)
class TableStats:
    """Static storage statistics for one table, used to compute scale-invariant scan fractions."""

    database: str
    table: str
    total_rows: int
    total_bytes_on_disk: int
    total_uncompressed_bytes: int
    total_granules: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize table stats to a dictionary."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TableStats:
        """Deserialize table stats from a dictionary."""
        return cls(
            database=str(data["database"]),
            table=str(data["table"]),
            total_rows=int(data["total_rows"]),
            total_bytes_on_disk=int(data["total_bytes_on_disk"]),
            total_uncompressed_bytes=int(data["total_uncompressed_bytes"]),
            total_granules=int(data["total_granules"]),
        )


@dataclass
class ExplainIndexSummary:
    """Structured summary parsed from ClickHouse ``EXPLAIN indexes = 1`` output."""

    raw_explain: str
    primary_key_used: bool = False
    secondary_indexes_used: list[str] = field(default_factory=list)
    selected_granules: int | None = None
    total_granules: int | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ExplainIndexSummary:
        """Deserialize explain summary from a dictionary."""
        return cls(
            raw_explain=str(data.get("raw_explain", "")),
            primary_key_used=bool(data.get("primary_key_used", False)),
            secondary_indexes_used=[str(name) for name in data.get("secondary_indexes_used", [])],
            selected_granules=(int(data["selected_granules"]) if data.get("selected_granules") is not None else None),
            total_granules=(int(data["total_granules"]) if data.get("total_granules") is not None else None),
        )


@dataclass
class QueryTelemetry:
    """Engine-side telemetry captured from ``system.query_log`` and ``EXPLAIN``."""

    query_duration_ms: float | None = None
    read_rows: int = 0
    read_bytes: int = 0
    result_rows: int = 0
    memory_usage_bytes: int = 0
    exception: str | None = None
    profile_events: dict[str, int] = field(default_factory=dict)
    explain: ExplainIndexSummary | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> QueryTelemetry:
        """Deserialize query telemetry from a dictionary."""
        explain_raw = data.get("explain")
        return cls(
            query_duration_ms=(float(data["query_duration_ms"]) if data.get("query_duration_ms") is not None else None),
            read_rows=int(data.get("read_rows", 0)),
            read_bytes=int(data.get("read_bytes", 0)),
            result_rows=int(data.get("result_rows", 0)),
            memory_usage_bytes=int(data.get("memory_usage_bytes", 0)),
            exception=str(data["exception"]) if data.get("exception") is not None else None,
            profile_events={str(k): int(v) for k, v in data.get("profile_events", {}).items()},
            explain=ExplainIndexSummary.from_dict(explain_raw) if isinstance(explain_raw, dict) else None,
        )


@dataclass
class QueryRecord:
    """Complete record of one SQL query issued by an agent, plus engine telemetry and analysis tags."""

    query_id: str
    turn_idx: int
    call_idx_in_turn: int
    batch_size: int
    sql: str
    started_at_utc: str
    db_wall_ms: float
    rows_returned: int
    rows_shown: int
    truncated: bool
    error: str | None = None
    result_preview: str = ""
    telemetry: QueryTelemetry = field(default_factory=QueryTelemetry)
    target_table: str | None = None
    query_intent: str = "other"
    text_predicate_style: str = "none"
    scan_fraction: float | None = None
    granule_selectivity: float | None = None
    projected_50tb_cold_scan_gb: float | None = None
    unique_template_count: int | None = None
    unique_template_ratio: float | None = None
    window_overlap_prev: bool = False
    flags: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> QueryRecord:
        """Deserialize a query record from a dictionary."""
        telemetry_raw = data.get("telemetry")
        return cls(
            query_id=str(data["query_id"]),
            turn_idx=int(data["turn_idx"]),
            call_idx_in_turn=int(data["call_idx_in_turn"]),
            batch_size=int(data["batch_size"]),
            sql=str(data["sql"]),
            started_at_utc=str(data["started_at_utc"]),
            db_wall_ms=float(data["db_wall_ms"]),
            rows_returned=int(data["rows_returned"]),
            rows_shown=int(data["rows_shown"]),
            truncated=bool(data["truncated"]),
            error=str(data["error"]) if data.get("error") is not None else None,
            result_preview=str(data.get("result_preview", "")),
            telemetry=(
                QueryTelemetry.from_dict(telemetry_raw) if isinstance(telemetry_raw, dict) else QueryTelemetry()
            ),
            target_table=str(data["target_table"]) if data.get("target_table") is not None else None,
            query_intent=str(data.get("query_intent", "other")),
            text_predicate_style=str(data.get("text_predicate_style", "none")),
            scan_fraction=float(data["scan_fraction"]) if data.get("scan_fraction") is not None else None,
            granule_selectivity=(
                float(data["granule_selectivity"]) if data.get("granule_selectivity") is not None else None
            ),
            projected_50tb_cold_scan_gb=(
                float(data["projected_50tb_cold_scan_gb"])
                if data.get("projected_50tb_cold_scan_gb") is not None
                else None
            ),
            unique_template_count=(
                int(data["unique_template_count"]) if data.get("unique_template_count") is not None else None
            ),
            unique_template_ratio=(
                float(data["unique_template_ratio"]) if data.get("unique_template_ratio") is not None else None
            ),
            window_overlap_prev=bool(data.get("window_overlap_prev", False)),
            flags=[str(flag) for flag in data.get("flags", [])],
        )


@dataclass
class TurnRecord:
    """One LLM reasoning turn and all tool queries executed during that turn."""

    turn_idx: int
    llm_wall_ms: float
    db_batch_wall_ms: float
    is_parallel: bool
    assistant_text: str
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    tool_result_chars: int
    queries: list[QueryRecord] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TurnRecord:
        """Deserialize a turn record from a dictionary."""
        return cls(
            turn_idx=int(data["turn_idx"]),
            llm_wall_ms=float(data["llm_wall_ms"]),
            db_batch_wall_ms=float(data["db_batch_wall_ms"]),
            is_parallel=bool(data["is_parallel"]),
            assistant_text=str(data.get("assistant_text", "")),
            input_tokens=int(data.get("input_tokens", 0)),
            cached_input_tokens=int(data.get("cached_input_tokens", 0)),
            output_tokens=int(data.get("output_tokens", 0)),
            tool_result_chars=int(data.get("tool_result_chars", 0)),
            queries=[QueryRecord.from_dict(q) for q in data.get("queries", [])],
        )


@dataclass
class RunTrace:
    """Complete end-to-end record of one agent investigation run."""

    run_id: str
    experiment_name: str
    incident_id: str
    engine: str
    schema_variant: str
    prompt_variant: str
    model: str
    seed: int
    alert_time_utc: str
    started_at_utc: str
    total_wall_ms: float
    total_llm_ms: float
    total_db_ms: float
    final_response: str
    ground_truth_service: str
    ground_truth_fault: str
    mentioned_ground_truth_service: bool
    table_stats: dict[str, TableStats] = field(default_factory=dict)
    turns: list[TurnRecord] = field(default_factory=list)

    def all_queries(self) -> list[QueryRecord]:
        """Return all queries across turns in chronological order."""
        return [query for turn in self.turns for query in turn.queries]

    def to_dict(self) -> dict[str, Any]:
        """Serialize the complete run trace to a JSON-compatible dictionary."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RunTrace:
        """Deserialize a run trace from a dictionary."""
        return cls(
            run_id=str(data["run_id"]),
            experiment_name=str(data["experiment_name"]),
            incident_id=str(data["incident_id"]),
            engine=str(data["engine"]),
            schema_variant=str(data["schema_variant"]),
            prompt_variant=str(data["prompt_variant"]),
            model=str(data["model"]),
            seed=int(data["seed"]),
            alert_time_utc=str(data["alert_time_utc"]),
            started_at_utc=str(data["started_at_utc"]),
            total_wall_ms=float(data["total_wall_ms"]),
            total_llm_ms=float(data["total_llm_ms"]),
            total_db_ms=float(data["total_db_ms"]),
            final_response=str(data.get("final_response", "")),
            ground_truth_service=str(data["ground_truth_service"]),
            ground_truth_fault=str(data["ground_truth_fault"]),
            mentioned_ground_truth_service=bool(data.get("mentioned_ground_truth_service", False)),
            table_stats={str(name): TableStats.from_dict(stats) for name, stats in data.get("table_stats", {}).items()},
            turns=[TurnRecord.from_dict(turn) for turn in data.get("turns", [])],
        )
