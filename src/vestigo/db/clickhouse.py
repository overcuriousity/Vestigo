"""ClickHouse connection and event storage.

The event table schema is optimised for forensic timeline analysis:
* MergeTree ordered by (case_id, source_id, timestamp)
* Projections or token bloom filters for full-text search
* Forensic provenance columns (``content_hash``/``file_hash``) computed from
  the raw record/file bytes at ingest and never recomputed afterwards.

Events are scoped by ``source_id`` (one ingested file) so that a Source can be
shared across multiple Timelines without duplication. Timeline queries resolve
member source IDs and use ``source_id IN (...)`` filtering.

Immutability contract: the *original evidence files* are hashed and immutable;
this table is a normalized derivative of them. Enrichers amend the
``attributes`` map after ingest via an atomic per-source partition rewrite
(``stage_enrichment_rows`` / ``finalize_enrichment_apply``) — the provenance
columns are never touched, so hash verification against the original file is
unaffected.
"""

from __future__ import annotations

import contextlib
import logging
import re
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

import clickhouse_connect
import pyarrow as pa

from vestigo.core.config import get_settings
from vestigo.db._arrow_schema import EVENT_ARROW_SCHEMA
from vestigo.db._columns import decode_fixed_string_columns
from vestigo.db._dt import is_null_ts_sentinel, to_clickhouse_utc
from vestigo.db._scan import (
    HEAVY_SCAN_GATE,
    acquire_scan_slot,
    foreground_scan_settings,
    heavy_scan_settings,
)
from vestigo.db._template import template_hash_expr
from vestigo.models.event import Event

logger = logging.getLogger(__name__)


def _normalize_event_datetimes(row: dict[str, Any]) -> dict[str, Any]:
    """Attach an explicit UTC offset to an event row's timestamp columns.

    The `events` table's `timestamp`/`ingest_time` columns have no explicit
    timezone component, so clickhouse-connect returns naive `datetime`
    objects for them. Left naive, a downstream `.isoformat()` call omits the
    timezone offset — and a bare "YYYY-MM-DDTHH:MM:SS" string is ambiguous to
    JS's `Date` parser (browsers treat it as local time), silently shifting
    the displayed/compared timestamp by the browser's UTC offset.

    A `timestamp` carrying the no-timestamp storage sentinel (see
    `db/_dt.py`) is presented as ``None`` — clients never see the fake 2299
    date. `ingest_time` is always real and can't carry the sentinel.
    """
    for key in ("timestamp", "ingest_time"):
        value = row.get(key)
        if value is None or isinstance(value, str):
            continue
        if key == "timestamp" and is_null_ts_sentinel(value):
            row[key] = None
            continue
        if getattr(value, "tzinfo", None) is None:
            value = value.replace(tzinfo=UTC)
        row[key] = value.isoformat()
    return row


def _validate_partition_id(value: str, label: str) -> str:
    """Fail closed on any ID that can't be safely interpolated into a partition expression.

    ``ALTER TABLE ... DROP/REPLACE PARTITION`` expressions cannot be
    query-parameterized, so IDs are string-interpolated there. All case and
    source IDs are server-generated via ``postgres.generate_id``, which only
    emits alphanumeric characters (Unicode-aware, matching ``str.isalnum``)
    plus ``-``/``_`` — the same predicate is enforced here, so quotes,
    whitespace, and control characters can never reach the DDL string.
    Anything else is a bug or tampering.
    """
    if not value or not all(c.isalnum() or c in "-_" for c in value):
        raise ValueError(f"unsafe {label} for partition expression: {value!r}")
    return value


def _partition_expr(case_id: str, source_id: str) -> str:
    """Build a validated ``(case_id, source_id)`` partition tuple expression."""
    return (
        f"tuple('{_validate_partition_id(case_id, 'case_id')}', "
        f"'{_validate_partition_id(source_id, 'source_id')}')"
    )


_EVENT_COLUMNS = [
    "event_id",
    "case_id",
    "source_id",
    "source_file",
    "byte_offset",
    "line_number",
    "content_hash",
    "file_hash",
    "parser_name",
    "parser_version",
    "ingest_time",
    "message",
    "timestamp",
    "timestamp_desc",
    "artifact",
    "artifact_long",
    "display_name",
    "tags",
    "attributes",
    "embedding_model",
    "embedding_config_hash",
]

# `search_blob` (M22): lowercased concat of every column the broad free-text
# search covers, kept in the exact field order add_broad_text_search ORs over.
# MATERIALIZED — computed server-side on insert (never part of the Arrow
# insert schema) and computed on the fly when read from a part written before
# the column existed, so queries against it are always correct; only the skip
# index's pruning waits on MATERIALIZE COLUMN/INDEX (see _ensure_search_blob).
# The '\n' separator keeps each source field contiguous, so any within-field
# substring match is also a blob substring (the superset property the
# fast-path pre-filter in queries.py relies on); folding is lowerUTF8 on BOTH
# the blob and the search pattern — the same simple-lowercase tables ILIKE
# uses internally, which is what keeps `blob LIKE lowerUTF8(pattern)` a
# superset of the per-field ILIKE OR-chain. ZSTD(3) offsets the text
# duplication; the ngrambf_v1(3, 65536, 4, 0) skip index prunes granules for
# any search literal >= 3 chars (~8 B/row; bloom false positives only cost a
# granule read, never correctness).
_SEARCH_BLOB_EXPR = (
    "lowerUTF8(concatWithSeparator('\\n', "
    "message, display_name, artifact, artifact_long, timestamp_desc, source_file, "
    "arrayStringConcat(tags, '\\n'), "
    "arrayStringConcat(mapValues(attributes), '\\n')))"
)
_SEARCH_BLOB_COLUMN_DDL = f"search_blob String MATERIALIZED {_SEARCH_BLOB_EXPR} CODEC(ZSTD(3))"
_SEARCH_BLOB_INDEX_DDL = "search_blob_idx search_blob TYPE ngrambf_v1(3, 65536, 4, 0) GRANULARITY 1"

# `template_hash` (W6): structural-shape identity of `message` — variable
# substrings (timestamps, UUIDs, IPs, hex, digit runs) masked via the
# versioned regex chain in `_template.py`, then hashed. MATERIALIZED like
# search_blob: correct immediately on old parts (computed on read), only the
# bloom index's pruning waits on MATERIALIZE COLUMN/INDEX (_ensure_template_hash).
# No normalized-text column is stored — `list_log_templates` reconstructs the
# representative template text on demand via the same expression applied to
# `any(message)` per group, avoiding a second message-sized column.
_TEMPLATE_HASH_COLUMN_DDL = f"template_hash UInt64 MATERIALIZED {template_hash_expr('message')}"
_TEMPLATE_HASH_INDEX_DDL = "template_hash_idx template_hash TYPE bloom_filter GRANULARITY 4"

# `timestamp` is deliberately non-Nullable: it sits in the MergeTree sort key,
# and a Nullable sort-key column (via allow_nullable_key) disables ClickHouse's
# read-in-order optimization — turning every ORDER BY timestamp LIMIT N grid
# page into a full-partition top-N sort. Events without a parseable timestamp
# store the year-2299 sentinel (db/_dt.py NULL_TS_SENTINEL) and are presented
# as null by the serialization helpers. The `{table}` slot exists so the
# one-time legacy migration can create the new-shape table under a scratch
# name before swapping it in.
_EVENTS_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS {database}.{table} (
    event_id UUID,
    case_id LowCardinality(String),
    source_id LowCardinality(String),
    source_file String,
    byte_offset UInt64,
    line_number UInt64,
    content_hash FixedString(64),
    file_hash FixedString(64),
    parser_name LowCardinality(String),
    parser_version LowCardinality(String),
    ingest_time DateTime64(3),
    message String,
    timestamp DateTime64(3),
    timestamp_desc LowCardinality(String),
    artifact LowCardinality(String),
    artifact_long LowCardinality(String),
    display_name LowCardinality(String),
    tags Array(String),
    attributes Map(String, String),
    embedding_model LowCardinality(String),
    embedding_config_hash FixedString(64),
    {search_blob_column},
    {template_hash_column},
    INDEX {search_blob_index},
    INDEX {template_hash_index},
    INDEX content_hash_idx content_hash TYPE bloom_filter GRANULARITY 4
)
ENGINE = MergeTree()
ORDER BY (case_id, source_id, timestamp, event_id)
PARTITION BY (case_id, source_id)
SETTINGS index_granularity = 8192
""".strip()

# Membership table for routine-motif grid collapse: one row per member event
# of each occurrence of a routine-dispositioned motif (see
# StatisticalAnomalyService.resolve_motif_occurrences). Read-time filtering is
# by *active* disposition_id resolved from Postgres per request, so rows of a
# deleted disposition are inert — no mutation needed on unmark.
_MOTIF_OCCURRENCES_DDL = """
CREATE TABLE IF NOT EXISTS {database}.motif_occurrences (
    case_id LowCardinality(String),
    disposition_id LowCardinality(String),
    source_id LowCardinality(String),
    event_id String,
    occurrence_ts DateTime64(3)
)
ENGINE = MergeTree()
ORDER BY (case_id, disposition_id, event_id)
PARTITION BY case_id
""".strip()

# Prefix for the transient tables the enrichment-apply stage/finalize step
# works through; stale ones (crash mid-apply) are swept at startup by
# drop_stale_enrichment_scratch_tables.
_ENRICH_SCRATCH_PREFIX = "tmp_enrich_"


def _events_to_record_batch(events: list[Event]) -> pa.RecordBatch:
    """Build an ``EVENT_ARROW_SCHEMA`` record batch from events.

    Goes through :meth:`Event.to_clickhouse_row` — the single place that
    encodes the null-timestamp sentinel and empty-attribute stripping — so the
    Arrow path can never drift from the row-encoding rules.
    """
    rows = [event.to_clickhouse_row() for event in events]
    columns = {column: [row[column] for row in rows] for column in _EVENT_COLUMNS}
    return pa.RecordBatch.from_pydict(columns, schema=EVENT_ARROW_SCHEMA)


#: Set once per process by the first :func:`_probe_versioned_settings`.
_versioned_settings_probed = False


def _probe_versioned_settings(client: Any) -> None:
    """Tell ``db/_scan.py`` which of its version-dependent settings this server knows.

    Once per process, from the first ``init_schema`` — which runs before every
    scan path, the CLI's and the tests' included, where the startup probe in
    ``api/main.py`` does not. A failed read of ``system.settings`` records
    nothing, which keeps sending every setting: no answer is not evidence that
    the server lacks one. See :data:`vestigo.db._scan.VERSIONED_SETTINGS`.
    """
    global _versioned_settings_probed  # noqa: PLW0603
    if _versioned_settings_probed:
        return
    from vestigo.db._scan import VERSIONED_SETTINGS, configure_server_settings

    _versioned_settings_probed = True
    try:
        rows = client.query(
            "SELECT name FROM system.settings WHERE name IN {names:Array(String)}",
            parameters={"names": list(VERSIONED_SETTINGS)},
        ).result_rows
    except Exception:  # noqa: BLE001 — an unreadable system table must not block a scan
        logger.warning("could not read system.settings; sending every scan setting", exc_info=True)
        return
    present = {row[0] for row in rows}
    configure_server_settings(present)
    if missing := sorted(set(VERSIONED_SETTINGS) - present):
        logger.warning(
            "ClickHouse does not know %s (added in 24.12); scans leave them out, "
            "which on this server is already their effect",
            ", ".join(missing),
        )


class ClickHouseStore:
    """Sync ClickHouse client for event data."""

    def __init__(self) -> None:
        settings = get_settings()
        self.database = settings.clickhouse_database
        host, port, secure, url_user, url_password = self._parse_url(settings.clickhouse_url)
        # Explicit settings win; creds embedded in the URL are a fallback for
        # the settings' defaults ("default" / empty password). Checking
        # `model_fields_set` (not just `!= "default"`) so an *explicitly*
        # configured `VESTIGO_CLICKHOUSE_USERNAME=default` isn't silently
        # overridden by different creds embedded in the URL.
        username_explicit = "clickhouse_username" in settings.model_fields_set
        username = (
            settings.clickhouse_username if username_explicit or url_user is None else url_user
        )
        password = settings.clickhouse_password or url_password or ""
        self.client = clickhouse_connect.get_client(
            host=host,
            port=port,
            secure=secure,
            username=username,
            password=password,
            database="default",
            # This client is a process-wide singleton shared across FastAPI's
            # threadpool workers. clickhouse-connect auto-generates a
            # session_id by default, and the server rejects concurrent
            # queries within the same session_id — so two overlapping
            # requests (e.g. the analysis tabs firing several queries at
            # once) would 500 with "Attempt to execute concurrent queries
            # within the same session." Nothing here relies on session-scoped
            # state (temp tables, session settings), so disable it.
            autogenerate_session_id=False,
        )

    @staticmethod
    def _parse_url(url: str) -> tuple[str, int, bool, str | None, str | None]:
        """Parse a ClickHouse URL into ``(host, port, secure, username, password)``.

        Accepts ``http(s)://[user[:pass]@]host[:port][/...]`` as well as bare
        ``host[:port]`` forms. ``https`` selects TLS and defaults the port to
        8443; everything else defaults to 8123.
        """
        parsed = urlparse(url if "://" in url else f"//{url}")
        secure = parsed.scheme == "https"
        host = parsed.hostname or "localhost"
        port = parsed.port or (8443 if secure else 8123)
        return host, port, secure, parsed.username, parsed.password

    @staticmethod
    def string_in_clause(prefix: str, values: list[str]) -> tuple[str, dict[str, str]]:
        """Build a parameterized IN-list body and its bindings for String values.

        Returns ``("{p0:String}, {p1:String}, ...", {"p0": v0, ...})`` — the
        caller wraps the body in ``... IN (<body>)`` and merges the bindings
        into its parameters dict. Prefixes must be distinct across clauses in
        the same query.
        """
        names = [f"{prefix}{i}" for i in range(len(values))]
        body = ", ".join(f"{{{name}:String}}" for name in names)
        return body, dict(zip(names, values, strict=False))

    def init_schema(self) -> None:
        """Create the target database and events table if they do not exist.

        Idempotent and cached per instance: called from every query-service
        entry point, so after the first success the three DDL round-trips are
        skipped. A dropped-and-recreated database mid-process (tests do this)
        can reset the flag via ``_schema_ready = False``.
        """
        if getattr(self, "_schema_ready", False):
            return
        self.client.command(f"CREATE DATABASE IF NOT EXISTS {self.database}")
        self.client.command(
            _EVENTS_TABLE_DDL.format(
                database=self.database,
                table="events",
                search_blob_column=_SEARCH_BLOB_COLUMN_DDL,
                search_blob_index=_SEARCH_BLOB_INDEX_DDL,
                template_hash_column=_TEMPLATE_HASH_COLUMN_DDL,
                template_hash_index=_TEMPLATE_HASH_INDEX_DDL,
            )
        )
        self._assert_not_legacy_schema()
        self._ensure_search_blob()
        self._ensure_template_hash()
        self.client.command(_MOTIF_OCCURRENCES_DDL.format(database=self.database))
        self._schema_ready = True
        _probe_versioned_settings(self.client)
        # Enrichment output moved into events.attributes (stage_enrichment_rows / finalize_enrichment_apply);
        # the former side table is dead. Destructive, but pre-release
        # databases are documented as deprecated and the data is derived —
        # re-running the enricher regenerates it.
        self.client.command(f"DROP TABLE IF EXISTS {self.database}.event_enrichments")

    def _assert_not_legacy_schema(self) -> None:
        """Fail loudly when the events table still has the legacy Nullable timestamp.

        The current query layer assumes the non-Nullable sentinel schema: its
        plain tuple cursor predicate evaluates to NULL for NULL-timestamp rows
        (silently unreachable by pagination) and its sentinel guards don't
        exclude genuine NULLs from aggregates. Refusing to run beats silently
        wrong forensic results. Fresh installs create the new shape directly
        and never trip this; existing deployments run the one-time migration
        documented in docs/DEPLOYMENT.md (rebuild + EXCHANGE TABLES).
        """
        result = self.client.query(
            "SELECT type FROM system.columns "
            "WHERE database = {db:String} AND table = 'events' AND name = 'timestamp'",
            parameters={"db": self.database},
        )
        rows = result.result_rows
        if rows and str(rows[0][0]).startswith("Nullable("):
            raise RuntimeError(
                "events table has the legacy Nullable(DateTime64(3)) timestamp schema; "
                "run the one-time timestamp-sentinel migration (docs/DEPLOYMENT.md) "
                "with the app stopped before starting this version."
            )

    def _has_search_blob_column(self) -> bool:
        result = self.client.query(
            "SELECT count() FROM system.columns "
            "WHERE database = {db:String} AND table = 'events' AND name = 'search_blob'",
            parameters={"db": self.database},
        )
        return bool(result.result_rows and result.result_rows[0][0])

    def _has_search_blob_index(self) -> bool:
        result = self.client.query(
            "SELECT count() FROM system.data_skipping_indices "
            "WHERE database = {db:String} AND table = 'events' AND name = 'search_blob_idx'",
            parameters={"db": self.database},
        )
        return bool(result.result_rows and result.result_rows[0][0])

    def _ensure_search_blob(self) -> None:
        """In-place upgrade for pre-`search_blob` deployments (M22). Idempotent.

        Adds the column and skip index, drops the dead ``message_idx`` tokenbf
        (nothing ever queried ``hasToken*``; ILIKE and ``match()`` can't use
        it), then kicks off ``MATERIALIZE COLUMN``/``MATERIALIZE INDEX``
        **asynchronously** (``mutations_sync = 0``). Async is safe: a
        MATERIALIZED column read from a not-yet-mutated part is computed on
        the fly, so queries are always correct — only the fast path's index
        pruning waits, gated by :meth:`search_blob_ready`. Synchronous
        materialization would block startup for hours on a 300M-row table.

        Both column and index presence are checked (not just the column): a
        crash between the ``ADD COLUMN`` and ``ADD INDEX`` statements below
        would otherwise leave the index permanently missing on the next
        startup, since a column-only guard would short-circuit here forever.
        Every statement is itself ``IF NOT EXISTS``, so re-running against a
        partially-upgraded table is safe.
        """
        if self._has_search_blob_column() and self._has_search_blob_index():
            return
        table = f"{self.database}.events"
        self.client.command(
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {_SEARCH_BLOB_COLUMN_DDL}"
        )
        self.client.command(f"ALTER TABLE {table} ADD INDEX IF NOT EXISTS {_SEARCH_BLOB_INDEX_DDL}")
        self.client.command(f"ALTER TABLE {table} DROP INDEX IF EXISTS message_idx")
        self.client.command(
            f"ALTER TABLE {table} MATERIALIZE COLUMN search_blob SETTINGS mutations_sync = 0"
        )
        self.client.command(
            f"ALTER TABLE {table} MATERIALIZE INDEX search_blob_idx SETTINGS mutations_sync = 0"
        )
        logger.info(
            "search_blob column/index added; background materialization started "
            "(text-search fast path activates when system.mutations drains)"
        )

    def _has_template_hash_column(self) -> bool:
        result = self.client.query(
            "SELECT count() FROM system.columns "
            "WHERE database = {db:String} AND table = 'events' AND name = 'template_hash'",
            parameters={"db": self.database},
        )
        return bool(result.result_rows and result.result_rows[0][0])

    def _has_template_hash_index(self) -> bool:
        result = self.client.query(
            "SELECT count() FROM system.data_skipping_indices "
            "WHERE database = {db:String} AND table = 'events' AND name = 'template_hash_idx'",
            parameters={"db": self.database},
        )
        return bool(result.result_rows and result.result_rows[0][0])

    def _ensure_template_hash(self) -> None:
        """In-place upgrade for pre-`template_hash` deployments (W6). Idempotent.

        Same shape as :meth:`_ensure_search_blob`: add column + index, then
        kick off ``MATERIALIZE COLUMN``/``MATERIALIZE INDEX`` asynchronously.
        A MATERIALIZED column read from a not-yet-mutated part is computed on
        the fly, so `list_log_templates` and the mute-template collapse are
        correct immediately — only the bloom index's pruning waits.
        """
        if self._has_template_hash_column() and self._has_template_hash_index():
            return
        table = f"{self.database}.events"
        self.client.command(
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {_TEMPLATE_HASH_COLUMN_DDL}"
        )
        self.client.command(
            f"ALTER TABLE {table} ADD INDEX IF NOT EXISTS {_TEMPLATE_HASH_INDEX_DDL}"
        )
        self.client.command(
            f"ALTER TABLE {table} MATERIALIZE COLUMN template_hash SETTINGS mutations_sync = 0"
        )
        self.client.command(
            f"ALTER TABLE {table} MATERIALIZE INDEX template_hash_idx SETTINGS mutations_sync = 0"
        )
        logger.info("template_hash column/index added; background materialization started")

    # Re-check cadence for search_blob_ready while materialization is pending.
    _SEARCH_BLOB_RECHECK_SECONDS = 60.0

    def search_blob_ready(self) -> bool:
        """True once the search-blob fast path may be used for text search.

        Ready ⇔ the column exists and no unfinished ``search_blob`` mutation
        (MATERIALIZE COLUMN/INDEX) is pending. Readiness is monotonic — parts
        never de-materialize — so a ``True`` is cached for the instance
        lifetime; while ``False``, ClickHouse is re-asked at most every
        :data:`_SEARCH_BLOB_RECHECK_SECONDS`. A failed/killed mutation counts
        as ready (the fast path stays *correct* on unmaterialized parts —
        the blob is computed on read — merely unpruned) but is logged so the
        operator sees the index never fully built.
        """
        if getattr(self, "_search_blob_ready", False):
            return True
        now = time.monotonic()
        checked_at = getattr(self, "_search_blob_checked_at", None)
        if checked_at is not None and now - checked_at < self._SEARCH_BLOB_RECHECK_SECONDS:
            return False
        self._search_blob_checked_at = now
        if not self._has_search_blob_column():
            return False
        result = self.client.query(
            "SELECT is_done, latest_fail_reason FROM system.mutations "
            "WHERE database = {db:String} AND table = 'events' "
            "AND command LIKE '%search_blob%'",
            parameters={"db": self.database},
        )
        for is_done, fail_reason in result.result_rows:
            if not is_done:
                return False
            if fail_reason:
                logger.warning(
                    "search_blob materialization mutation failed (%s); fast path "
                    "enabled but old parts stay unindexed",
                    fail_reason,
                )
        self._search_blob_ready = True
        return True

    def insert_events(self, events: list[Event]) -> int:
        """Insert a batch of events into ClickHouse via the Arrow bulk path.

        Args:
            events: List of :py:class:`~vestigo.models.event.Event` objects.

        Returns:
            Number of rows inserted.
        """
        if not events:
            return 0
        return self.insert_events_arrow(_events_to_record_batch(events))

    def insert_events_arrow(self, batch: pa.RecordBatch) -> int:
        """Insert a pre-built ``EVENT_ARROW_SCHEMA`` record batch.

        For callers that already hold a schema-conformant batch (the Parquet
        ingest path) and shouldn't round-trip through ``Event`` objects.

        Returns:
            Number of rows inserted.
        """
        if batch.num_rows == 0:
            return 0
        response = self.client.insert_arrow(
            table=f"{self.database}.events",
            arrow_table=pa.Table.from_batches([batch]),
        )
        return response.written_rows

    def insert_motif_occurrences(self, rows: list[tuple[str, str, str, str, Any]]) -> int:
        """Insert routine-motif occurrence membership rows.

        Each row is ``(case_id, disposition_id, source_id, event_id,
        occurrence_ts)`` — one per member event of one motif occurrence.
        """
        if not rows:
            return 0
        self.init_schema()
        response = self.client.insert(
            table=f"{self.database}.motif_occurrences",
            data=rows,
            column_names=["case_id", "disposition_id", "source_id", "event_id", "occurrence_ts"],
        )
        return response.written_rows

    def count_motif_occurrences(
        self, case_id: str, disposition_ids: list[str], source_ids: list[str] | None = None
    ) -> int:
        """Distinct member events covered by the given routine dispositions.

        The "N routine events collapsed" number: distinct because occurrences
        of one motif overlap by ``ngram - 1`` events, and two routine motifs
        can share events. Capped like the other counts here — see
        :meth:`count_routine_collapsed` for why a count carries a cap at all.
        """
        if not disposition_ids:
            return 0
        self.init_schema()
        params: dict[str, Any] = {"cid": case_id, "dids": disposition_ids}
        source_pred = ""
        if source_ids is not None:
            params["sids"] = source_ids
            source_pred = " AND has({sids:Array(String)}, source_id)"
        result = self.client.query(
            f"SELECT uniqExact(event_id) FROM {self.database}.motif_occurrences "
            "WHERE case_id = {cid:String} AND has({dids:Array(String)}, disposition_id)"
            f"{source_pred} {foreground_scan_settings()}",
            parameters=params,
        )
        rows = result.result_rows
        return int(rows[0][0]) if rows else 0

    def count_template_events(
        self, case_id: str, template_hashes: list[int], source_ids: list[str] | None = None
    ) -> int:
        """Events covered by the given muted log-templates (W6).

        Unlike motif occurrences, membership needs no side table — it's a
        direct predicate on the materialized ``template_hash`` column — so
        this is a plain count, not a lookup against an aux table. Capped like
        the other counts here — see :meth:`count_routine_collapsed`.

        The template predicate is written ``template_hash IN {ths}``, not the
        ``has({ths}, template_hash)`` form used everywhere else in this file.
        Deliberate: ``template_hash_idx`` is a ``bloom_filter`` skip index, and
        ClickHouse only applies one for ``equals``/``in``/``notIn`` on the
        indexed column. Its documented ``has`` support is for
        ``has(array_column, value)`` — an array *column* — so the constant-array
        form here would read every granule. Do not "restore" the convention.
        (The index does nothing for the grid's own ``template_hash NOT IN``
        collapse either — a bloom filter cannot prune a negation — so these
        count paths are the only place it pays for itself.)
        """
        if not template_hashes:
            return 0
        self.init_schema()
        params: dict[str, Any] = {"cid": case_id, "ths": template_hashes}
        source_pred = ""
        if source_ids is not None:
            params["sids"] = source_ids
            source_pred = " AND has({sids:Array(String)}, source_id)"
        result = self.client.query(
            f"SELECT count() FROM {self.database}.events "
            "WHERE case_id = {cid:String} AND template_hash IN {ths:Array(UInt64)}"
            f"{source_pred} {foreground_scan_settings()}",
            parameters=params,
        )
        rows = result.result_rows
        return int(rows[0][0]) if rows else 0

    def count_routine_collapsed(
        self,
        case_id: str,
        source_ids: list[str],
        motif_disposition_ids: list[str] | None,
        template_hashes: list[int] | None,
    ) -> int:
        """Distinct events hidden by either routine-collapse mechanism.

        A plain ``count_motif_occurrences(...) + count_template_events(...)``
        would double-count an event that is both a motif-occurrence member
        *and* carries a muted template — the grid excludes it on either
        predicate matching (an OR at the set level), so the reported count
        must be the union's cardinality, not the sum.

        Taken by inclusion–exclusion rather than as ``uniqExact`` over both
        branches' ids: ``|T| + |M| − |T ∩ M|``. The muted side ``T`` is a plain
        count over ``events``, so the only set held in memory is the
        motif-occurrence membership ``M``, a side table bounded per disposition
        (``resolve_motif_occurrences`` writes at most 500k rows each). The id
        set this replaced held one entry per *muted* event: a muted heartbeat
        on a billion-event case, on every Explorer page with collapse on.

        One query for every combination of arguments: an empty template list
        makes ``template_hash IN []`` read nothing (the bloom-filter skip index
        prunes every granule, verified on 26.6), and an empty disposition list
        makes both motif terms zero. Only "nothing is collapsed at all" skips
        the round-trip, since the answer is known.

        **Assumes one ``events`` row per ``event_id``.** ``|T|`` and the
        intersection are row counts while ``|M|`` is distinct ids, so a
        duplicated event row would put the badge off by one from both the
        rows the grid hides and the distinct events behind them. Nothing in
        the schema enforces the assumption (plain ``MergeTree``, no insert
        deduplication): it holds because ``event_id`` is derived from the row's
        provenance and every API ingest refuses a source whose file hash is
        already present and drops the partition of a failed one. ``vestigo
        ingest`` on the CLI performs neither check, and re-running it inserts
        every event twice — it is slated for deprecation rather than fixed.

        Carries the foreground cap, like its two helpers. Bounded by
        construction as it is, the cap is a bound and not a reservation — no
        gate slot is taken — so an unforeseen growth (a side table that
        outlived its dispositions, say) fails this one query at the cap rather
        than spending the server's ceiling on an Explorer page load.
        """
        dispositions = motif_disposition_ids or []
        templates = template_hashes or []
        if not dispositions and not templates:
            return 0
        self.init_schema()
        params: dict[str, Any] = {
            "cid": case_id,
            "sids": source_ids,
            "ths": templates,
            "dids": dispositions,
        }
        # `IN`, not `has(...)` — see count_template_events on why the bloom
        # skip index requires this form.
        muted = (
            f"FROM {self.database}.events "
            "WHERE case_id = {cid:String} AND has({sids:Array(String)}, source_id) "
            "AND template_hash IN {ths:Array(UInt64)}"
        )
        members = (
            f"FROM {self.database}.motif_occurrences "
            "WHERE case_id = {cid:String} AND has({sids:Array(String)}, source_id) "
            "AND has({dids:Array(String)}, disposition_id)"
        )
        # The membership side is cast to UUID rather than `event_id` to String:
        # a string per muted row, per read thread, is the one allocation left
        # here that grows with the scan instead of with the motif table. The
        # side table is read twice (a scalar subquery and an IN set); a named
        # WITH would not change that, since ClickHouse inlines it at each use.
        result = self.client.query(
            f"SELECT count() + (SELECT uniqExact(event_id) {members}) "
            f"- countIf(event_id IN (SELECT toUUIDOrZero(event_id) {members})) {muted} "
            f"{foreground_scan_settings()}",
            parameters=params,
        )
        rows = result.result_rows
        return int(rows[0][0]) if rows else 0

    def delete_motif_occurrences(self, case_id: str, disposition_id: str) -> None:
        """Best-effort cleanup of one disposition's occurrence rows.

        Rows are already inert once the disposition is deleted (read-time
        filtering is by active disposition_id); this just reclaims space.
        Lightweight delete — asynchronous on the server, fine for a small
        side table.
        """
        self.init_schema()
        self.client.command(
            f"DELETE FROM {self.database}.motif_occurrences "
            "WHERE case_id = {cid:String} AND disposition_id = {did:String}",
            parameters={"cid": case_id, "did": disposition_id},
        )

    def attribute_keys_present(
        self, case_id: str, source_ids: list[str], keys: list[str]
    ) -> set[str]:
        """Return which of *keys* actually occur as attribute map keys.

        Targeted existence check (bounded by ``len(keys)`` map lookups per
        row, no key-enumeration ``ARRAY JOIN``) for raw keys that field-mapping
        validation didn't find in the per-source field-stats cache — that
        cache caps attribute keys per source (``_MAX_ATTR_KEYS_PER_SOURCE`` in
        ``field_stats.py``) to bound its payload, so a real but low-coverage
        key can rank outside the cap and needs this live fallback instead of
        being rejected as nonexistent.
        """
        if not keys or not source_ids:
            return set()
        self.init_schema()
        db = self.database
        params: dict[str, Any] = {"cid": case_id, "sids": source_ids}
        select_parts = []
        for i, key in enumerate(keys):
            pname = f"k{i}"
            params[pname] = key
            select_parts.append(f"countIf(mapContains(attributes, {{{pname}:String}})) AS c{i}")
        result = self.client.query(
            f"SELECT {', '.join(select_parts)} FROM {db}.events "
            "WHERE case_id = {cid:String} AND source_id IN {sids:Array(String)}",
            parameters=params,
        )
        if not result.result_rows:
            return set()
        row = result.result_rows[0]
        return {key for i, key in enumerate(keys) if int(row[i]) > 0}

    def server_resource_facts(self) -> dict[str, float]:
        """What ClickHouse reports about its own ceiling, caches and core count.

        The app cannot infer any of it: its own container's view of RAM says
        nothing about what the ClickHouse container may use, and that gap is
        what OOM-killed a production server (see ``db/_scan.py``).

        Three groups, all optional — interpretation is
        :func:`vestigo.db._scan.resolve_clickhouse_ceiling`,
        :func:`vestigo.db._scan.resolve_cache_bytes` and
        :func:`vestigo.db._scan.parse_resolved_max_threads`' job:

        - the ceiling: ``max_server_memory_usage``,
          ``max_server_memory_usage_to_ram_ratio``, ``cgroup_memory_total``,
          ``os_memory_total``;
        - the caches that live *under* that ceiling and are filled by a
          MergeTree scan workload: ``mark_cache_size``,
          ``index_mark_cache_size``, ``primary_index_cache_size``. The server
          ships many more (``text_index_*``, ``vector_similarity_*``,
          ``parquet_metadata_*``, ``iceberg_*``, ``unique_key_*``) for engines
          and index types Vestigo does not use, and the two ``uncompressed``
          caches are gated on a query setting that is off by default; counting
          any of those would make the budget wrongly read as `over_budget` on a
          server that never allocates a byte of them;
        - ``resolved_max_threads`` and ``max_threads_is_auto``: what the server
          resolved ``max_threads`` to, and whether it derived that from its own
          core count or an operator pinned it. ``system.asynchronous_metrics``
          has no CPU-count metric on 26.6, so this comes from
          ``system.settings`` — see
          :func:`vestigo.db._scan.parse_max_threads_setting`.

        An empty dict means the probe failed — an old server, or a user without
        rights on the ``system`` tables — which is a reason to warn, never to
        refuse to start.
        """
        facts: dict[str, float] = {}
        try:
            rows = self.client.query(
                "SELECT name, value FROM system.server_settings WHERE name IN "
                "('max_server_memory_usage', 'max_server_memory_usage_to_ram_ratio', "
                "'mark_cache_size', 'index_mark_cache_size', 'primary_index_cache_size')"
            ).result_rows
            for name, value in rows:
                # Float throughout: the ratio is 0.9, and reading it as an int
                # truncates it to 0 — which would read as "no limit at all" and
                # invert the very conclusion this probe exists to draw.
                with contextlib.suppress(TypeError, ValueError):
                    facts[name] = float(value)
            metrics = self.client.query(
                "SELECT metric, value FROM system.asynchronous_metrics WHERE metric IN "
                "('CGroupMemoryTotal', 'OSMemoryTotal')"
            ).result_rows
            for metric, value in metrics:
                with contextlib.suppress(TypeError, ValueError):
                    facts[
                        "cgroup_memory_total"
                        if metric == "CGroupMemoryTotal"
                        else "os_memory_total"
                    ] = float(value)
            # Separate query, and separate failure: a server that renames this
            # setting must still yield the memory facts above, which are the
            # ones an OOM depends on.
            with contextlib.suppress(Exception):
                threads = self.client.query(
                    "SELECT value FROM system.settings WHERE name = 'max_threads'"
                ).result_rows
                if threads:
                    from vestigo.db._scan import parse_max_threads_setting

                    parsed = parse_max_threads_setting(threads[0][0])
                    if parsed:
                        resolved, is_auto = parsed
                        facts["resolved_max_threads"] = float(resolved)
                        facts["max_threads_is_auto"] = float(is_auto)
        except Exception:  # noqa: BLE001 — a failed probe must not block startup
            logger.warning("could not read ClickHouse resource limits", exc_info=True)
            return {}
        return facts

    def _enrichment_scratch_tables(self, scratch_suffix: str) -> tuple[str, str]:
        # Suffix comes from the in-process job id (uuid4 hex); defensive
        # strip anyway since it lands in DDL identifiers.
        suffix = re.sub(r"[^a-zA-Z0-9_]", "", scratch_suffix)
        return (
            f"{self.database}.{_ENRICH_SCRATCH_PREFIX}rows_{suffix}",
            f"{self.database}.{_ENRICH_SCRATCH_PREFIX}events_{suffix}",
        )

    def create_enrichment_scratch(self, scratch_suffix: str) -> None:
        """(Re)create the scratch rows table one source's apply stages into.

        Call once before any ``stage_enrichment_rows`` calls for this
        ``scratch_suffix`` (typically the job id).
        """
        rows_table, _ = self._enrichment_scratch_tables(scratch_suffix)
        self.client.command(f"DROP TABLE IF EXISTS {rows_table}")
        self.client.command(
            f"CREATE TABLE {rows_table} "
            "(event_id UUID, field_key String, value String) "
            "ENGINE = MergeTree ORDER BY event_id"
        )

    def stage_enrichment_rows(self, scratch_suffix: str, chunk: list[tuple[str, str, str]]) -> int:
        """Insert one page of ``(event_id, field_key, value)`` triples into the scratch table.

        Callers can stream pages in one at a time (each discarded from Python
        memory after this returns) instead of materializing the whole
        source's triples before staging any of them — ``finalize_enrichment_apply``
        does the actual (expensive, one-shot) partition rewrite once every
        page has been staged.
        """
        if not chunk:
            return 0
        rows_table, _ = self._enrichment_scratch_tables(scratch_suffix)
        self.client.insert(
            table=rows_table,
            data=chunk,
            column_names=["event_id", "field_key", "value"],
        )
        return len(chunk)

    def finalize_enrichment_apply(
        self,
        case_id: str,
        source_id: str,
        scratch_suffix: str,
        owned_suffixes: list[str] | None = None,
    ) -> None:
        """Atomically merge the staged scratch rows into one source's ``events.attributes``.

        An enriched copy of the source's partition is built into a scratch
        events table via ``mapUpdate`` over a LEFT JOIN against the rows
        staged by ``stage_enrichment_rows``, and the live partition is
        swapped in one ``ALTER TABLE ... REPLACE PARTITION``. Idempotent —
        re-applying the same rows overwrites the same map keys with the same
        values — so a crashed apply can simply be re-run from the Postgres
        staging rows.

        ``owned_suffixes`` is the enricher's ``output_fields`` (the ``<field>``
        half of each derived ``<attr_key>:<field>`` key). Before merging, every
        existing attribute key ending in one of these suffixes is stripped, so
        a re-run whose output *shrank* — e.g. an updated GeoLite2 database that
        no longer resolves an IP — does not leave a stale derived value behind
        (mapUpdate alone only overwrites keys that are re-emitted). Left None
        for callers that only add keys; then nothing is stripped. Note: if two
        enrichers ever shared an output-field suffix, one's apply would strip
        the other's keys — suffixes must stay unique across enrichers (today
        ``geo_*`` vs ``asn_*`` keeps that true).

        Transiently doubles the partition's disk footprint (scratch copy).
        Caller must serialize applies per ``(case_id, source_id)`` — two
        concurrent REPLACEs would silently discard one side's keys.

        The rewrite carries the same memory guardrails as the detector scans
        (``heavy_scan_settings()``: hard per-query cap + external spill +
        bounded threads) plus ``grace_hash`` so the staged-rows join spills
        to disk instead of holding its hash table in RAM — an unguarded
        whole-partition JOIN + GROUP BY is exactly the query shape that can
        OOM-kill the ClickHouse *server* on a large source (the per-query cap
        fails one apply, which crash-recovers from staging; a dead server
        takes every query down with it).

        It also takes a ``HEAVY_SCAN_GATE`` slot for its whole duration, the
        same admission control every ``find_*`` detector uses. ``max_memory_usage``
        is per *query*: without the gate this rewrite stacked on top of
        ``VESTIGO_STAT_SCAN_CONCURRENCY`` already-admitted detector scans, each
        carrying a full cap, which is how a 32 GiB full-docker host OOM-killed
        clickhouse-server mid-apply (session-56 incident — the same failure
        mode as session-52, reached from the enrichment side). The slot is held
        across the INSERT *and* the REPLACE, not just the INSERT: the swap
        queues merges on the freshly written parts, and merge memory was never
        covered by the per-query cap.

        Write-side memory is bounded separately from the scan settings — the
        INSERT materializes a full copy of the partition, which the scan
        settings (a read budget) do not cover. The one knob we set is
        ``min_insert_block_size_bytes``
        (``VESTIGO_ENRICHMENT_APPLY_INSERT_BLOCK_BYTES``), the size a block is
        squashed to before a part is written. ``max_insert_threads`` is
        deliberately left at ClickHouse's default of 0 — a single-threaded
        ``INSERT SELECT``. Raising it would give each thread its own squashing
        buffer, i.e. more peak memory on the exact query this method exists to
        keep bounded, in exchange for speed this path does not need.
        """
        settings = get_settings()
        rows_table, events_table = self._enrichment_scratch_tables(scratch_suffix)
        partition_expr = _partition_expr(case_id, source_id)
        # Strip this enricher's previously-derived keys (last ':'-segment in
        # owned_suffixes) before merging the fresh output, so stale values are
        # removed rather than lingering. With no suffixes the mapFilter is a
        # no-op (has() over an empty array is always false → nothing dropped).
        attr_source = (
            "mapFilter((k, v) -> NOT has({owned_suffixes:Array(String)}, "
            "splitByChar(':', k)[-1]), e.attributes)"
        )
        select_columns = ",\n            ".join(
            f"mapUpdate({attr_source}, m.enr) AS attributes"
            if column == "attributes"
            else f"e.{column}"
            for column in _EVENT_COLUMNS
        )
        # One admission slot for the whole rewrite. Acquired here rather than
        # by the caller so no future call site can forget it — the enrichment
        # job already runs this in a worker thread (asyncio.to_thread), so
        # blocking on the semaphore is correct.
        with acquire_scan_slot(HEAVY_SCAN_GATE, wait=None):
            self.client.command(f"DROP TABLE IF EXISTS {events_table}")
            # AS clones the full DDL (engine, ORDER BY, PARTITION BY, skip
            # indexes, settings) — required for REPLACE PARTITION. The MATERIALIZED
            # search_blob column is cloned too, and the base-column INSERT below
            # recomputes it from the post-mapUpdate attributes — swapped-in parts
            # land with the blob (and its index) fully materialized.
            self.client.command(f"CREATE TABLE {events_table} AS {self.database}.events")
            self.client.query(
                f"""
                INSERT INTO {events_table} ({", ".join(_EVENT_COLUMNS)})
                SELECT
                    {select_columns}
                FROM {self.database}.events AS e
                LEFT JOIN (
                    SELECT
                        event_id,
                        CAST(
                            (groupArray(field_key), groupArray(value)),
                            'Map(String, String)'
                        ) AS enr
                    FROM {rows_table}
                    GROUP BY event_id
                ) AS m ON e.event_id = m.event_id
                WHERE e.case_id = {{case_id:String}} AND e.source_id = {{source_id:String}}
                {heavy_scan_settings()}, join_use_nulls = 0,
                min_insert_block_size_bytes = {settings.enrichment_apply_insert_block_bytes}
                """,
                parameters={
                    "case_id": case_id,
                    "source_id": source_id,
                    "owned_suffixes": owned_suffixes or [],
                },
            )
            # Read before the swap, off the scratch table: it holds exactly the
            # parts about to be swapped in, under the same partition key, so
            # its partition_id *is* the one whose merges we are about to queue.
            # Deriving it this way avoids reconstructing ClickHouse's own
            # formatting of a tuple partition key.
            partition_ids = self._scratch_partition_ids(events_table)
            self.client.command(
                f"ALTER TABLE {self.database}.events "
                f"REPLACE PARTITION {partition_expr} FROM {events_table}"
            )
            self._await_merges(get_settings().enrichment_apply_merge_wait_seconds, partition_ids)

    def _scratch_partition_ids(self, events_table: str) -> list[str]:
        """The partition ids of the parts staged in *events_table*.

        Empty when the scratch table has no active parts (an apply over a
        source with no matching rows) or when the query is not permitted —
        both of which make the merge wait below a no-op rather than a
        five-minute wait on merges that are not ours.
        """
        database, _, table = events_table.rpartition(".")
        try:
            rows = self.client.query(
                "SELECT DISTINCT partition_id FROM system.parts "
                "WHERE database = {db:String} AND table = {tbl:String} AND active",
                parameters={"db": database, "tbl": table},
            ).result_rows
        except Exception:  # noqa: BLE001 — no rights on system.parts, say
            logger.debug("could not read scratch partition ids", exc_info=True)
            return []
        return [str(row[0]) for row in rows if row[0]]

    def _await_merges(self, timeout_seconds: int, partition_ids: list[str]) -> None:
        """Block until *partition_ids* have no merges left on ``events``, or *timeout*.

        Called while still holding the admission slot, and that is the point.
        ``REPLACE PARTITION`` returns as soon as the swap is done; the merges it
        queues on the freshly written parts run *afterwards*, and merge memory
        is the one consumer no ``max_memory_usage`` reaches. Holding the slot
        across the ALTER alone — which is what this method used to do — released
        it while the expensive part was still ahead, so a detector sweep could
        be admitted straight into the merge burst.

        Bounded, and non-fatal on timeout: the apply itself is already durably
        swapped in by this point, and merges are ClickHouse's business, not
        ours. The wait is a courtesy to whatever runs next, not a correctness
        requirement — so a slow merge must not fail a completed apply. Set
        ``VESTIGO_ENRICHMENT_APPLY_MERGE_WAIT_SECONDS`` to 0 to skip it, which
        is right when ClickHouse has a ``max_server_memory_usage`` of its own:
        that bounds merges directly, at the layer that can actually see them.

        Scoped to the partitions this apply just wrote, not to ``events`` as a
        whole. An instance with concurrent ingest into other sources has merges
        in flight essentially always, so an unscoped poll waits out the full
        timeout every time — and it does that holding the admission slot, which
        stalls every detector sweep on the box for five minutes over merges the
        apply did not cause.
        """
        if timeout_seconds <= 0 or not partition_ids:
            return
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            try:
                rows = self.client.query(
                    "SELECT count() FROM system.merges "
                    "WHERE database = {db:String} AND table = 'events' "
                    "AND partition_id IN {pids:Array(String)}",
                    parameters={"db": self.database, "pids": partition_ids},
                ).result_rows
            except Exception:  # noqa: BLE001 — no rights on system.merges, say
                logger.debug("could not poll system.merges; not waiting", exc_info=True)
                return
            if not rows or not rows[0][0]:
                return
            time.sleep(1.0)
        logger.info(
            "enrichment apply: merges on %s.events partitions %s still running after %ds; "
            "releasing the scan slot anyway",
            self.database,
            partition_ids,
            timeout_seconds,
        )

    def drop_enrichment_scratch(self, scratch_suffix: str) -> None:
        """Drop both scratch tables for ``scratch_suffix``, ignoring errors."""
        rows_table, events_table = self._enrichment_scratch_tables(scratch_suffix)
        with contextlib.suppress(Exception):
            self.client.command(f"DROP TABLE IF EXISTS {events_table}")
        with contextlib.suppress(Exception):
            self.client.command(f"DROP TABLE IF EXISTS {rows_table}")

    def drop_stale_enrichment_scratch_tables(self) -> int:
        """Drop scratch tables orphaned by a crash mid-apply. Returns how many were dropped."""
        result = self.client.query(
            "SELECT name FROM system.tables WHERE database = {db:String} AND name LIKE {p:String}",
            parameters={"db": self.database, "p": f"{_ENRICH_SCRATCH_PREFIX}%"},
        )
        names = [row[0] for row in result.result_rows]
        for name in names:
            with contextlib.suppress(Exception):
                self.client.command(f"DROP TABLE IF EXISTS {self.database}.{name}")
        return len(names)

    def count_events(
        self,
        case_id: str | None = None,
        source_id: str | None = None,
        source_ids: list[str] | None = None,
    ) -> int:
        """Return the number of events, optionally filtered by case/source."""
        query = f"SELECT count() FROM {self.database}.events"
        conditions: list[str] = []
        parameters: dict[str, str] = {}
        if case_id is not None:
            conditions.append("case_id = {case_id:String}")
            parameters["case_id"] = case_id
        if source_id is not None:
            conditions.append("source_id = {source_id:String}")
            parameters["source_id"] = source_id
        if source_ids is not None:
            if not source_ids:
                return 0
            source_in, source_binds = self.string_in_clause("s", source_ids)
            conditions.append(f"source_id IN ({source_in})")
            parameters.update(source_binds)
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        result = self.client.query(query, parameters=parameters)
        return result.result_rows[0][0] if result.result_rows else 0

    def list_events(
        self,
        case_id: str,
        source_id: str,
        limit: int,
        after: tuple[datetime, str] | None = None,
    ) -> tuple[list[dict[str, Any]], tuple[datetime, str] | None]:
        """Return a batch of raw event rows for a source, plus the next keyset cursor.

        This is used by the embedding pipeline and enrichers to read events
        source by source. Returns ``(rows, next_after)``; feed ``next_after``
        back as ``after`` to fetch the following batch (``None`` when the
        batch came back empty).

        Pagination is keyset-based on ``(timestamp, event_id)`` — the tail of
        the table sort key (case_id, source_id, timestamp, event_id) — rather
        than OFFSET or a bare event_id cursor. OFFSET re-sorts the whole
        source and materializes offset+limit rows per batch (memory grows
        with the offset and can OOM the server); an ``ORDER BY event_id``
        cursor is sort-key-misaligned, so every batch re-sorted the entire
        partition and the predicate pruned nothing — O(n²·log n) total scan
        work across a source. Aligned with the sort key, each batch is a
        read-in-order top-N; the redundant scalar ``timestamp >=`` bound is
        what lets the primary index prune granules (tuple comparisons don't —
        same trick as queries.py::_WhereBuilder.add_cursor). The cursor is
        built from the *raw* stored timestamp (including the no-timestamp
        year-2299 sentinel), captured before datetime normalization rewrites
        the presented value.
        """
        after_clause = ""
        parameters: dict[str, Any] = {"case_id": case_id, "source_id": source_id}
        if after is not None:
            after_ts, after_id = after
            after_clause = (
                "AND (timestamp, event_id) > ({after_ts:DateTime64(3)}, {after_id:UUID}) "
                "AND timestamp >= {after_ts:DateTime64(3)}"
            )
            parameters["after_ts"] = to_clickhouse_utc(after_ts, precise=True)
            parameters["after_id"] = after_id
        result = self.client.query(
            f"""
            SELECT
                event_id,
                case_id,
                source_id,
                source_file,
                byte_offset,
                line_number,
                content_hash,
                file_hash,
                parser_name,
                parser_version,
                ingest_time,
                message,
                timestamp,
                timestamp_desc,
                artifact,
                artifact_long,
                display_name,
                tags,
                attributes,
                embedding_model,
                embedding_config_hash
            FROM {self.database}.events
            WHERE case_id = {{case_id:String}} AND source_id = {{source_id:String}}
            {after_clause}
            ORDER BY timestamp, event_id
            LIMIT {limit}
            """,
            parameters=parameters,
        )
        columns = result.column_names
        rows = [dict(zip(columns, row, strict=False)) for row in result.result_rows]
        next_after: tuple[datetime, str] | None = None
        if rows:
            next_after = (rows[-1]["timestamp"], str(rows[-1]["event_id"]))
        for row in rows:
            _normalize_event_datetimes(row)
        return rows, next_after

    def iter_source_events(
        self,
        case_id: str,
        source_id: str,
        batch_size: int,
    ) -> Iterator[list[dict[str, Any]]]:
        """Yield successive ``list_events`` batches for one source.

        Shared batching primitive for whole-source jobs (embedding pipeline,
        enrichers). Stops on an empty batch; a short batch also ends the
        iteration (the table can't grow mid-job — sources are ingest-once).
        Each ``next()`` issues one blocking query, so async callers should
        drive the iterator from a worker thread. The keyset cursor returned
        by ``list_events`` is threaded through opaquely.
        """
        after: tuple[datetime, str] | None = None
        while True:
            batch, after = self.list_events(
                case_id=case_id,
                source_id=source_id,
                limit=batch_size,
                after=after,
            )
            if not batch:
                return
            yield batch
            if len(batch) < batch_size:
                return

    def get_events_by_ids(
        self,
        case_id: str,
        source_ids: list[str],
        event_ids: list[str],
    ) -> dict[str, dict[str, Any]]:
        """Return a mapping of event_id → event dict for a list of IDs.

        Only returns rows that exist in ClickHouse. Unknown IDs are silently
        absent from the result (callers should fall back to the Qdrant payload).
        """
        if not event_ids:
            return {}
        self.init_schema()
        # Build parameterized IN clauses (distinct prefixes so the bindings
        # don't collide in the merged parameters dict).
        event_in, event_binds = self.string_in_clause("e", event_ids)
        source_in, source_binds = self.string_in_clause("s", source_ids)
        parameters: dict[str, str] = {**event_binds, **source_binds, "case_id": case_id}
        result = self.client.query(
            f"""
            SELECT
                event_id, case_id, source_id, source_file, byte_offset, line_number,
                content_hash, file_hash, parser_name, parser_version, ingest_time,
                message, timestamp, timestamp_desc, artifact, artifact_long, display_name,
                tags, attributes, embedding_model, embedding_config_hash
            FROM {self.database}.events
            WHERE case_id = {{case_id:String}}
              AND source_id IN ({source_in})
              AND toString(event_id) IN ({event_in})
            """,
            parameters=parameters,
        )
        columns = result.column_names
        rows = [
            _normalize_event_datetimes(dict(zip(columns, row, strict=False)))
            for row in result.result_rows
        ]
        for row in rows:
            decode_fixed_string_columns(row)
            row["event_id"] = str(row["event_id"])
        return {row["event_id"]: row for row in rows}

    def delete_source_events(self, case_id: str, source_id: str) -> None:
        """Remove all events for a source by dropping its ClickHouse partition.

        The ``events`` table is partitioned by ``(case_id, source_id)`` so
        ``DROP PARTITION`` is instant and does not require a full-table scan.
        A missing partition is a server-side no-op; a missing ``events``
        table (fresh install, schema never initialized) is treated as a
        benign no-op too — but not as a reason to skip the side-table
        cleanup below, which is exactly the case where rows from an earlier
        schema may still be sitting there. Any other failure is logged and
        re-raised — a silently failed evidence delete would leave orphan
        events behind a "successful" delete, which is a forensic-integrity
        violation.
        """
        partition_expr = _partition_expr(case_id, source_id)
        try:
            self.client.command(
                f"ALTER TABLE {self.database}.events DROP PARTITION {partition_expr}"
            )
        except Exception as exc:
            if "UNKNOWN_TABLE" not in str(exc):
                logger.exception(
                    "Failed to drop events partition for source %s (case %s)", source_id, case_id
                )
                raise
            logger.debug(
                "events table missing while deleting source %s (case %s); nothing to drop",
                source_id,
                case_id,
            )
        self._delete_source_motif_occurrences(case_id, source_id)

    def _delete_source_motif_occurrences(self, case_id: str, source_id: str) -> None:
        """Drop a deleted source's rows from the motif-membership side table.

        The rows name events that no longer exist. Left behind they are
        normally out of scope — every read filters by the timeline's live
        source ids — but a source id is derived from the file hash, so
        re-ingesting the same file (under another parser, say) brings the
        same id back with different event ids, and the stale rows would then
        be *counted* as collapsed by ``count_routine_collapsed`` while hiding
        nothing in the grid. Best effort, like ``delete_motif_occurrences``:
        the evidence delete above has already succeeded, and a failure here
        leaves derived rows, not evidence. ``init_schema`` first, like the
        sibling: on a database where the side table was never created this
        would otherwise warn with a traceback on *every* source delete, and a
        benign missing table must not read like a failed cleanup.
        """
        try:
            self.init_schema()
            self.client.command(
                f"DELETE FROM {self.database}.motif_occurrences "
                "WHERE case_id = {cid:String} AND source_id = {sid:String}",
                parameters={"cid": case_id, "sid": source_id},
            )
        except Exception:  # noqa: BLE001 — derived rows; the evidence is already gone
            logger.warning(
                "Failed to delete motif occurrences for source %s (case %s); "
                "stale rows stay until the disposition is deleted",
                source_id,
                case_id,
                exc_info=True,
            )
