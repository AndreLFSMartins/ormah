"""Detect near-duplicate memories and merge the ones that clear the bar (ADR-0006)."""

from __future__ import annotations

import json
import logging
import re
import time

from ormah.background.memory_lock import RestoredUnderfoot, restore_aware_job

logger = logging.getLogger(__name__)

# Multi-signal weights
_W_EMBEDDING = 0.6
_W_TITLE = 0.2
_W_TOKEN = 0.2
_COMPOSITE_THRESHOLD = 0.60

_LLM_DUP_INTRO = """\
You are deciding whether two memories in a knowledge graph are duplicates that should be merged into one. If merged, the resulting memory replaces both originals — one is kept (updated), one is deleted. All edges from the deleted node are remapped to the kept node. This is irreversible (though undoable), so be conservative."""

_LLM_DUP_PAIR = """\
Memory A:
- Title: {title_a}
- Type: {type_a}
- Content: {content_a}

Memory B:
- Title: {title_b}
- Type: {type_b}
- Content: {content_b}"""

_LLM_DUP_RULES = """\
## Are they duplicates?

**YES — merge** if they describe the same core fact, decision, or preference and keeping both would create redundancy. One might be more detailed than the other, or they might phrase the same information differently. The test: if an AI assistant retrieved both while helping the user, would it think "these are saying the same thing"?

**NO — keep separate** if ANY of these apply:
- Different aspects of the same topic ("chose SQLite" vs "SQLite schema has 4 tables" — same subject, different information)
- Different granularity levels that are BOTH useful (architecture overview + specific implementation detail)
- Same system at different points in time, where both versions are still informative
- One is a decision, the other is a consequence or implementation of that decision
- Same project but different components, features, or modules
- One has context or reasoning the other lacks, and merging would lose the narrative
- **An observation/evaluation and the decision it led to** — "evaluated X and found problems" vs "chose Y over X because of those problems" contain different information (the evaluation findings vs the final choice). Merging loses the evaluation detail.
- **A config/parameter at one value and a later change to a different value with reasoning** — "set threshold to 0.38" vs "lowered threshold to 0.35 because 0.38 broke temporal queries" are NOT duplicates. The second contains the reasoning for why the first value was wrong. Keeping both preserves the decision history.

**When in doubt, keep separate.** Two similar-but-distinct memories are better than one merged memory that lost nuance. The graph's "supports" edges already connect related memories — you don't need to merge them to show they're related.

## If merging (is_duplicate=true)

The merged content must be the UNION of both memories — every concrete detail preserved:
- Names, versions, paths, specific numbers, dates
- Reasoning and "why" explanations
- Rejected alternatives in decisions
- Write 2-5 clear sentences as if this is the single canonical memory on this topic
- The title must be specific and searchable (titles get 10x weight in full-text search)

Return JSON:
{{
  "is_duplicate": true or false,
  "merged_title": "specific searchable title, 5-12 words (only if is_duplicate=true)",
  "merged_content": "merged content preserving ALL unique details from both (only if is_duplicate=true)",
  "reason": "one sentence referencing the actual memory titles"
}}"""

_LLM_DUPLICATE_PROMPT = _LLM_DUP_INTRO + "\n\n" + _LLM_DUP_PAIR + "\n\n" + _LLM_DUP_RULES
_LLM_DUP_INSTRUCTIONS = _LLM_DUP_INTRO + "\n\n" + _LLM_DUP_RULES  # fixed block, sent once per batch


def _render_dup_pair(pair: dict) -> str:
    """Render one candidate pair for a batched duplicate prompt (#87)."""
    node, other = pair["node"], pair["other"]
    return _LLM_DUP_PAIR.format(
        title_a=node["title"] or "(untitled)", type_a=node["type"],
        content_a=node["content"][:2000],
        title_b=other["title"] or "(untitled)", type_b=other["type"],
        content_b=other["content"][:2000],
    )


def _title_similarity(title_a: str | None, title_b: str | None) -> float:
    """Levenshtein-ratio similarity between two titles. Returns 0.0 if either is None."""
    if not title_a or not title_b:
        return 0.0
    a, b = title_a.lower().strip(), title_b.lower().strip()
    if a == b:
        return 1.0
    # Levenshtein ratio without external deps
    len_a, len_b = len(a), len(b)
    if len_a == 0 or len_b == 0:
        return 0.0
    # Build DP table (space-optimized)
    prev = list(range(len_b + 1))
    for i in range(1, len_a + 1):
        curr = [i] + [0] * len_b
        for j in range(1, len_b + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            curr[j] = min(curr[j - 1] + 1, prev[j] + 1, prev[j - 1] + cost)
        prev = curr
    dist = prev[len_b]
    return 1.0 - dist / max(len_a, len_b)


def _token_overlap(text_a: str, text_b: str) -> float:
    """Jaccard similarity on lowercased word sets."""
    tokens_a = set(text_a.lower().split())
    tokens_b = set(text_b.lower().split())
    if not tokens_a or not tokens_b:
        return 0.0
    intersection = tokens_a & tokens_b
    union = tokens_a | tokens_b
    return len(intersection) / len(union)


def _composite_score(embedding_sim: float, title_sim: float, token_sim: float) -> float:
    """Weighted composite duplicate score."""
    return _W_EMBEDDING * embedding_sim + _W_TITLE * title_sim + _W_TOKEN * token_sim


def _is_valid_verdict(result) -> bool:
    """True when *result* has the shape the prompt asks for.

    A merge deletes a node, so approving one takes a literal ``true``, every text field and no
    other key: an extra one may carry a second, contradictory answer. ``pair_id`` is the one
    exception, because the batched prompt asks for it.
    """
    if not isinstance(result, dict) or not isinstance(result.get("is_duplicate"), bool):
        return False
    if not result["is_duplicate"]:
        return True
    text_keys = {"merged_title", "merged_content", "reason"}
    if result.keys() - {"pair_id"} != {"is_duplicate", *text_keys}:
        return False
    return all(isinstance(result[key], str) and result[key].strip() for key in text_keys)


def _reject_repeated_keys(pairs: list[tuple]) -> dict:
    """``object_pairs_hook`` for ``json.loads``, which otherwise keeps only the last value."""
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("repeated key in the verdict")
    return result


def _has_json_line(text: str) -> bool:
    """True when a line of *text*, code fences aside, is a JSON value such as ``false``."""
    for line in re.sub(r"```(?:json)?", "\n", text, flags=re.IGNORECASE).splitlines():
        try:
            json.loads(line)
            return True
        except json.JSONDecodeError:
            continue
    return False


def _llm_check_duplicate(settings, node_row, other_row) -> dict | None:
    """Ask LLM whether two nodes are duplicates and get merged content.

    Returns parsed dict with keys is_duplicate, merged_title, merged_content,
    reason — or None if the LLM is unavailable or returns invalid output.
    """
    from ormah.background.llm_client import extract_json, llm_generate

    prompt = _LLM_DUPLICATE_PROMPT.format(
        title_a=node_row["title"] or "(untitled)",
        type_a=node_row["type"],
        content_a=node_row["content"][:2000],
        title_b=other_row["title"] or "(untitled)",
        type_b=other_row["type"],
        content_b=other_row["content"][:2000],
    )

    raw = llm_generate(settings, prompt, json_mode=True)
    if raw is None:
        return None

    try:
        verdict_json = extract_json(raw)
        # extract_json returns the first JSON it finds; a bracket left over means more JSON or a cut reply.
        rest = raw.replace(verdict_json, "\n", 1)
        if any(char in "{}[]" for char in rest):
            raise ValueError("bracket outside the verdict")
        if _has_json_line(rest):
            raise ValueError("second JSON value outside the verdict")
        result = json.loads(verdict_json, object_pairs_hook=_reject_repeated_keys)
        if not _is_valid_verdict(result):
            logger.warning("LLM returned an invalid duplicate verdict; pair left for the next run")
            return None
        return result
    except ValueError as e:  # includes json.JSONDecodeError
        logger.warning("LLM returned an unusable reply for duplicate check: %s", e)
        return None


def _find_merge_candidates(
    engine,
    limit: int = 8,
    *,
    max_seeds: int | None = None,
    delta: bool = False,
    respect_checked: bool = True,
):
    """Find node pairs that might be duplicates.

    ``delta=False`` (default — agent path): today's ``ORDER BY RANDOM()``
    selection, unchanged; returns a candidate list.

    ``delta=True`` (background run only, #81): seeds are nodes with ``seq``
    above the ``duplicate_check_watermark``, oldest-first, bounded by
    *max_seeds* (default: ``duplicate_check_max_nodes_per_run``). Vector
    neighbors are NOT age-filtered. Returns ``(candidates, drained_seeds)``;
    candidates carry ``seed_seq``. Only ``run_duplicate_detection`` advances
    the watermark. ``limit`` stays pair-denominated in both modes.

    ``respect_checked`` (default ``True``): skip pairs already present in
    ``auto_link_checked``. Background dedup (``run_duplicate_detection``)
    never consults this table at all (see its own docstring) — this flag
    exists for the standalone caller (the agent path), which keeps today's
    behavior.

    Does NOT call the LLM — just applies the same pre-filters as
    ``run_duplicate_detection`` (same type, composite score threshold).
    """
    drained_seeds: list[tuple[str, int]] = []
    from ormah.embeddings.encoder import get_encoder
    from ormah.embeddings.vector_store import VectorStore, stored_or_encoded

    settings = engine.settings
    encoder = get_encoder(settings)
    vec_store = VectorStore(engine.db)
    user_node_id = getattr(engine, "user_node_id", None)

    if delta:
        from ormah.background.watermark import DUPLICATE_WATERMARK_KEY, get_watermark

        if max_seeds is None:
            max_seeds = settings.duplicate_check_max_nodes_per_run
        watermark = get_watermark(engine.db.conn, DUPLICATE_WATERMARK_KEY)
        nodes = engine.db.conn.execute(
            "SELECT id, content, title, type, space, seq FROM nodes "
            "WHERE seq > ? ORDER BY seq ASC LIMIT ?",
            (watermark, max_seeds),
        ).fetchall()
    else:
        # Legacy selection (agent path).
        nodes = engine.db.conn.execute(
            "SELECT id, content, title, type, space, seq FROM nodes ORDER BY RANDOM()"
        ).fetchall()

    checked: set[tuple[str, str]] = set()
    candidates: list[dict] = []
    barrier_hit = False

    for node in nodes:
        if len(candidates) >= limit:
            break  # pair budget hit before this seed: not drained
        if node["id"] == user_node_id:
            if not barrier_hit:
                drained_seeds.append((node["id"], node["seq"]))
            continue

        text = f"{node['title'] or ''} {node['content']}".strip()
        if not text:
            if not barrier_hit:
                drained_seeds.append((node["id"], node["seq"]))
            continue

        # DRAIN BARRIER (overview invariant, mirrors upstream
        # auto_linker.py): a seed with text but no persisted vector must
        # not let the cursor advance past it — its pairs would be
        # permanently skipped once the vector is backfilled. `continue`,
        # not `break`: later seeds are still PROCESSED (liveness, mirrors
        # auto_linker) but no further seed drains once the barrier is hit.
        if delta and vec_store.get(node["id"]) is None:
            if not barrier_hit:
                logger.warning(
                    "duplicate delta stalled: node %s has no persisted vector (embedding "
                    "backfill pending?); cursor parked at seq %s until it embeds",
                    node["id"][:8], node["seq"],
                )
            barrier_hit = True
            continue

        query_vec = stored_or_encoded(
            vec_store,
            encoder,
            node["id"],
            node["title"],
            node["content"],
            settings.embedding_max_content_chars,
        )
        similar = vec_store.search(query_vec, limit=6)

        for match in similar:
            if len(candidates) >= limit:
                break
            if match["id"] == node["id"]:
                continue
            if match["id"] == user_node_id:
                continue

            pair = tuple(sorted([node["id"], match["id"]]))
            if pair in checked:
                continue
            checked.add(pair)

            if respect_checked:
                already_checked = engine.db.conn.execute(
                    "SELECT 1 FROM auto_link_checked WHERE node_a = ? AND node_b = ?", pair
                ).fetchone()
                if already_checked:
                    continue

            embedding_sim = match["similarity"]
            if embedding_sim < 0.25:
                continue

            other = engine.db.conn.execute(
                "SELECT id, type, title, content, space FROM nodes WHERE id = ?", (match["id"],)
            ).fetchone()
            if other is None or other["type"] != node["type"]:
                continue

            title_sim = _title_similarity(node["title"], other["title"])
            other_text = f"{other['title'] or ''} {other['content']}".strip()
            token_sim = _token_overlap(text, other_text)
            score = _composite_score(embedding_sim, title_sim, token_sim)

            if score < _COMPOSITE_THRESHOLD:
                continue

            def _nd(row) -> dict:
                return {
                    "id": row["id"],
                    "title": row["title"] or "",
                    "type": row["type"] or "",
                    "space": row["space"] or "",
                    "content": row["content"] or "",
                }

            candidates.append({
                "node_a": _nd(node),
                "node_b": _nd(other),
                "similarity": round(embedding_sim, 3),
                "score": round(score, 3),
                "embedding_sim": round(embedding_sim, 3),
                "title_sim": round(title_sim, 3),
                "token_sim": round(token_sim, 3),
                "seed_seq": node["seq"],
            })

        if len(candidates) >= limit:
            break  # pair budget hit mid-seed: possibly partial, not drained
        if not barrier_hit:
            drained_seeds.append((node["id"], node["seq"]))

    if delta:
        return candidates, drained_seeds
    return candidates


def _merge_did_not_happen(result: object) -> bool:
    """True when ``execute_merge`` came back without having merged anything.

    It does not raise when a node's markdown file is gone: it returns
    ``"Node <id> not found."`` and leaves both index rows in place, so the DB
    existence pre-check upstream of the call cannot see it either. Above the
    Auto-merge bar merge is the only outcome (ADR-0006), which makes that return
    a failure rather than a merge — counting it as one drains a Pair the LLM
    confirmed and the bar accepted, permanently.

    Keying on the message is only safe while the message is pinned:
    ``test_missing_node_return_is_the_contract_the_no_op_guard_reads`` calls the
    real engine and fails here if it is ever reworded.
    """
    return (isinstance(result, str)
            and result.startswith("Node ")
            and result.rstrip().endswith("not found."))


@restore_aware_job
def run_duplicate_detection(engine, epoch: int) -> dict | None:
    """Find near-duplicate nodes and merge the ones above the auto-merge bar.

    Uses a multi-signal approach: embedding similarity (primary),
    title similarity, and token overlap for candidate generation.
    LLM confirmation is mandatory — no merges happen without LLM
    saying ``is_duplicate: true``.

    A confirmed pair whose composite score clears ``auto_merge_threshold``
    merges by itself; below it, nothing happens to the pair — no merge
    proposal, no row, no queue (ADR-0006). Barred pairs are reported instead:
    ``below_threshold`` counts them and ``below_threshold_mean_score`` is their
    mean composite score (``None`` when none were barred), which is the
    instrument a recalibration of the bar would start from.

    Above the bar merge is the only outcome, so a merge that does not happen is
    work the run owes and did not deliver: ``merge_failed`` counts it and its
    seed parks the watermark, exactly as an unavailable LLM does. Without both,
    the pair would drain and never be looked at again while the run reported a
    clean success (council, 2026-09-02). That covers ``execute_merge`` raising
    *and* it returning ``"Node … not found."`` without merging — the second was
    the silent half, since it read as a successful merge (council, 2026-09-02).

    Seeds are delta-selected via a seq watermark (#81): only nodes newer than
    the last successfully-drained seed are scanned each run (bounded by
    ``duplicate_check_max_nodes_per_run``), so coverage converges instead of
    re-scanning the whole store every time. This scan never consults
    ``auto_link_checked`` — that table records auto_linker's LINK decisions
    (including "no link"), not dedup verdicts, so background dedup relies on
    its own seq-watermark for convergence instead. Candidate pairs are judged
    in K-sized LLM calls (#87); at K=1 the judge is a pure map — one
    _llm_check_duplicate per candidate, exactly as before — so the existing
    suite is the K=1 regression net.
    """
    t0 = time.monotonic()
    try:
        from ormah.background.llm.pair_batch import judge_pairs
        from ormah.background.watermark import (
            DUPLICATE_WATERMARK_KEY, get_watermark, set_watermark,
        )
        from ormah.embeddings.encoder import get_encoder
        from ormah.embeddings.vector_store import VectorStore, stored_or_encoded

        settings = engine.settings
        encoder = get_encoder(settings)
        vec_store = VectorStore(engine.db)

        if not settings.llm_enabled:
            logger.debug("Duplicate detection skipped: LLM not enabled")
            return {"skipped": "llm_disabled"}

        conn = engine.db.conn
        user_node_id = getattr(engine, "user_node_id", None)
        max_pairs = settings.duplicate_check_max_pairs_per_run   # 0 = unbounded (default)
        max_seeds = settings.duplicate_check_max_nodes_per_run   # seed batch per run (#81)
        k = max(settings.duplicate_check_pairs_per_call or settings.maintenance_pairs_per_call, 1)

        watermark = get_watermark(conn, DUPLICATE_WATERMARK_KEY)
        nodes = conn.execute(
            "SELECT id, content, title, type, seq FROM nodes WHERE seq > ? "
            "ORDER BY seq ASC LIMIT ?",
            (watermark, max_seeds),
        ).fetchall()

        checked: set[tuple[str, str]] = set()
        window: list[dict] = []          # pending candidate pairs, at most K, across nodes
        merged_pairs = 0
        merge_failed_pairs = 0
        below_threshold_pairs = 0
        below_threshold_score_sum = 0.0
        pairs_attempted = 0
        pairs_evaluated = 0
        cap_hit = False
        drained_seeds: list[tuple[str, int]] = []
        failed_seed_seqs: set[int] = set()
        barrier_hit = False

        def _flush() -> None:
            """Judge the windowed pairs (one K-chunk) and merge the ones above the bar."""
            nonlocal merged_pairs, merge_failed_pairs
            nonlocal below_threshold_pairs, below_threshold_score_sum
            nonlocal pairs_attempted, pairs_evaluated
            verdicts = judge_pairs(
                settings, _LLM_DUP_INSTRUCTIONS, window, _render_dup_pair,
                judge_single=lambda p: _llm_check_duplicate(settings, p["node"], p["other"]),
                k=k,
            )
            for pair, llm_result in zip(window, verdicts):
                pairs_attempted += 1
                # LLM unavailable, or a batched verdict in the wrong shape — the next run retries
                if not _is_valid_verdict(llm_result):
                    failed_seed_seqs.add(pair["seed_seq"])
                    continue
                pairs_evaluated += 1
                if not llm_result["is_duplicate"]:
                    logger.debug("LLM rejected duplicate for %s / %s: %s",
                                 pair["node"]["id"][:8], pair["other"]["id"][:8],
                                 llm_result.get("reason", ""))
                    continue
                # An earlier auto-merge in this window may have deleted one of these
                # nodes (execute_merge picks the keeper by quality, not arg order, and
                # silently no-ops on a missing node — which would miscount it as a
                # merge). Skip stale pairs; they are re-collected next run against
                # fresh state — the survivor's rewrite bumps seq (#81), so it
                # re-enters the delta. (#87 council: overlapping in-flight pairs.)
                if (conn.execute("SELECT 1 FROM nodes WHERE id = ?",
                                 (pair["node"]["id"],)).fetchone() is None
                        or conn.execute("SELECT 1 FROM nodes WHERE id = ?",
                                        (pair["other"]["id"],)).fetchone() is None):
                    continue
                # Below the Auto-merge threshold nothing happens to the Pair — no
                # merge, no Merge proposal, no row (ADR-0006). It is counted so a
                # future recalibration of the bar starts from measurement.
                if pair["score"] < settings.auto_merge_threshold:
                    below_threshold_pairs += 1
                    below_threshold_score_sum += pair["score"]
                    continue
                with engine.memory_operation_at(epoch):
                    # Revalidate: merged_content was written by the LLM from the content
                    # snapshotted before the call. Applying it over an edit made since would
                    # silently discard that edit. Skip the pair; the next run re-checks it
                    # against the new content (#240).
                    fresh = conn.execute(
                        "SELECT id, content FROM nodes WHERE id IN (?, ?)",
                        (pair["node"]["id"], pair["other"]["id"]),
                    ).fetchall()
                    current = {r["id"]: r["content"] for r in fresh}
                    if (
                        current.get(pair["node"]["id"]) != pair["node"]["content"]
                        or current.get(pair["other"]["id"]) != pair["other"]["content"]
                    ):
                        logger.debug(
                            "Auto-merge skipped %s / %s: content changed since the snapshot",
                            pair["node"]["id"][:8], pair["other"]["id"][:8])
                        continue
                    # Two failure modes, one outcome. execute_merge raises for a
                    # genuine error, but merely RETURNS "Node … not found." when a
                    # markdown file is missing — and the silent one is the dangerous
                    # one, because it looks like a merge.
                    try:
                        result = engine.execute_merge(
                            pair["node"]["id"], pair["other"]["id"],
                            merged_content=llm_result["merged_content"],
                            merged_title=llm_result["merged_title"])
                    except Exception as e:
                        failure = str(e)
                    else:
                        failure = result if _merge_did_not_happen(result) else None
                    if failure is None:
                        logger.info("Auto-merged: %s", result)
                        merged_pairs += 1
                    else:
                        # Above the bar merge is the only outcome (ADR-0006), so a
                        # failure here is a Pair the run owes and did not deliver.
                        # Count it, and park its seed the way an unavailable LLM
                        # does — draining it would retire the Pair for good.
                        merge_failed_pairs += 1
                        failed_seed_seqs.add(pair["seed_seq"])
                        logger.warning("Auto-merge failed for %s / %s: %s",
                                       pair["node"]["id"][:8], pair["other"]["id"][:8], failure)
            window.clear()

        for node in nodes:
            if cap_hit:
                break
            if node["id"] == user_node_id:
                if not barrier_hit:
                    drained_seeds.append((node["id"], node["seq"]))
                continue

            # A node consumed by an earlier auto-merge THIS run (execute_merge
            # deletes both the row and its vector) is gone — nothing left to
            # find for it, and the watermark will never re-select a deleted id
            # anyway. Treat as drained, not a vectorless barrier: its vector is
            # missing because the node is gone, not because embedding is pending.
            if conn.execute("SELECT 1 FROM nodes WHERE id = ?", (node["id"],)).fetchone() is None:
                if not barrier_hit:
                    drained_seeds.append((node["id"], node["seq"]))
                continue

            text = f"{node['title'] or ''} {node['content']}".strip()
            if not text:
                if not barrier_hit:
                    drained_seeds.append((node["id"], node["seq"]))
                continue

            # DRAIN BARRIER (mirrors upstream auto_linker.py, #81): a seed with
            # text but no persisted vector must not let the cursor advance past
            # it — its pairs would be permanently skipped once the vector is
            # backfilled. Later seeds are still PROCESSED (liveness) but no
            # further seed drains once the barrier is hit.
            if vec_store.get(node["id"]) is None:
                if not barrier_hit:
                    logger.warning(
                        "duplicate delta stalled: node %s has no persisted vector "
                        "(embedding backfill pending?); cursor parked at seq %s until it embeds",
                        node["id"][:8], node["seq"],
                    )
                barrier_hit = True
                continue

            node_vec = stored_or_encoded(
                vec_store, encoder, node["id"], node["title"], node["content"],
                settings.embedding_max_content_chars,
            )
            for match in vec_store.search(node_vec, limit=6):
                if match["id"] in (node["id"], user_node_id):
                    continue
                pair_key = tuple(sorted([node["id"], match["id"]]))
                if pair_key in checked:
                    continue
                checked.add(pair_key)
                embedding_sim = match["similarity"]
                if embedding_sim < 0.25:          # pre-filter: skip very dissimilar pairs
                    continue
                other = conn.execute(
                    "SELECT id, type, title, content FROM nodes WHERE id = ?",
                    (match["id"],)).fetchone()
                if other is None or other["type"] != node["type"]:   # same type only
                    continue
                title_sim = _title_similarity(node["title"], other["title"])
                other_text = f"{other['title'] or ''} {other['content']}".strip()
                token_sim = _token_overlap(text, other_text)
                score = _composite_score(embedding_sim, title_sim, token_sim)
                if score < _COMPOSITE_THRESHOLD:
                    continue
                if max_pairs and (pairs_attempted + len(window)) >= max_pairs:
                    cap_hit = True
                    break
                window.append({"node": node, "other": other, "score": score,
                               "seed_seq": node["seq"]})
                if len(window) >= k:
                    _flush()

            if cap_hit:
                break  # pair budget hit mid-seed: possibly partial, not drained
            if not barrier_hit:
                drained_seeds.append((node["id"], node["seq"]))

        if window:
            _flush()

        # ponytail: contiguous-prefix advance; deterministic failure parks the
        # cursor — dead-letter escape hatch is upstream #122.
        new_watermark = get_watermark(conn, DUPLICATE_WATERMARK_KEY)
        for _seed_id, seed_seq in drained_seeds:  # ascending seq
            if seed_seq in failed_seed_seqs:
                break
            new_watermark = seed_seq
        set_watermark(engine, DUPLICATE_WATERMARK_KEY, new_watermark)

        duration = time.monotonic() - t0
        stats = {
            "nodes_scanned": len(nodes),
            "pairs_attempted": pairs_attempted,
            "pairs_evaluated": pairs_evaluated,
            "merged": merged_pairs,
            "merge_failed": merge_failed_pairs,
            "below_threshold": below_threshold_pairs,
            "below_threshold_mean_score": (
                round(below_threshold_score_sum / below_threshold_pairs, 3)
                if below_threshold_pairs else None
            ),
            "cap_hit": cap_hit,
            "duration_s": round(duration, 3),
            "pairs_per_s": round(pairs_evaluated / duration, 2) if duration > 0 else 0.0,
        }
        logger.info("duplicate_merger run: %s", stats)
        return stats

    except RestoredUnderfoot:
        raise
    except Exception as e:
        logger.warning("Duplicate detection failed: %s", e)
        return {"error": str(e)}
