"""Central facade for all memory operations."""

from __future__ import annotations

import json
import hashlib
from collections.abc import Callable
from contextlib import contextmanager
from functools import wraps
import logging
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ormah.background.llm_client import ingest_provider_configured
from ormah.background.llm_errors import LlmCancelledError
from ormah.background.memory_lock import RestoredUnderfoot
from ormah.embeddings.runtime import inference_request
from ormah.config import Settings
from ormah.embeddings.text import embedding_text as _embedding_text
from ormah.engine.context_builder import ContextBuilder
from ormah.engine.node_reference import (
    FULL_ID_LENGTH,
    PATTERN_CHARACTERS,
    SHORT_ID_LENGTH,
    NodeResolution,
    resolve_node_reference,
)
from ormah.engine.maintenance_signal import (
    is_maintenance_due_signal,
    maintenance_due_signal,
)
from ormah.engine.tier_manager import TierManager
from ormah.ingest_prompt import _INGEST_LLM_PROMPT, _INGEST_RESPONSE_SCHEMA
from ormah.engine.whisper_health import compute_whisper_health
from ormah.engine.traversal import (
    format_node_with_neighbors,
    format_search_results,
)
from ormah import lifecycle
from ormah import signal_strength
from ormah.index.builder import IndexBuilder
from ormah.index.db import Database
from ormah.index.graph import GraphIndex
from ormah.models.node import (
    ConnectRequest,
    Connection,
    CreateNodeRequest,
    EdgeType,
    MemoryNode,
    NodeType,
    Tier,
    UpdateNodeRequest,
    normalize_space,
)
from ormah.store.file_store import FileStore, UnresolvedNodeReference
from ormah.store.markdown import _parse_dt, parse_node, serialize_node
from ormah.text.tokens import STOP_WORDS

logger = logging.getLogger(__name__)

# What a maintenance edge decision may carry: a real edge type, or "none" for a pair
# the agent looked at and chose not to link.
_MAINTENANCE_EDGE_TYPES = frozenset({"none", *(edge.value for edge in EdgeType)})

# The only types whose about_self label is trusted when the Extractor set it:
# small ones label almost everything (#61).
SELF_LABEL_TYPES = frozenset({NodeType.person, NodeType.preference})

# Edge type factors for spreading activation scoring.
# Higher factor = tighter structural link = more activation propagated.
_EMBEDDING_SCHEMA_VERSION = 2

# A merge can raise these two groups on the kept node. Each is one value: a working node has
# no archive date, and a stability means nothing without the dates it counts from.
_TIER_FIELDS = ("tier", "archived_at")
_USAGE_CLOCK_FIELDS = ("last_accessed", "stability", "last_review")

# Reads, background scoring, decay, promotion and auto-clustering write these. A change here
# after a merge is not an edit, and undo_merge keeps the current value.
_KEPT_ACROSS_UNDO = (
    "updated", "access_count", "importance", "space", *_TIER_FIELDS, *_USAGE_CLOCK_FIELDS,
)


def _edited_fields(reference: dict, current: dict) -> list[str]:
    """Fields where the node dump *current* differs from *reference* by an edit."""
    # Links change without an edit too: the auto-linker adds them.
    ignored = {*_KEPT_ACROSS_UNDO, "connections", "deleted_at"}
    return sorted(f for f in current if f not in ignored and current[f] != reference.get(f))


def _outgoing_connections(node: MemoryNode, edges: list[dict]) -> list[Connection]:
    """Every connection from *node*: what its file declares, plus what only *edges* has.

    Merges before #85 wrote these edges in the index only.
    """
    outgoing = {
        (e["target_id"], e["edge_type"]): Connection(
            target=e["target_id"], edge=e["edge_type"], weight=e["weight"]
        )
        for e in edges if e["source_id"] == node.id
    }
    outgoing.update({(c.target, c.edge.value): c for c in node.connections})
    return list(outgoing.values())


def _merged_target_connections(merge, node_id: str) -> list[tuple[dict, bool]]:
    """The connections to *merge*'s removed node that it found in the file of *node_id*.

    Each comes with True if the merge retargeted it to the kept node, and False if it
    dropped it, as the file already had that edge. A row without the record tells it from
    the index, with no reason: there, False can also be a retargeted connection whose row
    was skipped for an edge in the other direction.
    """
    if merge["neighbour_connections"] is not None:
        return [
            (c["connection"], c["retargeted"])
            for c in json.loads(merge["neighbour_connections"]) if c["source_id"] == node_id
        ]
    inserted = {
        (e["source_id"], e["target_id"], e["edge_type"])
        for e in json.loads(merge["remapped_edges"] or "[]")
    }
    return [
        (
            {"target": e["target_id"], "edge": e["edge_type"], "weight": e["weight"]},
            (node_id, merge["kept_node_id"], e["edge_type"]) in inserted,
        )
        for e in json.loads(merge["original_edges"])
        if (e["source_id"], e["target_id"]) == (node_id, merge["removed_node_id"])
    ]


# Issue #220: the only feedback sources that count as confirmed use. Fail-closed —
# anything not listed here, and every negative signal, does not reinforce.
# auto_heuristic was excluded pending #218 signal calibration; #272 admits it above
# HEURISTIC_CONFIRM_FLOOR, which the ladder now makes meaningful.
_CONFIRMED_USE_SOURCES = frozenset({"explicit", "implicit", "auto_llm_judge", "auto_heuristic"})

# Issue #272: the evidence rung a heuristic hit must reach to confirm use. Defined by
# reference to the ladder, not as a literal, so the two cannot drift apart in silence.
# At IMPLICIT (0.80) this admits the three verbatim match kinds and excludes
# token_overlap by construction — that band's supremum is 0.78.
HEURISTIC_CONFIRM_FLOOR = signal_strength.IMPLICIT

# Lifecycle-model version. 1 = the legacy FSRS seed (previously recorded as the
# boolean meta key 'fsrs_migrated'); 2 = bounded reinforcement (#221). An integer
# so a future curve migration can tell which model produced the stored values.
LIFECYCLE_MODEL_VERSION = 2

# Evidence-ladder version for signals.strength (#218). Bump when the ladder's
# values or mappings change, so a stamped store recomputes from its evidence.
SIGNAL_STRENGTH_LADDER_VERSION = 1

EXTRACT_ERR_NO_PROVIDER = (
    "No LLM available for server-side extraction. "
    "Pass pre-extracted memories via the 'memories' parameter instead."
)
EXTRACT_ERR_CALL_FAILED = (
    "Server-side extraction call returned no result (provider configured — likely a "
    "timeout or error; see the adapter log). Will retry."
)

# Backfill version for the #272 heuristic confirmed-use repair. Bump to force a full
# re-scan when the floor or the selection changes.
HEURISTIC_CONFIRMED_USE_VERSION = 1


def _generate_title(content: str, max_chars: int = 60) -> str:
    """Generate a short title from the first line/sentence of content."""
    # Take the first line
    first_line = content.strip().split("\n", 1)[0].strip()
    if len(first_line) <= max_chars:
        return first_line
    # Truncate at last word boundary within max_chars
    truncated = first_line[:max_chars].rsplit(" ", 1)[0]
    return truncated + "…" if truncated else first_line[:max_chars]


def _split_for_extraction(content: str, chunk_chars: int, hard_cap: int) -> list[str]:
    """Split content into pieces at line (turn) boundaries; each piece is <=hard_cap.

    Chunks target chunk_chars but never exceed hard_cap (the sanity ceiling). A single line longer
    than hard_cap is split at character boundaries into <=hard_cap pieces (rare — one oversized
    turn), NOT truncated: reassembling the chunks reproduces the input exactly, so no tail is
    dropped and the byte cursor never advances past unextracted content (council-pr C2). Never
    drops whole turns/lines or their tails."""
    limit = min(chunk_chars, hard_cap)  # a chunk must never exceed the hard cap
    if len(content) <= limit:
        return [content]
    chunks: list[str] = []
    current: list[str] = []
    size = 0

    def _flush() -> None:
        nonlocal current, size
        if current:
            chunks.append("".join(current))
            current, size = [], 0

    for line in content.splitlines(keepends=True):
        if len(line) > hard_cap:
            # One oversized turn: break it into hard_cap-sized pieces instead of truncating, so
            # every character is still extracted (no silent tail loss). Splits mid-turn, which is
            # acceptable for a lone pathological turn (e.g. a huge tool-output paste).
            logger.warning(
                "ingest extraction: a single turn of %d chars exceeds ingest_max_content_chars "
                "%d; split into %d pieces (no data dropped)",
                len(line), hard_cap, -(-len(line) // hard_cap),
            )
            _flush()
            for i in range(0, len(line), hard_cap):
                chunks.append(line[i:i + hard_cap])
            continue
        if current and size + len(line) > limit:
            _flush()
        current.append(line)
        size += len(line)
    _flush()
    return chunks


def _ingest_adapter_baseline_timeout(settings) -> int:
    """The timeout the ACTIVE ingest adapter would use on its own.

    Adapters treat timeout_hint_seconds as a REPLACEMENT (`timeout_hint_seconds or self.timeout`),
    so a hint below this baseline silently shortens the provider's own budget. claude_cli is built
    with claude_cli_timeout_seconds (120) while ollama/litellm get llm_timeout_seconds (60), so the
    baseline is provider-specific and must be resolved, never assumed (llm/__init__.py:22,47).
    """
    provider = settings.ingest_llm_provider or settings.llm_provider
    if provider == "claude_cli":
        return settings.claude_cli_timeout_seconds
    return settings.llm_timeout_seconds


def _prompt_exceeds_provider_capacity(settings, prompt: str) -> int | None:
    """The prompt's ESTIMATED token count when it overflows the usable input window, else None.

    (None also covers "unknown": a provider whose window we cannot introspect.)

    Deliberately conservative and estimate-based: the goal is to convert a SILENT truncation into
    a LOUD, retryable failure, not to be exact. Only providers whose window we actually control
    are checked -- for the rest, capacity stays a documented requirement (there is nothing to
    introspect, and inventing a limit would reject valid work).
    """
    from ormah.ingest_capacity import estimated_tokens, usable_input_tokens

    provider = settings.ingest_llm_provider or settings.llm_provider
    if provider != "ollama":
        return None
    usable = usable_input_tokens(settings)
    estimated = estimated_tokens(len(prompt))
    return estimated if estimated > usable else None


# Edge type factors for spreading activation scoring.
# Higher factor = tighter structural link = more activation propagated.
_EDGE_TYPE_FACTORS: dict[str, float] = {
    "supports": 1.0,
    "part_of": 1.0,
    "depends_on": 1.0,
    "defines": 1.0,
    "derived_from": 1.0,
    "evolved_from": 0.8,
    "related_to": 0.7,
    "contradicts": 0.4,
}


def apply_identity_space_invariants(node: MemoryNode) -> None:
    """Identity (about_self) memories are always global: force space=None + lock so no
    write path (remember, update_node, consolidator) can leave them project-scoped or
    unlocked for auto_cluster to reassign (#22)."""
    if "about_self" in node.tags:
        node.space = None
        node.space_locked = True


def _serialized_memory_operation(method):
    @wraps(method)
    def locked(self, *args, **kwargs):
        with self._memory_operation_lock:
            return method(self, *args, **kwargs)

    return locked


def _select_cluster_within_budget(
    cluster: list[dict], budget: int, min_size: int
) -> list[dict]:
    """Greedy seed-first selection of nodes whose serialized sizes fit `budget`.

    The seed is always kept: it is the node the cluster was built around, and a
    consolidation written without it is not a consolidation of that cluster. The
    matches follow in descending similarity; a match that does not fit is
    *skipped*, not a stop signal — stopping at the first oversized match would
    hide every smaller match behind it, and because the finder rebuilds the same
    ordered cluster every cycle, it would hide them permanently.

    Nodes are never sliced. Returns [] when the seed alone exceeds the budget or
    when fewer than `min_size` nodes fit.
    """
    from ormah.engine.maintenance_budget import utf16_len

    if not cluster:
        return []

    # Sizes in UTF-16 units, the unit of the Phase 1 budget (see maintenance_budget).
    seed, matches = cluster[0], cluster[1:]
    seed_size = utf16_len(json.dumps(seed, ensure_ascii=False))
    if seed_size > budget:
        logger.warning(
            "consolidation: seed %s serializes to %d chars, over the %d-char budget; "
            "cluster dropped, its nodes stay in the working tier",
            seed.get("id", "?"), seed_size, budget,
        )
        return []

    selected = [seed]
    used = seed_size
    skipped: list[str] = []

    for node in matches:
        size = utf16_len(json.dumps(node, ensure_ascii=False))
        if used + size > budget:
            skipped.append(node.get("id", "?"))
            continue
        selected.append(node)
        used += size

    if len(selected) < min_size:
        logger.warning(
            "consolidation: only %d of %d nodes fit the %d-char budget (minimum %d); "
            "cluster dropped, its nodes stay in the working tier",
            len(selected), len(cluster), budget, min_size,
        )
        return []

    if skipped:
        logger.info(
            "consolidation: cluster trimmed from %d to %d nodes to fit the %d-char budget "
            "(skipped: %s)",
            len(cluster), len(selected), budget, ", ".join(skipped),
        )

    return selected


class MemoryEngine:
    """Main facade: remember(), recall(), connect(), context()."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.maintenance_is_active: Callable[[], bool] | None = None
        self._memory_operation_lock = threading.RLock()
        self._restore_epoch = 0
        self.file_store = FileStore(settings.nodes_dir, self._memory_operation_lock)
        self.db = Database(settings.db_path)
        self.db.init_schema()
        self.db.init_vec_table(
            settings.embedding_dim,
            allow_drop=settings.reindex_on_dim_change == settings.embedding_dim,
        )

        self.graph = GraphIndex(self.db)
        self.builder = IndexBuilder(self.db, self.file_store)
        self.tier_manager = TierManager(settings.core_memory_cap)
        self.context_builder = ContextBuilder(self.graph, engine=self)

        self.user_node_id: str | None = None

        # Lazy-loaded components
        self._hybrid_search = None
        self._hybrid_search_lock = threading.Lock()
        self._whisper_reranker_available = False

    def startup(self) -> None:
        """Initialize on server start: rebuild index if empty, ensure self node."""
        count = self.db.conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
        if count == 0:
            try:
                n = self.builder.full_rebuild()
                logger.info("Initial index rebuild: %d nodes", n)
            except Exception as e:
                # Rebuild aborted (e.g. fd exhaustion) — the index is left as-is instead of
                # partially overwritten. Log loudly and continue; do NOT crash-loop under
                # launchd KeepAlive.
                logger.error("Initial index rebuild FAILED; index left as-is: %s", e)

        # Rebuild FTS index if tokenizer was migrated
        fts_rebuild_row = self.db.conn.execute(
            "SELECT value FROM meta WHERE key = 'fts_needs_rebuild'"
        ).fetchone()
        if fts_rebuild_row and fts_rebuild_row["value"] == "1":
            logger.info("Rebuilding FTS index after tokenizer migration")
            try:
                n = self.builder.full_rebuild()
                logger.info("FTS rebuild complete: %d nodes", n)
                with self.db.transaction() as conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO meta (key, value) VALUES ('fts_needs_rebuild', '0')"
                    )
            except Exception as e:
                # Leave fts_needs_rebuild='1' so the next startup retries once fds recover.
                logger.error("FTS rebuild FAILED; will retry next startup: %s", e)

        # Embedding recovery (delta + schema bump) is no longer done synchronously
        # here -- it would block the port bind on a full O(n) re-embed. It now lives
        # in backfill_embeddings(), driven by the embedding_backfill background job
        # (and a scheduler-independent fallback). The encoder is still warmed below
        # via _warmup_embedder(). (#32)

        # One-time FSRS data migration: seed stability from access patterns
        self._migrate_fsrs()
        self._migrate_signal_strength()
        # Defence in depth, NOT the safety mechanism: eligibility is recomputed from each
        # row's own evidence, so a stale DEFAULT-1.0 strength cannot claim whatever the
        # order. The two migrations commit separately, so ordering never closed that
        # window on its own anyway (#272).
        self._migrate_heuristic_confirmed_use()

        self._ensure_self_node()
        self._migrate_identity_tiers()
        self._migrate_lock_identity_spaces()
        self._seed_initial_maintenance_grace_period()
        self._warmup_embedder()
        self._warmup_reranker()

    def _meta_int(self, key: str) -> int:
        """Read an integer meta value, treating absent or unparseable as 0."""
        row = self.db.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        try:
            return int(row["value"]) if row else 0
        except (TypeError, ValueError):
            return 0

    def _migrate_signal_strength(self) -> None:
        """Normalise signals.strength onto the #218 ordinal evidence ladder.

        Runs on every startup, not once. The first pass covers the whole table; every
        later pass covers only rows that appeared since the previous one, tracked by a
        cutoff on signals.id (AUTOINCREMENT, so ids are monotonic and never reused).

        The rescan exists because a one-time stamp cannot repair what an OLD binary
        writes AFTER the stamp is set -- a rollback then re-upgrade, or the second
        unmanaged server process this project already knows about (#238). Those rows
        would carry pre-ladder values forever on a table the stamp calls migrated, and
        the column would silently mix incomparable scales.

        Rescanning already-correct rows is safe because strength_from_evidence is a
        pure function of (source, polarity, evidence) and every write site stores
        exactly what it returns for what it recorded, so a row written by the current
        code recomputes to itself. That property is what makes this a repair instead
        of a drift, and it did not hold until evidence became a lossless record of the
        overlap ratio.

        The cutoff advances only to the highest id actually processed, never to
        MAX(id). db.transaction() opens BEGIN IMMEDIATE, so no writer -- in this
        process or any other -- can commit between the SELECT and the stamp, which
        means that interleaving cannot occur as the code stands. Advancing by
        processed id is therefore defence in depth against a future change to that
        isolation, not a fix for a reachable race.

        Recompute is exact, not estimated: the judge stamps the min_confidence in
        force when its row was written, so a row normalises to what it would have
        stored had the ladder existed then, not to what today's settings would give.

        No file_store call, so this does not take db-lock before memory-lock and stays
        outside the ordering hazard documented on _record_confirmed_use.
        """
        version = self._meta_int("signal_strength_ladder_version")
        # An unstamped store, or one stamped by a build that predates the cutoff, gets
        # a full pass: 0 is the only lower bound that cannot skip a row.
        lower_bound = (
            self._meta_int("signal_strength_ladder_cutoff")
            if version >= SIGNAL_STRENGTH_LADDER_VERSION
            else 0
        )

        with self.db.transaction() as conn:
            rows = conn.execute(
                "SELECT id, source, polarity, evidence FROM signals WHERE id > ?",
                (lower_bound,),
            ).fetchall()
            processed_max = lower_bound
            for row in rows:
                conn.execute(
                    "UPDATE signals SET strength = ? WHERE id = ?",
                    (
                        signal_strength.strength_from_evidence(
                            row["source"], row["polarity"], row["evidence"]
                        ),
                        row["id"],
                    ),
                )
                processed_max = max(processed_max, row["id"])
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES "
                "('signal_strength_ladder_version', ?)",
                (str(SIGNAL_STRENGTH_LADDER_VERSION),),
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES "
                "('signal_strength_ladder_cutoff', ?)",
                (str(processed_max),),
            )
        if rows:
            logger.info(
                "Normalised strength on %d signal rows above id %d (#218 ladder v%d)",
                len(rows),
                lower_bound,
                SIGNAL_STRENGTH_LADDER_VERSION,
            )

    def _migrate_heuristic_confirmed_use(self) -> None:
        """Claim and reinforce heuristic rows the pre-#272 code left unclaimed.

        The heuristic detector recorded positive signals for years without ever taking
        a confirmed-use claim, because only the judge block called the helper. Those
        rows are evidence of real use that never reached the lifecycle. This repairs
        the ones whose evidence clears HEURISTIC_CONFIRM_FLOOR.

        Eligibility is recomputed from each row's own evidence with
        strength_from_evidence, and never read from signals.strength. That column
        defaults to 1.0 -- above the floor -- and _migrate_signal_strength commits in a
        SEPARATE transaction, so an old binary (#238) can write a stale 1.0 row in the
        window between the two; ordering alone would not stop this from claiming it. The
        recompute is a pure function of stored evidence and fail-closed (an unknown or
        malformed match returns UNKNOWN, 0.40), so the stored column cannot mislead it.
        Running after _migrate_signal_strength stays correct, as defence in depth.

        Rescans on every boot rather than stamping once, for the reason
        _migrate_signal_strength documents: an old binary -- a rollback, or the second
        unmanaged process of #238 -- can write pre-fix rows AFTER a one-time stamp, and
        they would stay unclaimed forever on a table the stamp calls migrated.

        The claims are taken inside one transaction and the reinforcement runs after it
        commits: _record_confirmed_use does file I/O, so calling it inside would hold
        the process-wide write lock across N markdown saves and take db_lock before
        memory_lock, inverting the order every serialized writer uses (#220 4.3).
        """
        version = self._meta_int("heuristic_confirmed_use_version")
        lower_bound = (
            self._meta_int("heuristic_confirmed_use_cutoff")
            if version >= HEURISTIC_CONFIRMED_USE_VERSION
            else 0
        )

        confirmed_node_ids: list[tuple[int, str]] = []
        with self.db.transaction() as conn:
            # EVERY eligibility test is applied in Python, and the SELECT filters only on
            # source and the cutoff. Council round 1 (Codex, MEDIUM) caught the earlier
            # shape: any predicate in the WHERE hides those rows' ids from the loop, so
            # processed_max stalls behind them and every boot rescans a growing tail —
            # and on a store whose newest heuristic rows are all polarity 0, non-injected,
            # or below the floor, the cutoff never advances at all.
            # LEFT JOIN, not INNER. Council round 3 (Codex, MEDIUM): signals.whisper_log_id
            # is nullable and declared ON DELETE SET NULL, so whisper_log_cleanup orphans
            # rows routinely. An INNER JOIN drops those ids before the loop sees them —
            # the same cutoff stall in a third disguise. Missing provenance is ineligible,
            # but it is ineligible IN PYTHON, after its id has advanced the high-water mark.
            rows = conn.execute(
                """
                SELECT s.id, s.whisper_log_id, s.node_id, s.polarity, s.evidence,
                       wl.was_injected, wl.node_id AS event_node_id
                FROM signals s
                LEFT JOIN whisper_log wl ON wl.id = s.whisper_log_id
                WHERE s.id > ?
                  AND s.source = ?
                ORDER BY s.id ASC
                """,
                (lower_bound, signal_strength.HEURISTIC_SOURCE),
            ).fetchall()
            processed_max = lower_bound
            for row in rows:
                # Council round 1 (Codex, HIGH): the claim helper inserts the node id it is
                # GIVEN, checking only that the event was injected — it never asserts the
                # node belongs to the event. The live path is safe because its query reads
                # both ids from the same whisper_log row, but here they come from different
                # tables, so a legacy or hand-repaired signal could reinforce a node the
                # agent never saw for this event. Checked explicitly.
                # Recomputed, never read from signals.strength. That column defaults to
                # 1.0 -- above the floor -- and the ladder migration commits in a separate
                # transaction, so a stale row written in the window between the two would
                # otherwise take an irreversible claim. Pure function of stored evidence,
                # fail-closed: an unknown or malformed match returns UNKNOWN (0.40).
                strength = signal_strength.strength_from_evidence(
                    signal_strength.HEURISTIC_SOURCE,
                    row["polarity"],
                    row["evidence"],
                )
                eligible = (
                    row["whisper_log_id"] is not None
                    and row["event_node_id"] is not None  # LEFT JOIN found no parent row
                    and row["polarity"] == 1
                    and row["was_injected"] == 1
                    and row["node_id"] == row["event_node_id"]
                    and strength >= HEURISTIC_CONFIRM_FLOOR
                )
                if eligible and self._claim_confirmed_use(
                    conn,
                    row["whisper_log_id"],
                    row["node_id"],
                    signal=1,
                    source="auto_heuristic",
                    strength=strength,
                    historical=True,
                ):
                    confirmed_node_ids.append((row["whisper_log_id"], row["node_id"]))
                processed_max = max(processed_max, row["id"])
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES "
                "('heuristic_confirmed_use_version', ?)",
                (str(HEURISTIC_CONFIRMED_USE_VERSION),),
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES "
                "('heuristic_confirmed_use_cutoff', ?)",
                (str(processed_max),),
            )

        # Isolated per node: the claims are committed, so letting one failure escape
        # would abandon every later node with its claim taken and nothing to retry it.
        for whisper_log_id, node_id in confirmed_node_ids:
            try:
                self._record_confirmed_use(node_id, whisper_log_id=whisper_log_id)
            except Exception:
                logger.exception("confirmed-use backfill failed for node %s", node_id)

        if confirmed_node_ids:
            logger.info(
                "Backfilled confirmed use on %d heuristic events above id %d (#272)",
                len(confirmed_node_ids),
                lower_bound,
            )

    def _migrate_fsrs(self) -> None:
        """Seed FSRS stability once, and record the store's lifecycle-model version."""
        # The seed runs on every call, gated by nothing (#236, council round 4,
        # Codex high@0.98). A store-wide marker cannot decide a per-node
        # question: a pre-FSRS node can arrive at any time — an external tool
        # writes it into nodes/ and incremental_update indexes it — long after
        # the store records the current version. Gating the seed on that marker
        # stranded such a node at stability 1.0 forever. The per-node predicate
        # inside the seed is what makes this cheap and safe: on a store with
        # nothing to do it matches no rows, and a node it already seeded no
        # longer qualifies.
        self._seed_stability_from_access_count()

        version = self._lifecycle_model_version()
        if version >= LIFECYCLE_MODEL_VERSION:
            return

        if not self._graph_is_fully_indexed():
            # Recording a version over a partial graph is the one irreversible
            # mistake here (council round 2, Codex F2; round 3, Cursor F1): a
            # pre-FSRS node that lands on a later incremental pass would sit
            # behind the early return above forever. Seeding what IS indexed is
            # safe and idempotent, so keep it and simply withhold the marker.
            logger.warning(
                "Lifecycle migration ran on an incomplete graph; withholding the "
                "version marker so the next start re-evaluates it."
            )
            return

        with self.db.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES "
                "('lifecycle_model_version', ?)",
                (str(LIFECYCLE_MODEL_VERSION),),
            )
            # Keep the legacy flag in sync so rolling back to a binary that only
            # knows 'fsrs_migrated' does not reseed a store built under #221.
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('fsrs_migrated', '1')"
            )

    def _graph_is_fully_indexed(self) -> bool:
        """True when every Markdown node file has a row in the index.

        full_rebuild logs and skips files it cannot hash, parse, or index, then
        returns a partial count, so "the rebuild finished" does not mean "the
        graph is whole". The check belongs here rather than on the caller: both
        paths this issue is about — startup() (including the start that
        follows a CLI BackupService.restore) and MemoryEngine.rebuild_index —
        reach the migration without ever seeing the builder's bookkeeping.

        Membership AND cardinality (#236, council rounds 4 and 5). Equal counts
        do not establish that every file has its row: a file replaced externally
        by a different node while the process was stopped leaves both sides at
        the same count while the id sets diverge. Membership alone is not enough
        either: a set discards multiplicity, so two files carrying the same id
        collapse to one entry against SQLite's single row and would read as
        complete (round 5, Codex high@0.99). Both checks are kept.

        A file that fails to parse returns False before any comparison, and the
        ordering is load-bearing. An unparseable file contributes no id, so it
        would drop out of BOTH sets and a bare set equality would call such a
        graph complete — the opposite of what this guard exists to say. Fail
        closed on every edge: unreadable file, duplicate id, or sets unequal in
        either direction.

        list_paths() globs nodes/*.md only, and soft-deleted files are moved to
        deleted/, so tombstones are absent from both sides of the comparison.
        """
        paths = self.file_store.list_paths()
        on_disk: set[str] = set()
        for path in paths:
            try:
                on_disk.add(parse_node(path.read_text(encoding="utf-8")).id)
            except Exception:
                logger.warning(
                    "Lifecycle completeness check: cannot read %s; treating the "
                    "graph as incomplete.",
                    path,
                )
                return False

        if len(on_disk) != len(paths):
            logger.warning(
                "Lifecycle completeness check: %d files carry only %d distinct "
                "node ids; treating the graph as incomplete.",
                len(paths),
                len(on_disk),
            )
            return False

        indexed = {
            row["id"] for row in self.db.conn.execute("SELECT id FROM nodes").fetchall()
        }
        return on_disk == indexed

    def _lifecycle_model_version(self) -> int:
        """Read the store's lifecycle-model version, upgrading the legacy flag.

        Stores written before #221 only carry the boolean 'fsrs_migrated' key,
        which could say migrated/not-migrated and nothing else; it maps to
        version 1.

        An ambiguous signal fails closed at 1 (already migrated), because the
        only action version 0 unlocks is a destructive one: the seed overwrites
        stability and rewrites the Markdown. Skipping a needed seed leaves
        defaults in place; running an unneeded one destroys real values. A
        stored value below 1 — a literal '0', a negative integer, or anything
        that fails to parse — is clamped up to 1 for the same reason. Only
        the total absence of any signal — no version key, no legacy flag, and
        no node carrying last_review — returns 0.

        #223 deliberately does not bump this. The version records which
        reinforcement model wrote a store's stability values; #223 changes a
        creation default and adds a column, not the model. A bump would not
        help either way — this is a store-level flag, and a real store spans
        both eras of nodes.
        """
        row = self.db.conn.execute(
            "SELECT value FROM meta WHERE key = 'lifecycle_model_version'"
        ).fetchone()
        if row:
            try:
                value = int(row["value"])
            except (TypeError, ValueError):
                return 1
            return value if value >= 1 else 1

        legacy = self.db.conn.execute(
            "SELECT value FROM meta WHERE key = 'fsrs_migrated'"
        ).fetchone()
        if legacy:
            return 1

        # No meta at all. SQLite is derived and excluded from backups
        # (backup.py:331-334), so this is also what a fresh-device restore or a
        # deleted index looks like — not only a genuinely pre-FSRS store. Ask
        # the durable source instead: last_review lives in the Markdown
        # frontmatter (markdown.py:81-82) and is restored on rebuild
        # (builder.py:265), so any store that ever seeded or reinforced carries
        # it. Seeding over that would overwrite stability the user actually earned.
        reviewed = self.db.conn.execute(
            "SELECT 1 FROM nodes WHERE last_review IS NOT NULL LIMIT 1"
        ).fetchone()
        return 1 if reviewed else 0

    def _seed_stability_from_access_count(self) -> None:
        """Seed FSRS stability from access_count, updating both DB and markdown.

        Eligibility is per node, not per store (#236, council round 1). A node
        qualifies only when it carries no evidence of its own lifecycle state:
        no last_review, the default stability, and a real usage history. Any
        other node — one Ormah reinforced, one seeded by an earlier run, one an
        external tool wrote a real stability into — is left untouched in the DB
        and on disk. Fail-closed, because the seed is destructive: skipping a
        node leaves a default in place, seeding one destroys a real value.

        The whole loop below runs inside one DB transaction, so a mid-loop
        failure rolls back every row already written to the DB while the
        Markdown files already saved stay rewritten — the two stores diverge.
        The retry is correct anyway: the seed formula is deterministic and the
        write idempotent, so reseeding a node the interrupted run had already
        written reproduces the same value, and the DB and Markdown reconverge.
        """
        candidate_ids = [
            r["id"]
            for r in self.db.conn.execute(
                "SELECT id FROM nodes "
                "WHERE last_review IS NULL AND stability = 1.0 AND access_count > 0"
            ).fetchall()
        ]

        seeded = 0
        with self.db.transaction() as conn:
            for node_id in candidate_ids:
                node = self.file_store.load(node_id)
                if node is None:
                    continue

                # Compute strictly from the loaded node's own durable fields,
                # never the SQLite row that made it a candidate (council-pr,
                # round 1: Codex medium@0.97). The row only decides WHICH
                # nodes are worth loading; using its access_count/last_accessed
                # to compute the seeded VALUE reproduces whatever the index
                # last saw, which can be older than disk -- an external tool
                # can advance access_count on Markdown without the index (or
                # this predicate's own stability=1.0/last_review=NULL shape)
                # ever changing, so the row stays a "candidate" while it is
                # already stale on the one input the formula actually uses.
                stability = min(30.0, node.access_count * 2.0)
                last_review_dt = node.last_accessed

                # Re-check the predicate against the loaded node too (Codex
                # high@0.99, Cursor high@0.90, converged independently).
                # startup() with a non-empty index never refreshes it before
                # _migrate_fsrs() runs, so the index can be stale relative to
                # disk -- an external tool wrote a real stability into a node
                # the index still shows as pre-FSRS. Writing unconditionally
                # from the stale row would destroy that newer value on disk.
                #
                # A node this same seed already wrote in an earlier,
                # interrupted attempt is not such a case: the formula is
                # deterministic over the node's own fields, so its disk state
                # already equals what this pass would produce again.
                # Recognizing that keeps the resumability this method's
                # docstring promises (Codex F3) -- a node the failed attempt
                # had already (re)written still converges instead of being
                # skipped as "someone else's value".
                pre_fsrs = node.last_review is None and node.stability == 1.0
                already_seeded = (
                    node.stability == stability and node.last_review == last_review_dt
                )
                if not (pre_fsrs or already_seeded):
                    continue

                conn.execute(
                    "UPDATE nodes SET stability = ?, last_review = ? WHERE id = ?",
                    (stability, last_review_dt.isoformat() if last_review_dt else None, node_id),
                )

                node.stability = stability
                node.last_review = last_review_dt
                self.file_store.save(node)
                seeded += 1

        logger.info("FSRS data migration: seeded %d eligible nodes from access_count", seeded)

    def _seed_initial_maintenance_grace_period(self) -> None:
        """Avoid firing agent-backed maintenance immediately on fresh installs."""
        if not getattr(self.settings, "claude_maintenance_enabled", False):
            return

        row = self.db.conn.execute(
            "SELECT value FROM meta WHERE key = 'last_maintenance_run'"
        ).fetchone()
        if row is not None:
            return

        now = datetime.now(timezone.utc).isoformat()
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('last_maintenance_run', ?)",
                (now,),
            )
        logger.info("Seeded initial maintenance grace period at %s", now)

    def _ensure_self_node(self) -> None:
        """Load or create the user self node."""
        row = self.db.conn.execute(
            "SELECT value FROM meta WHERE key = 'user_node_id'"
        ).fetchone()

        if row:
            node_id = row["value"]
            # Verify node still exists on disk
            if self.file_store.load(node_id) is not None:
                self.user_node_id = node_id
                return
            # Node gone from disk — fall through to create a new one

        # Create self node
        node = MemoryNode(
            type=NodeType.person,
            tier=Tier.core,
            source="system:self",
            space=None,
            space_locked=True,
            tags=["self", "identity"],
            title="Self",
            content="The user's identity and personal information.",
        )

        path = self.file_store.save(node)
        self.builder.index_single(path)
        self._index_embedding(node)

        # Persist in meta table
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('user_node_id', ?)",
                (node.id,),
            )
        self.user_node_id = node.id
        logger.info("Created user self node: %s", node.id[:8])

    def _migrate_identity_tiers(self) -> None:
        """One-time migration: fix identity node tiers and edges.

        Phase 1 (identity_tier_migrated): Demote core identity preferences to working.
        Phase 2 (identity_edges_repaired): Re-link orphaned about_self nodes that lost
        their 'defines' edge (e.g. after consolidation merged the linked original).
        """
        conn = self.db.conn
        if not self.user_node_id:
            return

        # Phase 1: demote core identity preferences to working
        if not conn.execute(
            "SELECT value FROM meta WHERE key = 'identity_tier_migrated'"
        ).fetchone():
            with self.db.transaction() as conn:
                identity_ids = [
                    r["target_id"]
                    for r in conn.execute(
                        "SELECT target_id FROM edges WHERE source_id = ? AND edge_type = 'defines'",
                        (self.user_node_id,),
                    ).fetchall()
                ]
                if identity_ids:
                    placeholders = ",".join("?" * len(identity_ids))
                    demoted = conn.execute(
                        f"UPDATE nodes SET tier = 'working' WHERE id IN ({placeholders}) "
                        f"AND tier = 'core' AND type NOT IN ('person')",
                        identity_ids,
                    ).rowcount
                    if demoted:
                        for nid in identity_ids:
                            node = self.file_store.load(nid)
                            if node and node.tier == Tier.core and node.type != NodeType.person:
                                node.tier = Tier.working
                                # Tier change is a content mutation; the one-time
                                # completion flag means it never reruns, so an
                                # unstamped save could lose permanently to a stale
                                # remote copy under LWW sync.
                                node.touch_updated()
                                self.file_store.save(node)
                        logger.info("Migrated %d identity nodes from core to working tier", demoted)

                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES ('identity_tier_migrated', '1')"
                )

        # Phase 2: re-link orphaned about_self nodes missing their defines edge
        if not self.db.conn.execute(
            "SELECT value FROM meta WHERE key = 'identity_edges_repaired'"
        ).fetchone():
            with self.db.transaction() as conn:
                # Find non-archival nodes with about_self tag but no defines edge
                orphaned = conn.execute(
                    """
                    SELECT n.id FROM nodes n
                    JOIN node_tags t ON n.id = t.node_id AND t.tag = 'about_self'
                    WHERE n.tier != 'archival'
                      AND n.id != ?
                      AND n.id NOT IN (
                          SELECT target_id FROM edges
                          WHERE source_id = ? AND edge_type = 'defines'
                      )
                    """,
                    (self.user_node_id, self.user_node_id),
                ).fetchall()

                now = datetime.now(timezone.utc).isoformat()
                linked = 0
                for row in orphaned:
                    conn.execute(
                        "INSERT OR IGNORE INTO edges (source_id, target_id, edge_type, weight, created) "
                        "VALUES (?, ?, 'defines', 1.0, ?)",
                        (self.user_node_id, row["id"], now),
                    )
                    linked += 1

                # Persist repaired edges to the self node's markdown too — the
                # edges table is derived and wiped on full_rebuild, and the
                # completion flag means this repair never reruns.
                if linked:
                    self_node = self.file_store.load(self.user_node_id)
                    if self_node:
                        existing_targets = {c.target for c in self_node.connections}
                        added_md = 0
                        for row in orphaned:
                            if row["id"] not in existing_targets:
                                self_node.connections.append(
                                    Connection(
                                        target=row["id"],
                                        edge=EdgeType.defines,
                                        weight=1.0,
                                    )
                                )
                                added_md += 1
                        if added_md:
                            self_node.touch_updated()
                            self.file_store.save(self_node)

                # Also demote any remaining core preferences (missed by phase 1
                # because they had no defines edge at that time)
                demoted = conn.execute(
                    """
                    UPDATE nodes SET tier = 'working'
                    WHERE id IN (
                        SELECT n.id FROM nodes n
                        JOIN node_tags t ON n.id = t.node_id AND t.tag = 'about_self'
                        WHERE n.tier = 'core' AND n.type NOT IN ('person')
                        AND n.id != ?
                    )
                    """,
                    (self.user_node_id,),
                ).rowcount
                if demoted:
                    # Update file store copies
                    for row in conn.execute(
                        """
                        SELECT n.id FROM nodes n
                        JOIN node_tags t ON n.id = t.node_id AND t.tag = 'about_self'
                        WHERE n.tier = 'working' AND n.type NOT IN ('person')
                        AND n.id != ?
                        """,
                        (self.user_node_id,),
                    ).fetchall():
                        node = self.file_store.load(row["id"])
                        if node and node.tier == Tier.core:
                            node.tier = Tier.working
                            node.touch_updated()
                            self.file_store.save(node)

                if linked:
                    logger.info("Re-linked %d orphaned identity nodes", linked)
                if demoted:
                    logger.info("Demoted %d remaining core preferences to working", demoted)

                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES ('identity_edges_repaired', '1')"
                )

    def _migrate_lock_identity_spaces(self) -> None:
        """One-time: lock the identity cluster's space as global so auto_cluster never
        reassigns it (#22). On an upgraded store, legacy identity memories carry
        space_locked=0; without this they could be re-swept into a project space in the
        window before `migrations repair-identity` is run by hand.
        """
        migrated = self.db.conn.execute(
            "SELECT value FROM meta WHERE key = 'identity_space_locked_migrated'"
        ).fetchone()
        if migrated and migrated["value"] == "1":
            return

        if self.user_node_id:
            uid = self.user_node_id
            edged = self.db.conn.execute(
                "SELECT DISTINCT CASE WHEN source_id = ? THEN target_id ELSE source_id END "
                "FROM edges WHERE source_id = ? OR target_id = ?",
                (uid, uid, uid),
            ).fetchall()
            for nid in {uid} | {r[0] for r in edged}:
                node = self.file_store.load(nid)
                if node and (node.space is not None or not node.space_locked):
                    node.space = None
                    node.space_locked = True
                    self.builder.index_single(self.file_store.save(node))

        with self.db.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) "
                "VALUES ('identity_space_locked_migrated', '1')"
            )

    def _warmup_embedder(self) -> None:
        """Load the embedding model now so the first request doesn't stall.

        On a fresh install the local model may need to be downloaded (~420 MB).
        Running this during startup ensures the health endpoint only becomes
        reachable after the model is ready.
        """
        try:
            from ormah.embeddings.encoder import get_encoder

            get_encoder(self.settings).encode("")
        except Exception as e:
            logger.warning("Embedding model warmup failed: %s", e)

    def _warmup_reranker(self) -> None:
        """Download/load the whisper reranker before the server becomes ready.

        Model provisioning must not depend on first-run agent onboarding: desktop upgrades can
        legitimately reuse an existing onboarding marker on a machine whose model cache is empty.
        A download failure still degrades to conservative embedding-only whisper so local memory
        remains usable offline.
        """
        if not self.settings.whisper_reranker_enabled:
            logger.info("Whisper reranker disabled in settings.")
            self._whisper_reranker_available = False
            return

        try:
            from ormah.embeddings.cache import get_fastembed_cache_dir
            from ormah.embeddings.reranker import model_is_cached, preload_model

            model_name = self.settings.whisper_reranker_model
            cache_dir = get_fastembed_cache_dir()
            logger.info(
                "Whisper reranker check: model=%s cache_dir=%s",
                model_name,
                cache_dir,
            )
            if not model_is_cached(model_name):
                logger.info(
                    "Whisper reranker model %s is not cached in %s; downloading...",
                    model_name,
                    cache_dir,
                )

            logger.info("Loading whisper reranker...")
            preload_model(model_name)
            self._whisper_reranker_available = True
            logger.info("Whisper reranker ready.")
        except Exception as e:
            logger.warning(
                "Whisper reranker unavailable; whisper will run without reranking: %s",
                e,
            )
            self._whisper_reranker_available = False

    def _refresh_whisper_reranker_if_cached(self) -> bool:
        """Load the whisper reranker if setup cached it after server startup.

        The desktop app starts the server before the user clicks "Connect".
        That setup path can download the reranker after startup, so a one-time
        startup check is not enough. This method never downloads: it only
        notices a completely cached model and loads it into the process cache.
        Startup and setup are what repair an incomplete cache.
        """
        if not self.settings.whisper_reranker_enabled:
            return False
        if self._whisper_reranker_available:
            return True

        try:
            from ormah.embeddings.reranker import model_is_cached, preload_model

            model_name = self.settings.whisper_reranker_model
            if not model_is_cached(model_name):
                return False

            logger.info("Whisper reranker found on disk after startup; loading...")
            # The files can vanish after the check above, so the load stays off the network too.
            preload_model(model_name, local_files_only=True)
            self._whisper_reranker_available = True
            logger.info("Whisper reranker ready.")
            return True
        except Exception as e:
            logger.warning("Whisper reranker refresh failed: %s", e)
            return False

    def shutdown(self) -> None:
        self.db.close()

    # --- Core operations ---

    def resolve_node_reference(self, reference: str) -> NodeResolution:
        """Resolve a caller's node reference (Full id or Short id alias) to one Full id.

        Every entry point that writes or reinforces calls this before any side effect,
        and acts only on `full_id`. See `ormah.engine.node_reference` for the rules.
        """
        return resolve_node_reference(self.graph, self.file_store, reference)

    def _load_referenced_node(self, reference: str, action: str) -> MemoryNode | None:
        """Resolve *reference* and load that memory's file, for an entry point that writes.

        Returns None only for a confirmed absence. Raises `UnresolvedNodeReference`
        when Ormah cannot tell which memory the reference names, or cannot read the
        file of the one it names: a refusal is an exception, never a return value a
        caller could take for success.
        """
        resolution = self.resolve_node_reference(reference)
        if resolution.problem is not None:
            raise UnresolvedNodeReference(
                f"Cannot {action} {reference}: {resolution.problem} Nothing was changed."
            )
        if resolution.full_id is None:
            return None
        try:
            return self.file_store.resolve(resolution.full_id)
        except UnresolvedNodeReference as exc:
            raise UnresolvedNodeReference(
                f"Cannot {action} {reference}: {exc} Nothing was changed."
            ) from exc

    def _canonical_connections(
        self, connections: list[Connection]
    ) -> tuple[list[Connection], list[str]]:
        """Resolve each connection target to a Full id; drop and describe the rest.

        A link is an annotation on a memory, not the memory itself, so an alias that
        does not name exactly one memory is skipped rather than failing the write it
        rides on. The caller reports each skip back to the agent.
        """
        kept: list[Connection] = []
        skipped: list[str] = []
        seen: set[tuple[str, EdgeType]] = set()
        for connection in connections:
            resolution = self.resolve_node_reference(connection.target)
            if resolution.full_id is None:
                skipped.append(
                    resolution.problem
                    or f"No memory has the id {connection.target}."
                )
                continue
            # A Short id and the Full id of one memory are the same link.
            if (resolution.full_id, connection.edge) in seen:
                continue
            seen.add((resolution.full_id, connection.edge))
            kept.append(connection.model_copy(update={"target": resolution.full_id}))
        return kept, skipped

    @staticmethod
    def _skipped_links_note(skipped: list[str]) -> str:
        if not skipped:
            return ""
        lines = [f"\nSkipped {len(skipped)} link(s) that did not name exactly one memory:"]
        lines.extend(f"  - {reason}" for reason in skipped)
        return "\n".join(lines)

    @contextmanager
    def memory_operation(self):
        """Exclude a live graph mutation while a full restore is swapping files."""

        with self._memory_operation_lock:
            yield

    @property
    def restore_epoch(self) -> int:
        """Monotonic counter; every completed full restore bumps it."""
        return self._restore_epoch

    @contextmanager
    def memory_operation_at(self, epoch: int):
        """One exclusive apply step, valid only if no restore landed since *epoch*.

        The epoch check happens *inside* ``L_mem`` on purpose: a loose ``if``
        before the mutation would let a restore land between the check and the
        write, and a write landing between the file swap and
        ``rebuild_index()`` is silently overwritten, not corrupted (spec §2).
        """

        with self._memory_operation_lock:
            if self._restore_epoch != epoch:
                raise RestoredUnderfoot(
                    f"restore epoch moved {epoch} -> {self._restore_epoch}"
                )
            yield

    @_serialized_memory_operation
    def remember(self, req: CreateNodeRequest, agent_id: str | None = None) -> tuple[str, str]:
        """Store a new memory. Returns (node_id, formatted_text)."""
        title = req.title
        if not title and req.content.strip():
            title = _generate_title(req.content)

        # Links arrive as whatever the agent holds, often a Short id from a whisper.
        # Stored raw, a Short id never became an edge (the index matches Full ids)
        # and stayed in the markdown as a dangling alias.
        connections, skipped_links = self._canonical_connections(req.connections)

        node = MemoryNode(
            type=req.type,
            tier=req.tier,
            source=req.source or f"agent:{agent_id or 'unknown'}",
            space=req.space,
            space_locked=req.space_locked,
            tags=req.tags,
            connections=connections,
            title=title,
            content=req.content,
            confidence=req.confidence,
            stability=self.settings.fsrs_initial_stability,
        )

        # Mark and promote identity nodes
        if req.about_self:
            if "about_self" not in node.tags:
                node.tags.append("about_self")
            if node.type == NodeType.person:
                node.tier = Tier.core
            # Identity is always global (a default_space may have leaked into req.space).
            apply_identity_space_invariants(node)

        # Enforce core cap
        if node.tier == Tier.core:
            protected = {self.user_node_id} if self.user_node_id else set()
            core_nodes = [
                self.file_store.load(r["id"])
                for r in self.graph.get_nodes_by_tier("core")
            ]
            core_nodes = [n for n in core_nodes if n is not None]
            core_nodes.append(node)
            demoted = self.tier_manager.enforce_core_cap(core_nodes, protected_ids=protected)
            for d in demoted:
                self.file_store.save(d)

        path = self.file_store.save(node)
        self.builder.index_single(path)

        # Index embedding and auto-link to similar nodes
        self._index_embedding(node)
        auto_links = self._auto_link_node(node)

        # Link to self node if about_self
        if req.about_self and self.user_node_id:
            self._link_to_self(node)

        formatted = f"Remembered [{node.type.value}]: {node.title or node.content[:80]}\nID: {node.id}"
        if auto_links:
            formatted += f"\nAuto-linked to {len(auto_links)} related memories:"
            for link_id, link_title, sim in auto_links:
                formatted += f"\n  → {link_title} ({sim:.0%} similar)"
        formatted += self._skipped_links_note(skipped_links)
        return node.id, formatted

    def _encode_feedback_prompt_vec(self, prompt_text: str) -> bytes:
        """Best-effort prompt vector for feedback affinity matching."""
        try:
            search = self._get_hybrid_search()
            if search is None:
                return b""
            prompt_vec = search.encoder.encode(prompt_text)
            return prompt_vec.astype("float32").tobytes()
        except Exception as e:
            logger.warning("Failed to encode feedback prompt %r: %s", prompt_text[:80], e)
            return b""

    def _log_feedback_candidates(
        self,
        prompt_text: str,
        node_scores: list[tuple[str, float]],
        *,
        session_id: str | None = None,
        space: str | None = None,
        surface: str,
    ) -> dict[str, int]:
        """Log surfaced memories so submit_feedback can learn from them later."""
        if not node_scores:
            return {}

        unique_scores: dict[str, float] = {}
        for candidate_node_id, score in node_scores:
            if candidate_node_id and candidate_node_id not in unique_scores:
                unique_scores[candidate_node_id] = float(score)
        if not unique_scores:
            return {}

        prompt_hash = hashlib.sha256(prompt_text.encode()).hexdigest()
        prompt_vec_blob = self._encode_feedback_prompt_vec(prompt_text)
        now_iso = datetime.now(timezone.utc).isoformat()
        inserted: dict[str, int] = {}
        try:
            with self.db.transaction() as conn:
                retrieval_event_id = self.db.insert_retrieval_event(
                    conn,
                    surface=surface,
                    session_id=session_id or "",
                    space=space,
                    prompt_hash=prompt_hash,
                    prompt_text=prompt_text,
                    prompt_vec=prompt_vec_blob,
                    logged_at=now_iso,
                )
                for candidate_node_id, score in unique_scores.items():
                    cursor = conn.execute(
                        """
                        INSERT INTO whisper_log
                            (
                                session_id, space, prompt_hash, prompt_text, prompt_vec,
                                node_id, score, was_injected, logged_at, retrieval_event_id
                            )
                        VALUES (?, ?, ?, NULL, X'', ?, ?, ?, ?, ?)
                        """,
                        (
                            session_id or "",
                            space,
                            prompt_hash,
                            candidate_node_id,
                            score,
                            1,
                            now_iso,
                            retrieval_event_id,
                        ),
                    )
                    inserted[candidate_node_id] = int(cursor.lastrowid)
        except Exception as e:
            logger.warning("feedback candidate logging failed: %s", e)
            return {}
        return inserted

    def _attach_feedback_log_ids(
        self, results: list[dict[str, Any]], whisper_log_ids: dict[str, int],
    ) -> list[dict[str, Any]]:
        if not whisper_log_ids:
            return results
        annotated = []
        for result in results:
            node_id = result.get("node", {}).get("id")
            if node_id in whisper_log_ids:
                result = {**result, "_whisper_log_id": whisper_log_ids[node_id]}
            annotated.append(result)
        return annotated

    @inference_request("recall")
    def recall_node(self, node_id: str, session_id: str | None = None) -> str | None:
        """Get a specific node with its neighbors, formatted as text.

        Raises `UnresolvedNodeReference` when `node_id` does not name exactly one
        memory (see `resolve_node_reference`); for an ambiguous Short id its message
        lists the Full ids. Nothing is logged or reinforced in that case.
        """
        resolution = self.resolve_node_reference(node_id)
        if resolution.problem is not None:
            raise UnresolvedNodeReference(resolution.problem)
        if resolution.full_id is None:
            return None
        node = self.graph.get_node(resolution.full_id)
        if node is None:
            return None

        resolved_node_id = node["id"]

        edges = self.graph.get_edges_for(resolved_node_id)
        neighbors = self.graph.get_neighbors(resolved_node_id, depth=1)
        whisper_log_ids = self._log_feedback_candidates(
            f"recall_node:{resolved_node_id}",
            [(resolved_node_id, 1.0)] + [
                (neighbor["id"], 0.5) for neighbor in neighbors if neighbor.get("id")
            ],
            session_id=session_id,
            space=node.get("space"),
            surface="recall_node",
        )

        # Record confirmed use: this is a deliberate single-node fetch.
        #
        # Issue #220: claim this node's own event first. _log_feedback_candidates
        # above created a whisper_log row for it and the formatter hands that id to
        # the agent, whose instructions say to submit_feedback(+1) with it when the
        # memory is drawn on. Without the claim, that feedback finds the event
        # unclaimed and reinforces a second time — one fetch counting twice, on the
        # most deliberate surface there is. Claiming here makes the later feedback a
        # no-op and leaves this reinforcement untouched.
        #
        # The claim result gates the mutator, and is not merely taken. The row above
        # is committed by _log_feedback_candidates before this transaction opens, so
        # in that window a concurrent submit_feedback using the no-whisper_log_id
        # fallback resolves the same newest row and can claim it first. Reinforcing
        # regardless would make one fetch count twice — the exact invariant the claim
        # exists to hold. A lost claim means the winner already reinforced.
        #
        # No claim, no reinforcement: reinforcement fires on the claim, never on the
        # request. When _log_feedback_candidates fails it returns {}, leaving no event
        # to latch on, and an unlatched reinforcement here would be the request-driven
        # path this issue removes.
        #
        # The mutator stays outside the transaction: it does file I/O, and with
        # @_serialized_memory_operation calling it inside would take db_lock before
        # memory_lock, inverting the order every serialized writer uses.
        target_log_id = whisper_log_ids.get(resolved_node_id)
        claimed = False
        if target_log_id is not None:
            with self.db.transaction() as conn:
                claimed = self._claim_confirmed_use(
                    conn,
                    target_log_id,
                    resolved_node_id,
                    signal=1,
                    source="explicit",
                    strength=signal_strength.EXPLICIT,
                )
        if claimed:
            # Isolated, and never propagated — the same contract submit_feedback and the
            # session watcher already implement. The claim is committed and the fetch has
            # already succeeded, so raising here would cost the agent its answer over a
            # lifecycle write. At-most-once means the claim stays taken and this
            # reinforcement is simply a logged miss; a retry would only log a second event.
            try:
                self._record_confirmed_use(
                    resolved_node_id, whisper_log_id=target_log_id
                )
            except Exception:
                logger.exception(
                    "confirmed-use reinforcement failed for node %s", resolved_node_id
                )
        node_for_format = dict(node)
        if resolved_node_id in whisper_log_ids:
            node_for_format["_whisper_log_id"] = whisper_log_ids[resolved_node_id]
        neighbors_for_format = []
        for neighbor in neighbors:
            formatted_neighbor = dict(neighbor)
            neighbor_id = formatted_neighbor.get("id")
            if neighbor_id in whisper_log_ids:
                formatted_neighbor["_whisper_log_id"] = whisper_log_ids[neighbor_id]
            neighbors_for_format.append(formatted_neighbor)
        return format_node_with_neighbors(node_for_format, edges, neighbors_for_format)

    # Additional command-like words for detecting "pure temporal" queries.
    _STOP_WORDS = STOP_WORDS | frozenset({
        "after", "again", "above", "below", "between", "during", "further",
        "get", "give", "here", "me", "once", "only", "out", "over", "own", "same",
        "show", "tell", "then", "through", "under", "until", "up", "us",
        "while", "work", "worked", "working",
    })

    @inference_request("recall")
    def recall_search_structured(
        self, query: str, limit: int = 10, default_space: str | None = None,
        *, min_relevance: float | None = None,
        auto_temporal: bool = True, spread_activation: bool = True,
        query_vec: Any | None = None, **filters,
    ) -> list[dict]:
        """Deliberate structured recall, including direct engine and UI callers."""
        return self._search_structured(
            query, limit, default_space, min_relevance=min_relevance,
            auto_temporal=auto_temporal, spread_activation=spread_activation,
            query_vec=query_vec, **filters,
        )

    def _search_structured(
        self, query: str, limit: int = 10, default_space: str | None = None,
        *, min_relevance: float | None = None,
        auto_temporal: bool = True, spread_activation: bool = True,
        query_vec: Any | None = None, **filters,
    ) -> list[dict]:
        """Search memories and return structured results (list of dicts).

        Same logic as recall_search but returns raw dicts instead of formatted text.
        Shared retrieval for whisper and deliberate recall; inherits request origin.

        *min_relevance* overrides the deliberate-recall floor
        (settings.recall_min_relevance_score). Whisper passes 0.0: it needs
        the raw candidate pool because it applies its own floors and an
        absolute-signal gate downstream.
        """
        # Auto-extract temporal filters from query when none provided. Typed
        # applicability searches disable this: a standing rule remains relevant
        # even when the action mentions yesterday or last week.
        if (
            auto_temporal
            and not filters.get("created_after")
            and not filters.get("created_before")
        ):
            from ormah.engine.prompt_classifier import parser_for

            parser = parser_for(self.settings.temporal_locale_codes)
            if parser.has_temporal_phrases(query):
                time_params = parser.extract_time_params(query)
                filters.update(time_params)
                stripped_query = parser.strip_temporal_phrases(query)
                if stripped_query != query:
                    # A supplied vector belongs to the caller's original
                    # query. Once temporal preprocessing changes that query,
                    # HybridSearch must encode the effective text itself.
                    query_vec = None
                query = stripped_query

        explicit_spaces = filters.get("spaces")

        search = self._get_hybrid_search()
        if search is not None:
            # Fetch a wider pool so the space penalty decides what SURVIVES,
            # not just the order of whatever fit in `limit` — a current-space
            # match at raw rank 11 can now outlive a penalized cross-space hit.
            results = search.search(
                query,
                limit=limit * 3,
                query_vec=query_vec,
                **filters,
            )
            if default_space and not explicit_spaces:
                results = self._apply_space_scores(results, default_space)

            # Relevance floor: return fewer results rather than padding to
            # `limit` with cross-space noise. Recency-vouched supplements
            # (source="temporal") are exempt — their base score is not
            # semantic by design. Graph-activated neighbours
            # (source="activated"/"conflict") also bypass this floor: they are
            # added by _spread_activation *after* the cut below, so a
            # graph-vouched node may sit below the relevance floor by design.
            floor = (
                min_relevance if min_relevance is not None
                else self.settings.recall_min_relevance_score
            )
            results = [
                r for r in results
                if r.get("score", 0) >= floor or r.get("source") == "temporal"
            ]
            results = results[:limit]

            # Detect pure temporal queries (no topical signal after stripping)
            query_words = {w.lower() for w in re.findall(r'\w+', query)} - self._STOP_WORDS
            is_pure_temporal = len(query_words) == 0

            # Temporal supplement: for pure temporal queries, discard semantic
            # results entirely and use SQL recency.  For topical temporal queries,
            # supplement if under limit (existing behavior).
            created_after = filters.get("created_after")
            created_before = filters.get("created_before")
            if created_after:
                if is_pure_temporal or len(results) < limit:
                    results = self._supplement_temporal(
                        results if not is_pure_temporal else [],
                        limit, created_after, created_before, filters,
                        default_space=default_space,
                    )

            if spread_activation:
                results = self._spread_activation(results, limit)
            return results

        # Fallback to FTS only
        # Wider pool so space scores decide survival (no relevance floor
        # here: raw FTS scores are negated BM25, not on a [0,1] scale).
        fts_results = self.graph.fts_search(query, limit=limit * 3)
        created_after = filters.get("created_after")
        created_before = filters.get("created_before")
        enriched = []
        for r in fts_results:
            node = self.graph.get_node(r["id"])
            if node:
                if created_after and (node.get("created") or "") < created_after:
                    continue
                if created_before and (node.get("created") or "") > created_before:
                    continue
                enriched.append({"node": node, "score": r["score"], "source": "fts"})

        if default_space and not explicit_spaces:
            enriched = self._apply_space_scores(enriched, default_space)

        enriched = enriched[:limit]

        # Temporal fallback for FTS-only path
        if created_after and len(enriched) < limit:
            enriched = self._supplement_temporal(
                enriched, limit, created_after, created_before, filters,
                default_space=default_space,
            )

        if spread_activation:
            enriched = self._spread_activation(enriched, limit)

        return enriched

    def has_searchable_preferences(self) -> bool:
        """Return whether the applicability channel has any eligible nodes."""
        row = self.db.conn.execute(
            """
            SELECT 1
            FROM nodes
            WHERE type = 'preference'
              AND tier IN ('core', 'working')
              AND (
                  valid_until IS NULL
                  OR valid_until > strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')
              )
            LIMIT 1
            """
        ).fetchone()
        return row is not None

    @inference_request("recall")
    def recall_search(
        self,
        query: str,
        limit: int = 10,
        default_space: str | None = None,
        session_id: str | None = None,
        **filters,
    ) -> str:
        """Search memories and return formatted results.

        If default_space is set and no explicit spaces filter is provided,
        results are score-adjusted: current-project results keep their score,
        global results are scaled by space_boost_global, and other-project
        results by space_boost_other.
        """
        query_for_log = query
        # Auto-extract temporal filters from query when none provided
        if not filters.get("created_after") and not filters.get("created_before"):
            from ormah.engine.prompt_classifier import parser_for

            parser = parser_for(self.settings.temporal_locale_codes)
            if parser.has_temporal_phrases(query):
                time_params = parser.extract_time_params(query)
                filters.update(time_params)
                query = parser.strip_temporal_phrases(query)

        explicit_spaces = filters.get("spaces")

        search = self._get_hybrid_search()
        if search is not None:
            # Wider pool + space scores + relevance floor, then cut — see
            # recall_search_structured for rationale.
            results = search.search(query, limit=limit * 3, **filters)
            if default_space and not explicit_spaces:
                results = self._apply_space_scores(results, default_space)

            floor = self.settings.recall_min_relevance_score
            results = [
                r for r in results
                if r.get("score", 0) >= floor or r.get("source") == "temporal"
            ]
            results = results[:limit]

            # Detect pure temporal queries
            query_words = {w.lower() for w in re.findall(r'\w+', query)} - self._STOP_WORDS
            is_pure_temporal = len(query_words) == 0

            created_after = filters.get("created_after")
            created_before = filters.get("created_before")
            if created_after:
                if is_pure_temporal or len(results) < limit:
                    results = self._supplement_temporal(
                        results if not is_pure_temporal else [],
                        limit, created_after, created_before, filters,
                        default_space=default_space,
                    )

            results = self._spread_activation(results, limit)
            whisper_log_ids = self._log_feedback_candidates(
                query_for_log,
                [
                    (r["node"]["id"], r.get("score", 0.0))
                    for r in results
                    if r.get("node", {}).get("id")
                ],
                session_id=session_id,
                space=default_space,
                surface="recall_search",
            )
            results = self._attach_feedback_log_ids(results, whisper_log_ids)
            return format_search_results(results)

        # Fallback to FTS only
        # Wider pool so space scores decide survival (no relevance floor
        # here: raw FTS scores are negated BM25, not on a [0,1] scale).
        fts_results = self.graph.fts_search(query, limit=limit * 3)
        created_after = filters.get("created_after")
        created_before = filters.get("created_before")
        enriched = []
        for r in fts_results:
            node = self.graph.get_node(r["id"])
            if node:
                if created_after and (node.get("created") or "") < created_after:
                    continue
                if created_before and (node.get("created") or "") > created_before:
                    continue
                enriched.append({"node": node, "score": r["score"], "source": "fts"})

        if default_space and not explicit_spaces:
            enriched = self._apply_space_scores(enriched, default_space)

        enriched = enriched[:limit]

        # Temporal fallback for FTS-only path
        if created_after and len(enriched) < limit:
            enriched = self._supplement_temporal(
                enriched, limit, created_after, created_before, filters,
                default_space=default_space,
            )

        enriched = self._spread_activation(enriched, limit)
        whisper_log_ids = self._log_feedback_candidates(
            query_for_log,
            [
                (r["node"]["id"], r.get("score", 0.0))
                for r in enriched
                if r.get("node", {}).get("id")
            ],
            session_id=session_id,
            space=default_space,
            surface="recall_search",
        )

        enriched = self._attach_feedback_log_ids(enriched, whisper_log_ids)
        return format_search_results(enriched)

    @_serialized_memory_operation
    def update_node(self, node_id: str, req: UpdateNodeRequest) -> str | None:
        """Update a memory node. Returns formatted confirmation or None.

        None means confirmed absence. Raises `UnresolvedNodeReference`, having changed
        nothing, when `node_id` does not name exactly one memory.
        """
        node = self._load_referenced_node(node_id, "update")
        if node is None:
            return None
        node_id = node.id

        skipped_links: list[str] = []
        add_connections = req.add_connections
        if add_connections:
            add_connections, skipped_links = self._canonical_connections(add_connections)
            existing = {(c.target, c.edge) for c in node.connections}
            if any(c.target == node_id for c in add_connections):
                skipped_links.append(f"{node_id} is this memory itself.")
            add_connections = [
                c for c in add_connections
                if c.target != node_id and (c.target, c.edge) not in existing
            ]

        # Snapshot old state and track changed fields for audit
        old_snapshot = node.model_dump(mode="json")
        changed_fields = []
        for field in ("content", "type", "tier", "space", "tags", "title", "confidence", "valid_until"):
            if getattr(req, field, None) is not None:
                changed_fields.append(field)

        if req.content is not None:
            node.content = req.content
        if req.type is not None:
            node.type = req.type
        if req.tier is not None:
            old_tier = node.tier
            node.tier = req.tier
            if req.tier == Tier.archival and old_tier != Tier.archival:
                node.archived_at = datetime.now(timezone.utc)  # entered the graveyard
            elif req.tier != Tier.archival and old_tier == Tier.archival:
                node.archived_at = None  # left archival → reset the graveyard clock
        if req.space is not None:
            # Plain assignment bypasses the MemoryNode field validator, so normalize here.
            node.space = normalize_space(req.space)
        if req.space_locked is not None:
            node.space_locked = req.space_locked
        if req.tags is not None:
            node.tags = req.tags
        if req.title is not None:
            node.title = req.title
        if req.confidence is not None:
            node.confidence = req.confidence
        if req.valid_until is not None:
            node.valid_until = req.valid_until
        if add_connections:
            node.connections.extend(add_connections)
            changed_fields.append("connections")
        skipped_note = self._skipped_links_note(skipped_links)

        # Re-assert the identity invariant: an about_self node must stay global + locked
        # regardless of any space/space_locked the request tried to set. Runs before the
        # no-op guard so a reverted space edit is correctly seen as "nothing changed".
        apply_identity_space_invariants(node)

        # No-op guard: a request that changed nothing must not advance
        # `updated`, or it could beat a real remote edit under LWW sync.
        if node.model_dump(mode="json") == old_snapshot:
            return (
                f"Updated [{node.type.value}]: {node.title or node.content[:80]}\n"
                f"ID: {node.id}{skipped_note}"
            )

        node.touch_updated()
        path = self.file_store.save(node)
        self.builder.index_single(path)
        self._index_embedding(node)

        # Drop the auto-linker's Pair memo if content/title changed: that is what the linker
        # embeds, so its recorded verdicts no longer describe this node.
        if req.content is not None or req.title is not None:
            with self.db.transaction() as conn:
                conn.execute(
                    "DELETE FROM auto_link_checked WHERE node_a = ? OR node_b = ?",
                    (node_id, node_id),
                )

        # Audit log
        self._write_audit_log(
            operation="update",
            node_id=node_id,
            node_snapshot=json.dumps(old_snapshot),
            detail=json.dumps({"changed_fields": changed_fields}),
        )

        return (
            f"Updated [{node.type.value}]: {node.title or node.content[:80]}\n"
            f"ID: {node.id}{skipped_note}"
        )

    @_serialized_memory_operation
    def delete_node(self, node_id: str) -> str | None:
        """Delete a memory node from disk and index. Returns confirmation or None.

        None means confirmed absence. Raises `UnresolvedNodeReference`, having deleted
        nothing, when `node_id` does not name exactly one memory or its file will not
        parse.
        """
        resolution = self.resolve_node_reference(node_id)
        if resolution.problem is not None:
            raise UnresolvedNodeReference(
                f"Cannot delete {node_id}: {resolution.problem} Nothing was deleted."
            )
        if resolution.full_id is None:
            return None
        reference, node_id = node_id, resolution.full_id

        # Load full node from disk for audit snapshot. Only a confirmed absence may
        # fall back to the index: an unparseable file is not one, and the index
        # lookup would remove a row the store could not vouch for.
        try:
            full_node = self.file_store.resolve(node_id)
        except UnresolvedNodeReference as exc:
            raise UnresolvedNodeReference(
                f"Cannot delete {reference}: {exc} Nothing was deleted."
            ) from exc
        if full_node is None:
            # Fall back to graph index to check existence. Exact Full id only: the
            # store has just confirmed that no file holds it.
            node = self.graph.get_node(node_id)
            if node is None or node["id"] != node_id:
                return None
            title = node.get("title") or node.get("content", "")[:60]
            snapshot = json.dumps(node)
            node_type = node.get("type", "unknown")
            node_id = node["id"]
        else:
            title = full_node.title or full_node.content[:60]
            snapshot = json.dumps(full_node.model_dump(mode="json"))
            node_type = full_node.type.value
            node_id = full_node.id  # the caller may have passed a Short id

        # After resolution, so a Short id cannot slip past it.
        if node_id == self.user_node_id:
            return "Cannot delete the user self node."

        # Audit log before deletion
        self._write_audit_log(
            operation="delete",
            node_id=node_id,
            node_snapshot=snapshot,
        )

        # Remove from index and clean up auto-linker checked pairs
        with self.db.transaction() as conn:
            self.builder._remove_node(node_id)
            conn.execute(
                "DELETE FROM auto_link_checked WHERE node_a = ? OR node_b = ?",
                (node_id, node_id),
            )

        # Soft-delete from disk (move to deleted/ directory)
        self.file_store.soft_delete(node_id)

        return f"Deleted [{node_type}]: {title}\nID: {node_id}"

    @_serialized_memory_operation
    def delete_node_guarded(self, node_id: str, guard) -> str | None:
        """Soft-delete a node only if ``guard(conn)`` still holds inside the write txn.

        ``Database.transaction`` is BEGIN IMMEDIATE and holds the cross-thread write lock for
        its whole duration, so the guard's recheck and the index removal are atomic against any
        concurrent feedback/connect/promotion — closing the forgetting TOCTOU race (#28) without
        serializing the recall hot path.
        """
        if node_id == self.user_node_id:
            return None
        full_node = self.file_store.load(node_id)
        if full_node is None:
            return None
        title = full_node.title or full_node.content[:60]
        snapshot = json.dumps(full_node.model_dump(mode="json"))
        node_type = full_node.type.value

        with self.db.transaction() as conn:
            if not guard(conn):
                return None  # state changed since selection — abort atomically
            # Move the file FIRST (atomic), then remove from the index — both inside the txn
            # (council R3 H7). If we crash after the move but before COMMIT, the index still
            # references a now-missing file: load() returns None and the next full_rebuild drops
            # the dangling row. The reverse order would resurrect the node on rebuild.
            if not self.file_store.soft_delete(node_id):
                return None  # file already gone — index untouched, nothing to do
            self.builder._remove_node(node_id)
            conn.execute(
                "DELETE FROM auto_link_checked WHERE node_a = ? OR node_b = ?",
                (node_id, node_id),
            )
            conn.execute(
                "INSERT INTO audit_log (operation, node_id, node_snapshot, detail, performed_at) "
                "VALUES ('delete', ?, ?, ?, ?)",
                (node_id, snapshot, json.dumps({"reason": "bounded_forgetting"}),
                 datetime.now(timezone.utc).isoformat()),
            )

        return f"Deleted [{node_type}]: {title}\nID: {node_id}"

    @_serialized_memory_operation
    def connect(self, req: ConnectRequest) -> str:
        """Create an edge between two nodes.

        Both ends are resolved to Full ids before anything is written; the edge row and
        the source's markdown connection name those, never the caller's alias. An end
        that does not name exactly one memory raises `UnresolvedNodeReference`, having
        written nothing; an absent end returns "<Source|Target> node X not found.", and
        two references to the same memory are refused the same way.
        """
        resolved: list[str] = []
        for label, reference in (("Source", req.source_id), ("Target", req.target_id)):
            resolution = self.resolve_node_reference(reference)
            if resolution.problem is not None:
                raise UnresolvedNodeReference(
                    f"Cannot connect: {label.lower()} {resolution.problem} "
                    "Nothing was connected."
                )
            # The edge row needs both ends in the index (foreign keys), so a file that
            # is not indexed yet is as good as absent here.
            if resolution.full_id is None or self.graph.get_node(resolution.full_id) is None:
                return f"{label} node {reference} not found."
            resolved.append(resolution.full_id)
        source_id, target_id = resolved
        if source_id == target_id:
            # Two references to one memory, typically its Short id and its Full id.
            return f"Cannot connect {source_id} to itself. Nothing was connected."

        # The source's file is read before the edge row is written. Read afterwards, a
        # file that will not parse left the row in the index with no markdown behind it.
        try:
            source_node = self.file_store.resolve(source_id)
        except UnresolvedNodeReference as exc:
            raise UnresolvedNodeReference(
                f"Cannot connect: source {exc} Nothing was connected."
            ) from exc

        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO edges (source_id, target_id, edge_type, weight, created)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    source_id,
                    target_id,
                    req.edge.value,
                    req.weight,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

        # Also update the source node's markdown file. The edge row is keyed by both
        # ends and the type, so repeating a connection replaces it; the markdown keeps
        # one entry to match.
        if source_node:
            source_node.connections = [
                c for c in source_node.connections
                if (c.target, c.edge) != (target_id, req.edge)
            ]
            source_node.connections.append(
                Connection(target=target_id, edge=req.edge, weight=req.weight)
            )
            source_node.touch_updated()
            self.file_store.save(source_node)

        return f"Connected {source_id} →[{req.edge.value}]→ {target_id}"

    def note_synthetic_whisper_skip(
        self,
        prompt: str,
        space: str | None = None,
        session_id: str | None = None,
        matched_pattern: str | None = None,
    ) -> None:
        """Record a whisper call skipped because the prompt was machine-generated.

        Called from the ``/agent/whisper`` boundary instead of ``get_whisper_context``:
        the skip has to happen before this engine runs at all (its first statement
        consumes the one-time onboarding nudge), so the decision row is written here
        to keep ``whisper_decisions`` one-row-per-call (#134).
        """
        self.context_builder._log_decision(
            session_id=session_id, space=space, prompt=prompt,
            intent=None, outcome="silent_synthetic",
            matched_pattern=matched_pattern,
        )

    @inference_request("general")
    def get_whisper_context(
        self,
        prompt: str,
        space: str | None = None,
        recent_prompts: list[str] | None = None,
        session_id: str | None = None,
        _return_debug: bool = False,
    ) -> str | tuple[str, list[str]]:
        """Get compact whisper context for involuntary recall injection."""
        onboarding = self._maybe_get_onboarding_nudge(space=space)

        # Reranker unavailable (model still downloading on a fresh install,
        # or load failed): degrade to embedding-only whisper with a raised
        # (cosine-scale) gate instead of going dark. The raised gate keeps
        # degraded mode more conservative, never noisier.
        if self.settings.whisper_reranker_enabled and not self._whisper_reranker_available:
            self._refresh_whisper_reranker_if_cached()
        reranker_active = (
            self.settings.whisper_reranker_enabled and self._whisper_reranker_available
        )
        if self.settings.whisper_reranker_enabled and not reranker_active:
            logger.warning(
                "Whisper reranker unavailable (model not yet loaded?); degrading to "
                "embedding-only whisper with raised gate. prompt=%r session_id=%r",
                prompt[:80],
                session_id,
            )

        result = self.context_builder.build_whisper_context(
            prompt=prompt,
            space=space,
            user_node_id=self.user_node_id,
            max_nodes=self.settings.whisper_max_nodes,
            min_score=self.settings.whisper_min_relevance_score,
            candidate_pool_multiplier=self.settings.whisper_candidate_pool_multiplier,
            injected_content_max_chars=self.settings.whisper_injected_content_max_chars,
            reranker_enabled=reranker_active,
            reranker_model=self.settings.whisper_reranker_model,
            reranker_min_score=self.settings.whisper_reranker_min_score,
            reranker_blend_alpha=self.settings.whisper_reranker_blend_alpha,
            reranker_max_doc_chars=self.settings.whisper_reranker_max_doc_chars,
            recent_prompts=recent_prompts,
            # Without the reranker the gate cuts raw_cosine, a weaker
            # absolute signal — use the higher cosine-scale gate.
            injection_gate=(
                self.settings.whisper_injection_gate
                if reranker_active
                else self.settings.whisper_injection_gate_no_reranker
            ),
            no_overlap_ce_floor=self.settings.whisper_no_overlap_ce_floor,
            no_overlap_cosine_floor=self.settings.whisper_no_overlap_cosine_floor,
            preference_applicability_enabled=(
                self.settings.whisper_preference_applicability_enabled
            ),
            preference_applicability_gate=(
                self.settings.whisper_preference_applicability_gate
            ),
            preference_max_nodes=self.settings.whisper_preference_max_nodes,
            topic_shift_enabled=self.settings.whisper_topic_shift_enabled,
            topic_shift_threshold=self.settings.whisper_topic_shift_threshold,
            session_id=session_id,
            _return_debug=_return_debug,
        )
        if not onboarding:
            return result

        if _return_debug:
            text, injected_ids = result
            text = self._strip_maintenance_due_signal(text)
            text = f"{text.rstrip()}\n\n{onboarding}" if text else onboarding
            return text, injected_ids

        result = self._strip_maintenance_due_signal(result)
        return f"{result.rstrip()}\n\n{onboarding}" if result else onboarding

    def _maybe_get_maintenance_due_signal(self) -> str:
        return maintenance_due_signal(self, self.graph.conn)

    @staticmethod
    def _strip_maintenance_due_signal(text: str) -> str:
        lines = [line for line in text.splitlines() if not is_maintenance_due_signal(line)]
        return "\n".join(lines).rstrip()

    @_serialized_memory_operation
    def mark_outdated(self, node_id: str, reason: str | None = None) -> str | None:
        """Mark a memory as outdated: set valid_until to now, optionally append reason.

        None means confirmed absence. Raises `UnresolvedNodeReference`, having changed
        nothing, when `node_id` does not name exactly one memory.
        """
        node = self._load_referenced_node(node_id, "mark outdated")
        if node is None:
            return None
        node_id = node.id

        # Snapshot for audit
        old_valid_until = node.valid_until.isoformat() if node.valid_until else None

        node.valid_until = datetime.now(timezone.utc)
        if reason:
            node.content = node.content.rstrip() + f"\n\n[Outdated: {reason}]"
        node.touch_updated()

        path = self.file_store.save(node)
        self.builder.index_single(path)

        # Audit log
        self._write_audit_log(
            operation="mark_outdated",
            node_id=node_id,
            detail=json.dumps({
                "reason": reason,
                "old_valid_until": old_valid_until,
            }),
        )

        return (
            f"Marked outdated [{node.type.value}]: {node.title or node.content[:80]}\n"
            f"ID: {node.id} | valid_until: {node.valid_until.isoformat()}"
        )

    @_serialized_memory_operation
    def rebuild_index(self) -> int:
        """Full rebuild of the index from markdown files, including embeddings.

        full_rebuild wipes the lifecycle markers (#236), so the migration is
        re-evaluated here; the seed's per-node predicate decides which restored
        nodes are genuinely pre-FSRS, and _migrate_fsrs itself withholds the
        version marker if the rebuild left the graph incomplete. Serialized
        because the seed calls file_store inside db.transaction(); holding the
        memory lock first keeps the memory -> db order used by reinforcement.
        """
        count = self.builder.full_rebuild()
        self._reindex_all_embeddings()
        self._migrate_fsrs()
        return count

    @_serialized_memory_operation
    def reload_restored_graph(self) -> int:
        """Reload file, identity, and search state after a full memory restore."""

        # Bump first: this method is exclusive under L_mem, and the file swap has
        # already happened. Any job that computed against the pre-swap graph must
        # abort even if the rebuild below raises.
        self._restore_epoch += 1

        self.file_store = FileStore(self.settings.nodes_dir, self._memory_operation_lock)
        self.builder = IndexBuilder(self.db, self.file_store)
        with self._hybrid_search_lock:
            self._hybrid_search = None
        count = self.rebuild_index()

        row = self.db.conn.execute(
            "SELECT value FROM meta WHERE key = 'user_node_id'"
        ).fetchone()
        user_node_id = row["value"] if row is not None else None
        if user_node_id is not None and self.file_store.load(user_node_id) is None:
            raise RuntimeError("The restored Self pointer does not exist in the restored graph.")
        self.user_node_id = user_node_id
        return count

    def _embed_node_rows(self, nodes, stop_event=None) -> tuple[list[str], list[str]]:
        """Embed the given node rows into the vector store.

        Encode and upsert are interleaved: every 100 encoded rows are flushed
        to the vector store immediately, with a WAL checkpoint after each
        flush (sqlite-vec vec0 can silently drop rows in large transactions).
        Returns (embedded_ids, failed_ids). Nodes whose embedding text is
        empty are skipped (in neither list). Logs a warning if the final
        vec_count is below the number upserted (possible silent vec0 drop).

        Durability contract: persistence is atomic per chunk of 100 — a hard
        kill mid-``upsert_batch`` rolls back at most the current chunk, and
        every earlier chunk stays on disk. DELTA mode is restart-resumable
        (the anti-join that selects rows to embed skips already-persisted
        ones). SCHEMA mode still re-encodes every row until the schema
        version advances at the end — the upserts are idempotent, so a
        restart wastes compute but loses no data (schema-progress tracking
        to skip already-migrated rows is a deferred follow-up).

        A DB error raised while flushing a chunk (e.g. from ``upsert_batch``)
        is NOT treated as a per-node encode failure: it propagates out of
        this function so the caller's job tracking records it as an
        aborted job, instead of being caught and misattributed to whichever
        node happened to be encoding next (which would wrongly enter
        ``failed_ids`` and, in schema mode, get its persisted vector deleted
        by the failed-node cleanup).

        If ``stop_event`` is provided and becomes set, the encode loop exits
        early (cooperative cancellation) but pending encoded rows are still
        flushed before returning. Only ids that were actually written to the
        DB are returned as ``embedded_ids``.
        """
        from ormah.embeddings.vector_store import VectorStore
        from ormah.embeddings.encoder import get_encoder

        total = len(nodes)
        if total == 0:
            return [], []

        encoder = get_encoder(self.settings)
        vec_store = VectorStore(self.db)
        max_chars = self.settings.embedding_max_content_chars
        log_every = max(1, total // 10)

        chunk_size = 100
        pending: list[tuple[str, Any]] = []
        upserted_ids: list[str] = []
        failed_ids: list[str] = []

        def _flush() -> None:
            # Persistence errors are NOT per-node failures: they propagate so the
            # job aborts loudly (tracked() records it) instead of polluting
            # failed_ids — a failed_ids entry here would be wrong AND, in schema
            # mode, would get its (possibly persisted) vector deleted by the
            # failed-node cleanup.
            if not pending:
                return
            vec_store.upsert_batch(pending)
            self.db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            upserted_ids.extend(item[0] for item in pending)
            pending.clear()

        for idx, n in enumerate(nodes):
            if stop_event is not None and stop_event.is_set():
                break  # cooperative cancel — the final _flush() below persists pending
            text = _embedding_text(n["title"], n["content"], max_chars)
            if text:
                try:
                    embedding = encoder.encode(text)
                except Exception as e:
                    logger.warning("Failed to embed node %s: %s", n["id"][:8], e)
                    failed_ids.append(n["id"])
                else:
                    pending.append((n["id"], embedding))
                    if len(pending) >= chunk_size:
                        _flush()  # outside the encode try — DB errors propagate
            done = idx + 1
            if done % log_every == 0 or done == total:
                logger.info("Embedding memories: %d/%d", done, total)
        _flush()  # final partial chunk — runs on natural end AND cooperative cancel

        embedded_ids = upserted_ids
        vec_count = self.db.conn.execute("SELECT count(*) FROM node_vectors").fetchone()[0]
        logger.info(
            "Embedded %d/%d nodes (vec_count=%d, failed=%d)",
            len(embedded_ids), total, vec_count, len(failed_ids),
        )
        if vec_count < len(embedded_ids):
            logger.warning(
                "Vec table has fewer entries (%d) than embedded (%d) — "
                "possible sqlite-vec persistence issue",
                vec_count, len(embedded_ids),
            )
        return embedded_ids, failed_ids

    def _reindex_all_embeddings(self) -> None:
        """Re-embed all nodes in the index."""
        try:
            nodes = self.db.conn.execute("SELECT id, title, content FROM nodes").fetchall()
            self._embed_node_rows(nodes)
        except Exception as e:
            logger.warning("Failed to reindex embeddings: %s", e)

    def _usage_stats(
        self,
        now: datetime,
        days: int | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Return tray-facing usage counters and their window metadata."""
        conn = self.db.conn
        if days is None:
            window_days = now.weekday() + 1  # days elapsed in this calendar week
            cutoff = (now - timedelta(days=now.weekday())).replace(
                hour=0, minute=0, second=0, microsecond=0
            ).isoformat()
            window_kind = "calendar_week"
        else:
            window_days = days
            cutoff = (now - timedelta(days=days)).isoformat()
            window_kind = "rolling"

        used_key = "session_id || '|' || prompt_hash || '|' || logged_at"
        whispers_total = conn.execute(
            f"SELECT COUNT(DISTINCT {used_key}) FROM whisper_log WHERE was_injected = 1"
        ).fetchone()[0]
        whispers_window = conn.execute(
            f"SELECT COUNT(DISTINCT {used_key}) FROM whisper_log "
            "WHERE was_injected = 1 AND logged_at >= ?",
            (cutoff,),
        ).fetchone()[0]

        # Exclude system-seeded bootstrap nodes (e.g. the "Self" node) so a
        # fresh install honestly reads zero memories in the tray.
        not_system = "source NOT LIKE 'system:%'"
        memories_total = conn.execute(
            f"SELECT COUNT(*) FROM nodes WHERE {not_system}"
        ).fetchone()[0]
        memories_window = conn.execute(
            f"SELECT COUNT(*) FROM nodes WHERE {not_system} AND created >= ?", (cutoff,)
        ).fetchone()[0]

        usage = {
            "whispers_used_this_week": whispers_window,
            "whispers_used_total": whispers_total,
            "memories_this_week": memories_window,
            "memories_total": memories_total,
        }
        window = {
            "kind": window_kind,
            "days": window_days,
            "cutoff": cutoff,
        }
        return usage, window

    def _whisper_decision_stats(self, cutoff: str, window_days: int) -> dict[str, Any]:
        """Return whisper outcome aggregates from whisper_decisions.

        ``whisper_decisions`` records exactly one row per whisper call,
        including silent outcomes, so silence_rate and injection_rate partition
        all prompts in the selected stats window.
        """
        rows = self.db.conn.execute(
            "SELECT outcome, COUNT(*) AS n FROM whisper_decisions "
            "WHERE logged_at >= ? GROUP BY outcome",
            (cutoff,),
        ).fetchall()
        breakdown = {row["outcome"]: row["n"] for row in rows}
        total = sum(breakdown.values())
        injected = breakdown.get("injected", 0)

        return {
            "window_days": window_days,
            "prompts_total": total,
            "injection_rate": injected / total if total else None,
            "silence_rate": (total - injected) / total if total else None,
            "outcome_breakdown": breakdown,
        }

    # SQL proxy for "_embedding_text(title, content) is non-empty": a node is
    # embeddable when it has non-whitespace content OR title.
    _EMBEDDABLE_SQL = (
        "COALESCE(NULLIF(TRIM(content), ''), NULLIF(TRIM(title), '')) IS NOT NULL"
    )

    def _missing_embeddable_count(self) -> int:
        """Embeddable nodes with no row in the vector store (the honest gap)."""
        return self.db.conn.execute(
            f"SELECT count(*) FROM nodes n "
            f"LEFT JOIN node_vectors_rowids v ON n.id = v.id "
            f"WHERE v.id IS NULL AND {self._EMBEDDABLE_SQL}"
        ).fetchone()[0]

    def backfill_embeddings(self, stop_event=None) -> dict:
        """Reconcile the vector store. Idempotent; safe to run repeatedly.

        Two modes:
        - **schema bump** (stored version < current): every existing vector was
          built under an old scheme, so re-embed all embeddable nodes in a single
          pass. For each node that fails to encode, delete its stale vector so it
          becomes genuinely missing (caught by future delta runs). Advance the
          version only when the pass completes without interruption.
        - **delta** (stored version == current): embed only embeddable nodes
          missing from the vector store (anti-join), O(gap).

        If ``stop_event`` is provided and becomes set, both the encode loop and
        the upsert loop exit early. The schema version is NOT advanced on an
        interrupted schema pass — the pass must be re-run as schema next time.

        A permanently-failing node simply stays in ``missing`` and is retried each
        tick -- never dropped, never masked. Returns a summary dict where
        ``missing`` is the honest embedding gap after the run.
        """
        count = self.db.conn.execute("SELECT count(*) FROM nodes").fetchone()[0]
        ver_row = self.db.conn.execute(
            "SELECT value FROM meta WHERE key = 'embedding_schema_version'"
        ).fetchone()
        stored_version = int(ver_row["value"]) if ver_row else 0

        if stored_version < _EMBEDDING_SCHEMA_VERSION:
            mode = "schema"
            rows = self.db.conn.execute(
                f"SELECT id, title, content FROM nodes WHERE {self._EMBEDDABLE_SQL}"
            ).fetchall()
            logger.info(
                "Embedding backfill (schema v%d->v%d): re-embedding %d nodes",
                stored_version, _EMBEDDING_SCHEMA_VERSION, len(rows),
            )
        else:
            mode = "delta"
            rows = self.db.conn.execute(
                f"SELECT n.id, n.title, n.content FROM nodes n "
                f"LEFT JOIN node_vectors_rowids v ON n.id = v.id "
                f"WHERE v.id IS NULL AND {self._EMBEDDABLE_SQL}"
            ).fetchall()
            if rows:
                logger.info("Embedding backfill (delta): embedding %d missing nodes", len(rows))

        embedded_ids, failed_ids = self._embed_node_rows(rows, stop_event=stop_event)

        interrupted = stop_event is not None and stop_event.is_set()

        # Schema mode: drop the stale vector of any node that failed to re-embed
        # under the new scheme, so it is genuinely missing (and retried by delta)
        # rather than silently kept with an outdated embedding.
        # Guard with `not interrupted`: an interrupted pass must not write anything —
        # consistent with the version-advance guard immediately below (Fix B).
        if mode == "schema" and failed_ids and not interrupted:
            with self.db.transaction() as conn:
                for nid in failed_ids:
                    conn.execute("DELETE FROM node_vectors WHERE id = ?", (nid,))

        # Only advance the version on a COMPLETE schema pass. An interrupted pass
        # must be re-run as schema next time — advancing here would make a partial
        # reprocess look complete and hide un-reprocessed nodes from delta runs.
        if mode == "schema" and not interrupted:
            with self.db.transaction() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES "
                    "('embedding_schema_version', ?)",
                    (str(_EMBEDDING_SCHEMA_VERSION),),
                )

        missing = self._missing_embeddable_count()
        vec_count = self.db.conn.execute("SELECT count(*) FROM node_vectors").fetchone()[0]
        return {
            "mode": mode,
            "embedded": len(embedded_ids),
            "failed": len(failed_ids),
            "missing": missing,
            "vec_count": vec_count,
            "node_count": count,
        }

    def stats(self, days: int | None = None) -> dict[str, Any]:
        """Return the canonical stats payload for tray, CLI, UI, and diagnostics."""
        now = datetime.now(timezone.utc)
        tier_counts = self.graph.count_by_tier()
        total = sum(tier_counts.values())
        edge_count = self.db.conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
        vec_count = self.db.conn.execute("SELECT count(*) FROM node_vectors").fetchone()[0]
        ver_row = self.db.conn.execute(
            "SELECT value FROM meta WHERE key = 'embedding_schema_version'"
        ).fetchone()
        store = {
            "total_nodes": total,
            "by_tier": tier_counts,
            "total_edges": edge_count,
            "vec_count": vec_count,
            # Embeddable nodes still missing a vector -- the honest embedding gap.
            # Stays > 0 for any node that cannot be embedded (visible, never masked).
            "embedding_gap": self._missing_embeddable_count(),
            "embedding_schema_version": int(ver_row["value"]) if ver_row else 0,
            "whisper_health": compute_whisper_health(
                self.db.conn, datetime.now(timezone.utc)
            ),
        }
        usage, window = self._usage_stats(now, days=days)
        whisper_health = compute_whisper_health(self.db.conn, now)
        whisper_decisions = self._whisper_decision_stats(
            cutoff=window["cutoff"],
            window_days=window["days"],
        )

        return {
            "generated_at": now.isoformat(),
            "window": window,
            "usage": usage,
            "store": store,
            "vec_count": vec_count,
            # Embeddable nodes still missing a vector -- the honest embedding gap.
            # Stays > 0 for any node that cannot be embedded (visible, never masked).
            "embedding_gap": self._missing_embeddable_count(),
            "embedding_schema_version": int(ver_row["value"]) if ver_row else 0,
            "whisper": {
                "feedback_health": whisper_health,
                "decisions": whisper_decisions,
            },
        }

    # --- Merge operations ---

    @_serialized_memory_operation
    def execute_merge(
        self,
        node_id_a: str,
        node_id_b: str,
        proposal_id: str | None = None,
        merged_content: str | None = None,
        merged_title: str | None = None,
        keep_first: bool = False,
    ) -> str:
        """Merge two nodes, keeping the better one. Returns confirmation text.

        ``keep_first`` keeps *node_id_a* instead of the better one: the caller already
        chose. The self node is kept in every case. The kept node gets the higher tier of
        the two, so a memory in use does not leave the whisper through the merge. It also gets
        the later ``valid_until`` of the two, where none means no expiry.

        When *merged_content* or *merged_title* are provided (typically from an
        LLM-based merge), the kept node's content/title are overwritten so that
        details from both nodes are preserved.

        Both references are resolved to Full ids first. One that does not name exactly
        one memory raises `UnresolvedNodeReference`; two that name the same memory raise
        `ValueError`. Either way nothing is merged. An absent memory still returns
        "Node X not found.".

        An error before the merge is recorded puts the kept node back and propagates.
        """
        loaded: list[MemoryNode] = []
        for reference in (node_id_a, node_id_b):
            node = self._load_referenced_node(reference, "merge")
            if node is None:
                return f"Node {reference} not found."
            loaded.append(node)
        node_a, node_b = loaded
        if node_a.id == node_b.id:
            # A Short id and the Full id of one memory now resolve to the same node.
            # Merging it into itself would soft-delete the only copy.
            raise ValueError(
                f"Cannot merge {node_id_a} with {node_id_b}: both name the memory "
                f"{node_a.id}. Nothing was merged."
            )

        kept, removed = (node_a, node_b) if keep_first else self._pick_keeper(node_a, node_b)
        if removed.id == self.user_node_id:
            # user_node_id and every about_self edge hang on the self node: never remove it.
            kept, removed = removed, kept

        # undo_merge restores the keeper from this, so it precedes every change below.
        kept_snapshot = kept.model_dump(mode="json")

        if self.tier_manager.promote(kept, removed.tier):
            kept.archived_at = None
            # Decay reads this clock: on its own stale one, the next run would archive the
            # kept node again. The later value of each, so no clock moves backwards.
            kept.last_accessed = max(kept.last_accessed, removed.last_accessed)
            kept.last_review = max(
                filter(None, (kept.last_review, removed.last_review)), default=None
            )
            # Decay reads a stability of 0 as the initial one.
            kept.stability = max(
                kept.stability, removed.stability or self.settings.fsrs_initial_stability
            )

        # An expired keeper would hide the valid memory it absorbs. Loaded dates carry a timezone.
        validities = (kept.valid_until, removed.valid_until)
        kept.valid_until = None if None in validities else max(validities)

        # Apply LLM-generated merged content if provided
        if merged_content is not None:
            kept.content = merged_content
        if merged_title is not None:
            kept.title = merged_title

        # If the keeper was itself marked superseded by the node it is now absorbing,
        # the marker has nothing left to point at: redirecting it would write
        # kept.superseded_by == kept.id, a marker that always resolves live and buries
        # the node forever. Absorbing the replacement means nothing supersedes it (#223).
        # Cleared before save/index_single so markdown and the row agree from the start.
        if kept.superseded_by == removed.id:
            kept.superseded_by = None

        # Snapshot removed node before deletion
        snapshot = removed.model_dump(mode="json")

        # Capture all edges referencing the removed node BEFORE any deletions
        edge_rows = self.db.conn.execute(
            "SELECT source_id, target_id, edge_type, weight, created FROM edges "
            "WHERE source_id = ? OR target_id = ?",
            (removed.id, removed.id),
        ).fetchall()
        original_edges = [dict(r) for r in edge_rows]

        # Second discovery route for the supersession redirect below, because the
        # first one reads the index while the promotion gate reads the file, and the
        # two can diverge: _mark_superseded saves the markdown first and writes the row
        # second, so a crash in between leaves a marker only in the file. The
        # consolidator writes the derived_from edge BEFORE calling _mark_superseded, so
        # inside that window the edge is already there and names the source.
        #
        # derived_from on its own proves nothing — it is a general relationship, which
        # is exactly why #223 narrowed the promotion gate off it. The marker in the file
        # stays the criterion; the edge only says which files are worth opening, which
        # keeps this bounded to the consolidation cluster instead of scanning the store.
        # Read before the transaction: file I/O must not run holding the write lock.
        marked_in_markdown: set[str] = set()
        for edge in original_edges:
            if edge["edge_type"] != EdgeType.derived_from.value:
                continue
            if edge["source_id"] != removed.id:
                continue
            # Full-id check: FileStore resolves ids through an eight-character filename
            # prefix and can hand back an unrelated colliding node (#280).
            candidate = self.file_store.load(edge["target_id"])
            if candidate is None or candidate.id != edge["target_id"]:
                continue
            if candidate.superseded_by == removed.id:
                marked_in_markdown.add(candidate.id)

        # about_self is not unioned like the other tags: its tag and its edge follow one
        # rule. The self node itself is never labelled.
        carry_label = explicit_label = drop_kept_label = False
        if kept.id != self.user_node_id:
            carry_label, explicit_label = self.carried_self_label(
                [kept.id, removed.id], kept.type
            )
            # Not carried means that a label already on the kept node is not valid either.
            drop_kept_label = not carry_label
        if drop_kept_label:
            if "about_self" in kept.tags and kept.space is None:
                kept.space_locked = False  # the label is what locked it global (#22)
            kept.tags = [t for t in kept.tags if t != "about_self"]

        # Merge tags from removed into kept
        incoming_tags = set(removed.tags) - {"about_self"}
        if carry_label:
            incoming_tags.add("about_self")
        kept.tags.extend(sorted(incoming_tags - set(kept.tags)))
        if explicit_label:
            # Tagged auto-ingested, the kept node would lose this label in a later merge.
            kept.tags = [t for t in kept.tags if t != "auto-ingested"]

        # The kept node's own connections to the removed one would dangle.
        kept.connections = [c for c in kept.connections if c.target != removed.id]
        # The removed node's connections go in the file: a reindex deletes any other (#85).
        # What the kept node declares wins, and so does an edge in the other direction.
        taken = {(c.target, c.edge.value) for c in kept.connections} | {
            (r["source_id"], r["edge_type"])
            for r in self.db.conn.execute(
                "SELECT source_id, edge_type FROM edges WHERE target_id IN (?, ?)",
                (kept.id, removed.id),
            )
        }
        kept.connections.extend(
            c for c in _outgoing_connections(removed, original_edges)
            if c.target not in (kept.id, removed.id) and (c.target, c.edge.value) not in taken
        )

        # Save kept node, re-index, re-embed
        # NOTE: index_single calls _remove_node internally which wipes edges,
        # so we must remap the incoming edges AFTER this step.
        kept.touch_updated()
        # undo_merge compares this with a parsed file, and the round trip can normalize a
        # field. Never read the file for it: an edit made since the save would pass as ours.
        kept_merged = parse_node(serialize_node(kept)).model_dump(mode="json")
        with self._keeper_restored_on_error(kept_snapshot, kept_merged):
            path = self.file_store.save(kept)
            self.builder.index_single(path)
            self._index_embedding(kept)

        # The restore is the outer one: it runs after the rollback.
        with (
            self._keeper_restored_on_error(kept_snapshot, kept_merged),
            self.db.transaction() as conn,
        ):
            # Delete removed node from index
            self.builder._remove_node(removed.id)
            if drop_kept_label:
                conn.execute(
                    "DELETE FROM edges WHERE source_id = ? AND target_id = ? AND edge_type = ?",
                    (self.user_node_id, kept.id, EdgeType.defines.value),
                )

            # Remap the incoming edges: point removed→kept (skip self-loops and duplicates).
            # index_single already wrote the outgoing ones, from the kept node's file.
            # Done AFTER index_single since that rebuilds the kept node's OWN edges. Since #123
            # it no longer touches the edges pointing AT the kept node, so those need no rescue.
            affected_node_ids: set[str] = set()
            remapped_edges: list[dict] = []
            for edge in original_edges:
                if edge["source_id"] == removed.id:
                    continue
                new_source, new_target = edge["source_id"], kept.id

                # Skip self-loops
                if new_source == new_target:
                    continue

                # Track which nodes need their markdown files updated. This MUST run even when
                # the row below is skipped by the "edge already exists" check: the neighbour's
                # OWN markdown still declares a connection to the removed node's id, and unless
                # it is queued here that dangling target survives a rebuild from disk or an undo
                # (#123). Before #123's builder fix, index_single(kept) wiped every edge pointing
                # at kept, so the existence check below never matched and this add always ran;
                # now those edges survive the reindex, the check fires, and without moving this
                # above it the neighbour would never get rewritten. Runs AFTER the self-loop skip
                # on purpose: a self-loop only arises when source_id is the KEPT node's own edge
                # to removed, and that connection was pruned before the kept node was saved.
                affected_node_ids.add(edge["source_id"])

                # Skip the removed node's about_self edge when its label is not carried.
                # The self node's markdown keeps the entry: the index ignores a missing
                # target, and undo_merge brings that target back.
                if (
                    not carry_label
                    and edge["source_id"] == self.user_node_id
                    and edge["edge_type"] == EdgeType.defines.value
                ):
                    continue

                # Skip if edge already exists in either direction
                existing = conn.execute(
                    "SELECT 1 FROM edges WHERE "
                    "((source_id = ? AND target_id = ?) OR (source_id = ? AND target_id = ?)) "
                    "AND edge_type = ?",
                    (new_source, new_target, new_target, new_source, edge["edge_type"]),
                ).fetchone()
                if existing:
                    continue

                conn.execute(
                    "INSERT INTO edges (source_id, target_id, edge_type, weight, created) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (new_source, new_target, edge["edge_type"], edge["weight"], edge["created"]),
                )
                # Record only the rows this loop actually inserted, so undo_merge deletes
                # exactly those and never a pre-existing edge it never created (#123).
                remapped_edges.append(
                    {
                        "source_id": new_source,
                        "target_id": new_target,
                        "edge_type": edge["edge_type"],
                    }
                )

            # Consolidation sources marked superseded_by the removed node must follow
            # it into the keeper. The marker is what blocks their automatic promotion,
            # and after this merge the keeper is what represents them; left pointing at
            # the soft-deleted node it reads as dangling, and the next confirmed use
            # promotes a source back into the whisper-eligible tier (#223, PR #257).
            #
            # Union of both routes: the index, and the files named by the derived_from
            # edges read above. A source found only by the second route has a row whose
            # marker never landed, so the per-id UPDATE heals that row as it redirects.
            # The keeper is excluded — its own marker was already cleared above.
            redirected_sources = sorted(
                {
                    r["id"]
                    for r in conn.execute(
                        "SELECT id FROM nodes WHERE superseded_by = ?", (removed.id,)
                    ).fetchall()
                }
                | marked_in_markdown
                - {kept.id}
            )
            for source_id in redirected_sources:
                conn.execute(
                    "UPDATE nodes SET superseded_by = ? WHERE id = ?",
                    (kept.id, source_id),
                )

            # Clean up auto-linker checked pairs:
            # - removed node: delete all (node is gone)
            # - kept node: invalidate if content changed (merged_content applied)
            conn.execute(
                "DELETE FROM auto_link_checked WHERE node_a = ? OR node_b = ?",
                (removed.id, removed.id),
            )
            if merged_content is not None or merged_title is not None:
                conn.execute(
                    "DELETE FROM auto_link_checked WHERE node_a = ? OR node_b = ?",
                    (kept.id, kept.id),
                )

            # Insert into merge_history
            merge_id = str(uuid.uuid4())
            conn.execute(
                "INSERT INTO merge_history "
                "(id, proposal_id, kept_node_id, removed_node_id, removed_node_snapshot, "
                "kept_node_snapshot, kept_node_merged, "
                "original_edges, remapped_edges, merged_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    merge_id,
                    proposal_id,
                    kept.id,
                    removed.id,
                    json.dumps(snapshot),
                    json.dumps(kept_snapshot),
                    json.dumps(kept_merged),
                    json.dumps(original_edges),
                    json.dumps(remapped_edges),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

        # Update markdown files: rewrite connections from removed→kept
        neighbour_connections: list[dict] = []
        for node_id in affected_node_ids:
            neighbor = self.file_store.load(node_id)
            if neighbor is None:
                continue
            # Edge types the neighbour already declares toward kept, snapshotted before any
            # mutation below. A retarget made later in this same loop must never be mistaken
            # for a pre-existing declaration by a subsequent connection to removed (#123).
            existing_kept_edges = {c.edge for c in neighbor.connections if c.target == kept.id}
            # When the neighbour declares the same edge_type toward removed more than once,
            # only the LAST declaration is retargeted. _index_file_edges writes edges with
            # INSERT OR REPLACE on (source_id, target_id, edge_type), so the last markdown
            # declaration is what becomes effective at reindex time — the retarget must keep
            # that same winner, not the first one (#123).
            last_removed_connection_by_edge: dict = {}
            for c in neighbor.connections:
                if c.target == removed.id:
                    last_removed_connection_by_edge[c.edge] = c
            new_connections: list = []
            updated = False
            for c in neighbor.connections:
                if (
                    not carry_label
                    and node_id == self.user_node_id
                    and c.edge == EdgeType.defines
                ):
                    new_connections.append(c)  # the about_self edge the remap above skipped
                    continue
                if c.target == removed.id:
                    if c.edge in existing_kept_edges:
                        # Neighbour already declares this edge type toward kept: retargeting
                        # would create a second (source, kept, edge_type) connection, which
                        # collides at reindex time and silently clobbers the pre-existing
                        # edge's weight (INSERT OR REPLACE, last one wins) (#123). Drop this
                        # connection instead. Covers every connection to removed sharing that
                        # edge_type, since the pre-existing declaration always wins.
                        neighbour_connections.append({
                            "source_id": node_id, "connection": c.model_dump(mode="json"),
                            "retargeted": False,
                        })
                        updated = True
                        continue
                    if last_removed_connection_by_edge[c.edge] is not c:
                        # An earlier duplicate declaration of this edge_type toward removed:
                        # the later one (retargeted below) is the effective one after
                        # reindexing, so drop this one silently (#123).
                        updated = True
                        continue
                    neighbour_connections.append({
                        "source_id": node_id, "connection": c.model_dump(mode="json"),
                        "retargeted": True,
                    })
                    c.target = kept.id
                    existing_kept_edges.add(c.edge)
                    updated = True
                new_connections.append(c)
            if updated:
                neighbor.connections = new_connections
                neighbor.touch_updated()
                self.file_store.save(neighbor)

        # After the files, so it never claims a rewrite that a crash prevented. The merge is
        # already committed and undo works without the record, so a failure must not stop it.
        try:
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE merge_history SET neighbour_connections = ? WHERE id = ?",
                    (json.dumps(neighbour_connections), merge_id),
                )
        except sqlite3.Error:
            # With the traceback: on a locked database the rollback error hides the cause.
            logger.warning(
                "Failed to record the neighbour connections of merge %s", merge_id, exc_info=True
            )

        # The markdown side of the kept node's dropped label, or a rebuild restores the edge.
        self_node = (
            self.file_store.load(self.user_node_id)
            if drop_kept_label and self.user_node_id else None
        )
        if self_node:
            remaining = [
                c for c in self_node.connections
                if (c.target, c.edge) != (kept.id, EdgeType.defines)
            ]
            if len(remaining) != len(self_node.connections):
                self_node.connections = remaining
                self_node.touch_updated()
                self.file_store.save(self_node)

        # The edge remap covers a removed node that had the edge. This covers a label
        # that had only the tag. connect() keeps one markdown entry per edge.
        if carry_label and self.user_node_id and not self.db.conn.execute(
            "SELECT 1 FROM edges WHERE source_id = ? AND target_id = ? AND edge_type = 'defines'",
            (self.user_node_id, kept.id),
        ).fetchone():
            self.connect(ConnectRequest(
                source_id=self.user_node_id,
                target_id=kept.id,
                edge=EdgeType.defines,
                weight=1.0,
            ))

        # Markdown side of the supersession redirect: the promotion gate reads the
        # file, so the row alone is not enough. `updated` advances — unlike
        # _mark_superseded, nothing else in this path stamps it, and the marker feeds
        # LWW sync: a stale remote copy would otherwise win and restore the dead pointer.
        for node_id in redirected_sources:
            source = self.file_store.load(node_id)
            # Full-id check: FileStore resolves ids through an eight-character filename
            # prefix and can hand back an unrelated colliding node (#280).
            if source is None or source.id != node_id:
                continue
            source.superseded_by = kept.id
            source.touch_updated()
            self.file_store.save(source)

        # Delete the old replacement last. The promotion gate reads superseded_by
        # from source markdown, not from the index: deleting the removed node before
        # the redirects above creates a crash window where the row points at the
        # keeper but the file still points at the now-missing node, so confirmed use
        # promotes the source even though the keeper represents it. While the
        # removed node remains live, either the old or new marker safely blocks
        # promotion.
        self.file_store.soft_delete(removed.id)

        kept_title = kept.title or kept.content[:60]
        removed_title = removed.title or removed.content[:60]
        return (
            f"Merged: kept \"{kept_title}\" ({kept.id}), "
            f"removed \"{removed_title}\" ({removed.id}). "
            f"Merge ID: {merge_id}"
        )

    @contextmanager
    def _keeper_restored_on_error(self, before: dict, merged: dict):
        """Put the kept node back as *before* when a merge or a repair fails with no record.

        Only a file that still equals *merged* is replaced: any other content is the
        original, never overwritten, or an edit made since the save.
        """
        try:
            yield
        except BaseException:
            try:
                current = self.file_store.resolve(before["id"])
                if current is not None and current.model_dump(mode="json") == merged:
                    node = MemoryNode.model_validate(before)
                    node.touch_updated()  # must outrank a copy of the merged file in a sync
                    self.builder.index_single(self.file_store.save(node))
                    self._index_embedding(node)
            except Exception:
                logger.exception("Could not restore the kept node %s", before["id"])
            raise

    @_serialized_memory_operation
    def undo_merge(self, merge_id: str) -> str:
        """Rollback a merge by ID (supports prefix match). Returns confirmation.

        A prefix must name exactly one merge: an ambiguous one undoes nothing and lists
        the full merge IDs to retry with.

        Both nodes return to their state before the merge. If the kept node was edited
        since, nothing is undone. A later change of its tier or space is not an edit: it
        stays. An attempt that failed midway can be repeated, unless the removed node that
        it restored was edited since or used by a later merge: undo that merge first. A row
        without a snapshot of the kept node restores the removed node only.
        """
        merge_id = merge_id.strip() if isinstance(merge_id, str) else ""
        row = self.db.conn.execute(
            "SELECT * FROM merge_history WHERE id = ?", (merge_id,)
        ).fetchone()
        if row is None and 0 < len(merge_id) < SHORT_ID_LENGTH:
            return (
                f"Merge reference {merge_id} is too short to name one merge: "
                "use the full merge ID. Nothing was undone."
            )
        if row is None and merge_id and not any(ch in merge_id for ch in PATTERN_CHARACTERS):
            rows = self.db.conn.execute(
                "SELECT * FROM merge_history WHERE id LIKE ? ORDER BY id LIMIT 6",
                (merge_id + "%",),
            ).fetchall()
            if len(rows) > 1:
                shown = ", ".join(r["id"] for r in rows[:5])
                more = ", ..." if len(rows) > 5 else ""
                return (
                    f"Merge reference {merge_id} is ambiguous: it matches {shown}{more}. "
                    "Retry with one of these full merge IDs. Nothing was undone."
                )
            row = rows[0] if rows else None
        if row is None:
            return f"Merge {merge_id} not found."
        if row["undone_at"] is not None:
            return f"Merge {row['id']} was already undone at {row['undone_at']}."

        try:
            # First: a later merge that used the restored node also looks like an edited keeper.
            problem = self._later_merge_problem(row, "removed")
            if problem is None:
                kept_node, problem = self._keeper_before_merge(row)
                keeper = kept_node or self.file_store.resolve(row["kept_node_id"])
            if problem is None:
                node, problem = self._removed_before_merge(row)
        except UnresolvedNodeReference as exc:
            problem = str(exc)  # an unreadable file can hold an edit
        if problem is not None:
            return f"Merge {row['id']} was not undone: {problem} Nothing was undone."

        # Restoration is a new mutation event: stamping `updated` lets the live
        # node outrank the tombstone left in deleted/ during sync merges.
        node.deleted_at = None
        node.touch_updated()
        path = self.file_store.save(node)
        self.builder.index_single(path)
        self._index_embedding(node)

        # After the removed node: the kept node's edge to it needs both rows.
        if kept_node is not None:
            kept_node.touch_updated()
            self.builder.index_single(self.file_store.save(kept_node))
            self._index_embedding(kept_node)

        # Delete remapped edges that were created during merge
        # (edges involving kept_id that originated from removed_id)
        original_edges = json.loads(row["original_edges"])

        # remapped_edges records exactly which rows execute_merge inserted, so undo deletes
        # only those and never a pre-existing edge the merge skipped (#123). Access it
        # defensively via row.keys(): a stale connection without the column, or a row written
        # before this column existed, must fall back to deriving the remapped key from
        # original_edges — today's behaviour.
        if "remapped_edges" in row.keys() and row["remapped_edges"] is not None:
            edges_to_delete = json.loads(row["remapped_edges"])
        else:
            edges_to_delete = []
            for edge in original_edges:
                remapped_source = row["kept_node_id"] if edge["source_id"] == row["removed_node_id"] else edge["source_id"]
                remapped_target = row["kept_node_id"] if edge["target_id"] == row["removed_node_id"] else edge["target_id"]
                if remapped_source == remapped_target:
                    continue
                edges_to_delete.append(
                    {
                        "source_id": remapped_source,
                        "target_id": remapped_target,
                        "edge_type": edge["edge_type"],
                    }
                )

        # What the keeper's file declares stays: the row must match the file.
        declared = {(c.target, c.edge.value) for c in keeper.connections} if keeper else set()
        with self.db.transaction() as conn:
            for edge in edges_to_delete:
                if (
                    edge["source_id"] == row["kept_node_id"]
                    and (edge["target_id"], edge["edge_type"]) in declared
                ):
                    continue
                conn.execute(
                    "DELETE FROM edges WHERE source_id = ? AND target_id = ? AND edge_type = ?",
                    (edge["source_id"], edge["target_id"], edge["edge_type"]),
                )

            # Restore original edges (check both endpoints still exist)
            for edge in original_edges:
                src_exists = conn.execute(
                    "SELECT 1 FROM nodes WHERE id = ?", (edge["source_id"],)
                ).fetchone()
                tgt_exists = conn.execute(
                    "SELECT 1 FROM nodes WHERE id = ?", (edge["target_id"],)
                ).fetchone()
                if src_exists and tgt_exists:
                    conn.execute(
                        "INSERT OR IGNORE INTO edges (source_id, target_id, edge_type, weight, created) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (edge["source_id"], edge["target_id"], edge["edge_type"],
                         edge["weight"], edge["created"]),
                    )

            # Mark undone
            conn.execute(
                "UPDATE merge_history SET undone_at = ? WHERE id = ?",
                (datetime.now(timezone.utc).isoformat(), row["id"]),
            )

        title = node.title or node.content[:60]
        return f"Undone merge {row['id']}: restored \"{title}\" ({node.id})"

    def _later_merge_problem(self, row, role: str) -> str | None:
        """Why undo must wait when a later merge used *row*'s *role* ("kept", "removed") node."""
        node_id = row[f"{role}_node_id"]
        later = self.db.conn.execute(
            "SELECT id FROM merge_history WHERE (kept_node_id = ? OR removed_node_id = ?) "
            "AND merged_at > ? AND undone_at IS NULL ORDER BY merged_at DESC LIMIT 1",
            (node_id, node_id, row["merged_at"]),
        ).fetchone()
        if later is None:
            return None
        return f"merge {later['id']} used the {role} node after it; undo that merge first."

    def _keeper_before_merge(self, row) -> tuple[MemoryNode | None, str | None]:
        """The kept node as *row*'s merge found it, or why undo must not restore it.

        ``(None, None)`` means there is no keeper to restore: the row predates the
        snapshot, or the keeper was deleted since, so there is no edit to overwrite.
        """
        if row["kept_node_snapshot"] is None:
            return None, None
        kept_id = row["kept_node_id"]
        # A later merge recorded the kept node as this one left it. Restoring it now would
        # make the undo of that later merge look like an overwrite of an edit.
        problem = self._later_merge_problem(row, "kept")
        if problem is not None:
            return None, problem
        current_node = self.file_store.resolve(kept_id)
        if current_node is None:
            return None, None

        before = json.loads(row["kept_node_snapshot"])
        merged = json.loads(row["kept_node_merged"])
        current = current_node.model_dump(mode="json")
        edited = _edited_fields(merged, current)
        # An undo that failed midway left the keeper restored and the removed node live.
        # Both are required: original values alone can be a person's edit.
        if edited and (
            _edited_fields(before, current)
            or self.file_store.resolve(row["removed_node_id"]) is None
        ):
            return None, f"the kept node {kept_id} changed after the merge ({', '.join(edited)})."
        if (
            before["space_locked"] and not merged["space_locked"]
            and current["space"] != merged["space"]
        ):
            return None, (
                f"the merge released the locked space of the kept node {kept_id}, "
                "and it got a new space since."
            )
        if edited:
            return current_node, None  # the failed attempt restored it: its live values stay

        live = {f: current[f] for f in _KEPT_ACROSS_UNDO}
        # What the merge raised goes back unless it changed since. The clock goes back only
        # with the tier: a tier that stays would decay on the clock from before the merge.
        for fields in (_TIER_FIELDS, _USAGE_CLOCK_FIELDS):
            if any(current[f] != merged[f] for f in fields):
                break
            live.update({f: before[f] for f in fields})

        return MemoryNode.model_validate({
            **before,
            **live,
            "connections": self._connections_before_merge(row, before, merged, current),
        }), None

    def _connections_before_merge(
        self, row, before: dict, merged: dict, current: dict
    ) -> list[dict]:
        """The connections that the keeper would have now without *row*'s merge.

        Links change without an edit (the auto-linker adds them), so what changed since the
        merge stays. An equal value does not tell a copy from the keeper's own connection:
        each one is followed through the later merges of its target, which retarget it, or
        join it with the one that the file already had. The undo of a later merge does not
        write the old target back (#79), so undone merges count for where it is in the file.
        """
        def link_of(c: dict) -> dict:
            return {"value": c, "targets": [c["target"]], "joined": None, "join_order": 0}

        links = [link_of(c) for c in merged["connections"]]
        own_links = [
            next((k for k in links if k["value"] == c), None) or link_of(c)
            for c in before["connections"]
        ]
        joins = 0
        # The node that each of the keeper's own targets is now.
        home = {c["target"]: c["target"] for c in before["connections"]}
        for merge in self.db.conn.execute(
            "SELECT kept_node_id, removed_node_id, original_edges, remapped_edges, "
            "neighbour_connections, undone_at FROM merge_history "
            "WHERE merged_at > ? ORDER BY merged_at", (row["merged_at"],),
        ).fetchall():
            old, new = merge["removed_node_id"], merge["kept_node_id"]
            if merge["undone_at"] is None:
                home = {t: new if now == old else now for t, now in home.items()}
            for c, retargeted in _merged_target_connections(merge, row["kept_node_id"]):
                link = next((
                    k for k in links if not k["joined"] and k["targets"][-1] == old
                    and all(k["value"][f] == v for f, v in c.items() if f != "target")
                ), None)
                if retargeted:
                    if link:
                        link["targets"].append(new)
                    continue
                holder = next((
                    k for k in links if not k["joined"]
                    and (k["targets"][-1], k["value"]["edge"]) == (new, c["edge"])
                ), None)
                if holder is None:
                    continue  # the keeper got that connection after the merge, so it stays
                if link is None:  # the keeper got this one after the merge
                    link = link_of(c)
                    links.append(link)
                    own_links.append(link)
                    home.setdefault(old, old if merge["undone_at"] else new)
                joins += 1
                link.update(joined=holder, join_order=joins)

        def in_file(link: dict) -> dict | None:
            """The entry of the keeper's file that stands for *link* now."""
            while link["joined"]:
                link = link["joined"]
            entries = ({**link["value"], "target": t} for t in reversed(link["targets"]))
            return next((c for c in entries if c in current["connections"]), None)

        explained = [in_file(link) for link in links if not link["joined"]]
        gained = [
            c for c in current["connections"]
            if c not in explained and c not in before["connections"]
        ]
        gained_keys = {(c["target"], c["edge"]) for c in gained}

        def precedence(link: dict) -> tuple[int, ...]:
            """Of two at one target, the one that was there first wins, as in a merge."""
            holder = link["joined"]
            return (*precedence(holder), link["join_order"]) if holder else ()

        own: list[dict] = []
        for link in sorted(own_links, key=precedence):
            c = {**link["value"], "target": home[link["value"]["target"]]}
            if (
                link in links  # else it named the removed node, and the merge took it off
                and not in_file(link)
                and c not in current["connections"]  # a failed attempt can have put it there
            ):
                continue  # removed since the merge
            taken = {(o["target"], o["edge"]) for o in own} if link["joined"] else set()
            if (c["target"], c["edge"]) not in gained_keys | taken:
                own.append(c)
        return own + gained

    def _removed_before_merge(self, row) -> tuple[MemoryNode | None, str | None]:
        """The removed node as *row*'s merge found it, or why undo must not restore it."""
        node = MemoryNode.model_validate_json(row["removed_node_snapshot"])
        live = self.file_store.resolve(node.id)
        if live is None:
            return node, None
        # A failed attempt already restored it, so only what changed since is at stake. The
        # snapshot takes the same round trip through the file, which can normalize a field.
        restored = parse_node(serialize_node(node)).model_dump(mode="json")
        edited = _edited_fields(restored, live.model_dump(mode="json"))
        if edited:
            return None, (
                f"an earlier attempt restored the removed node {node.id}, "
                f"and it changed since ({', '.join(edited)})."
            )
        return live, None

    def list_merges(self, limit: int = 20) -> list[dict]:
        """List recent merge history."""
        rows = self.db.conn.execute(
            "SELECT * FROM merge_history ORDER BY merged_at DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    @_serialized_memory_operation
    def repair_merged_connections(self, dry_run: bool = True) -> dict:
        """Give kept nodes the outgoing connections that merges before #85 lost.

        Follows chains of merges, skips undone merges and endpoints that no longer exist,
        and adds nothing that either node's file already declares, or that a merge or an
        earlier repair wrote to the keeper's file: if that is missing now, it was removed on
        purpose. An edge that only the index has is reported with ``in_index``: the next
        reindex would delete it. A dry run writes nothing. A file that will not parse raises
        `UnresolvedNodeReference` before anything is written.
        """
        conn = self.db.conn
        rows = conn.execute(
            "SELECT * FROM merge_history WHERE undone_at IS NULL ORDER BY merged_at"
        ).fetchall()
        merge_of = {r["removed_node_id"]: r for r in rows}
        loaded: dict[str, MemoryNode | None] = {}

        def survivor(node_id: str | None) -> MemoryNode | None:
            """The live node that *node_id* is now, through any later merge."""
            seen: set[str] = set()
            while node_id is not None and node_id not in seen:
                seen.add(node_id)
                if node_id not in loaded:
                    loaded[node_id] = self.file_store.resolve(node_id)
                if loaded[node_id] is not None:
                    return loaded[node_id]
                node_id = merge_of[node_id]["kept_node_id"] if node_id in merge_of else None
            return None

        def declares(node: MemoryNode, target: MemoryNode, edge: EdgeType) -> bool:
            return any((c.target, c.edge) == (target.id, edge) for c in node.connections)

        def written(position: int, c: Connection) -> bool:
            """Whether the merge at *position*, or a later one, left *c* in the keeper's file.

            A later merge that lost it again has it in its own removed node.
            """
            keeper_id, target_id = rows[position]["kept_node_id"], c.target
            for merge in rows[position:]:
                if merge["removed_node_id"] == keeper_id:
                    keeper_id = merge["kept_node_id"]
                elif merge["removed_node_id"] == target_id:
                    target_id = merge["kept_node_id"]
                if merge["kept_node_id"] == keeper_id and merge["kept_node_merged"]:
                    if any(
                        (d["target"], d["edge"]) == (target_id, c.edge.value)
                        for d in json.loads(merge["kept_node_merged"])["connections"]
                    ):
                        return True
            return False

        # When an earlier repair wrote each connection, by the nodes that its ends are now. Undo
        # of the merge that brought it to the keeper takes it off again, so that one is void.
        repaired_at: dict[tuple[str, str, str], str] = {}
        applied = {r["id"] for r in rows}
        for entry in conn.execute(
            "SELECT node_id, detail, performed_at FROM audit_log "
            "WHERE operation = 'repair_merged_connection' ORDER BY id"
        ).fetchall():
            detail = json.loads(entry["detail"])
            source, target = survivor(entry["node_id"]), survivor(detail["target_id"])
            if detail["merge_id"] in applied and source and target:
                for ends in ((source.id, target.id), (target.id, source.id)):
                    repaired_at[(*ends, detail["edge_type"])] = entry["performed_at"]

        added: list[dict] = []
        changed: dict[str, tuple[MemoryNode, dict]] = {}  # with the keeper as it was before
        given: list[tuple[str, str, Connection]] = []
        for position, row in enumerate(rows):
            keeper = survivor(row["removed_node_id"])
            if keeper is None or keeper.id == row["removed_node_id"]:
                continue  # gone, or restored with its own connections
            removed = MemoryNode.model_validate_json(row["removed_node_snapshot"])
            edges = json.loads(row["original_edges"])
            # Only a merge before #85 recorded its outgoing edges as remapped, and it left out
            # one that it skipped. The oldest rows recorded none: any original edge can be one.
            moved = {
                (e["target_id"], e["edge_type"])
                for e in json.loads(row["remapped_edges"] or row["original_edges"])
                if e["source_id"] in (row["kept_node_id"], removed.id)
            }
            for c in _outgoing_connections(removed, edges):
                if (c.target, c.edge.value) not in moved:
                    continue
                target = survivor(c.target)
                if target is None or target.id == keeper.id:
                    continue
                if declares(keeper, target, c.edge) or declares(target, keeper, c.edge):
                    continue
                indexed_sources = {
                    r["source_id"] for r in conn.execute(
                        "SELECT source_id FROM edges WHERE edge_type = ? AND "
                        "((source_id = ? AND target_id = ?) OR (source_id = ? AND target_id = ?))",
                        (c.edge.value, keeper.id, target.id, target.id, keeper.id),
                    )
                }
                if target.id in indexed_sources or written(position, c):
                    continue
                # Only for a merge before that repair: a later one can lose it again.
                if repaired_at.get((keeper.id, target.id, c.edge.value), "") > row["merged_at"]:
                    continue
                # Also makes a second merge that lost the same connection a duplicate.
                repaired = c.model_copy(update={"target": target.id})
                changed.setdefault(keeper.id, (keeper, keeper.model_dump(mode="json")))
                keeper.connections.append(repaired)
                into_keeper = merge_of[row["removed_node_id"]]
                while into_keeper["kept_node_id"] != keeper.id:
                    into_keeper = merge_of[into_keeper["kept_node_id"]]
                given.append((into_keeper["id"], keeper.id, repaired))
                added.append({
                    "merge_id": row["id"],
                    "merged_at": row["merged_at"],
                    "source_id": keeper.id,
                    "source_title": keeper.title or keeper.content[:60],
                    "edge_type": c.edge.value,
                    "target_id": target.id,
                    "target_title": target.title or target.content[:60],
                    "weight": c.weight,
                    "reason": c.reason,
                    "in_index": keeper.id in indexed_sources,
                })

        if not dry_run:
            for node, before in changed.values():
                node.touch_updated()
                repaired_node = parse_node(serialize_node(node)).model_dump(mode="json")
                # A retry skips a connection that the file declares, so none may stay there without
                # its record: the save comes after the rows, and an error after the save puts the
                # file back, once the rows are rolled back.
                # shortcut: a process killed between save and COMMIT leaves one keeper unrecorded,
                # write an intent record before the save if that ever happens.
                with (
                    self._keeper_restored_on_error(before, repaired_node),
                    self.db.transaction() as tx,
                ):
                    for merge_id, keeper_id, c in given:
                        if keeper_id != node.id:
                            continue
                        tx.execute(
                            "INSERT INTO audit_log (operation, node_id, detail, performed_at) "
                            "VALUES ('repair_merged_connection', ?, ?, ?)",
                            (keeper_id, json.dumps({
                                "merge_id": merge_id,
                                "target_id": c.target,
                                "edge_type": c.edge.value,
                            }), datetime.now(timezone.utc).isoformat()),
                        )
                        # The undo of the merge that brought it to the keeper takes it off again.
                        tx.execute(
                            "UPDATE merge_history SET kept_node_merged = "
                            "json_insert(kept_node_merged, '$.connections[#]', json(?)) "
                            "WHERE id = ? AND kept_node_merged IS NOT NULL",
                            (c.model_dump_json(), merge_id),
                        )
                    self.builder.index_single(self.file_store.save(node))
        return {"dry_run": dry_run, "edges": added}

    # --- Audit log ---

    def _write_audit_log(
        self,
        operation: str,
        node_id: str,
        node_snapshot: str | None = None,
        detail: str | None = None,
    ) -> None:
        """Insert an entry into the audit_log table."""
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO audit_log (operation, node_id, node_snapshot, detail, performed_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    operation,
                    node_id,
                    node_snapshot,
                    detail,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

    def list_audit_log(
        self,
        limit: int = 20,
        node_id: str | None = None,
        operation: str | None = None,
    ) -> list[dict]:
        """List recent audit log entries, optionally filtered by node_id or operation."""
        query = "SELECT * FROM audit_log WHERE 1=1"
        params: list = []
        if node_id is not None:
            query += " AND node_id = ?"
            params.append(node_id)
        if operation is not None:
            query += " AND operation = ?"
            params.append(operation)
        query += " ORDER BY performed_at DESC LIMIT ?"
        params.append(limit)
        rows = self.db.conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]

    def get_maintenance_batches(self, limit_per_batch: int | None = None) -> dict:
        """Return pending maintenance work for Claude-in-the-loop processing.

        Phase 1 of the ``run_maintenance`` two-call protocol.  Returns four
        batches of candidates (link, conflict, merge, consolidation clusters)
        plus a summary string.  Batch sizes are capped: up to *limit_per_batch*
        pairs for link/conflict/merge (default from settings), up to 4 clusters
        for consolidation (max nodes per cluster from
        ``settings.consolidation_max_cluster_nodes``).  The four batches
        together are then cut to ``settings.claude_maintenance_payload_max_chars``
        (see ``maintenance_budget``); a cut candidate stays pending for a
        later run, and the summary counts only the emitted candidates.

        The pairs name their memories by id; ``nodes`` holds each of those memories
        once, whole for a conflict or merge pair, with its ``valid_until``. Phase 2 checks
        a merge against it.
        """
        from ormah.background.auto_linker import _find_link_candidates
        from ormah.background.conflict_detector import _find_conflict_candidates
        from ormah.background.consolidator import _find_consolidation_clusters
        from ormah.background.duplicate_merger import _find_merge_candidates
        from ormah.engine.maintenance_budget import cut_node, evidence_node, fit_to_budget

        if limit_per_batch is None:
            limit_per_batch = getattr(self.settings, "claude_maintenance_batch_size", 25)

        # Finders fail INDEPENDENTLY (issue #90 council R4) — each has its own
        # query and data-dependent path, not a shared crash point, so a
        # persistent defect in one must not block the other three. A healthy
        # batch must still reach Phase 2; a failed batch must be explicit
        # (batch_errors) rather than indistinguishable from "nothing found".
        batch_errors: dict[str, str] = {}

        try:
            link_candidates = _find_link_candidates(self, limit_per_batch)
        except Exception as e:
            logger.warning("_find_link_candidates failed: %s", e)
            link_candidates = []
            batch_errors["link_candidates"] = f"{type(e).__name__}: {e}"
        try:
            conflict_candidates = _find_conflict_candidates(self, limit_per_batch)
        except Exception as e:
            logger.warning("_find_conflict_candidates failed: %s", e)
            conflict_candidates = []
            batch_errors["conflict_candidates"] = f"{type(e).__name__}: {e}"
        try:
            merge_candidates = _find_merge_candidates(self, limit_per_batch)
        except Exception as e:
            logger.warning("_find_merge_candidates failed: %s", e)
            merge_candidates = []
            batch_errors["merge_candidates"] = f"{type(e).__name__}: {e}"
        try:
            consolidation_clusters = _find_consolidation_clusters(self, limit=4)
        except Exception as e:
            logger.warning("_find_consolidation_clusters failed: %s", e)
            consolidation_clusters = []
            batch_errors["consolidation_clusters"] = f"{type(e).__name__}: {e}"

        # Phase 2 (apply_maintenance_results) is a separate MCP call that never
        # sees this return value — it learns about a failed batch only through
        # this meta marker, so it can skip stamping last_maintenance_run.
        with self.db.transaction() as conn:
            if batch_errors:
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES ('maintenance_phase1_errors', ?)",
                    (json.dumps(batch_errors),),
                )
            else:
                conn.execute("DELETE FROM meta WHERE key = 'maintenance_phase1_errors'")

        def _norm_pair(c: dict) -> dict:
            return {
                "node_a": evidence_node(c["node_a"]),
                "node_b": evidence_node(c["node_b"]),
                "similarity": c.get("similarity", 0.0),
            }

        cluster_budget = self.settings.claude_maintenance_cluster_max_chars
        min_size = self.settings.consolidation_min_cluster_size
        consolidation_clusters = [
            trimmed
            for cluster in consolidation_clusters
            if (trimmed := _select_cluster_within_budget(
                [cut_node(evidence_node(n), content_limit=None) for n in cluster],
                cluster_budget,
                min_size,
            ))
        ]

        # The budget cut is the single owner of what Phase 1 issues; the formatter never cuts.
        batches = fit_to_budget(
            {
                "link_candidates": [_norm_pair(c) for c in link_candidates],
                "conflict_candidates": [_norm_pair(c) for c in conflict_candidates],
                "merge_candidates": [_norm_pair(c) for c in merge_candidates],
                "consolidation_clusters": consolidation_clusters,
            },
            self.settings.claude_maintenance_payload_max_chars,
        )
        # Read here, not in each finder, so no pair can reach Phase 2 without it.
        for node_id, node in batches["nodes"].items():
            row = self.db.conn.execute(
                "SELECT valid_until FROM nodes WHERE id = ?", (node_id,)
            ).fetchone()
            node["valid_until"] = row["valid_until"] if row else None

        labels = (
            ("link_candidates", "link candidates"),
            ("conflict_candidates", "conflict candidates"),
            ("merge_candidates", "merge candidates"),
            ("consolidation_clusters", "cluster(s)"),
        )
        parts = [f"{len(batches[key])} {label}" for key, label in labels if batches[key]]
        summary = ", ".join(parts) if parts else "nothing to process"
        if batch_errors:
            summary += "; FAILED: " + ", ".join(sorted(batch_errors))

        return {"batch_errors": batch_errors, **batches, "summary": summary}

    @_serialized_memory_operation
    def apply_maintenance_results(self, results: dict, issued: dict | None = None) -> dict:
        """Apply Claude's maintenance decisions.

        Phase 2 of the ``run_maintenance`` two-call protocol.  Accepts
        ``results`` as returned by Claude (edges, merges, consolidations) and
        applies each decision, returning a summary of counts and errors.

        The ids come back from an agent, so each decision's ids are resolved to Full
        ids first. A decision naming any id that does not resolve to exactly one memory
        is not applied at all and is counted under ``unresolved``.

        *issued* is the Phase 1 assignment (the job's batches). When it is given, a
        decision must match what Phase 1 issued for its kind (see
        ``_outside_assignment``), and a merge also needs both sources shown in full and
        unchanged since (see ``_unseen_merge_source``). A merge whose ``merged_content``
        would erase a source is refused with or without it. ``refused_merges`` counts every
        merge refused by one of these checks; none leaves a verdict from this submission,
        its edges included, so the pair comes back. Every decision that was not
        applied is listed in ``errors`` as ``{kind, ids, reason}``; the rest of the submission still applies.
        """
        from ormah.background.auto_linker import _apply_edge
        from ormah.background.consolidator import _apply_consolidation

        summary: dict[str, Any] = {
            "edges": 0, "merges": 0, "refused_merges": 0, "consolidations": 0, "skipped": 0,
            "unresolved": 0, "errors": [],
        }

        started = datetime.now(timezone.utc).isoformat()
        refused_pairs: list[tuple[str, ...]] = []

        def refuse_merge(ids: list[str]) -> None:
            summary["refused_merges"] += 1
            refused_pairs.append(tuple(sorted(ids)))

        def record(kind: str, ids: list, reason: str) -> None:
            summary["errors"].append({"kind": kind, "ids": ids, "reason": reason})
            logger.warning(
                "apply_maintenance_results: %s %s not applied: %s", kind, ids, reason
            )

        def canonical(kind: str, submitted: list, references: list[str]) -> list[str] | None:
            full_ids: list[str] = []
            for reference in references:
                resolution = self.resolve_node_reference(reference)
                if resolution.full_id is None:
                    summary["unresolved"] += 1
                    record(kind, submitted, resolution.problem or f"node not found: {reference}")
                    return None
                full_ids.append(resolution.full_id)
            return full_ids

        def apply_edge(e: dict, ids: list[str]) -> str | None:
            if ids[0] == ids[1]:
                summary["skipped"] += 1
                return f"both ends name {ids[0]}"
            if e["edge_type"] not in _MAINTENANCE_EDGE_TYPES:
                # `_apply_edge` writes the index row before it builds the markdown
                # connection, so an unknown type would leave a row nothing backs.
                summary["skipped"] += 1
                return f"unknown edge type {e['edge_type']!r}"
            _apply_edge(
                self, ids[0], ids[1], e["edge_type"], e.get("reason", ""), similarity=0.0
            )
            summary["skipped" if e["edge_type"] == "none" else "edges"] += 1
            return None

        def apply_merge(m: dict, ids: list[str]) -> str | None:
            reason = self._unseen_merge_source(ids, issued) or self._merged_content_problem(
                m.get("merged_content"), ids
            )
            if reason is not None:
                refuse_merge(ids)
                return reason
            self.execute_merge(
                ids[0],
                ids[1],
                merged_content=m.get("merged_content"),
                merged_title=m.get("merged_title"),
                keep_first=True,
            )
            summary["merges"] += 1
            return None

        def apply_consolidation(c: dict, ids: list[str]) -> str | None:
            # A Short id and the Full id of one memory are one source, not two.
            ids = list(dict.fromkeys(ids))
            if len(ids) < 2:
                summary["skipped"] += 1
                return "it names fewer than two distinct memories"
            _apply_consolidation(self, ids, c["title"], c["content"], c.get("type", "fact"))
            summary["consolidations"] += 1
            return None

        kinds = (
            ("edge", "edges", lambda e: [e["node_a_id"], e["node_b_id"]], apply_edge),
            ("merge", "merges", lambda m: [m["keep_id"], m["discard_id"]], apply_merge),
            ("consolidation", "consolidations", lambda c: list(c["node_ids"]), apply_consolidation),
        )

        # Every alias in the batch is pinned to a Full id before any decision is
        # applied. Resolved one decision at a time, an alias that two memories shared
        # when the agent wrote it becomes unique once an earlier decision removes one
        # of them, and the batch would then act on the survivor.
        pinned: dict[str, list[tuple[dict, list, list[str]]]] = {}
        for kind, key, ids_of, _ in kinds:
            pinned[kind] = []
            for decision in results.get(key, []):
                submitted: list = []
                try:
                    submitted = ids_of(decision)
                    ids = canonical(kind, submitted, submitted)
                    if ids is None:
                        continue
                    reason = self._outside_assignment(kind, decision, ids, issued)
                    if reason is None:
                        pinned[kind].append((decision, submitted, ids))
                        continue
                    if kind == "merge":
                        refuse_merge(ids)
                except Exception as exc:
                    reason = f"{type(exc).__name__}: {exc}"
                record(kind, submitted, reason)

        # At apply time the pinned Full ids are resolved once more: a memory removed by
        # an earlier decision in this batch is now absent, and its decision is dropped.
        for kind, _, _, apply in kinds:
            for decision, submitted, pinned_ids in pinned[kind]:
                try:
                    ids = canonical(kind, submitted, pinned_ids)
                    reason = None if ids is None else apply(decision, ids)
                except Exception as exc:
                    reason = f"{type(exc).__name__}: {exc}"
                if reason is not None:
                    record(kind, submitted, reason)

        # An edge of this submission marks its pair as judged, and that mark also hides the
        # pair from the merge finder. A mark from an earlier run is older and stays.
        if refused_pairs:
            with self.db.transaction() as conn:
                conn.executemany(
                    "DELETE FROM auto_link_checked "
                    "WHERE node_a = ? AND node_b = ? AND checked_at >= ?",
                    [(*pair, started) for pair in refused_pairs],
                )

        # Skip the stamp if the Phase 1 that produced these results had a
        # failed batch — apply_maintenance_results is a separate MCP call
        # and only learns this via the meta marker get_maintenance_batches
        # left behind (issue #90 council R4).
        phase1_errors_row = self.db.conn.execute(
            "SELECT value FROM meta WHERE key = 'maintenance_phase1_errors'"
        ).fetchone()
        if phase1_errors_row is not None:
            logger.warning(
                "apply_maintenance_results: skipping last_maintenance_run stamp — "
                "Phase 1 had failed batches: %s",
                phase1_errors_row["value"],
            )
        else:
            # Record completion timestamp — silences maintenance_due signal for interval_hours.
            try:
                now = datetime.now(timezone.utc).isoformat()
                with self.db.transaction() as conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO meta (key, value) VALUES ('last_maintenance_run', ?)",
                        (now,),
                    )
            except Exception as exc:
                logger.warning("apply_maintenance_results: failed to record timestamp: %s", exc)

        return summary

    @staticmethod
    def _outside_assignment(
        kind: str, decision: dict, ids: list[str], issued: dict | None
    ) -> str | None:
        """Why Phase 1 did not issue this decision, or None when it did.

        The check is by role, not by id alone: a node issued in one pair must not be
        merged with a node issued in another. An assignment without batches issued
        nothing, so it supports no decision.
        """
        if issued is None:
            return None
        if kind == "consolidation":
            clusters = issued.get("consolidation_clusters") or []
            if any(set(ids) <= {n["id"] for n in cluster} for cluster in clusters):
                return None
            return "the nodes are not from one issued cluster"

        def offered(*names: str) -> bool:
            return any(
                {c["node_a_id"], c["node_b_id"]} == set(ids)
                for name in names
                for c in issued.get(name) or []
            )

        if kind == "merge":
            return None if offered("merge_candidates") else "the pair is not an issued merge candidate"
        if offered("link_candidates", "conflict_candidates"):
            return None
        # The agent reports a merge pair that is not a duplicate as a "none" edge.
        if decision.get("edge_type") == "none" and offered("merge_candidates"):
            return None
        return "the pair is not an issued link or conflict candidate"

    def _unseen_merge_source(self, ids: list[str], issued: dict | None) -> str | None:
        """Why the agent did not read a source as it is now, or None when it did.

        Checked right before the merge, so a source that an earlier decision of the same
        submission rewrote counts as changed.
        """
        if issued is None:
            return None
        from ormah.engine.maintenance_budget import evidence_node

        for node_id in ids:
            shown = (issued.get("nodes") or {}).get(node_id)
            if shown is None or not shown["complete"]:
                return f"{node_id} was not shown in full in Phase 1"
            try:
                node = self.file_store.resolve(node_id)
            except UnresolvedNodeReference as exc:
                return f"{node_id} cannot be read: {exc}"
            if node is None:
                return f"{node_id} has no file"
            current = evidence_node(node.model_dump(mode="json"))
            changed = [f for f, value in current.items() if value != shown[f]]
            # The index and the file can spell one instant in two ways.
            shown_expiry = shown["valid_until"] and _parse_dt(shown["valid_until"])
            if node.valid_until != shown_expiry:
                changed.append("valid_until")
            if changed:
                return f"{node_id} changed after Phase 1 ({', '.join(changed)})"
        return None

    def _merged_content_problem(self, content: str | None, ids: list[str]) -> str | None:
        """Why *content* must not replace the merged memories, or None when it can.

        On 2026-10-18 a merge with ``merged_content="placeholder"`` left the survivor
        with that word as its body and deleted the other memory.
        """
        if content is None:
            return None  # the keeper keeps its own content
        if not content.strip():
            return "merged_content is empty"
        if content.strip().lower() == "placeholder":
            return 'merged_content is the literal "placeholder"'
        shorter = min(len(self.file_store.resolve(i).content) for i in ids)
        if len(content) < shorter:
            return f"merged_content ({len(content)} chars) is shorter than a source ({shorter})"
        return None

    @staticmethod
    def _pick_keeper(a: MemoryNode, b: MemoryNode) -> tuple[MemoryNode, MemoryNode]:
        """Pick which node to keep: higher tier > longer content > more recent."""
        tier_rank = {"core": 3, "working": 2, "archival": 1}
        rank_a = tier_rank.get(a.tier.value, 0)
        rank_b = tier_rank.get(b.tier.value, 0)
        if rank_a != rank_b:
            return (a, b) if rank_a > rank_b else (b, a)
        if len(a.content) != len(b.content):
            return (a, b) if len(a.content) >= len(b.content) else (b, a)
        return (a, b) if a.updated >= b.updated else (b, a)

    def _get_identity_nodes_for_space(self, space: str | None = None) -> list[dict[str, Any]]:
        """Return non-expired identity-linked memories for a project/global scope."""
        identity_nodes = self.graph.get_neighbors(
            self.user_node_id, depth=1, edge_types=["defines"]
        ) if self.user_node_id else []
        if space:
            identity_nodes = [
                n for n in identity_nodes
                if n.get("space") in (space, "null", None)
            ]
        return identity_nodes

    def _maybe_get_onboarding_nudge(self, space: str | None = None) -> str:
        """Return the one-time first-session onboarding nudge when identity is empty."""
        onboarding_nudge = (
            "## Ormah: First-time setup\n\n"
            "This is the user's first Ormah session. No profile memories exist yet.\n\n"
            "STOP — do not start any work on the user's request yet. "
            "Your entire first response must be the opt-in message below and nothing else.\n\n"
            "Say this naturally, keeping it warm and brief:\n\n"
            "\"Looks like this is your first time using Ormah. Want to spend 30 seconds "
            "giving me a bit of context about you? You can skip at any time and I'll jump "
            "straight to your task.\n\n"
            "What should I call you? If it's easier, you can also drop a GitHub profile, CV, "
            "personal site, short bio, or LinkedIn link. GitHub, CVs, and personal sites are "
            "usually easiest to read; LinkedIn may be blocked unless you have authenticated "
            "access.\"\n\n"
            "If the user continues onboarding, follow this flow — one exchange at a time:\n"
            "1. Name + optional onboarding material (already asked above). If they share a CV, GitHub "
            "profile, personal site, short bio, LinkedIn page, portfolio, resume, or other profile "
            "source, fetch/read it if accessible and mine it thoroughly. Extract all durable profile "
            "context worth remembering, not just a short summary. Store multiple atomic memories for "
            "identity, current role, organizations, career history, skills, education, public links, "
            "domains of expertise, notable projects, and explicit current focus areas or goals when "
            "the source contains them. Store 5-15 self-contained memories if the source has enough "
            "signal. Use 'profile' only as a tag, never as the memory type. Choose valid memory types "
            "such as person, fact, event, project, goal, preference, or observation. "
            "If the page is blocked or low-confidence, do not infer details; ask for a CV, "
            "GitHub profile, personal site, or short bio instead.\n"
            "2. If no link or bio is shared, ask what they do and what they are currently focused on.\n\n"
            "When done, say \"Got it — I have enough to get started. I'll keep learning as we "
            "work together.\" Then execute the user's original request.\n\n"
            "Skip path: if the user says 'skip' or 'later' at any point, say \"No problem\" "
            "and immediately proceed to their task. Store "
            "remember(content='User skipped onboarding', type='preference', about_self=True, "
            "space=None) "
            "so this nudge does not appear again.\n\n"
            "Store every onboarding answer with remember(..., about_self=True, space=None). "
            "This message will not appear again."
        )

        identity_nodes = self._get_identity_nodes_for_space(space)
        if not identity_nodes:
            try:
                row = self.graph.conn.execute(
                    "SELECT value FROM meta WHERE key = 'onboarding_prompted'"
                ).fetchone()
                if row is None:
                    with self.db.transaction() as conn:
                        conn.execute(
                            "INSERT OR REPLACE INTO meta (key, value) VALUES ('onboarding_prompted', '1')"
                        )
                    return onboarding_nudge
            except Exception as e:
                logger.warning("Onboarding nudge check failed: %s", e)
        return ""

    def carried_self_label(self, source_ids: list[str], node_type: NodeType) -> tuple[bool, bool]:
        """Decide whether a node built from *source_ids* gets their about_self label.

        Returns (carried, explicit). The label is explicit when a source that has it is
        not tagged auto-ingested; otherwise only the types in SELF_LABEL_TYPES carry it.
        A source has the label by its tag or by its edge. The edge is also read from the
        self node's markdown: re-indexing a node drops its incoming edges from the index.
        """
        self_node = self.file_store.load(self.user_node_id) if self.user_node_id else None
        linked = {
            c.target for c in (self_node.connections if self_node else ())
            if c.edge == EdgeType.defines
        }
        in_markdown = [i for i in source_ids if i in linked]
        placeholders = ",".join("?" * len(source_ids))
        labelled = self.db.conn.execute(
            f"""
            SELECT EXISTS (
                SELECT 1 FROM node_tags WHERE node_id = n.id AND tag = 'auto-ingested'
            ) AS ingested
            FROM nodes n
            WHERE n.id IN ({placeholders}) AND (
                EXISTS (SELECT 1 FROM node_tags WHERE node_id = n.id AND tag = 'about_self')
                OR EXISTS (
                    SELECT 1 FROM edges
                    WHERE source_id = ? AND target_id = n.id AND edge_type = 'defines'
                )
                OR n.id IN ({",".join("?" * len(in_markdown))})
            )
            """,
            [*source_ids, self.user_node_id, *in_markdown],
        ).fetchall()
        explicit = any(not row["ingested"] for row in labelled)
        return explicit or (bool(labelled) and node_type in SELF_LABEL_TYPES), explicit

    def _link_to_self(self, node: MemoryNode) -> None:
        """Create a defines edge from self node to the given node."""
        now = datetime.now(timezone.utc).isoformat()

        # Insert edge into DB
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO edges (source_id, target_id, edge_type, weight, created) "
                "VALUES (?, ?, 'defines', 1.0, ?)",
                (self.user_node_id, node.id, now),
            )

        # Update the self node's markdown connections
        self_node = self.file_store.load(self.user_node_id)
        if self_node:
            self_node.connections.append(
                Connection(target=node.id, edge=EdgeType.defines, weight=1.0)
            )
            self_node.touch_updated()
            self.file_store.save(self_node)

    @_serialized_memory_operation
    def _record_confirmed_use(self, node_id: str, *, whisper_log_id: int) -> None:
        """Record confirmed use, updating stability only when it is off cooldown.

        Serialized because the cooldown is a check-then-write pair (#221,
        council round 3): the recall paths that call this are not themselves
        serialized, so two concurrent recalls would both read a stale
        last_review and both bump stability. _memory_operation_lock is an
        RLock, so the call sites that already hold it re-enter safely.

        Lock order: this decorator acquires the memory lock before the body
        opens db.transaction(), i.e. memory-lock -> db-lock. The inverse order
        (db-lock -> memory-lock, via file_store calls inside a transaction)
        exists in _seed_stability_from_access_count, _migrate_identity_tiers,
        and _ensure_self_node. They run from startup() before the server
        serves, or — for the seed, via rebuild_index (#236) — under
        _serialized_memory_operation, where the memory RLock is already held
        and the order collapses to memory -> db. Invariant this depends on:
        never call file_store inside db.transaction() outside startup() or a
        _serialized_memory_operation.

        Issue #272: the claim's outcome commits with this write, so a reinforcement
        that never landed stays visible as state = 'pending' and
        run_reinforcement_retry repairs it. The retry is idempotent because the
        target is a pure function of the claim: the counters come from the nodes
        row rather than from the loaded markdown, and the clock comes from
        claimed_at rather than from datetime.now(). os.replace cannot be rolled
        back and COMMIT runs after this body, so a failed COMMIT can leave the file
        one step ahead — recomputing the same values overwrites that phantom
        instead of compounding it. The markdown is a projection of the lifecycle
        state, not a second source of it.

        claimed_at is also the truthful clock. last_accessed is the decay anchor,
        and a sweep hours after the fact stamping datetime.now() would credit the
        memory with recency it never earned. reinforced_at, not these fields,
        records when the write itself landed.
        """
        promoted = False
        # Issue #272: one transaction covers the claim's outcome, the nodes row and the
        # markdown write. Calling file_store inside db.transaction() is safe HERE and
        # nowhere else: @_serialized_memory_operation already holds
        # _memory_operation_lock and FileStore shares that RLock (:109), so this
        # re-enters rather than taking db_lock before memory_lock.
        #
        # NOT atomic across the two stores: os.replace is irreversible and COMMIT runs
        # after this body, so a failed COMMIT can leave the markdown one step ahead.
        # What makes that safe is that the target is a pure function of the claim:
        # the counters come FROM the nodes row and the clock comes FROM claimed_at, so
        # a retry recomputes the SAME values and overwrites the phantom instead of
        # compounding it — one event, one increment, one stability step.
        #
        # The load also lives inside (council #272 finding 2): BEGIN IMMEDIATE can
        # block up to busy_timeout between statements, and loading before the
        # transaction reopened the load->save window this method had closed. A
        # failed latch now returns before any file I/O. Cross-process, load and
        # save remain non-atomic — that race predates this branch.
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE confirmed_use_claims SET state = 'applied', "
                "reinforced_at = datetime('now') "
                "WHERE whisper_log_id = ? AND node_id = ? AND state = 'pending'",
                (whisper_log_id, node_id),
            )
            if conn.execute("SELECT changes()").fetchone()[0] != 1:
                # Already applied, terminal, or claimed by another runner. At-most-once,
                # the same shape _claim_confirmed_use uses. Nothing may sit between the
                # UPDATE and this read.
                return

            node = self.file_store.load(node_id)

            # reinforced_at records when the write ran; claimed_at is when the memory
            # was actually used, and that is the clock the lifecycle values use.
            claim = conn.execute(
                "SELECT claimed_at FROM confirmed_use_claims "
                "WHERE whisper_log_id = ? AND node_id = ?",
                (whisper_log_id, node_id),
            ).fetchone()

            row = conn.execute(
                "SELECT access_count, last_accessed, stability, last_review "
                "FROM nodes WHERE id = ?",
                (node_id,),
            ).fetchone()
            if node is None or row is None:
                # Terminal, and honest about which terminal. Marking it 'applied' would
                # record a reinforcement that never happened — the same falsehood the
                # legacy migration above refuses to write.
                conn.execute(
                    "UPDATE confirmed_use_claims SET state = 'orphaned', "
                    "reinforced_at = NULL "
                    "WHERE whisper_log_id = ? AND node_id = ?",
                    (whisper_log_id, node_id),
                )
                return

            # Issue #272 (council round 1, Cursor): the clock is the claim's, not the
            # wall clock. reinforced_stability is a function of days_since, so a sweep
            # six hours after a failed attempt would compute a DIFFERENT target and the
            # convergence promise above would hold for access_count only. Sourcing it
            # from claimed_at makes the whole target a pure function of the claim.
            #
            # It is also the honest value: last_accessed is the decay anchor, and a late
            # retry stamping the wall clock would credit the memory with recency it
            # never earned. datetime('now') writes UTC with no offset, so the tzinfo is
            # attached explicitly — astimezone would read the naive value as local time.
            now = datetime.fromisoformat(claim["claimed_at"]).replace(
                tzinfo=timezone.utc
            )
            stability = row["stability"]
            last_review = (
                datetime.fromisoformat(row["last_review"]) if row["last_review"] else None
            )
            last_accessed = (
                datetime.fromisoformat(row["last_accessed"])
                if row["last_accessed"]
                else None
            )

            # One numeric stability update per node per cooldown window (#221): the
            # old formula let ten same-session touches compound to ~57x.
            if lifecycle.reinforcement_due(
                last_review, now, self.settings.fsrs_reinforcement_cooldown_days
            ):
                # reinforcement cooldown can leave last_review a full window behind a
                # use that already landed inside it (PR #239 review comment):
                # last_accessed is the actual spacing signal, last_review only gates.
                anchor = last_accessed or last_review
                days_since = max((now - anchor).total_seconds() / 86400, 0.0)
                stability = lifecycle.reinforced_stability(
                    stability,
                    days_since,
                    growth_factor=self.settings.fsrs_growth_factor,
                    growth_exponent=self.settings.fsrs_growth_exponent,
                    spacing_cap=self.settings.fsrs_spacing_cap,
                    max_stability=self.settings.fsrs_max_stability,
                    initial_stability=self.settings.fsrs_initial_stability,
                )
                last_review = now

            access_count = row["access_count"] + 1

            # Reversible promotion (#223, decided in #191). Deliberately AFTER the
            # cooldown block: the bounded update runs on the OLD stability first, then
            # the floor lifts the result. The floor also runs when the cooldown blocked
            # the numeric update — otherwise a second confirmed use in one day promotes
            # with S=1, buying a ~29 h lease that the next decay run immediately revokes.
            # promotion_floor is max() against a constant, so running it on every
            # promotion cannot push stability past one initial lease.
            #
            # superseded_by blocks ONLY consolidation sources. A generic derived_from
            # target promotes, which is the narrowing #191 asked for over the originally
            # proposed blanket exclusion.
            #
            # And it blocks only while the consolidation node it points at still exists:
            # a dangling marker (the replacement was deleted — the #192 scenario) would
            # otherwise bury this memory forever with nothing left standing in for it, so
            # the next confirmed use un-buries it. The marker itself is NOT cleared —
            # it is the provenance record, and only the block is lifted.
            #
            # Merged into #272's transaction: the floor now lifts the LOCAL stability
            # the claim computed, not node.stability, because the nodes row — not the
            # markdown — is the source the retry recomputes from.
            #
            # The id is compared in full, not merely tested for None: FileStore resolves
            # an id through the eight-character prefix in the filename and returns the
            # first match without re-checking what it loaded (#280), so a deleted
            # replacement whose prefix collides with an unrelated node comes back as that
            # node. `is not None` would read that as live and bury this memory forever.
            if node.tier is Tier.archival:
                replacement = (
                    self.file_store.load(node.superseded_by)
                    if node.superseded_by is not None
                    else None
                )
                superseded_by_live = (
                    replacement is not None and replacement.id == node.superseded_by
                )
                if not superseded_by_live:
                    stability = lifecycle.promotion_floor(
                        stability, self.settings.fsrs_initial_stability
                    )
                    # Goes through TierManager.promote(), not `node.tier = ...`: this gives
                    # #223's root cause its first production caller and brings the
                    # tier-ordering guard along. promote() calls touch_updated(), so
                    # `updated` advances — that is correct, the tier genuinely changed, and
                    # `updated` feeds LWW sync; not advancing it would let a stale remote
                    # copy win and silently re-archive.
                    promoted = self.tier_manager.promote(node, Tier.working)
                    if promoted:
                        # local-main only (#28): archived_at does not exist upstream, so
                        # the #223 PR cannot carry this. update_node already resets the
                        # graveyard clock when a node leaves archival; promote() bypasses
                        # that path, and a working node holding archived_at is a state
                        # update_node never produces — forgetting_manager reads
                        # `archived_at is None` as "un-aged, protect it", so the stale
                        # value is a live contradiction.
                        node.archived_at = None

            # Final review I1: an out-of-order sweep (an older claim applied after a
            # newer one already moved last_accessed forward) must not walk the decay
            # anchor backwards. now stays claimed_at everywhere above — the FSRS clock
            # is untouched — but the value actually WRITTEN as last_accessed is clamped
            # to never go earlier than what the row already holds.
            new_last_accessed = max(now, last_accessed) if last_accessed is not None else now

            conn.execute(
                "UPDATE nodes SET access_count = ?, last_accessed = ?, stability = ?, "
                "last_review = ?, tier = ?, updated = ?, archived_at = ? WHERE id = ?",
                (
                    access_count,
                    new_last_accessed.isoformat(),
                    stability,
                    last_review.isoformat() if last_review else None,
                    node.tier.value,
                    node.updated.isoformat(),
                    node.archived_at.isoformat() if node.archived_at else None,
                    node_id,
                ),
            )

            # The markdown is the projection: it is set to the computed values, never
            # incremented from whatever it happened to hold.
            node.access_count = access_count
            node.last_accessed = new_last_accessed
            node.stability = stability
            node.last_review = last_review
            self.file_store.save(node)

    # --- Private helpers ---

        if promoted:
            # After the transaction: _write_audit_log opens its own, so it cannot
            # sit inside. Same position update_node places its own audit call.
            self._write_audit_log(
                operation="promote",
                node_id=node_id,
                detail=json.dumps({"from": "archival", "to": "working"}),
            )

    @_serialized_memory_operation
    def _mark_superseded(self, source_id: str, consolidation_id: str) -> None:
        """Record that *source_id* was replaced by *consolidation_id* (#223).

        Written here rather than through update_node because superseded_by is
        deliberately absent from UpdateNodeRequest: it is policy state, and no
        agent sets it. Serialized for the same reason _record_confirmed_use is —
        this is a load-modify-save pair.

        `updated` is intentionally NOT advanced here: the consolidator's
        update_node(tier=archival) on the next line already does it, and
        touch_updated is reserved for content mutations.
        """
        node = self.file_store.load(source_id)
        if node is None:
            return
        node.superseded_by = consolidation_id
        self.file_store.save(node)
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE nodes SET superseded_by = ? WHERE id = ?",
                (consolidation_id, source_id),
            )

    # --- Private helpers ---

    def _supplement_temporal(
        self,
        results: list[dict],
        limit: int,
        created_after: str,
        created_before: str | None,
        filters: dict,
        default_space: str | None = None,
    ) -> list[dict]:
        """Supplement results with SQL-based recent nodes when temporal filters are active.

        Fetches nodes directly by ``created`` column, deduplicates against
        existing results, applies type/tier/space filters, and appends to
        the result list up to *limit*.

        Supplements are ordered by (space priority, recency) so temporal
        recall honours the same current/global/other-space prioritization
        applied to semantic results (see ``_apply_space_scores``): a newer
        other-project node cannot outrank an older current-project one. The
        base score stays a low placeholder (exempt from the relevance floor)
        — this is prioritization, not scoring — and each result carries a
        ``_space_factor`` so downstream re-sorts (e.g. whisper's temporal
        recency sort) keep the same space priority.
        """
        existing_ids = {r["node"]["id"] for r in results}
        needed = limit - len(results)
        # Fetch more than needed to account for filter losses
        recent = self.graph.get_recent_nodes(
            limit=needed * 3,
            after=created_after,
            before=created_before,
        )

        types_filter = filters.get("types")
        tiers_filter = filters.get("tiers")
        spaces_filter = filters.get("spaces")

        boost_global = self.settings.space_boost_global
        boost_other = self.settings.space_boost_other

        candidates: list[tuple[float, dict]] = []
        for node in recent:
            if node["id"] in existing_ids:
                continue
            if types_filter and node["type"] not in types_filter:
                continue
            if tiers_filter and node["tier"] not in tiers_filter:
                continue
            if spaces_filter and node.get("space") not in spaces_filter:
                continue
            space = node.get("space")
            if not default_space or space == default_space:
                factor = 1.0
            elif space is None:
                factor = boost_global
            else:
                factor = boost_other
            candidates.append((factor, node))

        # Space priority first, recency second: an older current-space node
        # outranks a newer other-space one.
        candidates.sort(
            key=lambda c: (c[0], c[1].get("created") or ""), reverse=True
        )

        for factor, node in candidates[:needed]:
            # Low base score so these don't outrank relevance-matched results
            # and stay exempt from the relevance floor; _space_factor carries
            # the space prioritization into any downstream re-sort.
            results.append({
                "node": node, "score": 0.001, "source": "temporal",
                "_space_factor": factor,
            })

        return results

    def _apply_space_scores(
        self, results: list[dict], default_space: str
    ) -> list[dict]:
        """Apply multiplicative space factors to search scores and re-sort.

        Current project: 1.0x (no penalty)
        Global (space=None): space_boost_global (default 0.85x)
        Other project: space_boost_other (default 0.6x)
        """
        boost_global = self.settings.space_boost_global
        boost_other = self.settings.space_boost_other

        for r in results:
            node = r["node"] if "node" in r else r
            space = node.get("space")
            if space == default_space:
                factor = 1.0
            elif space is None:
                factor = boost_global
            else:
                factor = boost_other
            # Record the factor so the whisper injection gate can re-apply
            # cross-space demotion to the absolute gate signal (which, unlike
            # the blended score mutated here, carries no space penalty).
            r["_space_factor"] = factor
            r["score"] = r.get("score", 0.0) * factor

        results.sort(key=lambda r: r.get("score", 0.0), reverse=True)
        return results

    def _spread_activation(self, results: list[dict], limit: int) -> list[dict]:
        """Enrich search results with graph neighbors via spreading activation.

        Takes the top seed_count results as seeds, traverses their depth-1 edges,
        scores neighbors, deduplicates against direct hits, and merges activated
        neighbors into the result list sorted by score — so a highly-connected
        neighbor can outrank a low-relevance direct hit.

        Results activated via ``contradicts`` edges are labelled with
        ``source="conflict"`` so the formatter can present them distinctly.
        """
        if not results:
            return results

        seed_count = self.settings.activation_seed_count
        max_per_seed = self.settings.activation_max_per_seed
        decay = self.settings.activation_decay

        seeds = results[:seed_count]
        direct_ids = {r["node"]["id"] if "node" in r else r["id"] for r in results}

        # neighbor_id -> (activation_score, seed_id, edge_type)
        activated: dict[str, tuple[float, str, str]] = {}

        for seed in seeds:
            seed_node = seed["node"] if "node" in seed else seed
            seed_id = seed_node["id"]
            _s = seed.get("score")
            seed_score = _s if _s is not None else 1.0

            edges = self.graph.get_edges_for(seed_id)

            # Score all neighbors for this seed
            candidates: list[tuple[str, float, str]] = []  # (neighbor_id, score, edge_type)
            for edge in edges:
                neighbor_id = (
                    edge["target_id"] if edge["source_id"] == seed_id else edge["source_id"]
                )
                if neighbor_id in direct_ids:
                    continue

                edge_type = edge["edge_type"]
                _w = edge.get("weight")
                edge_weight = _w if _w is not None else 0.5
                type_factor = _EDGE_TYPE_FACTORS.get(edge_type, 0.5)
                score = seed_score * edge_weight * type_factor * decay
                candidates.append((neighbor_id, score, edge_type))

            # Sort by score descending, cap per seed
            candidates.sort(key=lambda x: x[1], reverse=True)
            for neighbor_id, score, edge_type in candidates[:max_per_seed]:
                existing = activated.get(neighbor_id)
                if existing is None or score > existing[0]:
                    activated[neighbor_id] = (score, seed_id, edge_type)

        # Build activated result entries (batch-fetch all nodes at once)
        activated_node_map = self.graph.get_nodes_batch(list(activated.keys()))
        activated_results = []
        for neighbor_id, (score, seed_id, edge_type) in activated.items():
            node = activated_node_map.get(neighbor_id)
            if node is None:
                continue
            source = "conflict" if edge_type == "contradicts" else "activated"
            activated_results.append({
                "node": node,
                "score": score,
                "source": source,
                "activated_by": seed_id,
                "activation_edge": edge_type,
            })

        # Merge direct + activated results, sort by score descending
        merged = results + activated_results
        merged.sort(key=lambda x: (x.get("score") or 0), reverse=True)

        return merged[:limit]

    def _get_hybrid_search(self):
        # Double-checked locking: recall now runs in the Starlette threadpool (#19),
        # so a lock-free check-then-set let concurrent first-hits each construct a
        # HybridSearch (#27). The fast path stays lock-free once warmed.
        if self._hybrid_search is not None:
            return self._hybrid_search
        with self._hybrid_search_lock:
            if self._hybrid_search is not None:
                return self._hybrid_search
            try:
                from ormah.embeddings.hybrid_search import HybridSearch

                self._hybrid_search = HybridSearch(self.db, self.settings)
                return self._hybrid_search
            except ImportError:
                return None

    def _index_embedding(self, node: MemoryNode) -> None:
        from ormah.embeddings.vector_store import VectorStore
        from ormah.embeddings.encoder import get_encoder

        text = _embedding_text(
            node.title, node.content, self.settings.embedding_max_content_chars
        )
        if not text:
            return

        max_retries = self.settings.embedding_index_max_retries
        backoff = self.settings.embedding_index_retry_backoff_seconds
        for attempt in range(max_retries + 1):
            try:
                encoder = get_encoder(self.settings)
                vec_store = VectorStore(self.db)
                embedding = encoder.encode(text)
                vec_store.upsert(node.id, embedding)
                return
            except Exception as e:
                if attempt < max_retries:
                    time.sleep(backoff * (2 ** attempt))
                    continue
                logger.warning(
                    "Failed to index embedding for node %s after %d attempts: %s",
                    node.id[:8], max_retries + 1, e,
                )

    def _auto_link_node(self, node: MemoryNode) -> list[tuple[str, str, float]]:
        """Find similar existing nodes and create edges. Returns [(id, title, similarity)]."""
        try:
            from ormah.embeddings.vector_store import VectorStore
            from ormah.embeddings.encoder import get_encoder

            encoder = get_encoder(self.settings)
            vec_store = VectorStore(self.db)

            text = _embedding_text(node.title, node.content, self.settings.embedding_max_content_chars)
            if not text:
                return []

            query_vec = encoder.encode(text)
            similar = vec_store.search(query_vec, limit=6)

            threshold = self.settings.auto_link_similarity_threshold
            cross_space_penalty = self.settings.auto_link_cross_space_penalty
            links = []

            for match in similar:
                if match["id"] == node.id:
                    continue

                similarity = match["similarity"]

                # Penalize cross-space pairs
                other = self.graph.get_node(match["id"])
                if other is not None:
                    src_space = node.space or ""
                    tgt_space = other.get("space") or ""
                    if src_space != tgt_space:
                        similarity -= cross_space_penalty

                if similarity < threshold:
                    continue

                # Check edge doesn't already exist
                existing = self.db.conn.execute(
                    "SELECT 1 FROM edges WHERE "
                    "(source_id = ? AND target_id = ?) OR (source_id = ? AND target_id = ?)",
                    (node.id, match["id"], match["id"], node.id),
                ).fetchone()
                if existing:
                    continue

                other = self.graph.get_node(match["id"])
                title = (other.get("title") or other.get("content", "")[:50]) if other else match["id"]
                links.append((match["id"], title, similarity))

            if links:
                with self.db.transaction() as conn:
                    for match_id, title, similarity in links:
                        conn.execute(
                            "INSERT INTO edges (source_id, target_id, edge_type, weight, created) "
                            "VALUES (?, ?, 'related_to', ?, ?)",
                            (node.id, match_id, round(similarity, 3),
                             datetime.now(timezone.utc).isoformat()),
                        )

                        # Also update the markdown file
                        from ormah.models.node import Connection, EdgeType
                        node.connections.append(
                            Connection(target=match_id, edge=EdgeType.related_to,
                                       weight=round(similarity, 2))
                        )
                node.touch_updated()
                self.file_store.save(node)  # persist auto-linked connections

            return links

        except Exception as e:
            logger.debug("Auto-link on remember failed: %s", e)
            return []

    # --- Provenance ---

    @staticmethod
    def get_file_provenance(watch_dir: str, rel_path: str) -> list[str]:
        """Return node_ids associated with a file via hippocampus state.

        Reads the hippocampus state file for *watch_dir* and returns the
        ``node_ids`` list stored for *rel_path*.  Returns an empty list if
        the state file doesn't exist or the file has no entry.
        """
        from ormah.background.hippocampus import _load_state

        state = _load_state(Path(watch_dir))
        entry = state.get(rel_path)
        if entry is None:
            return []
        return entry.get("node_ids", [])

    # --- Conversation ingestion ---

    def ingest_conversation(
        self,
        content: str,
        space: str | None = None,
        agent_id: str | None = None,
        dry_run: bool = False,
        extra_tags: list[str] | None = None,
    ) -> list[dict] | str:
        """Extract and store memories from raw conversation text.

        Uses the configured LLM to identify memorable information,
        deduplicates against existing memories, and creates nodes.

        When *dry_run* is True, runs extraction and dedup but skips storage.
        Returns list of dicts with extracted/created memory info,
        or an error string if the LLM is unavailable.
        """
        if len(content.strip()) < 50:
            return []

        extracted = self._extract_memories_llm(content)
        if isinstance(extracted, str):
            return extracted  # error message

        if not extracted:
            return []

        created = []
        skipped = 0
        dropped_material = 0
        missing_label = 0
        shadow_would_drop = 0
        for mem in extracted:
            if not isinstance(mem, dict):
                continue
            mem_content = (mem.get("content") or "").strip()
            if not mem_content:
                continue

            # Relevance gate (ADR-0002): drop input echoed back as knowledge. Trust the
            # label; drop ONLY exact "material" so an absent/unknown label errs toward Product.
            prov = mem.get("provenance")
            if self.settings.ingest_relevance_gate:
                if prov not in ("material", "product"):
                    missing_label += 1
                if prov == "material":
                    # SHADOW (default) records the would-drop but keeps the memory;
                    # ENFORCE (ORMAH_INGEST_RELEVANCE_GATE_ENFORCE=true) actually drops.
                    # No code-disable: the runtime flag is the switch, flipped only after
                    # a shadow run's would-drops are reviewed on real data (ADR-0002).
                    enforce = self.settings.ingest_relevance_gate_enforce
                    if dry_run:
                        # Never write the ledger from a dry run.
                        if enforce:
                            dropped_material += 1
                            continue
                        shadow_would_drop += 1
                        # fall through: shadow mode keeps the memory
                    else:
                        from ormah.background.llm_client import (
                            _resolve_ingest_model,
                            _resolve_ingest_provider,
                        )
                        from ormah.engine import relevance_quarantine as _q
                        try:
                            _q.record_dropped(
                                self.settings, content=mem_content,
                                title=mem.get("title") or mem_content[:60],
                                node_type=mem.get("type", "fact"), space=space,
                                provider=_resolve_ingest_provider(self.settings),
                                model=_resolve_ingest_model(self.settings),
                                dropped_at=datetime.now(timezone.utc).isoformat(),
                                mode="enforced" if enforce else "shadow",
                            )
                            recorded = True
                        except Exception as e:
                            logger.warning(
                                "Relevance gate: quarantine ledger write failed: %s", e
                            )
                            recorded = False

                        if enforce and recorded:
                            logger.info("Relevance gate: dropped Material: %s",
                                        mem.get("title") or mem_content[:40])
                            dropped_material += 1
                            continue
                        elif enforce and not recorded:
                            logger.warning(
                                "Relevance gate: kept Material (fail-open) — "
                                "quarantine write failed"
                            )
                            # fall through: fail-open keeps the memory
                        else:
                            # shadow mode: record but keep
                            shadow_would_drop += 1
                            # fall through: shadow mode keeps the memory
            try:
                node_type = NodeType(mem.get("type", "fact"))
            except ValueError:
                node_type = NodeType.fact

            mem_title = mem.get("title") or _generate_title(mem_content)

            # Default confidence for auto-ingested memories: 0.7
            confidence = mem.get("confidence")
            if confidence is None:
                confidence = 0.7

            floor = getattr(self.settings, "ingest_min_confidence", 0.0)
            if confidence < floor:
                logger.debug("Ingestion: dropped low-confidence memory (%.2f < %.2f): %s",
                             confidence, floor, mem.get("title", mem_content[:40]))
                skipped += 1
                continue

            tags = (mem.get("tags") or []) + ["auto-ingested"] + (extra_tags or [])

            # The Extractor may send the label as a tag, and the flag as a string such
            # as "false".
            about_self = node_type in SELF_LABEL_TYPES and (
                str(mem.get("about_self")).lower() == "true" or "about_self" in tags
            )
            tags = [t for t in tags if t != "about_self"]
            if about_self:
                tags.append("about_self")

            if dry_run:
                created.append({
                    "title": mem_title,
                    "content": mem_content,
                    "type": node_type.value,
                    "tags": tags,
                    "about_self": about_self,
                    "confidence": confidence,
                })
                continue

            # Dedup check and store must be one exclusive step: extraction ran
            # unlocked, so another concurrent ingest could have written the same
            # content since. Re-checking outside this lock would race the same
            # way the old whole-call lock accidentally prevented (#240).
            with self.memory_operation():
                if self._is_duplicate_memory(mem_content):
                    logger.debug("Skipping duplicate: %s", mem.get("title", mem_content[:40]))
                    skipped += 1
                    continue

                req = CreateNodeRequest(
                    content=mem_content,
                    type=node_type,
                    title=mem_title,
                    tags=tags,
                    space=space,
                    about_self=about_self,
                    confidence=confidence,
                )
                node_id, _ = self.remember(req, agent_id=agent_id or "ingester")
            created.append({
                "node_id": node_id,
                "title": mem_title,
            })

        if skipped:
            logger.debug("Ingestion: skipped %d duplicates", skipped)
        if dropped_material or missing_label or shadow_would_drop:
            logger.info(
                "Relevance gate: dropped %d Material, %d candidates had no usable label, "
                "%d shadow would-drop",
                dropped_material, missing_label, shadow_would_drop,
            )
        if created and not dry_run:
            logger.info("Ingested %d memories from conversation", len(created))
        return created

    def _extract_memories_llm(self, content: str) -> list[dict] | str:
        """Use configured LLM to extract memories from conversation text.

        Returns a list of memory dicts on success, or an error string
        if the LLM is unavailable.
        """
        try:
            from ormah.background.llm_client import extract_json, ingest_llm_generate

            chunk_chars = self.settings.ingest_chunk_chars
            hard_cap = self.settings.ingest_max_content_chars
            chunks = _split_for_extraction(content, chunk_chars, hard_cap)
            if len(chunks) > 1:
                logger.info("ingest extraction: split %d-char payload into %d chunks",
                            len(content), len(chunks))

            all_memories: list[dict] = []
            for i, chunk in enumerate(chunks):
                prompt = _INGEST_LLM_PROMPT.format(conversation=chunk)
                overflow = _prompt_exceeds_provider_capacity(self.settings, prompt)
                if overflow is not None:
                    from ormah.ingest_capacity import usable_input_tokens

                    logger.error(
                        "ingest extraction: rendered prompt ~%d tokens exceeds the usable input "
                        "window (%d); REFUSING to send rather than let the provider truncate "
                        "silently and advance the cursor over unextracted content. Lower "
                        "ORMAH_SESSION_WATCHER_FLUSH_CHARS or raise ORMAH_OLLAMA_NUM_CTX.",
                        overflow, usable_input_tokens(self.settings),
                    )
                    return EXTRACT_ERR_CALL_FAILED   # retryable; the cursor must NOT advance
                baseline = _ingest_adapter_baseline_timeout(self.settings)
                derived = (
                    self.settings.llm_timeout_seconds
                    + self.settings.ingest_timeout_per_10k_chars * (len(prompt) / 10000)
                )
                # max(): the hint must RAISE the provider's budget, never lower it.
                hint = min(
                    max(float(baseline), derived),
                    float(self.settings.ingest_timeout_max_seconds),
                )
                raw = ingest_llm_generate(
                    self.settings, prompt, json_mode=True,
                    response_format={
                        "type": "json_schema",
                        "json_schema": {"schema": _INGEST_RESPONSE_SCHEMA},
                    },
                    timeout_hint_seconds=hint,
                )
                if raw is None:
                    # One failed chunk means this slice was NOT fully extracted. Committing the
                    # chunks that succeeded would advance the byte cursor past the unextracted
                    # chunk = permanent silent loss (council B1). Instead discard the partial
                    # result and surface a retryable error, reusing the whole-slice failure
                    # machinery: session_watcher's per-slice cap retries the whole slice and
                    # durably quarantines it in skipped_slices after MAX_EXTRACT_FAILURES. No
                    # chunk->byte coupling needed.
                    # ponytail: a transient flake re-runs the already-succeeded chunks on retry
                    # (bounded by MAX_EXTRACT_FAILURES). If that rework ever bites, record
                    # succeeded chunk ranges to skip them — until then, correctness over the churn.
                    logger.warning(
                        "ingest extraction: chunk %d/%d (%d chars) returned no result — "
                        "whole slice retryable (partial result discarded)",
                        i + 1, len(chunks), len(chunk),
                    )
                    if ingest_provider_configured(self.settings):
                        return EXTRACT_ERR_CALL_FAILED
                    return EXTRACT_ERR_NO_PROVIDER

                # Extract JSON from response — handle markdown fences and surrounding prose.
                # Uses the shared raw_decode-based extractor: a naive fence regex truncates
                # valid JSON at a ``` quoted inside a memory's content value.
                stripped = extract_json(raw)
                logger.debug("LLM raw (%d chars), extracted JSON (%d chars): %.300s",
                             len(raw), len(stripped), stripped)
                result = json.loads(stripped)
                # Unwrap: support {"memories": [...]}, {"memories": {"memories": [...]}}, bare list
                memories = result
                while isinstance(memories, dict) and "memories" in memories:
                    memories = memories["memories"]
                if isinstance(memories, list):
                    all_memories.extend(memories)

            return all_memories
        except LlmCancelledError:
            # A host cancellation (shutdown/stop) says NOTHING about this slice. Route it to
            # the provider-wide transient sentinel so _ingest_session requeues it (never counts
            # it toward the per-slice cap). ADR-0004 H1: a cancel must never burn a slice.
            return EXTRACT_ERR_CALL_FAILED
        except Exception as e:
            logger.warning("LLM extraction failed: %s", e)
            return (
                "LLM extraction failed. "
                "Pass pre-extracted memories via the 'memories' parameter instead."
            )

    def _canonical_feedback_reference(
        self, node_id: str, whisper_log_id: int | None
    ) -> tuple[str, str | None]:
        """Apply the node-reference rules to feedback. Returns (reference, refusal).

        Feedback reinforces a memory, so its reference follows the same rules as every
        other entry point: at least 8 characters, no pattern syntax, and never a guess
        between two memories. This runs before the feedback transaction opens because
        the resolver reads the file store, and taking the store's lock inside a
        database transaction would invert the order every writer uses.

        With a *whisper_log_id* the event itself names the memory, so the reference
        only has to be that id or a prefix of it at least 8 characters long; that check
        stays where the event is loaded. Without one, a prefix that names exactly one live memory is replaced by
        its Full id, so `whisper_log` is then matched exactly and feedback can never
        land on a different memory that merely shares the prefix. A prefix no live
        memory has is passed through for the legacy `whisper_log` lookup.
        """
        if not isinstance(node_id, str):
            return "", "The node reference must be a string. No feedback was recorded."
        reference = node_id.strip().lower()
        if not reference:
            return "", "The node reference is empty. No feedback was recorded."
        if whisper_log_id is None and len(reference) < SHORT_ID_LENGTH:
            return reference, (
                f"Node reference {reference} is too short to name one memory: "
                "use its Full id. No feedback was recorded."
            )
        if any(ch in PATTERN_CHARACTERS for ch in reference):
            return reference, f"No whisper_log entry found for node {reference}"
        if whisper_log_id is None and len(reference) < FULL_ID_LENGTH:
            resolution = self.resolve_node_reference(reference)
            if resolution.problem is not None:
                return reference, f"{resolution.problem} No feedback was recorded."
            if resolution.full_id is not None:
                reference = resolution.full_id
        return reference, None

    def _resolve_feedback_node_id(self, node_id: str) -> tuple[str | None, str | None]:
        """Resolve a feedback node ID against whisper_log.

        Whisper output exposes short 8-character IDs, but whisper_log stores
        full UUIDs. Accept an exact match first, then fall back to a unique
        prefix match so feedback works with whispered IDs.
        """
        exact = self.db.conn.execute(
            """
            SELECT node_id
            FROM whisper_log
            WHERE node_id = ?
            ORDER BY logged_at DESC, id DESC
            LIMIT 1
            """,
            (node_id,),
        ).fetchone()
        if exact is not None:
            return exact["node_id"], None

        if len(node_id) >= 36:
            return None, f"No whisper_log entry found for node {node_id}"

        matches = self.db.conn.execute(
            """
            SELECT node_id, MAX(logged_at) AS last_logged_at
            FROM whisper_log
            WHERE node_id LIKE ?
            GROUP BY node_id
            ORDER BY last_logged_at DESC
            LIMIT 2
            """,
            (node_id + "%",),
        ).fetchall()
        if not matches:
            return None, f"No whisper_log entry found for node {node_id}"
        if len(matches) > 1:
            matched = ", ".join(row["node_id"] for row in matches)
            return None, f"Ambiguous node ID prefix {node_id}; matched {matched}"
        return matches[0]["node_id"], None

    def _load_feedback_whisper_log_row(
        self,
        node_id: str,
        whisper_log_id: int | None,
    ) -> tuple[str | None, Any | None, str | None]:
        if whisper_log_id is not None:
            row = self.db.conn.execute(
                """
                SELECT
                    wl.id, wl.node_id,
                    COALESCE(re.prompt_vec, wl.prompt_vec) AS prompt_vec,
                    COALESCE(re.prompt_text, wl.prompt_text) AS prompt_text,
                    COALESCE(re.prompt_hash, wl.prompt_hash) AS prompt_hash,
                    COALESCE(re.session_id, wl.session_id) AS session_id,
                    COALESCE(re.space, wl.space) AS space
                FROM whisper_log wl
                LEFT JOIN retrieval_events re ON re.id = wl.retrieval_event_id
                WHERE wl.id = ?
                """,
                (whisper_log_id,),
            ).fetchone()
            if row is None:
                return None, None, f"No whisper_log entry found for whisper_log_id {whisper_log_id}"
            resolved_node_id = row["node_id"]
            # The event names the memory; the reference has to be that id or a prefix
            # of it long enough to be an alias.
            if not node_id or (
                node_id != resolved_node_id
                and not (
                    len(node_id) >= SHORT_ID_LENGTH
                    and resolved_node_id.startswith(node_id)
                )
            ):
                return (
                    None,
                    None,
                    f"whisper_log_id {whisper_log_id} belongs to node "
                    f"{resolved_node_id}, not {node_id}",
                )
            return resolved_node_id, row, None

        resolved_node_id, error = self._resolve_feedback_node_id(node_id)
        if error is not None:
            return None, None, error
        if resolved_node_id != node_id:
            # Matched by prefix. whisper_log only knows the memories that were surfaced,
            # so a prefix unique there can still be shared by a memory that was not —
            # and the agent may mean that one. Feedback reinforces, so it waits for an
            # alias that names one memory.
            try:
                self.graph.resolve_node(node_id)
            except UnresolvedNodeReference as exc:
                return None, None, f"{exc} No feedback was recorded."

        row = self.db.conn.execute(
            """
            SELECT
                wl.id, wl.node_id,
                COALESCE(re.prompt_vec, wl.prompt_vec) AS prompt_vec,
                COALESCE(re.prompt_text, wl.prompt_text) AS prompt_text,
                COALESCE(re.prompt_hash, wl.prompt_hash) AS prompt_hash,
                COALESCE(re.session_id, wl.session_id) AS session_id,
                COALESCE(re.space, wl.space) AS space
            FROM whisper_log wl
            LEFT JOIN retrieval_events re ON re.id = wl.retrieval_event_id
            WHERE wl.node_id = ?
            ORDER BY wl.logged_at DESC, wl.id DESC
            LIMIT 1
            """,
            (resolved_node_id,),
        ).fetchone()

        if row is None:
            return None, None, f"No whisper_log entry found for node {node_id}"
        return resolved_node_id, row, None

    def _claim_confirmed_use(
        self,
        conn,
        whisper_log_id: int | None,
        node_id: str,
        *,
        signal: int,
        source: str,
        strength: float,
        historical: bool = False,
    ) -> bool:
        """Take the at-most-once confirmed-use claim for one (event, node) pair.

        Returns True only for the caller that actually inserts the claim, so a
        whisper event reinforces at most once no matter how many qualified
        positives arrive, from how many sources, in what order.

        The claim is a durable monotonic latch, deliberately independent of
        affinity and signals. affinity is mutable — explicit feedback UPDATEs the
        single row per (node_id, whisper_log_id) — so deriving confirmation from
        it makes a +1/-1/+1 cycle confirm twice, and makes a pre-existing
        auto_heuristic row swallow a later qualified positive. The signals unique
        key omits polarity and is never updated, so deriving it from there makes
        -1 followed by +1 never confirm at all.

        Fail-closed: an unqualified signal, a source outside the allowlist, a
        missing whisper_log_id, or an event that was never injected claims
        nothing. was_injected = 1 is the provenance test: only a memory the
        agent actually saw can have been used. Historical held-back events have
        was_injected = 0, so feedback on them can be relevance evidence but is
        never use. The other two callers already satisfy this —
        _log_feedback_candidates hardcodes was_injected = 1 and the session
        watcher filters on it — so the condition costs them nothing.

        Enforced in SQL rather than by the caller so a future fourth caller
        cannot reopen the hole. changes() returns 0 both for a non-injected
        event and for an already-taken claim; both mean "do not reinforce".

        MUST be called inside the caller's transaction. Claiming after the
        mutator instead would let two concurrent confirmations both pass and
        both reinforce; @_serialized_memory_operation keeps the read-modify-write
        correct but cannot enforce once-per-event.

        Issue #272 admits auto_heuristic, but only above HEURISTIC_CONFIRM_FLOOR.
        submit_feedback needs no special case for it: feedback_strength maps that
        source to UNKNOWN (0.40), below the floor by construction, because a
        submit_feedback call carries no evidence of a verbatim match and so cannot
        earn a verbatim rung.
        """
        if whisper_log_id is None or signal != 1 or source not in _CONFIRMED_USE_SOURCES:
            return False
        # Issue #272: auto_heuristic confirms only on verbatim evidence. Scoped to that
        # one source deliberately: explicit (1.00) and implicit (0.80) clear the floor
        # anyway, and the judge's band starts at 0.82 — applying it to them would add a
        # second gate on paths that do not need one, and would couple the judge's band
        # to a constant it does not own. A low strength arriving on those sources means
        # the CALLER is wrong, and dropping the claim would hide that instead of failing.
        if source == "auto_heuristic" and strength < HEURISTIC_CONFIRM_FLOOR:
            return False
        # Issue #272 (council finding 1): a backfilled claim carries the EVENT's
        # clock, not the boot's — claimed_at drives last_accessed, last_review and
        # FSRS in _record_confirmed_use, so stamping datetime('now') would credit
        # 2-13 day old uses with recency they never earned. The truthful timestamp
        # comes from the very whisper_log row this INSERT already reads, and SQLite's
        # datetime() normalizes its Python-isoformat shape ('...T...+00:00') to the
        # same space-format UTC datetime('now') writes — the sweeper compares
        # claimed_at lexicographically (reinforcement_retry.py), so mixed shapes
        # would misorder. COALESCE: a malformed logged_at (datetime() -> NULL) falls
        # back to the boot clock rather than aborting the whole backfill transaction
        # (claimed_at is NOT NULL) or orphaning the signal forever (the cutoff
        # advances regardless). Live claims keep datetime('now'): their skew is
        # minutes, and their sources' semantics are not this fix's scope.
        conn.execute(
            """
            INSERT INTO confirmed_use_claims (whisper_log_id, node_id, claimed_at, state)
            SELECT wl.id, ?,
                   CASE WHEN ? THEN COALESCE(datetime(wl.logged_at), datetime('now'))
                        ELSE datetime('now') END,
                   'pending'
            FROM whisper_log wl
            WHERE wl.id = ? AND wl.was_injected = 1
            ON CONFLICT DO NOTHING
            """,
            (node_id, 1 if historical else 0, whisper_log_id),
        )
        return conn.execute("SELECT changes()").fetchone()[0] == 1

    def submit_feedback(
        self,
        node_id: str,
        signal: int,
        source: str = "explicit",
        whisper_log_id: int | None = None,
    ) -> str:
        """Record feedback while preventing retention from deleting its event."""
        node_id, refusal = self._canonical_feedback_reference(node_id, whisper_log_id)
        if refusal is not None:
            return refusal
        with self.db.transaction():
            resolved_node_id, became_confirmed, claimed_log_id, message = (
                self._submit_feedback_locked(
                    node_id=node_id,
                    signal=signal,
                    source=source,
                    whisper_log_id=whisper_log_id,
                )
            )
        # Reinforcement runs after the transaction commits: db.transaction() holds a
        # process-level lock for its whole body, and _record_confirmed_use does file
        # I/O. Calling it inside would also take db_lock before memory_lock, inverting
        # the order every serialized writer uses.
        #
        # Isolated, and never propagated. The affinity and signals rows are already
        # durably committed and the route returns this value straight to the caller,
        # so raising here would report a failure for evidence that was recorded. The
        # contract is at-most-once: the claim stays taken and
        # this reinforcement is simply lost, as a logged miss.
        #
        # claimed_log_id, not the whisper_log_id parameter (which may be None on the
        # legacy fallback path): the claim was taken on the id _submit_feedback_locked
        # resolved internally, and re-resolving here could pick a DIFFERENT event.
        # It cannot be None when became_confirmed is True — _claim_confirmed_use
        # returns False for a None id.
        if became_confirmed:
            try:
                self._record_confirmed_use(
                    resolved_node_id, whisper_log_id=claimed_log_id
                )
            except Exception:
                logger.exception(
                    "confirmed-use reinforcement failed for node %s", resolved_node_id
                )
        return message

    def _submit_feedback_locked(
        self,
        node_id: str,
        signal: int,
        source: str = "explicit",
        whisper_log_id: int | None = None,
    ) -> tuple[str | None, bool, int | None, str]:
        """Record explicit or implicit feedback signal for a whisper candidate.

        When *whisper_log_id* is supplied, feedback attaches to that exact
        whisper/recall event after verifying the event belongs to *node_id*.
        Without it, Ormah keeps the legacy compatibility fallback of using the
        most recent whisper_log row for the resolved node ID. That fallback is
        not exact and callers should pass whisper_log_id whenever it is shown.
        """
        resolved_node_id, row, error = self._load_feedback_whisper_log_row(
            node_id, whisper_log_id,
        )
        if error is not None:
            return None, False, None, error
        assert resolved_node_id is not None
        assert row is not None

        prompt_vec = row["prompt_vec"]
        prompt_text = row["prompt_text"]
        prompt_hash = row["prompt_hash"]
        session_id = row["session_id"]
        space = row["space"]
        whisper_log_id = row["id"]
        # Computed once and used twice: the claim's floor and the signals row must
        # agree by construction, not by two call sites happening to match.
        strength = signal_strength.feedback_strength(source, signal)

        with self.db.transaction() as conn:
            became_confirmed = self._claim_confirmed_use(
                conn,
                whisper_log_id,
                resolved_node_id,
                signal=signal,
                source=source,
                strength=strength,
            )
            conn.execute(
                """
                INSERT INTO affinity
                    (
                        prompt_vec, prompt_text, node_id, signal, source,
                        confirmed_at, space, session_id, whisper_log_id
                    )
                VALUES (?, ?, ?, ?, ?, datetime('now'), ?, ?, ?)
                ON CONFLICT DO NOTHING
                """,
                (
                    prompt_vec,
                    prompt_text,
                    resolved_node_id,
                    signal,
                    source,
                    space,
                    session_id,
                    whisper_log_id,
                ),
            )
            if source == "explicit":
                conn.execute(
                    """
                    UPDATE affinity
                    SET signal = ?, source = ?, confirmed_at = datetime('now')
                    WHERE node_id = ? AND whisper_log_id = ?
                    """,
                    (signal, source, resolved_node_id, whisper_log_id),
                )
            conn.execute(
                """
                INSERT INTO signals
                    (
                        whisper_log_id, node_id, signal_type, polarity, strength,
                        source, session_id, surface, space, prompt_hash, evidence, created
                    )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
                ON CONFLICT DO NOTHING
                """,
                (
                    whisper_log_id,
                    resolved_node_id,
                    "feedback_submitted",
                    signal,
                    strength,
                    source,
                    session_id,
                    "submit_feedback",
                    space,
                    prompt_hash,
                    json.dumps({"source": source}),
                ),
            )
            if source != "implicit":
                conn.execute(
                    """
                    UPDATE review_log SET answered = 1
                    WHERE id = (
                        SELECT id FROM review_log
                        WHERE node_id = ? AND answered = 0
                        ORDER BY surfaced_at DESC LIMIT 1
                    )
                    """,
                    (resolved_node_id,),
                )

        return (
            resolved_node_id,
            became_confirmed,
            whisper_log_id,
            f"Feedback recorded for node {resolved_node_id}",
        )

    def _is_duplicate_memory(self, content: str) -> bool:
        """Check if a very similar memory already exists using vector search."""
        try:
            from ormah.embeddings.encoder import get_encoder
            from ormah.embeddings.vector_store import VectorStore

            encoder = get_encoder(self.settings)
            vec_store = VectorStore(self.db)

            query_vec = encoder.encode(content)
            results = vec_store.search(query_vec, limit=1)

            if results and results[0]["similarity"] >= self.settings.auto_merge_threshold:
                return True
        except Exception as e:
            logger.debug("Dedup check failed: %s", e)

        return False

