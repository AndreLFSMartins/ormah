"""Session watcher — auto-ingest completed agent JSONL transcripts."""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from threading import Event, Lock, Thread, Timer

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from ormah import signal_strength
from ormah.background.ingest_spool import IngestSpool, root_key, spool_root
from ormah.background.llm_client import (
    cancel_active_llm_calls,
    ingest_provider_configured,
    resume_llm_adapters,
)
from ormah.engine.memory_engine import (
    EXTRACT_ERR_CALL_FAILED,
    EXTRACT_ERR_NO_PROVIDER,
    HEURISTIC_CONFIRM_FLOOR,
    MemoryEngine,
)
from ormah.text.tokens import distinctive_tokens
from ormah.transcript.parser import (
    TranscriptResult,
    TranscriptTurn,
    parse_transcript,
    should_rewind,
)

logger = logging.getLogger(__name__)


class IngestResult(Enum):
    """Why an ingest attempt did/didn't commit, so reconcile parks only files that cannot
    progress (corrupt / frozen safe boundary) and never parks transient external failures."""
    OK = "ok"                    # committed new content
    NO_PROGRESS = "no_progress"  # nothing new at the safe boundary, or unparseable (file's fault) -> park-eligible
    TRANSIENT = "transient"      # external failure (engine error) or defer -> retry, never park
    GONE = "gone"                # the transcript no longer exists -> deterministic, dead-letter


class ParkOutcome(Enum):
    """What _mark_frozen_prefix_parked actually did with a single stat(), decided INSIDE the
    method so the caller never needs (and must never take) a second, separately-timed
    path.exists() to classify the same moment (ADR-0004 Fix A, council R2)."""
    PARKED = "parked"  # a durable frozen_until fact is confirmed present for this examination
    GONE = "gone"       # FileNotFoundError at the re-stat -> deterministic, dead-letter
    RETRY = "retry"     # any other stat() failure, or the file changed identity under
                         # examination but still exists -> persisted-backoff retry

_STATE_FILENAME = ".session_watcher_state"
MAX_EXTRACT_FAILURES = 3  # per-slice extraction failures (provider present) before skipping it
_HEURISTIC_SOURCE = signal_strength.HEURISTIC_SOURCE
_LLM_JUDGE_SOURCE = signal_strength.LLM_JUDGE_SOURCE
_HEURISTIC_AFFINITY_SOURCE = "auto_heuristic"
_LLM_JUDGE_AFFINITY_SOURCE = "auto_llm_judge"
_DEFAULT_SESSION_WATCHER_DIR = Path("~/.claude/projects")
_CODEX_SESSION_WATCHER_DIR = Path("~/.codex/sessions")

_LLM_FEEDBACK_JUDGE_PROMPT = """\
You are judging retrieval feedback for Ormah, a memory system.

Given a user prompt, the assistant response, and memories that Ormah injected before the
assistant answered, decide whether each memory was actually useful retrieval context.

Verdicts:
- "used": the assistant response materially uses, cites, paraphrases, or relies on the memory.
- "irrelevant": the memory is clearly unrelated/noisy for this prompt and response.
- "uncertain": there is not enough evidence either way. Silence alone is uncertain, not irrelevant.

Rules:
- Do not mark a memory "used" just because it shares generic words with the response.
- Do not mark a memory "irrelevant" just because the assistant omitted it.
- Use "irrelevant" only when the memory is plainly off-topic for the user's prompt and answer.
- Prefer "uncertain" when the judgment is ambiguous.

Return strict JSON matching this shape:
{
  "verdicts": [
    {
      "whisper_log_id": 123,
      "verdict": "used|irrelevant|uncertain",
      "confidence": 0.0
    }
  ]
}
"""


def _normalise_text(text: str) -> str:
    """Lowercase text and collapse punctuation/whitespace for matching."""
    cleaned = re.sub(r"[^a-zA-Z0-9]+", " ", text.lower())
    return " ".join(cleaned.split())


def _assistant_response_after_prompt(
    turns: list[TranscriptTurn],
    prompt_text: str | None,
) -> str | None:
    """Return assistant text immediately following the matching user prompt."""
    if not prompt_text:
        return None

    wanted = _normalise_text(prompt_text)
    if not wanted:
        return None

    for idx, turn in enumerate(turns):
        if turn.role != "user" or _normalise_text(turn.text) != wanted:
            continue

        responses: list[str] = []
        for next_turn in turns[idx + 1:]:
            if next_turn.role == "user":
                break
            if next_turn.role == "assistant":
                responses.append(next_turn.text)
        return "\n\n".join(responses) if responses else None

    return None


# What follows the Short id in a Full id: the remaining four groups of the UUID.
_FULL_ID_TAIL = r"(-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})?"


def _node_usage_evidence(row, response_text: str) -> tuple[bool, float, dict]:
    """Detect whether an assistant response clearly referenced an injected memory."""
    response_norm = _normalise_text(response_text)
    response_tokens = distinctive_tokens(response_text, extra_stop_words={"memory", "ormah"})

    # Whispers now show the Full id, so a response that cites a memory carries it.
    # Older transcripts only ever saw the 8-character Short id, so that still counts,
    # as a fallback; the evidence keeps the "node_id" match and its "short_id" key.
    node_id = row["node_id"] or ""
    response_lower = response_text.lower()
    short_id = node_id[:8]
    if node_id and node_id.lower() in response_lower:
        return True, signal_strength.VERBATIM_NODE_ID, {
            "match": "node_id", "node_id": node_id, "short_id": short_id,
        }
    # A Short id that opens some other memory's Full id is that memory's citation, not
    # this one's: two memories can share the Short id, and crediting both would
    # reinforce the one the response never mentioned.
    if short_id and any(
        match.group(1) is None
        for match in re.finditer(
            re.escape(short_id.lower()) + _FULL_ID_TAIL, response_lower
        )
    ):
        return True, signal_strength.VERBATIM_NODE_ID, {"match": "node_id", "short_id": short_id}

    title = row["title"] or ""
    title_tokens = distinctive_tokens(title, extra_stop_words={"memory", "ormah"})
    title_norm = _normalise_text(title)
    if len(title_tokens) >= 2 and len(title_norm) >= 12 and title_norm in response_norm:
        return True, signal_strength.VERBATIM_TITLE, {"match": "title", "title": title}

    content = row["content"] or ""
    for sentence in re.split(r"[\n.!?]+", content):
        sentence = sentence.strip()
        if len(sentence) < 24:
            continue
        sentence_tokens = distinctive_tokens(sentence, extra_stop_words={"memory", "ormah"})
        sentence_norm = _normalise_text(sentence)
        if len(sentence_tokens) >= 4 and sentence_norm in response_norm:
            return True, signal_strength.VERBATIM_SENTENCE, {
                "match": "sentence",
                "text": sentence[:160],
            }

    node_tokens = distinctive_tokens(
        f"{title} {content}",
        extra_stop_words={"memory", "ormah"},
    )
    prompt_tokens = distinctive_tokens(row["prompt_text"] or "")
    candidate_tokens = node_tokens - prompt_tokens
    overlap = sorted(candidate_tokens & response_tokens)
    denominator = min(len(candidate_tokens), 12)
    overlap_ratio = (len(overlap) / denominator) if denominator else 0.0
    if len(overlap) >= 4 and overlap_ratio >= signal_strength.OVERLAP_GATE:
        # Round ONCE, then use that same value for both the strength and the evidence.
        # The #218 backfill recomputes strength from evidence, so a strength derived
        # from a more precise ratio than the one recorded makes the recompute perturb
        # a correct row instead of confirming it. The gate above still reads the raw
        # ratio, so which responses count as referenced is unchanged.
        recorded_ratio = round(overlap_ratio, 3)
        return True, signal_strength.token_overlap_strength(recorded_ratio), {
            "match": "token_overlap",
            "overlap": overlap[:12],
            "overlap_ratio": recorded_ratio,
        }

    return False, 0.0, {
        "match": "none",
        "overlap": overlap[:12],
        "overlap_ratio": round(overlap_ratio, 3),
    }


def _normalise_judge_verdict(raw: object) -> str:
    """Map loose LLM verdict labels to the canonical feedback verdicts."""
    value = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if value in {"used", "useful", "referenced", "positive", "relevant"}:
        return "used"
    if value in {
        "irrelevant",
        "clearly_irrelevant",
        "not_useful",
        "negative",
        "noisy",
        "noise",
    }:
        return "irrelevant"
    return "uncertain"


def _confidence(raw: object) -> float:
    """Parse and clamp an LLM confidence value into [0.0, 1.0]."""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, min(1.0, value))


def _llm_feedback_judge_response_format() -> dict:
    """Return the compact structured-output schema for whisper feedback judgments."""
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "whisper_feedback_verdicts",
            "strict": True,
            "schema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "verdicts": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "whisper_log_id": {"type": "integer"},
                                "verdict": {
                                    "type": "string",
                                    "enum": ["used", "irrelevant", "uncertain"],
                                },
                                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                            },
                            "required": ["whisper_log_id", "verdict", "confidence"],
                        },
                    },
                },
                "required": ["verdicts"],
            },
        },
    }


def _feedback_llm_judge_enabled(engine: MemoryEngine) -> bool:
    settings = engine.settings
    return bool(
        getattr(settings, "feedback_llm_judge_enabled", False)
        and getattr(settings, "llm_enabled", False)
    )


def _llm_judge_whisper_usage(
    engine: MemoryEngine,
    prompt_text: str,
    response_text: str,
    rows: list,
) -> dict[int, dict]:
    """Ask the configured LLM to judge ambiguous whisper usage for one turn."""
    if not rows:
        return {}

    from ormah.background.llm_client import extract_json, llm_generate

    candidates = [
        {
            "whisper_log_id": row["id"],
            "node_id": row["node_id"] or "",
            "title": row["title"] or "",
            "content": (row["content"] or "")[:1200],
        }
        for row in rows
    ]
    payload = {
        "user_prompt": (prompt_text or "")[:2500],
        "assistant_response": response_text[:5000],
        "memories": candidates,
    }
    prompt = (
        _LLM_FEEDBACK_JUDGE_PROMPT
        + "\n\nInput JSON:\n"
        + json.dumps(payload, ensure_ascii=False, indent=2)
    )

    raw = llm_generate(
        engine.settings,
        prompt,
        json_mode=True,
        response_format=_llm_feedback_judge_response_format(),
        temperature=0,
        max_tokens=512,
    )
    if raw is None:
        return {}

    try:
        parsed = json.loads(extract_json(raw))
    except (json.JSONDecodeError, TypeError, ValueError):
        logger.warning("LLM returned invalid JSON for feedback judgment")
        return {}

    verdicts = parsed.get("verdicts") if isinstance(parsed, dict) else parsed
    if not isinstance(verdicts, list):
        return {}

    judgments: dict[int, dict] = {}
    valid_ids = {int(row["id"]) for row in rows}
    for item in verdicts:
        if not isinstance(item, dict):
            continue
        raw_id = item.get("whisper_log_id", item.get("id"))
        try:
            whisper_log_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        if whisper_log_id not in valid_ids:
            continue

        verdict = _normalise_judge_verdict(item.get("verdict"))
        confidence = _confidence(item.get("confidence"))
        judgments[whisper_log_id] = {
            "verdict": verdict,
            "confidence": confidence,
            "reason": str(item.get("reason") or "")[:500],
        }

    return judgments


def _insert_usage_signal(
    conn,
    row,
    transcript: TranscriptResult,
    *,
    signal_type: str,
    polarity: int,
    strength: float,
    source: str,
    evidence: dict,
    created: str,
) -> int:
    conn.execute(
        """
        INSERT INTO signals
            (
                whisper_log_id, node_id, signal_type, polarity, strength,
                source, session_id, agent_id, surface, space, prompt_hash,
                evidence, created
            )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT DO NOTHING
        """,
        (
            row["id"],
            row["node_id"],
            signal_type,
            polarity,
            strength,
            source,
            row["session_id"],
            transcript.source,
            "transcript_watcher",
            row["space"],
            row["prompt_hash"],
            json.dumps(evidence, sort_keys=True),
            created,
        ),
    )
    return conn.execute("SELECT changes()").fetchone()[0]


def _insert_affinity(
    conn,
    row,
    *,
    signal: int,
    source: str,
    confirmed_at: str,
) -> None:
    conn.execute(
        """
        INSERT INTO affinity
            (
                prompt_vec, prompt_text, node_id, signal, source,
                confirmed_at, space, session_id, whisper_log_id
            )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT DO NOTHING
        """,
        (
            row["prompt_vec"],
            row["prompt_text"],
            row["node_id"],
            signal,
            source,
            confirmed_at,
            row["space"],
            row["session_id"],
            row["id"],
        ),
    )


def _record_whisper_usage_signals(
    engine: MemoryEngine,
    transcript: TranscriptResult,
    turns: list | None = None,
) -> int:
    """Mine transcript responses for clear usage of injected whisper memories.

    *turns* restricts mining to a subset of ``transcript.turns`` (e.g. only the
    closed/safe blocks of an active session, so a still-growing assistant response
    is not judged from a partial body). Defaults to all turns.
    """
    if turns is None:
        turns = transcript.turns
    llm_judge_enabled = _feedback_llm_judge_enabled(engine)
    rows = engine.db.conn.execute(
        """
        SELECT
            wl.id, wl.node_id,
            COALESCE(re.prompt_text, wl.prompt_text) AS prompt_text,
            COALESCE(re.prompt_hash, wl.prompt_hash) AS prompt_hash,
            COALESCE(re.prompt_vec, wl.prompt_vec) AS prompt_vec,
            COALESCE(re.session_id, wl.session_id) AS session_id,
            COALESCE(re.space, wl.space) AS space,
            n.title, n.content,
            (
                SELECT s.polarity FROM signals s
                WHERE s.whisper_log_id = wl.id
                  AND s.source = ?
                ORDER BY s.id DESC
                LIMIT 1
            ) AS heuristic_polarity,
            EXISTS (
                SELECT 1 FROM signals s
                WHERE s.whisper_log_id = wl.id
                  AND s.source = ?
            ) AS has_llm_judge,
            EXISTS (
                SELECT 1 FROM confirmed_use_claims c
                WHERE c.whisper_log_id = wl.id
                  AND c.node_id = wl.node_id
            ) AS already_confirmed
        FROM whisper_log wl
        LEFT JOIN retrieval_events re ON re.id = wl.retrieval_event_id
        JOIN nodes n ON n.id = wl.node_id
        WHERE wl.session_id = ?
          AND wl.was_injected = 1
        ORDER BY wl.logged_at ASC, wl.id ASC
        """,
        (_HEURISTIC_SOURCE, _LLM_JUDGE_SOURCE, transcript.session_id),
    ).fetchall()
    if not rows:
        return 0

    now_iso = datetime.now(UTC).isoformat()
    recorded = 0

    heuristic_records: list[dict] = []
    llm_groups: dict[tuple[str, str], list] = {}
    response_cache: dict[str, str | None] = {}
    for row in rows:
        prompt_text = row["prompt_text"] or ""
        if prompt_text not in response_cache:
            response_cache[prompt_text] = _assistant_response_after_prompt(
                turns,
                prompt_text,
            )
        response = response_cache[prompt_text]
        if response is None:
            continue

        heuristic_polarity = row["heuristic_polarity"]
        has_heuristic = heuristic_polarity is not None
        has_llm_judge = bool(row["has_llm_judge"])

        confirms = False
        if not has_heuristic:
            referenced, strength, evidence = _node_usage_evidence(row, response)
            signal_type = "whisper_referenced" if referenced else "whisper_unreferenced"
            polarity = 1 if referenced else 0
            # Issue #272: whether THIS hit will take the claim in the transaction below.
            # Not the same question as `referenced`: a token_overlap hit is referenced
            # but sits under the floor, so it confirms nothing.
            confirms = referenced and strength >= HEURISTIC_CONFIRM_FLOOR
            heuristic_records.append({
                "row": row,
                "signal_type": signal_type,
                "polarity": polarity,
                "strength": strength,
                "evidence": {
                    **evidence,
                    "detector": _HEURISTIC_SOURCE,
                    "response_chars": len(response),
                },
            })

        # Issue #272: suppress the judge only for an event that is already settled —
        # not for any heuristic sighting. A below-floor hit keeps the judge, which is
        # the only route left that can still confirm it.
        #
        # already_confirmed covers the two cases `confirms` cannot: a re-ingest, where
        # the strength is not in scope at all, and a positive submit_feedback through
        # MCP, which has_llm_judge is structurally blind to because it only sees this
        # watcher's own signal source (#220 contract 13a).
        settled = confirms or bool(row["already_confirmed"])
        if llm_judge_enabled and not has_llm_judge and not settled:
            llm_groups.setdefault((prompt_text, response), []).append(row)

    heuristic_confirmed_ids: list[tuple[int, str]] = []
    with engine.db.transaction() as conn:
        for record in heuristic_records:
            row = record["row"]
            recorded += _insert_usage_signal(
                conn,
                row,
                transcript,
                signal_type=record["signal_type"],
                polarity=record["polarity"],
                strength=record["strength"],
                source=_HEURISTIC_SOURCE,
                evidence=record["evidence"],
                created=now_iso,
            )
            if record["polarity"] == 1:
                _insert_affinity(
                    conn,
                    row,
                    signal=1,
                    source=_HEURISTIC_AFFINITY_SOURCE,
                    confirmed_at=now_iso,
                )
                # Issue #272: the same at-most-once claim the judge block takes. The
                # engine gates it on HEURISTIC_CONFIRM_FLOOR, so a token_overlap hit
                # records its evidence here and confirms nothing.
                #
                # _insert_affinity MUST stay above this call: the claim helper reads
                # changes(), so nothing may sit between its INSERT and that read.
                if engine._claim_confirmed_use(
                    conn,
                    row["id"],
                    row["node_id"],
                    signal=1,
                    source=_HEURISTIC_AFFINITY_SOURCE,
                    strength=record["strength"],
                ):
                    heuristic_confirmed_ids.append((row["id"], row["node_id"]))

    # Issue #272: reinforcement runs after the transaction commits — _record_confirmed_use
    # does file I/O, and calling it inside would hold the process-wide write lock across
    # N markdown saves and take db_lock before memory_lock, inverting the order every
    # serialized writer uses.
    #
    # This is deliberately NOT the judge's loop below: the `if not llm_groups: return`
    # that follows means the judge's loop never runs when there is nothing to judge —
    # which, since a confirming heuristic hit now suppresses the judge, is exactly the
    # case this loop exists for.
    #
    # Isolated per node: the signals and claims are already committed, so letting one
    # failure escape would abandon every later node with its claim taken and nothing to
    # retry it. At-most-once means a miss is logged, never raised.
    for whisper_log_id, node_id in heuristic_confirmed_ids:
        try:
            engine._record_confirmed_use(node_id, whisper_log_id=whisper_log_id)
        except Exception:
            logger.exception("confirmed-use reinforcement failed for node %s", node_id)

    if not llm_groups:
        return recorded

    judge_records: list[dict] = []
    min_confidence = getattr(engine.settings, "feedback_llm_judge_min_confidence", 0.75)
    for (prompt_text, response), group_rows in llm_groups.items():
        judgments = _llm_judge_whisper_usage(engine, prompt_text, response, group_rows)
        for row in group_rows:
            judgment = judgments.get(int(row["id"]))
            if judgment is None:
                continue

            verdict = judgment["verdict"]
            confidence = judgment["confidence"]
            promoted = confidence >= min_confidence and verdict in {"used", "irrelevant"}
            polarity = 0
            signal_type = "whisper_judged_uncertain"
            if promoted and verdict == "used":
                polarity = 1
                signal_type = "whisper_judged_used"
            elif promoted and verdict == "irrelevant":
                polarity = -1
                signal_type = "whisper_judged_irrelevant"

            judge_records.append({
                "row": row,
                "signal_type": signal_type,
                "polarity": polarity,
                "strength": signal_strength.judge_strength(
                    confidence, min_confidence, polarity
                ),
                "evidence": {
                    "detector": _LLM_JUDGE_SOURCE,
                    "verdict": verdict,
                    "confidence": confidence,
                    "min_confidence": min_confidence,
                    "reason": judgment["reason"],
                    "promoted": promoted,
                    "response_chars": len(response),
                },
            })

    confirmed_node_ids: list[tuple[int, str]] = []
    with engine.db.transaction() as conn:
        for record in judge_records:
            row = record["row"]
            recorded += _insert_usage_signal(
                conn,
                row,
                transcript,
                signal_type=record["signal_type"],
                polarity=record["polarity"],
                strength=record["strength"],
                source=_LLM_JUDGE_SOURCE,
                evidence=record["evidence"],
                created=now_iso,
            )
            if record["polarity"] in (1, -1):
                _insert_affinity(
                    conn,
                    row,
                    signal=record["polarity"],
                    source=_LLM_JUDGE_AFFINITY_SOURCE,
                    confirmed_at=now_iso,
                )
                # Issue #272: affinity is keyed unique on (node_id, whisper_log_id) and
                # _insert_affinity is ON CONFLICT DO NOTHING, so for an event the
                # heuristic block already wrote a +1 for, the INSERT above is a no-op.
                # Before this task that could not happen — a positive hit never reached
                # the judge — but Step 4 is what sends weak hits here, so without this
                # UPDATE an `irrelevant` verdict would be recorded in signals and
                # silently ignored by retrieval, which would keep consuming the +1.
                #
                # Same shape _submit_feedback_locked uses for explicit feedback
                # (memory_engine.py:2869-2877): INSERT ... DO NOTHING, then an UPDATE
                # scoped by source. Scoped to auto_heuristic ONLY — the judge outranks
                # the heuristic, and explicit feedback outranks the judge.
                conn.execute(
                    """
                    UPDATE affinity
                    SET signal = ?, source = ?, confirmed_at = ?
                    WHERE node_id = ?
                      AND whisper_log_id = ?
                      AND source = ?
                    """,
                    (
                        record["polarity"],
                        _LLM_JUDGE_AFFINITY_SOURCE,
                        now_iso,
                        row["node_id"],
                        row["id"],
                        _HEURISTIC_AFFINITY_SOURCE,
                    ),
                )
            # Issue #220: the same at-most-once claim submit_feedback takes, not a
            # parallel polarity check. has_llm_judge only sees this watcher's own
            # signal source, so it is blind to feedback submitted through MCP — the
            # claim is what makes one whisper event reinforce once across both
            # callers. Note _insert_affinity must run first: it reads changes()
            # nowhere, but the claim helper does, so nothing may sit between its
            # INSERT and its read.
            if engine._claim_confirmed_use(
                conn,
                row["id"],
                row["node_id"],
                signal=record["polarity"],
                source=_LLM_JUDGE_AFFINITY_SOURCE,
                strength=record["strength"],
            ):
                confirmed_node_ids.append((row["id"], row["node_id"]))

    # Issue #220: reinforcement runs after the transaction commits. db.transaction()
    # holds a process-level lock for its whole body and _record_confirmed_use writes
    # markdown to disk, so doing this inside would stall every writer in the process
    # for the length of N file saves — and would take db_lock before memory_lock,
    # inverting the order every serialized writer uses.
    #
    # Each node is isolated: the signals and claims above are already committed, so
    # letting one node's failure escape would abort the ingest slice, skip every later
    # node, and leave both has_llm_judge set and the claims taken — nothing would ever
    # retry them. Failures here are logged, never raised. This is the at-most-once
    # contract.
    for whisper_log_id, node_id in confirmed_node_ids:
        try:
            engine._record_confirmed_use(node_id, whisper_log_id=whisper_log_id)
        except Exception:
            logger.exception("confirmed-use reinforcement failed for node %s", node_id)

    return recorded


def _is_subagent_transcript(path: Path) -> bool:
    """True for subagent transcripts (Claude Code writes them under ``<uuid>/subagents/``).

    Skipped for cost and redundancy, not for low value: a subagent transcript is large
    (often ~10x a normal session), so ingesting one would burn many extraction calls, and
    its deliverable already reaches the store through the parent session's tool-result — only
    the intermediate tool-call noise is dropped. Matches a ``subagents`` segment at any depth
    so nested layouts are covered too.
    """
    return "subagents" in path.parts


def _space_from_encoded_dir(dirname: str) -> str | None:
    """Extract project space from an encoded transcript directory name.

    Claude Code uses paths like ``-Users-johndoe-Projects-ormah``.
    The current compatibility strategy uses the last ``-`` segment as
    the project name; future transcript sources should provide their
    own space strategy before reaching the watcher.
    Leading ``-`` is stripped before splitting.
    """
    stripped = dirname.lstrip("-")
    if not stripped:
        return None
    parts = stripped.split("-")
    return parts[-1] if parts else None


def _resolve_transcript_session_id(
    engine: MemoryEngine,
    path: Path,
    parsed_session_id: str,
    source: str,
) -> str:
    """Resolve source-specific transcript filenames back to hook session ids.

    Claude Code transcript filenames are the session id. Codex rollout filenames can embed
    the hook session id inside a longer filename, so use recent whisper_log rows to recover
    the id that was used when whispers were injected.
    """
    if not parsed_session_id:
        return parsed_session_id

    exact = engine.db.conn.execute(
        "SELECT 1 FROM whisper_log WHERE session_id = ? LIMIT 1",
        (parsed_session_id,),
    ).fetchone()
    if exact is not None:
        return parsed_session_id

    if source != "codex":
        return parsed_session_id

    row = engine.db.conn.execute(
        """
        SELECT session_id
        FROM whisper_log
        WHERE session_id IS NOT NULL
          AND session_id != ''
          AND length(session_id) >= 6
          AND ? LIKE '%' || session_id || '%'
        ORDER BY length(session_id) DESC, logged_at DESC, id DESC
        LIMIT 1
        """,
        (path.name,),
    ).fetchone()
    return row["session_id"] if row is not None else parsed_session_id


def _space_from_whisper_log(engine: MemoryEngine, session_id: str) -> str | None:
    """Return the most recent non-empty space logged for a whisper session."""
    if not session_id:
        return None

    row = engine.db.conn.execute(
        """
        SELECT space
        FROM whisper_log
        WHERE session_id = ?
          AND space IS NOT NULL
          AND space != ''
        ORDER BY logged_at DESC, id DESC
        LIMIT 1
        """,
        (session_id,),
    ).fetchone()
    return row["space"] if row is not None else None


def _space_for_transcript(
    engine: MemoryEngine,
    path: Path,
    result: TranscriptResult,
) -> str | None:
    """Choose the project space for a parsed transcript."""
    logged_space = _space_from_whisper_log(engine, result.session_id)
    if logged_space:
        return logged_space

    if result.source == "claude_code":
        return _space_from_encoded_dir(path.parent.name)

    return None


def _expand_watch_dir(path: Path) -> Path:
    return Path(path).expanduser().resolve()


def _default_acceptance_roots() -> list[Path]:
    """The standard hook locations a nudge may target regardless of discovery config.

    Patchable (council R10/D8): a nudge is an explicit user request, so a path under the
    default Claude or Codex root is accepted even when a custom ``session_watcher_dir``
    replaced the discovery defaults — otherwise every ``~/.codex/sessions`` transcript
    would get a permanent 422. Tests patch this to ``[]`` so the suite never builds watches
    over the real ``~/.claude`` / ``~/.codex`` on a dev machine.
    """
    return [
        _expand_watch_dir(_DEFAULT_SESSION_WATCHER_DIR),
        _expand_watch_dir(_CODEX_SESSION_WATCHER_DIR),
    ]


def _configured_watch_roots(settings) -> list[Path]:
    """Discovery roots for the current settings, WITHOUT an ``exists()`` filter (council
    R4/R5), so an absent configured dir still yields a handler and a later nudge for a
    transcript under it is accepted instead of 422'd forever."""
    primary = _expand_watch_dir(settings.session_watcher_dir)
    roots = [primary]
    if primary == _expand_watch_dir(_DEFAULT_SESSION_WATCHER_DIR):
        roots.append(_expand_watch_dir(_CODEX_SESSION_WATCHER_DIR))
    return roots


def _is_nested_or_equal(a: Path, b: Path) -> bool:
    """True when ``a`` is ``b`` or lives inside ``b``."""
    return a == b or b in a.parents


def _resolve_acceptance_roots(settings) -> list[tuple[Path, bool]]:
    """Return ``(root, discover)`` for every root a nudge may target.

    Separate "where I discover" from "what I accept" (council R10/R11):
      - Discovery roots (``_configured_watch_roots``) get an Observer and a reconcile sweep,
        but only while ``session_watcher_enabled`` is true.
      - Acceptance roots = discovery ∪ the default Claude/Codex roots. Every acceptance root
        gets a handler + spool so ``/ingest/nudge`` can be honoured, but an acceptance-only
        root is never swept (``discover=False``) — sweeping it would ingest transcripts under
        a directory the user deliberately swapped out.

    Roots are deduplicated by resolved path, and any root nested under (or containing) a root
    already kept is collapsed away, so one transcript can never get two cursors — the ADR's
    single-cursor invariant. Discovery roots are considered first so they win the collapse
    and keep their ``discover`` flag.
    """
    enabled = bool(settings.session_watcher_enabled)
    discovery = _configured_watch_roots(settings)
    discovery_set = set(discovery)
    ordered = discovery + [r for r in _default_acceptance_roots() if r not in discovery_set]

    kept: list[tuple[Path, bool]] = []
    for root in ordered:
        if any(
            _is_nested_or_equal(root, k) or _is_nested_or_equal(k, root) for k, _ in kept
        ):
            continue
        kept.append((root, enabled and root in discovery_set))
    return kept


def _file_hash(path: Path) -> str:
    """Return SHA-256 hex digest of a file's contents."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_state(watch_dir: Path) -> dict:
    """Load persisted state for the watch directory."""
    state_path = watch_dir / _STATE_FILENAME
    if state_path.exists():
        try:
            return json.loads(state_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            logger.warning("Corrupted session watcher state file %s, starting fresh", state_path)
    return {}


def _save_state(watch_dir: Path, state: dict) -> None:
    """Persist state atomically — a torn ``write_text`` would discard every cursor in this
    dir (``_load_state`` treats corrupt JSON as "start fresh"), and with an always-on worker
    a concurrent reader is the norm, not the exception (measured: 7081 torn reads on a direct
    write vs 0 via ``os.replace``). Stage in a per-pid tmp file, fsync it, then rename it into
    place; fsync the directory so the rename itself survives a crash."""
    state_path = watch_dir / _STATE_FILENAME
    tmp = state_path.with_suffix(state_path.suffix + f".tmp{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, state_path)
    with contextlib.suppress(OSError):  # durability of the rename itself, best-effort
        dir_fd = os.open(state_path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


def _commit_state(
    state: dict, rel: str, entry: dict, state_lock, watch_dir: Path,
    *, allow_rewind: bool = False,
) -> None:
    """Write one state entry and persist, honoring the optional cross-thread lock.

    Monotonic invariant (#154): ``end_offset`` never moves backward. The read-clamp-
    write sequence is ONE critical section — a stale read outside the lock would let
    two writers interleave a higher then a lower offset and persist the retreat anyway
    (council R1). Only the offset field is clamped — the rest of the entry
    (extract_fail_count, skipped_slices…) always persists, so a refused retreat can
    never lose the failure/quarantine trail (council-pr I1). Callers with a LEGITIMATE
    retreat (file shrank; deliberate backfill) opt in with ``allow_rewind=True``.
    Threat model: same-path concurrent writers do not exist in-process — _run_job
    serializes per path via _ingesting_guard — so the clamp is a backstop against
    LOGIC bugs (a code path that computes a lower offset), not a substitute for that
    ownership. Cross-PROCESS writers are NOT covered (threading.Lock is per-process)
    — the pre-existing #150-class spool limitation, unchanged here.
    """
    def _clamp_and_save() -> None:
        committed = entry
        if not allow_rewind:
            current = (state.get(rel) or {}).get("end_offset")
            new = entry.get("end_offset")
            if current is not None and new is not None and new < current:
                logger.warning(
                    "Session watcher refusing cursor retreat for %s: %d -> %d (clamped)",
                    rel, current, new,
                )
                committed = {**entry, "end_offset": current}
        # Persist FIRST, publish SECOND (council R2, codex): if _save_state raises, the
        # shared in-memory dict must not already claim the new cursor — a requeued job
        # would look consumed while disk kept the old offset, and a restart would undo
        # a supposedly durable commit.
        snapshot = dict(state)
        snapshot[rel] = committed
        _save_state(watch_dir, snapshot)
        state[rel] = committed

    if state_lock is not None:
        with state_lock:
            _clamp_and_save()
    else:
        _clamp_and_save()


def _frozen_unchanged(entry: dict, st: os.stat_result) -> bool:
    """True when this file is still EXACTLY the one the freeze examined, so re-selecting it
    would reproduce the same dead-letter and nothing else.

    Identity, not a ceiling. Council round 1 killed the first draft (`frozen_until >= size`):
    it also skipped a file that shrank, so a rotated transcript was suppressed forever and the
    shrink reset became unreachable through either producer. Any change — growth, shrink,
    replacement at the same byte count — re-selects.

    Two explicit escapes, both defence-in-depth rather than load-bearing today:
    - ``shrink_pending``: the two-tick shrink gate is mid-confirmation; dropping the file from
      the sweep now would strand the marker, exactly as the arm above this one already guards.
    - a cursor above EOF: the file shrank relative to the stored cursor, which is the state the
      shrink gate exists to resolve, so it must not be suppressed here.

    Neither escape is reachable as the producers stand: any size change makes the ceiling
    conjunct below false first, and ``reconcile``'s own arm skips a cursor-above-EOF entry
    before this predicate is consulted. They are kept so a future reordering of the arms
    cannot silently turn suppression into a trap -- not because they fire today.
    """
    if entry.get("shrink_pending"):
        return False
    if (entry.get("end_offset") or 0) > st.st_size:
        return False
    return (
        (entry.get("frozen_until") or 0) == st.st_size
        and entry.get("frozen_ino") == st.st_ino
        and entry.get("frozen_mtime_ns") == st.st_mtime_ns
        # ...and ctime, because the three above are not byte identity (council-pr R2, codex):
        # an in-place rewrite of the SAME length keeps the inode and size, and utime puts
        # mtime_ns back, so newly closed turns would be suppressed forever. The kernel bumps
        # ctime on any inode change and userspace cannot set it, so it survives exactly the
        # tampering mtime does not. Upstream accepts this hole on the grounds that closing it
        # means hashing every consumed file each tick -- a false choice: this is one stat
        # field. Where ctime is unreliable the predicate simply returns False more often,
        # which costs one extra job and never suppresses a file it should not.
        and entry.get("frozen_ctime_ns") == st.st_ctime_ns
    )


def _should_flush(is_idle: bool, capped: bool) -> bool:
    """A Batch closes once idle, or once the parser filled a full batch.

    Gating on ``capped`` (not a length comparison) matters: break-before capping guarantees a
    multi-turn slice's committed conversation stays BELOW the budget, so a threshold comparison
    would never fire for the common multi-turn case. ``capped`` is the parser's own "a full
    batch is ready, more closed content remains" signal, and it now covers BOTH budgets
    (conversation length and raw span) — the gate does not care which one bound.
    """
    return is_idle or capped


def _ingest_session(
    engine: MemoryEngine,
    path: Path,
    state: dict,
    watch_dir: Path,
    min_turns: int,
    idle_threshold: float = 600.0,
    flush_chars: int = 60000,
    max_raw_bytes: int | None = None,
    on_defer_active=None,
    state_lock=None,
    boundary: int | None = None,
    force_flush: bool = False,
) -> IngestResult:
    """Ingest a single JSONL session transcript if changed.

    ``boundary`` is the accepted EOF the drain forwards from the spool job (ADR-0004 Task 3).
    When present it does two narrow things, and nothing else: (1) it is an absolute
    ``stop_offset`` ceiling passed to EVERY parse in this lane — the happy path, the
    orphan-recovery rewind probe, and the rewind re-parse — so ingestion never reads past the
    bytes the nudge measured (PreCompact nudges a LIVE, still-growing session); (2) it
    FORCE-FLUSHES, bypassing ONLY the idle-threshold and the ``min_turns`` gate, so a short
    just-ended session is not stranded. It must NOT touch the safe-boundary rule or any
    cap/quarantine rule: an ended session is final, but a response still being written must
    never be split from its prompt.

    Returns:
        IngestResult.OK         — new content was committed.
        IngestResult.NO_PROGRESS — nothing to commit at the safe boundary (file is frozen,
                                   corrupt, or already fully consumed). The drain completes an
                                   empty delta, or dead-letters an idle file whose bytes never
                                   reach a safe boundary.
        IngestResult.TRANSIENT  — external failure (engine error, in-flight defer, or below
                                   min_turns while active); the drain requeues with backoff.
    """
    if _is_subagent_transcript(path):
        return IngestResult.NO_PROGRESS
    rel = str(path.relative_to(watch_dir))

    try:
        h = _file_hash(path)
    except FileNotFoundError:
        # Deterministic, not external: no retry can bring a deleted transcript back, and
        # classing it "external" is what retried 8 jobs into the backoff overflow.
        logger.info("Transcript no longer exists, dead-lettering: %s", path)
        return IngestResult.GONE
    except OSError as e:
        logger.warning("Cannot read %s: %s", path, e)
        return IngestResult.TRANSIENT
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        logger.info("Transcript no longer exists, dead-lettering: %s", path)
        return IngestResult.GONE
    except OSError as e:
        logger.warning("Cannot stat %s: %s", path, e)
        return IngestResult.TRANSIENT

    # Incremental: only parse the turns appended since the last ingest.
    existing = state.get(rel)
    prev_offset = existing.get("end_offset", 0) if existing else 0
    # Skip an unchanged file only if the previous ingest already consumed it whole. A stored
    # offset behind EOF means a pending tail or a legacy mid-response cursor still to process,
    # which must be re-parsed (so recovery can run) even when the hash is unchanged. The
    # shrink_pending exemption (task 4) matters for the marker-CLEARING tick below: once a
    # truncated file is restored, hash and offset can both coincide with this pre-shrink
    # observation again, which would otherwise return here before the marker is ever
    # cleared -- stranding the reconcile predicate's shrink_pending bypass open forever.
    if (
        existing
        and existing.get("hash") == h
        and prev_offset >= size
        and not existing.get("shrink_pending")
    ):
        return IngestResult.NO_PROGRESS
    if prev_offset > size:
        # File shrank (compaction/rewrite). A single stat() cannot tell a real shrink from
        # an in-place editor's truncate-then-rewrite window (milliseconds) -- task 4, council-
        # pr M: durably publishing end_offset=0 from ONE observation let a transient
        # truncation re-ingest the whole file the moment the writer finished restoring it.
        # Require the shrink to be observed on a SECOND, independent tick (separated by a
        # reconcile interval of minutes, which cannot fit inside that window) before it is
        # trusted durably.
        marker = (existing or {}).get("shrink_pending")
        # `not marker` (never `marker is None`): a falsy-but-present marker must also take
        # the re-arm branch below, not the confirmed-reset one -- the reconcile predicate
        # and the clearing branch already key off truthiness, and drifting from that here
        # would let an edge-case falsy marker confirm on its very first observation.
        if not marker or marker.get("size") != size:
            # Tick 1 (no marker yet), OR a marker IS present but recorded a DIFFERENT size
            # than this observation: two independent transient truncations of different
            # sizes must not confirm each other (review follow-up, Change 3) -- that would
            # durably reset on a coincidence of "shrunk twice", not "shrunk the same way
            # twice". Re-arm with THIS observation's size/timestamp and wait for it, in
            # turn, to be confirmed. This does not catch two same-size independent
            # truncations (a stricter identity check would need file content, not just
            # size) -- accepted, since the primary defense is the multi-order-of-magnitude
            # gap between a millisecond truncate-then-rewrite window and the multi-second
            # spool backoff (or reconcile interval) separating any two observations.
            #
            # Persist WITHOUT touching hash or end_offset. If this tick stored the NEW
            # (shrunk-file) hash instead, a later confirming tick -- where the file is
            # STILL shrunk, so prev_offset >= size still holds -- would see that hash match
            # too and hit the early-return guard above before ever reaching this branch,
            # deadlocking the marker permanently. Leaving hash at its old value keeps the
            # two hashes distinct until the confirmed reset below actually commits the new
            # one.
            pending_entry = dict(existing or {})
            pending_entry["shrink_pending"] = {
                "size": size, "at": datetime.now(UTC).isoformat(),
            }
            _commit_state(state, rel, pending_entry, state_lock, watch_dir)
            return IngestResult.NO_PROGRESS
        # Tick 2: the SAME shrink confirmed on a second, independent observation (marker
        # present AND its recorded size matches this tick's) -> durable reset.
        # The ONLY legitimate cursor retreat: the old offset no longer exists in the file.
        # Without this opt-in the monotonic clamp would freeze the cursor above EOF and
        # reconcile would drop the file from the sweep forever. Persist the reset NOW
        # (council C2): if this very tick finds no safe boundary (malformed/unclosed
        # rewrite), _ingest_session returns NO_PROGRESS without any further commit, the
        # durable cursor stays at 0 (not above EOF), and reconcile re-selects it normally on
        # the next sweep. This reset commit runs BEFORE any quarantine/fail/happy-path commit
        # later in THIS SAME tick (trap 2): once 0 is published, none of those later commits
        # can be a retreat, so none of them needs (or may re-acquire) allow_rewind.
        prev_offset = 0
        reset_entry = dict(existing or {})
        reset_entry.update({"hash": h, "end_offset": 0})
        reset_entry.pop("shrink_pending", None)
        # The frozen fact belongs to the file that was rotated away. Left in place it would
        # describe a file that no longer exists and the producer gates would act on it
        # (ADR-0004, 2026-08-12).
        for _k in ("frozen_until", "frozen_ino", "frozen_mtime_ns", "frozen_ctime_ns"):
            reset_entry.pop(_k, None)
        _commit_state(state, rel, reset_entry, state_lock, watch_dir, allow_rewind=True)
        existing = state.get(rel)
    elif existing and existing.get("shrink_pending"):
        # File is no longer shrunk relative to the stored cursor, but a marker survives:
        # the transient-truncation case this two-tick gate exists to catch. The old cursor
        # was valid all along -- clear the marker (persisted, so it does not strand the
        # reconcile predicate's bypass open forever) and continue normally; end_offset is
        # untouched (no retreat here, so no allow_rewind is needed for this commit).
        cleared_entry = dict(existing)
        cleared_entry.pop("shrink_pending", None)
        _commit_state(state, rel, cleared_entry, state_lock, watch_dir)
        existing = state.get(rel)

    # Two INDEPENDENT effects of a nudge, decoupled (council-pr F3): the `boundary`
    # stop_offset ceiling applies to EVERY producer's job (never read past accepted bytes),
    # but the FORCE-FLUSH intent (bypass idle + min_turns) belongs ONLY to an explicit nudge.
    # Deriving force_flush from `boundary is not None` leaked the bypass to Observer/reconcile
    # jobs (which also carry a boundary), fragmenting active sessions. The caller now passes
    # force_flush from the job's reason; boundary keeps pinning the ceiling for all jobs.
    abandon_range: tuple[int, int] | None = None
    # Durable pre-rewind cursor for the failure-counter key (council R1, Cursor). Re-pointed
    # to the true pre-rewind offset inside the orphan-recovery branch below, before that
    # branch zeroes prev_offset — so a clamped fail-path entry stays consistent with the
    # cursor the invariant refuses to retreat.
    fail_key_offset = prev_offset
    try:
        result = parse_transcript(
            path, start_offset=prev_offset, max_conversation_chars=flush_chars,
            max_raw_bytes=max_raw_bytes, stop_offset=boundary,
        )
        if should_rewind(result, prev_offset):
            # Orphan with NO forward progress: a genuine cursor left mid-response by an
            # older version. Re-parse the whole file so the dropped tail is re-paired with
            # its prompt. With forward progress the orphan is a false positive (ADR-0003,
            # #149): the fragment is dropped and the cursor advances — rewinding there
            # would re-ingest the whole file on every tick forever.
            original_offset = prev_offset
            fail_key_offset = original_offset
            logger.info("Session watcher recovering legacy mid-response cursor for %s", rel)
            prev_offset = 0
            # Uncapped probe: decide progress on the true whole-file boundary. A capped
            # re-parse can stop before the parked cursor even when recoverable closed
            # content exists past it, which would mis-park a recoverable file forever.
            # The stop_offset ceiling still applies: the recovery path must honour the same
            # accepted boundary as the happy path, or it becomes the consent leak.
            result = parse_transcript(path, start_offset=0, stop_offset=boundary)
            if result.safe_end_offset <= original_offset:
                # The rewind itself made no progress: the "orphan" tail is a still-open
                # in-flight response, not a recoverable one. ADR-0003: a no-progress
                # transcript parks, it does not re-extract the closed prefix every tick.
                return IngestResult.NO_PROGRESS
            # Abandonment target (council R2/R3): the probe's CLOSED-turn boundary.
            # Line-aligned by construction and never past the accepted stop_offset —
            # unlike raw min(size, boundary) (mid-write boundary can bisect a record)
            # or end_offset (f.tell() can overrun the ceiling on a straddling record).
            probe_safe_end = result.safe_end_offset
            # There is something to recover: drain capped as usual so the ingest slice
            # honours flush_chars; later ticks continue incrementally from the new cursor.
            result = parse_transcript(
                path, start_offset=0, max_conversation_chars=flush_chars,
                max_raw_bytes=max_raw_bytes, stop_offset=boundary,
            )
            if result.safe_end_offset <= original_offset:
                # The capped drain cannot get PAST the original cursor in one slice.
                # Committing it would move the cursor backward; later ticks would climb
                # back to the orphan and rewind again — a permanent re-extraction loop
                # (#154 above-flush_bytes class, measured at 5,342 re-ingests of one
                # file). A bare NO_PROGRESS is no better: _run_job would treat the idle
                # unsafe tail as frozen and bump the cursor to EOF by SIDE EFFECT, with
                # no loss record (council R1). Abandon EXPLICITLY: decided here, but
                # COMMITTED below, outside this try — a storage error must surface as
                # itself, never as a fake parse failure -> NO_PROGRESS (council R3).
                #
                # This range can never hold a completed user<->assistant pair (verified
                # against parser.py): _would_overshoot() only refuses a candidate close
                # once something is already safe (_safe_len > 0), so a byte cap can never
                # suppress the FIRST close, and both close sites (a new user-turn boundary
                # and a terminal assistant record) require it. So if any user turn followed
                # by a terminal assistant existed past the cursor, the from-cursor parse
                # above would already have closed there and should_rewind() could not have
                # fired. Reaching this branch means it did not -- the whole [original_offset,
                # probe_safe_end) span is the tail of the ONE still-open leading response
                # (possibly a multi-record tool chain) that the uncapped probe finally closed
                # once replayed from 0 with its true prompt back in view. That is why the
                # write-off is bounded to ~1 KB in practice, not a whole conversation -- and
                # why a future change to should_rewind or to these close sites could silently
                # widen it.
                abandon_range = (original_offset, probe_safe_end)
    except FileNotFoundError:
        # The parser re-reads the file, so it can vanish after the hash/stat above. Without
        # this clause the generic handler below returns NO_PROGRESS, and the drain COMPLETES
        # the job -- erasing it with no dead-letter record at all.
        logger.info("Transcript vanished mid-parse, dead-lettering: %s", path)
        return IngestResult.GONE
    except Exception as e:  # noqa: BLE001 - transcript parsers can raise provider-specific errors
        logger.warning("Session transcript parse error for %s: %s", path, e)
        return IngestResult.NO_PROGRESS

    if abandon_range is not None:
        abandon_from, abandon_to = abandon_range
        if abandon_to <= abandon_from:
            return IngestResult.NO_PROGRESS  # nothing safely closed past the cursor
        skip_entry = dict(existing or {})
        skipped_slices = list(skip_entry.get("skipped_slices", []))
        skipped_slices.append({
            "start": abandon_from,
            "end": abandon_to,
            "source_hash": h,
            "reason": "orphan_above_cap",
            "at": datetime.now(UTC).isoformat(),
        })
        skip_entry.update({
            "hash": h,
            "end_offset": abandon_to,
            "skipped_slices": skipped_slices,
        })
        skip_entry.pop("extract_fail_offset", None)
        skip_entry.pop("extract_fail_count", None)
        _commit_state(state, rel, skip_entry, state_lock, watch_dir)
        logger.error(
            "Session watcher ABANDONING above-cap orphan recovery for %s: "
            "cursor %d->%d, %d bytes recorded in skipped_slices "
            "(observable data loss)",
            rel, abandon_from, abandon_to, abandon_to - abandon_from,
        )
        return IngestResult.OK

    # Commit only the "safe" payload — the closed boundary, content proven complete by a
    # terminal stop_reason (Claude Code), a Codex task_complete event, or a following user
    # turn. This never splits a multi-record response from its prompt. A trailing block
    # with no completion signal yet is genuinely in-flight and is held back; once it
    # completes the file changes and the next parse picks it up. (A response left forever
    # in-flight — a process killed mid-turn — is intentionally never ingested.)
    payload_offset = result.safe_end_offset
    payload_conversation = result.safe_conversation
    payload_users = result.safe_user_turn_count
    payload_turns = result.safe_turns

    # When the file looks idle/finished, commit whatever is closed even below flush_chars,
    # so a short finished session is not stranded.
    try:
        age = time.time() - path.stat().st_mtime
    except OSError:
        age = idle_threshold + 1  # treat unstatable file as idle
    is_idle = age > idle_threshold

    # Salience: don't extract from a below-threshold window unless the session is finished (idle).
    # A short but complete session is still captured; a short ACTIVE window defers to accumulate.
    # A nudge force-flushes: a SessionEnd/PreCompact on a short session is an explicit ask, so
    # the min_turns accumulation gate does not apply.
    if not is_idle and not force_flush and payload_users < min_turns:
        if on_defer_active is not None:
            on_defer_active()
        return IngestResult.TRANSIENT

    # Nothing new to commit at the closed boundary.
    if payload_offset <= prev_offset:
        # Active session with appended-but-unclosed content (a still-streaming response):
        # schedule a retry so the turn is committed once it completes.
        if not is_idle and result.end_offset > prev_offset and on_defer_active is not None:
            on_defer_active()
            return IngestResult.TRANSIENT  # will grow; retry, never park
        return IngestResult.NO_PROGRESS   # idle/frozen safe boundary -> park-eligible

    # Batch gate: flush once idle, or once the parser filled a full flush_chars batch
    # (result.capped). Below that, defer so a Batch accumulates instead of round-tripping
    # the LLM per turn. A nudge force-flushes past this too: it authorised these exact bytes.
    if not force_flush and not _should_flush(is_idle, result.capped):
        if on_defer_active is not None:
            on_defer_active()  # schedule a retry so the tail is not lost
        return IngestResult.TRANSIENT

    result.session_id = _resolve_transcript_session_id(
        engine,
        path,
        result.session_id,
        result.source,
    )
    space = _space_for_transcript(engine, path, result)
    signals_recorded = _record_whisper_usage_signals(engine, result, turns=payload_turns)

    provider_on = ingest_provider_configured(engine.settings)

    def _record_extract_failure(reason: str) -> IngestResult:
        """Per-slice failure cap: a deterministically un-processable slice would otherwise pin the
        byte-cursor forever (every retry re-parses the same slice, re-fails, never advances). Count
        failures at this offset (persisted, so it survives restarts); once capped, SKIP the slice
        forward and record the loss durably (not just a log line) so it can be replayed. Shared by
        the extract-error-string path and the ingest-exception path so a deterministic non-string
        failure cannot pin the cursor either (council-pr I1)."""
        fail_count = (
            existing.get("extract_fail_count", 0) + 1
            if existing and existing.get("extract_fail_offset") == fail_key_offset
            else 1
        )
        if fail_count >= MAX_EXTRACT_FAILURES:
            skip_entry = dict(existing or {})
            skipped_slices = list(skip_entry.get("skipped_slices", []))
            skipped_slices.append({
                # council C2: the durable pre-rewind cursor, not the transient zeroed
                # prev_offset — otherwise a rewind quarantine records [0, payload_offset)
                # and the deferred backfill would replay already-ingested history.
                "start": fail_key_offset,
                "end": payload_offset,
                "source_hash": h,
                "reason": reason,
                "at": datetime.now(UTC).isoformat(),
            })
            skip_entry.update({
                "hash": h,
                "end_offset": payload_offset,  # advance past the toxic slice
                "last_ingested": datetime.now(UTC).isoformat(),
                "session_id": result.session_id,
                "source": result.source,
                "space": space,
                "skipped_slices": skipped_slices,
            })
            skip_entry.pop("extract_fail_offset", None)
            skip_entry.pop("extract_fail_count", None)
            _commit_state(state, rel, skip_entry, state_lock, watch_dir)
            logger.error(
                "Session watcher SKIPPING un-processable slice for %s after %d failures (%s): "
                "cursor %d->%d, %d chars dropped (observable data loss)",
                rel, fail_count, reason, fail_key_offset, payload_offset,
                payload_offset - fail_key_offset,
            )
            # The cursor advanced -> progress, like a successful empty extraction. If more
            # closed content remains past this slice, drain it now instead of waiting for the
            # next reconcile tick (mirror the success path below).
            if result.capped and on_defer_active is not None:
                on_defer_active()
            return IngestResult.OK
        # Not yet capped: persist the counter (cursor stays) and retry.
        fail_entry = dict(existing or {})
        fail_entry.update({
            # fail_key_offset, not prev_offset: outside a rewind they're equal; inside
            # one, fail_key_offset is the durable pre-rewind cursor (== current), so this
            # is exactly what the monotonic clamp would restore -- writing it directly
            # means the clamp never has to act, and its own backstop warning (a LOGIC-bug
            # signal) never fires on this intended path.
            "hash": h,
            "end_offset": fail_key_offset,
            "extract_fail_offset": fail_key_offset,
            "extract_fail_count": fail_count,
        })
        _commit_state(state, rel, fail_entry, state_lock, watch_dir)
        return IngestResult.TRANSIENT

    try:
        ingested = engine.ingest_conversation(
            content=payload_conversation,
            space=space,
            agent_id=result.source,
            extra_tags=["session-transcript"],
        )
    except sqlite3.OperationalError as e:
        # A locked DB (WAL contention with the background scheduler) or a transient disk error is
        # RETRYABLE — it resolves on a later tick. Never count it toward the cap: doing so would
        # permanently skip a slice that would have committed once the lock cleared (council-pr H2).
        # Some OperationalErrors are deterministic (a broken schema) — treating those as transient
        # too is deliberate (council-pr M): a broken DB should stall LOUDLY (a warning every tick,
        # no data loss), never silently skip data the way capping would. Loud stall > silent loss.
        logger.warning("Session watcher transient storage error for %s: %s", path, e)
        return IngestResult.TRANSIENT
    except OSError as e:
        # Filesystem-level transient failure — same reasoning as the SQLite lock above.
        logger.warning("Session watcher transient I/O error for %s: %s", path, e)
        return IngestResult.TRANSIENT
    except Exception as e:  # noqa: BLE001 - engine providers surface heterogeneous failures
        logger.warning("Session watcher ingestion error for %s: %s", path, e)
        # A DETERMINISTIC exception (e.g. a memory whose content always breaks a write) would pin
        # the cursor forever, re-calling the LLM every tick — count it toward the per-slice cap so
        # it skips after MAX_EXTRACT_FAILURES. Transient storage/IO errors are handled above and
        # never reach here. Reaching here means extraction produced memories -> provider on (I1).
        if not provider_on:
            return IngestResult.TRANSIENT
        return _record_extract_failure("ingest_exception_x3")

    if isinstance(ingested, str):
        # Provider-wide failures — no provider, or the LLM call itself failed (binary missing, auth,
        # network, timeout -> raw is None) — resolve when the provider recovers, so they must NEVER
        # burn the slice. Counting them would skip every slice during an outage after the cap = mass
        # silent loss (council-pr H1). Only a SLICE-SPECIFIC failure (the LLM responded but its
        # content was unparseable/invalid) is deterministic and counts toward the per-slice cap —
        # this is the class that caused the original 1393x loop (a parse failure), still guarded.
        if ingested in (EXTRACT_ERR_NO_PROVIDER, EXTRACT_ERR_CALL_FAILED):
            logger.warning("Session watcher extraction deferred (provider-wide) for %s: %s",
                           path, ingested)
            return IngestResult.TRANSIENT
        logger.warning("Session watcher ingestion failed (slice-specific) for %s: %s", path, ingested)
        return _record_extract_failure("extract_failed_x3")

    count = len(ingested) if isinstance(ingested, list) else 0

    new_node_ids = [m["node_id"] for m in ingested] if isinstance(ingested, list) else []
    # prev_offset == 0 means a fresh/whole re-ingest; don't carry stale cumulative
    # turns or node_ids forward (the new ingest re-covers them).
    carry = existing and prev_offset > 0
    prev_node_ids = existing.get("node_ids", []) if carry else []
    prev_turns = existing.get("user_turns", 0) if carry else 0

    # Carry forward durable state (esp. skipped_slices — the quarantine trail) when advancing
    # incrementally. Building the entry from scratch wiped skipped_slices, so the first successful
    # slice after a capped one destroyed the durable loss record (council-pr C1). A fresh whole
    # re-ingest (prev_offset == 0, carry False) legitimately starts clean — those byte ranges are
    # being re-read, so any prior quarantine of them is stale.
    entry = dict(existing) if carry else {}
    entry.update({
        "hash": h,
        "end_offset": payload_offset,
        "last_ingested": datetime.now(UTC).isoformat(),
        "session_id": result.session_id,
        "source": result.source,
        "space": space,
        "user_turns": prev_turns + payload_users,
        "node_ids": prev_node_ids + new_node_ids,
        "signals_recorded": signals_recorded,
    })
    entry.pop("extract_fail_offset", None)  # a success at this offset clears the retry counter
    entry.pop("extract_fail_count", None)
    # A successful ingest un-freezes the file: the fact described a parse that closed nothing,
    # and this one closed something. Keeping it would leave a stale ceiling on a healthy entry.
    for _k in ("frozen_until", "frozen_ino", "frozen_mtime_ns", "frozen_ctime_ns"):
        entry.pop(_k, None)
    _commit_state(state, rel, entry, state_lock, watch_dir)

    logger.info(
        "Session watcher ingested %s (%d new turns, %d memories extracted, %d signals recorded)",
        rel, payload_users, count, signals_recorded,
    )
    if result.capped and on_defer_active is not None:
        # The parse stopped at the byte cap with more closed content past payload_offset —
        # retrigger the retry timer so the next slice drains promptly instead of waiting
        # for the next file-append event or reconcile tick.
        on_defer_active()
    return IngestResult.OK


class SessionHandler(FileSystemEventHandler):
    """Watches for .jsonl file create/modify events with debouncing."""

    def __init__(
        self,
        engine: MemoryEngine,
        watch_dir: Path,
        debounce_seconds: float,
        min_turns: int,
        idle_threshold: float = 600.0,
        lookback_hours: int = 72,
        retry_seconds: float = 30.0,
        flush_chars: int = 60000,
        max_raw_bytes: int | None = None,
        stop_event: Event | None = None,
        spool: "IngestSpool | None" = None,
    ) -> None:
        self.engine = engine
        self.watch_dir = watch_dir
        self.debounce_seconds = debounce_seconds
        self.min_turns = min_turns
        self.idle_threshold = idle_threshold
        self.lookback_hours = lookback_hours
        self.retry_seconds = retry_seconds
        self.flush_chars = flush_chars
        self.max_raw_bytes = max_raw_bytes
        self.spool = spool
        self._state = _load_state(watch_dir)
        self._timers: dict[str, Timer] = {}
        self._ingesting: set[str] = set()
        self._lock = Lock()
        self._state_lock = Lock()
        self._stop_event = stop_event or Event()
        # Always-on drain worker (ADR-0004): one serial consumer owns _ingesting and the
        # state lock; producers (Observer, reconcile, /ingest/nudge) only enqueue.
        self._wake = Event()
        self._drain_thread: Thread | None = None
        self._idle_poll_seconds = 2.0  # belt-and-braces: covers any missed wake() signal
        # Idle-branch recover() only reclaims running/ claims older than this, so it never
        # steals a legitimately in-flight claim or races a fresh requeue's two-copy window
        # (council-pr R3 F3). Longer than any healthy _run_job extraction; orphans are rare.
        self._recover_stale_seconds = 60.0

    # --- Producer side: the Observer debounces file events into the spool -----------------

    def _schedule_enqueue(self, path: Path) -> None:
        """Debounce a file event, then ENQUEUE (never ingest) so the single drain owns
        extraction. The debounce belongs here — on the producer — not on the drain."""
        if self._stop_event.is_set() or self.spool is None:
            return
        key = str(path)
        with self._lock:
            if self._stop_event.is_set():
                return
            if key in self._timers:
                self._timers[key].cancel()
            timer = Timer(self.debounce_seconds, self._enqueue_path, args=(path, "observer"))
            timer.daemon = True
            self._timers[key] = timer
            timer.start()

    def _enqueue_path(self, path: Path, reason: str) -> None:
        """Enqueue the file at its current EOF and wake the drain. The claim/dedup is the
        spool's; a boundary already queued is never lowered (Task 1)."""
        with self._lock:
            self._timers.pop(str(path), None)
        if self._stop_event.is_set() or self.spool is None:
            return
        try:
            st = path.stat()
        except OSError:
            return
        # Frozen and byte-for-byte unchanged -> the last parse of this file closed nothing,
        # and this event would only reproduce that dead-letter. BOTH producer lanes carry the
        # gate: suppressing only the sweep would trade a growing failed/ for a hot enqueue
        # loop here (ADR-0004, 2026-08-12). The predicate is _frozen_unchanged, shared with
        # reconcile — never a second copy, which is how the two would drift apart.
        try:
            rel = str(path.relative_to(self.watch_dir))
        except ValueError:
            rel = None      # outside this watch -- no state to consult, enqueue as before
        if rel is not None and _frozen_unchanged(self._state.get(rel, {}), st):
            return
        # force_flush=False: the Observer/idle-retry lane is discovery, never an explicit ask;
        # it must respect min_turns/idle so an active session is not fragmented (council-pr R2).
        self.spool.enqueue(path, boundary=st.st_size, reason=reason, force_flush=False)
        self.wake()

    # --- Consumer side: the one serial drain thread ---------------------------------------

    def start_drain(self) -> None:
        """Start the always-on drain worker. Call after ``spool.recover()``."""
        self._drain_thread = Thread(
            target=self._drain_forever, daemon=True,
            name=f"ingest-drain-{self.watch_dir.name}",
        )
        self._drain_thread.start()

    def wake(self) -> None:
        """Signal that the spool has work. Never blocks — the request path calls this."""
        self._wake.set()

    def join_drain(self, timeout: float | None = None) -> None:
        if self._drain_thread is not None:
            self._drain_thread.join(timeout)

    def drain_alive(self) -> bool:
        """True while the drain thread is still running (ADR-0004 slice 2 shutdown fence)."""
        return self._drain_thread is not None and self._drain_thread.is_alive()

    def _drain_forever(self) -> None:
        while not self._stop_event.is_set():
            try:
                job = self.spool.claim_next()
            except Exception as e:  # a broken spool must not kill the worker
                logger.warning("Ingest drain claim error on %s: %s", self.watch_dir, e)
                job = None
            if job is None:
                # council-pr R2 F1: a job orphaned in running/ (a requeue that itself failed on
                # an FS fault, below) is invisible to claim_next, which scans only pending/, and
                # startup recover() will not run again until the NEXT restart. Sweep STALE
                # running/ claims back to pending/ here so they self-heal live. Age-gated
                # (council-pr R3 F3): only claims older than _recover_stale_seconds are reclaimed,
                # so this never steals a legitimately in-flight claim (another process sharing the
                # spool, #150) nor races a fresh requeue's sub-ms two-copy window. recover()
                # no-ops on an empty running/ (the steady state) -- a cheap listdir per idle tick.
                with contextlib.suppress(Exception):
                    self.spool.recover(min_age_seconds=self._recover_stale_seconds)
                self._wake.wait(timeout=self._idle_poll_seconds)
                self._wake.clear()
                continue
            try:
                self._run_job(job)
            except Exception as e:  # one bad job must not kill the worker
                logger.warning("Ingest drain run error on %s: %s", self.watch_dir, e)
                # council-pr F2: the job was already claimed into running/ by claim_next.
                # An unexpected error here (OSError from _commit_state/complete, an
                # _ingest_session raise, ...) would otherwise strand it in running/ until the
                # NEXT restart's recover() -- the live drain only scans pending/. Requeue it
                # as an EXTERNAL failure (persisted backoff), retried forever, never
                # dead-lettered (H1: an unexpected error is treated as transient). Guard the
                # double-dispose: if _run_job already completed/requeued the job its running/
                # file is gone, so resurrecting it would duplicate-extract -- skip then. A
                # requeue that itself raises must not kill the worker either.
                with contextlib.suppress(Exception):
                    if job._file.exists():
                        self.spool.requeue(job, failure_class="external")

    @contextlib.contextmanager
    def _ingesting_guard(self, path: Path):
        """The single in-flight marker, so ``in_flight_count`` (shutdown drain) sees the
        one running extraction and ``stop_session_watcher`` waits it out."""
        key = str(path)
        with self._lock:
            self._ingesting.add(key)
        try:
            yield
        finally:
            with self._lock:
                self._ingesting.discard(key)

    def _run_job(self, job) -> None:
        """The ONE place a transcript is ingested. Owns the guard and the state lock, so
        there is exactly one writer per path and one writer of the cursor regardless of how
        many producers enqueued it."""
        if self._stop_event.is_set():
            # Shutting down: refuse before touching the engine (use-after-close guard, #52).
            # The job stays claimed in running/ and spool.recover() requeues it next start.
            return
        path = job.path
        rel = str(path.relative_to(self.watch_dir))
        # Force-flush is the explicit nudge's intent, persisted on the job and read back here
        # -- NEVER re-derived from job.reason (council-pr R2 F4: deriving it from a shared
        # "drain" reason force-flushed every producer's capped remainder, including Observer's).
        # Observer and reconcile jobs pass the boundary CEILING but do NOT force-flush, so an
        # active, below-min_turns session keeps accumulating instead of fragmenting per event.
        force_flush = job.force_flush
        with self._ingesting_guard(path):
            result = _ingest_session(
                self.engine, path, self._state, self.watch_dir, self.min_turns,
                idle_threshold=self.idle_threshold, flush_chars=self.flush_chars,
                max_raw_bytes=self.max_raw_bytes,
                boundary=job.boundary, force_flush=force_flush, state_lock=self._state_lock,
            )
        if result is IngestResult.GONE:
            # Deterministic failure class -> requeue dead-letters it at once, keeping the
            # job payload in failed/ as a record. Never retried: the file is gone.
            self.spool.requeue(job, failure_class="transcript_deleted")
            return
        if result is IngestResult.TRANSIENT:
            # External failure class -> retried forever with persisted backoff, never
            # dead-lettered: an outage must not discard accepted work (ADR-0004 H1).
            self.spool.requeue(job, failure_class="external")
            return
        if result is IngestResult.OK:
            if (self._state.get(rel, {}).get("end_offset") or 0) < job.boundary:
                # Capped batch: the boundary is not drained yet. ENQUEUE the remainder
                # FIRST, COMPLETE SECOND (council R12) — the reverse order loses the intent
                # if the process dies between the two calls; a duplicate job is a no-op.
                # The continuation INHERITS this job's force_flush (council-pr R2 F4): an
                # Observer's remainder stays non-forcing, a nudge's remainder stays forcing.
                self.spool.enqueue(
                    path, boundary=job.boundary, reason="drain", force_flush=job.force_flush
                )
            self.spool.complete(job)
            return
        # NO_PROGRESS: the closed delta at the safe boundary is empty.
        examined = self._idle_with_unsafe_tail(path, rel, job.boundary)
        if examined is not None:
            outcome = self._mark_frozen_prefix_parked(
                path, rel, job.boundary, examined=examined
            )
            # ADR-0004 Fix A (council R1/R2): dispatch on the ParkOutcome ALONE, return in
            # every branch. Never re-check path.exists() here -- that reintroduced the race
            # R2 found (a recreate between two separately-timed checks could still reach the
            # unconditional complete() below this whole block).
            if outcome is ParkOutcome.PARKED:
                # The suppression fact IS the durable record now (Fix B). Treating a
                # confirmed park as a spool-level failure was pure noise once frozen_until
                # already stopped the hot re-enqueue loop and already guaranteed
                # reprocessing on growth -- 96% of this dead-letter class was the normal
                # end-of-session path, not a real loss (measured 2026-07-27). complete()
                # removes the job; the log line is the cheap substitute for the operational
                # signal `grep no_safe_boundary failed/*.error` used to give.
                logger.info(
                    "Parked %s at frozen_until=%s (no safe boundary yet)",
                    rel, self._state.get(rel, {}).get("frozen_until"),
                )
                self.spool.complete(job)
                return
            if outcome is ParkOutcome.GONE:
                # Same disposition the existing `if not path.exists()` guard a few lines
                # below already gives every other NO_PROGRESS path that finds the file
                # missing -- reusing its failure class, not duplicating its call.
                self.spool.requeue(job, failure_class="transcript_deleted")
                return
            # ParkOutcome.RETRY: transient stat() failure, or changed identity but still
            # present. Persisted-backoff retry -- identical to the shrink_pending race a few
            # lines below, for the identical acceptance-only-root reason: nothing else would
            # ever re-select the file on its own.
            self.spool.requeue(job, failure_class="external")
            return
        if self._state.get(rel, {}).get("shrink_pending"):
            # Task 4 review follow-up: tick 1 of the shrink gate returns NO_PROGRESS with
            # no guaranteed second observation -- an acceptance-only root (`discover=False`
            # on SessionWatch; run_session_reconcile only sweeps `if w.discover`) is NEVER
            # reconciled, so `complete`-ing this job would strand the marker (and the
            # cursor above EOF) forever if no further nudge ever arrives for this path.
            # requeue(..., failure_class="external") gives it the spool's own persisted
            # exponential backoff instead (starts at 2s), so tick 2 is reachable through
            # the spool alone. This narrows the two-observation separation from a
            # reconcile interval (minutes) to a spool backoff (seconds) -- still orders of
            # magnitude past the millisecond truncate-then-rewrite window the gate exists
            # to defend against, so the guarantee is worth more than the shorter gap.
            self.spool.requeue(job, failure_class="external")
            return
        if not path.exists():
            # A transcript that vanished after _ingest_session returned still arrives here as
            # NO_PROGRESS: _idle_with_unsafe_tail swallows the ENOENT in both its stat and its
            # parse and returns False. Completing would erase the job with no record.
            # Deliberately a guard on the FINAL disposition rather than a classifier inside the
            # predicate: it catches ANY route that reaches complete() with the transcript gone,
            # including interleavings nobody has enumerated yet.
            self.spool.requeue(job, failure_class="transcript_deleted")
            return
        self.spool.complete(job)

    def _idle_with_unsafe_tail(
        self, path: Path, rel: str, boundary: int | None = None
    ) -> os.stat_result | None:
        """The stat of an idle file that has bytes past the cursor yet closes nothing there
        (a single unterminated turn), or None. Returning the STAT rather than a bool is what
        lets the caller prove the parked file is the file that was parsed — see
        _mark_frozen_prefix_parked (council round 2, codex).

        Non-idle files keep being retried (re-enqueued as they grow); an unparseable/empty
        delta is the file's own fault.

        The parse honours the accepted ``boundary`` as a ``stop_offset`` ceiling (council-pr
        F1): a still-growing session can have bytes past the boundary that the nudge never
        accepted, and examining them here would decide "frozen" on unaccepted content."""
        try:
            st = path.stat()
        except OSError:
            return None
        if time.time() - st.st_mtime <= self.idle_threshold:
            return None
        cursor = self._state.get(rel, {}).get("end_offset") or 0
        if st.st_size <= cursor:
            return None
        try:
            parsed = parse_transcript(path, start_offset=cursor, stop_offset=boundary)
        except Exception:
            return None
        return st if parsed.safe_end_offset <= cursor else None

    def _mark_frozen_prefix_parked(
        self, path: Path, rel: str, boundary: int | None = None,
        *, examined: os.stat_result,
    ) -> ParkOutcome:
        """Record that this file closed nothing up to ``boundary`` — WITHOUT moving the
        cursor (ADR-0004, 2026-08-12).

        The predecessor (`_mark_frozen_prefix_consumed`) expressed "stop re-selecting this"
        by advancing ``end_offset``, which claims bytes nothing ingested. Measured on the
        live Beta: 75 state entries whose cursor had been advanced with nothing ingested,
        68 transcripts still on disk, and a whole-file parse closes recoverable content in
        14 of them. Suppression of selection is never expressed by moving the cursor.

        ``frozen_until`` means: the last examination of this file, up to byte N, closed
        nothing; do not re-select it while the file is still exactly the one examined. It is
        not a progress offset. Monotonic — a stale or out-of-order job carrying a LOWER
        boundary must not lower the ceiling, which would re-open the ratchet this method
        exists to stop. NEVER past the accepted ``boundary`` (council-pr F1): bytes above it
        were never accepted, so a later, higher nudge must still be able to examine them.

        ``frozen_ino``/``frozen_mtime_ns``/``frozen_ctime_ns`` describe the file the
        examination actually read. ``ctime`` is there because the other two are not byte
        identity (council-pr R2, codex): an in-place rewrite of the same length keeps the
        inode and size, and ``utime`` puts ``mtime_ns`` back. The kernel bumps ``ctime`` on
        any inode change and userspace cannot set it. A
        ceiling alone cannot express "unchanged": a rotation to a size at or below it, or a
        same-size replacement, would otherwise be suppressed forever (council round 1,
        both peers). Identity is what the producers compare; the ceiling only bounds it.

        ``examined`` is the stat ``_idle_with_unsafe_tail`` used. Re-stating here and
        refusing on any difference closes a TOCTOU that would be worse than the one this
        change removes (council round 2, codex, high): a rotation landing between the
        examination and this call would record the REPLACEMENT's identity, and both
        producers would then classify a file nobody has ever parsed as frozen-and-unchanged.
        Writing no fact is always safe — the file is simply re-selected.

        The monotonic rule applies to the CEILING only. Identity always converges (council
        round 2, cursor, high): after a same-size replacement the producers correctly
        re-open, the drain freezes again at the same ``target``, and an early return that
        skipped the identity write would leave the stale identity in place forever — every
        sweep re-selecting, re-dead-lettering, growing ``failed/`` without bound.

        And monotonicity holds only WITHIN one identity (council round 3, both peers, the
        single finding of that round). A ceiling belonging to a different file is not a
        ratchet guard, it is a lie: file A frozen at 1000, replaced by an unparseable B of
        size 500, would keep 1000, and ``frozen_until == st_size`` could never be true again.
        That identity is (inode, mtime_ns, **and a ceiling that fits this size**) —
        council-pr R1 (codex) showed the first two are not enough. "Same inode and same
        mtime means the same bytes" reads like a theorem and is not one: an in-place
        ``truncate`` keeps the inode, and ``utime`` (or rsync --times, or an editor
        preserving timestamps) restores the mtime, so a 4000-byte file shrunk to 500 kept
        its 4000 ceiling and could never re-arm. ``ceiling <= st.st_size`` is therefore a
        guard, not a consequence — the round-3 test could not reach this because it
        replaces the file, which changes the inode.

        Returns a ParkOutcome, decided from the single stat() this method takes (ADR-0004
        Fix A, council R1/R2): PARKED only after a successful ``_commit_state`` write, so the
        frozen_until fact is durable on disk BY CONSTRUCTION when the call returns -- never
        by trusting ``self._state`` alone. An earlier version short-circuited on an "already
        recorded, identically" equality check against ``self._state`` and returned PARKED
        without writing; that was removed (council-pr R1, codex) because in-memory state is
        loaded once at handler construction and never re-read, so it can outlive an
        externally destroyed or rolled-back state file, silently claiming a fact that no
        longer exists on disk. GONE when the file did not exist at that stat
        (FileNotFoundError specifically); RETRY for any other stat() failure or an identity
        mismatch against examined (the file changed between the examination and this re-stat,
        but still exists). A caller must dispatch on this value and return in every branch --
        never re-derive disposition from a fresh path.exists() afterward, which would reopen
        the exact race this return value exists to close.
        """
        try:
            st = path.stat()
        except FileNotFoundError:
            return ParkOutcome.GONE
        except OSError:
            return ParkOutcome.RETRY
        if (st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size) != (
            examined.st_ino, examined.st_mtime_ns, examined.st_ctime_ns, examined.st_size
        ):
            return ParkOutcome.RETRY  # changed under examination, still exists -- never park
                                       # a file nobody parsed at this boundary
        target = min(boundary, st.st_size) if boundary is not None else st.st_size
        entry = dict(self._state.get(rel, {}))
        same_file = (
            entry.get("frozen_ino") == st.st_ino
            and entry.get("frozen_mtime_ns") == st.st_mtime_ns
            and entry.get("frozen_ctime_ns") == st.st_ctime_ns
            # ...and the stored ceiling can actually belong to a file THIS size. An in-place
            # truncate keeps the inode, and a writer that restores the timestamp keeps
            # st_mtime_ns, so (ino, mtime) alone would call a shrunk file the same file and
            # keep the larger ceiling -- after which `frozen_until == st_size` can never hold
            # and every sweep re-selects it (council-pr R1, codex).
            and (entry.get("frozen_until") or 0) <= st.st_size
        )
        # Never lower the ceiling for the SAME file (an out-of-order job would re-open the
        # ratchet); always take the new one for a different file.
        ceiling = max(target, entry.get("frozen_until") or 0) if same_file else target
        entry["frozen_until"] = ceiling
        entry["frozen_ino"] = st.st_ino
        entry["frozen_mtime_ns"] = st.st_mtime_ns
        entry["frozen_ctime_ns"] = st.st_ctime_ns
        _commit_state(self._state, rel, entry, self._state_lock, self.watch_dir)
        return ParkOutcome.PARKED

    def cancel_pending_timers(self) -> None:
        """Cancel debounce/retry timers that have not fired yet (shutdown)."""
        with self._lock:
            for timer in self._timers.values():
                timer.cancel()
            self._timers.clear()

    def in_flight_count(self) -> int:
        """Number of ingests that have claimed a file and not yet released it."""
        with self._lock:
            return len(self._ingesting)

    def reconcile(self) -> int:
        """Disk-truth safety net, now a PRODUCER: ENQUEUE (never ingest) transcripts the
        live FSEvents path dropped, so the one serial drain still owns extraction.

        A stat-only scan finds files that still need work — never-seen (within lookback) or a
        state cursor behind EOF — and enqueues at most
        ``session_watcher_reconcile_max_per_tick`` of them, OLDEST-first by mtime (D3: the
        producer-side cap preserves both the per-tick budget and the no-starvation guard; the
        serial drain paces consumption, this cap paces production so one sweep of a 10k-file
        backlog cannot enqueue 10k jobs at once). ``enqueue`` is idempotent per (path,
        boundary), so re-sweeping a still-pending file is a no-op. Returns the number enqueued.

        Gated by the caller on the per-watch ``discover`` flag — an acceptance-only root is
        never swept.
        """
        if self.spool is None:
            return 0
        cutoff = time.time() - (self.lookback_hours * 3600) if self.lookback_hours > 0 else 0
        cap = self.engine.settings.session_watcher_reconcile_max_per_tick
        candidates: list[tuple[float, Path, int]] = []
        for jsonl_file in self.watch_dir.rglob("*.jsonl"):
            if _is_subagent_transcript(jsonl_file):
                continue
            try:
                st = jsonl_file.stat()
            except OSError:
                continue
            rel = str(jsonl_file.relative_to(self.watch_dir))
            entry = self._state.get(rel)
            if entry is None:
                # Never-seen: mirror the lookback catch-up rules below.
                if self.lookback_hours < 0:
                    continue  # catch-up disabled -> skip never-seen files
                if cutoff > 0 and st.st_mtime < cutoff:
                    continue
            elif (entry.get("end_offset") or 0) >= st.st_size and not entry.get(
                "shrink_pending"
            ):
                # Fully consumed -> skip cheaply. EXCEPT a shrink_pending entry (task 4):
                # between tick 1 and tick 2 the durable cursor is still above EOF -- skipping
                # here would drop the file from the sweep and tick 2 would never arrive,
                # stranding the marker itself.
                #
                # `>=`, not `==`: a cursor ABOVE EOF is skipped here, so the shrink gate is
                # reachable only through the Observer. That is a real defect -- and upstream
                # uses `==` -- but flipping it needs a bound this codebase does not have
                # (upstream pairs `==` with a `_reconcile_attempts` retry park; here nothing
                # stops a cursor-above-EOF file whose content is unchanged). Measured on the
                # live Beta 2026-08-12: 3 such entries would re-enqueue forever and 13 more
                # would re-ingest 59 MB from offset 0. Tracked separately; not ADR-0004's.
                continue
            elif _frozen_unchanged(entry, st):
                # Frozen and byte-for-byte the file that was examined: re-selecting it would
                # reproduce the same dead-letter and nothing else (ADR-0004, 2026-08-12).
                # A SEPARATE arm on purpose: the one above carries the shrink_pending
                # exception, and folding two independent gates into one expression ties them
                # together.
                continue
            # else: seen with cursor behind EOF -> pending/failed tail (or a grown file).
            candidates.append((st.st_mtime, jsonl_file, st.st_size))
        # Oldest-first: the longest-waiting transcript is enqueued before newer ones, so a
        # steady drip of fresh files cannot indefinitely defer an older one past the cap.
        candidates.sort(key=lambda t: t[0])
        enqueued = 0
        for _mtime, jsonl_file, size in candidates[:cap]:
            # force_flush=False: reconcile is a disk-truth safety net, not an explicit ask --
            # it must respect min_turns/idle so it never fragments an active session (R2 F4).
            self.spool.enqueue(jsonl_file, boundary=size, reason="reconcile", force_flush=False)
            enqueued += 1
        if enqueued:
            self.wake()
            logger.info(
                "Session watcher reconcile enqueued %d transcript(s) the live path missed",
                enqueued,
            )
        return enqueued

    def on_created(self, event):
        if not event.is_directory and event.src_path.endswith(".jsonl"):
            path = Path(event.src_path)
            if not _is_subagent_transcript(path):
                self._schedule_enqueue(path)

    def on_modified(self, event):
        if not event.is_directory and event.src_path.endswith(".jsonl"):
            path = Path(event.src_path)
            if not _is_subagent_transcript(path):
                self._schedule_enqueue(path)


@dataclass
class SessionWatch:
    """A live watch root: its directory, always-on handler + spool, and — only when this root
    is a discovery root and the watcher is enabled — a swappable Observer."""
    watch_dir: Path
    handler: SessionHandler
    observer: "Observer | None"
    spool: "IngestSpool"
    discover: bool = False


def _run_startup_discovery(handler: SessionHandler) -> None:
    """One reconcile sweep at startup so a discovery root does not wait a full reconcile
    interval after a restart to re-enqueue transcripts whose cursor is behind EOF.

    ``reconcile`` only ENQUEUES (no DB writes), so this may run on a daemon thread off the
    bind path — the original bind-blocking bug was the old catch-up scan ingesting
    synchronously.
    """
    try:
        handler.reconcile()
    except Exception as e:  # a bad backlog file must not crash the startup thread
        logger.warning("Session watcher startup discovery error for %s: %s", handler.watch_dir, e)


def start_session_watcher(engine: MemoryEngine) -> list[SessionWatch]:
    """Build the always-on ingest worker for every acceptance root and return the watches.

    Each root gets a handler + spool + drain thread unconditionally (the worker is always on,
    so ``/ingest/nudge`` is honoured even when the watcher is disabled). A discovery root that
    is enabled additionally gets an Observer and a startup discovery sweep. Crash recovery is
    ``spool.recover()`` — microseconds — not a startup tree walk.
    """
    s = engine.settings
    roots = _resolve_acceptance_roots(s)
    if not roots:
        logger.warning("Session watcher: no watch root resolved from %s", s.session_watcher_dir)
        return []

    stop_event = Event()
    watches: list[SessionWatch] = []
    try:
        for watch_dir, discover in roots:
            try:
                # Our own watch root: create it if absent (council R4/R5) so a later nudge is
                # accepted, not 422'd forever. Skip only a root whose creation raises.
                watch_dir.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                logger.warning("Session watcher: cannot create watch root %s: %s", watch_dir, e)
                continue
            spool = IngestSpool(spool_root(s) / root_key(watch_dir))
            requeued = spool.recover()  # BEFORE the drain thread starts
            if requeued:
                logger.info("Recovered %d in-flight ingest job(s) on %s", requeued, watch_dir)
            handler = SessionHandler(
                engine, watch_dir, s.session_watcher_debounce_seconds, s.session_watcher_min_turns,
                s.session_watcher_idle_threshold, s.session_watcher_lookback_hours,
                retry_seconds=s.session_watcher_retry_seconds,
                flush_chars=s.session_watcher_flush_chars,
                max_raw_bytes=s.session_watcher_max_raw_bytes,
                stop_event=stop_event, spool=spool,
            )
            handler.start_drain()  # the always-on worker
            # HIGH-B (council R1, Codex): register the PROVISIONAL watch (observer=None) BEFORE
            # observer.start() — so a failing observer.start() below still leaves this root's
            # already-draining handler inside `watches`. Without this, the rollback except-block
            # can never join_drain() it (an orphan drain thread could then touch the DB after
            # engine.shutdown() closes it, #52). The observer is filled in only once started.
            watch = SessionWatch(
                watch_dir=watch_dir, handler=handler, observer=None,
                spool=spool, discover=discover,
            )
            watches.append(watch)
            observer = None
            if discover:
                observer = Observer()
                observer.schedule(handler, str(watch_dir), recursive=True)
                # M-3: assign onto the watch BEFORE start() — watchdog can spin up emitter
                # threads before raising, and a raise here must still leave `watch.observer`
                # populated so the rollback's _stop_and_drain stops/joins it instead of
                # leaking a half-started Observer.
                watch.observer = observer
                observer.start()
                # Off-bind startup sweep so a restart re-enqueues a behind-EOF cursor now,
                # not one reconcile interval later. reconcile is DB-free, so daemon is safe.
                Thread(
                    target=_run_startup_discovery, args=(handler,),
                    name="ormah-session-startup-discovery", daemon=True,
                ).start()
            logger.info("Ingest worker started on %s (observer=%s)", watch_dir, bool(observer))
    except Exception:
        # Transactional startup: tear down everything already running — drain threads,
        # observers, timers, and any in-flight ingest — so a leaked, never-drained handler
        # cannot write to the DB after engine.shutdown() closes it. HIGH-A: the process keeps
        # serving after a caught rollback (main.lifespan), so re-arm any cancelled adapter.
        _stop_and_drain(watches, rearm=True)
        raise

    return watches


def _drain_handlers(handlers: list["SessionHandler"]) -> None:
    """Poll until no handler has an in-flight ingest, so nothing touches the DB after db.close().

    Uncapped: a deadline cap would abandon a running ingest and re-open the use-after-close window.
    A watchdog log every ~5s surfaces a stuck drain instead of a silent hang.
    """
    waited = 0.0
    while any(h.in_flight_count() > 0 for h in handlers):
        time.sleep(0.05)
        waited += 0.05
        if waited >= 5.0:
            n = sum(h.in_flight_count() for h in handlers)
            logger.warning("Session watcher shutdown still draining %d in-flight ingest(s)", n)
            waited = 0.0


def _stop_and_drain(watches: list[SessionWatch], *, rearm: bool = False) -> None:
    """Shared shutdown/rollback sequence (ADR-0004 slice 2): stop, cancel (rollback-only), drain,
    rearm.

    On the NORMAL shutdown path (``rearm=False``, the default) this function does NOT cancel
    in-flight LLM calls itself — ownership of the final cancel now sits entirely with the
    lifespan's shutdown ``finally`` (``main.lifespan``), which issues the ONE final
    ``cancel_active_llm_calls`` call before ``stop_session_watcher`` -> ``_stop_and_drain`` is
    even entered (see the ordering note on ``stop_session_watcher``'s docstring). What bounds the
    join wait below on that path is the globally-read ``llm_cancel`` epoch bumped by that earlier
    call: a killed extraction raises ``LlmCancelledError``, which the engine maps to a
    provider-wide transient (never the per-slice failure cap — see
    ``memory_engine._extract_memories_llm``), so the slice is durably re-ingested on next boot.

    On the ROLLBACK path (``rearm=True``, only from ``start_session_watcher``'s except-block)
    this function DOES call ``cancel_active_llm_calls`` itself — startup failed before the
    lifespan's shutdown finally could ever run, so nothing else has cancelled yet, and this is
    the only place that can bound the drain for that path.

    HIGH-C (council R2, Codex) is now resolved by the epoch itself rather than by re-cancelling
    every drain iteration: a single cancel (wherever it comes from) bumps the ONE global
    ``llm_cancel`` epoch, and a late-built adapter reads that cancelled epoch at ``generate()``
    entry (ADR-0004 slice 2) — so one cancel reaches every call, past and future, and the join
    below only needs to wait for exit.

    HIGH-3 (council-pr R3, Codex): on the rollback path, ``cancel_active_llm_calls()`` is
    BEST-EFFORT and suppressed — the join fence after it is LOAD-BEARING and must never be
    skipped by a cancel failure (an un-joined orphan drain thread can touch the DB after
    ``engine.shutdown()``, #52). Accepted consequence: if cancellation fails systematically the
    drain stops being bounded by the cancel and is bounded only by the provider timeout again —
    strictly no worse than the pre-slice baseline, and the fence still runs.

    HIGH-A (council R1, Cursor): only the ROLLBACK caller passes ``rearm=True`` — the process
    keeps serving after a caught startup failure (``main.lifespan``), so leaving the adapters
    cancelled would poison every later maintenance/ingest LLM call until restart. A normal
    shutdown must NEVER rearm — the DB is about to close.
    """
    # HIGH-2 refine (council-pr R2, Codex): the ENTIRE drain body runs inside the try, so a raise
    # ANYWHERE in it (most directly an adapter's own poll loop raising LlmCancelledError after
    # noticing the global llm_cancel epoch changed) still rearms on the rollback path instead of
    # leaving adapters permanently cancelled while main.lifespan keeps serving. The raise is NOT
    # swallowed — it propagates after the finally runs (the rollback re-raises by design); we
    # only guarantee rearm happened first.
    try:
        for w in watches:
            w.handler._stop_event.set()  # no NEW job starts (_run_job's stop-check refuses)
        for w in watches:
            if w.observer is not None:
                # HIGH-3: individually exception-safe. A provisional Observer whose start()
                # raised (HIGH-B assigns watch.observer BEFORE start()) is a never-started
                # thread; its stop()/join() can raise RuntimeError. One bad observer must not
                # abort the sequence before the rearm below.
                with contextlib.suppress(Exception):
                    w.observer.stop()
            w.handler.cancel_pending_timers()
            w.handler.wake()  # unblock the drain's idle wait so it exits promptly
        # Cancel ONLY on the rollback path (council R1, Cursor MEDIUM 3). rearm=True means startup
        # failed BEFORE the lifespan's shutdown finally ran, so nothing else has cancelled — and
        # the process keeps serving, so it must be RECOVERABLE (final=False). On the NORMAL
        # shutdown path (rearm=False) the lifespan's finally already issued the final cancel before
        # calling us; re-bumping here is redundant and muddies the invalidated-count log.
        if rearm:
            try:
                invalidated = cancel_active_llm_calls(final=False)
                if invalidated:
                    logger.info("Cancelled %d in-flight LLM call(s) for rollback", invalidated)
            except Exception as e:
                logger.debug("Cancelling in-flight LLM calls for rollback failed: %s", e)
        # The join fence below is LOAD-BEARING (HIGH-3, council-pr R3): an un-joined orphan drain
        # thread can touch the DB after engine.shutdown() closes it (#52). It no longer re-cancels
        # each turn — that existed for HIGH-C (council R2), to reach an adapter built AFTER the
        # first pass. A globally-read epoch removes the reason: whoever cancelled (the lifespan
        # finally on shutdown, or the `if rearm` above on rollback) bumped the ONE global epoch, and
        # a late-built adapter reads that cancelled epoch at generate() entry — so one cancel reaches
        # every call, past and future, and the fence only needs to join.
        while any(w.handler.drain_alive() for w in watches):
            for w in watches:
                w.handler.join_drain(timeout=0.2)
        _drain_handlers([w.handler for w in watches])  # in_flight_count()==0 -> returns at once
        for w in watches:
            if w.observer is not None:
                # HIGH-3: a never-started Observer thread raises RuntimeError("cannot join
                # thread before it is started"). Per-observer suppress/log so it can't escape.
                try:
                    w.observer.join(timeout=5)
                except Exception as e:
                    logger.debug("Observer join during shutdown failed: %s", e)
    finally:
        # HIGH-3/HIGH-2: rearm must ALWAYS run on the rollback path (rearm=True), whatever raised
        # above — otherwise main.lifespan keeps serving with adapters permanently cancelled
        # (ingest AND maintenance dead until restart). A normal shutdown NEVER rearms.
        if rearm:
            resume_llm_adapters()


def stop_session_watcher(watches: list[SessionWatch]) -> None:
    """Stop observers and fully drain in-flight ingests before returning.

    The lifespan calls engine.shutdown() (db.close()) right after this. The stop check in
    ``_run_job`` rejects NEW ingests; we stop the drain thread and wait for any in-flight
    ingest to finish, so nothing touches the DB after db.close(). The wait is NOT capped — a
    deadline cap would re-open the use-after-close window by abandoning a running ingest (#52).
    ``rearm`` stays False here (the default): the process is going away and the DB is about to
    close, so adapters must never be resumed on this path.

    Ordering precondition: by the time this is called from ``main.lifespan``'s shutdown, the
    lifespan's ``finally`` has ALREADY issued the ONE final ``llm_cancel`` epoch cancel
    (``cancel_active_llm_calls(final=True)``). This function (via ``_stop_and_drain``) does not
    cancel again on this path — the join fence below only needs to WAIT for in-flight calls to
    observe that already-cancelled epoch. Moving the cancel to run AFTER this call instead would
    make the fence spin until the provider timeout, undoing the whole point of ADR-0004 slice 2.
    """
    _stop_and_drain(watches)
    if watches:
        logger.info("Session watcher stopped")


def run_session_reconcile(watches: list[SessionWatch]) -> int:
    """Periodic safety net: recreate any dead Observer, then reconcile each DISCOVERY watch.

    Recreating the Observer keeps the fast path alive going forward; the reconcile sweep
    enqueues anything the live path dropped. ``reconcile`` is gated on the per-watch
    ``discover`` flag, never a global read of ``session_watcher_enabled`` — an acceptance-only
    root (a default Claude/Codex root under a custom ``session_watcher_dir``) must never be
    swept. Returns total enqueued.
    """
    total = 0
    for w in watches:
        if w.observer is not None:
            try:
                alive = w.observer.is_alive()
            except Exception:
                alive = False
            if not alive:
                logger.warning("Session watcher Observer not alive for %s; recreating", w.watch_dir)
                try:
                    w.observer.stop()
                    w.observer.join(timeout=5)
                except Exception as e:
                    logger.debug("Stopping dead Observer for %s failed: %s", w.watch_dir, e)
                try:
                    observer = Observer()
                    observer.schedule(w.handler, str(w.watch_dir), recursive=True)
                    observer.start()
                    w.observer = observer
                except Exception as e:
                    logger.warning("Failed to recreate Observer for %s: %s", w.watch_dir, e)
        if w.discover:
            total += w.handler.reconcile()
    return total
