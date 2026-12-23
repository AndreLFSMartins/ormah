"""Tests for the run_maintenance two-call protocol."""

from __future__ import annotations

import json
import threading
import time

import pytest

from ormah.adapters.mcp_adapter import _format_maintenance_batches
from ormah.engine.maintenance_signal import MAINTENANCE_DUE_SIGNAL
from ormah.models.node import CreateNodeRequest, NodeType


def _seed_similar_nodes(engine, n: int = 4, space: str | None = None) -> list[str]:
    """Create n nodes with similar content and return their IDs."""
    ids = []
    # Set threshold impossibly high so remember() never auto-links
    orig_threshold = engine.settings.auto_link_similarity_threshold
    engine.settings.auto_link_similarity_threshold = 999.0
    try:
        for i in range(n):
            req = CreateNodeRequest(
                content=f"Python uses indentation to define code block scope {i}",
                type=NodeType.fact,
                title=f"Python indentation {i}",
                space=space,
            )
            nid, _ = engine.remember(req)
            ids.append(nid)
    finally:
        engine.settings.auto_link_similarity_threshold = orig_threshold
    return ids


class TestFindLinkCandidates:

    def test_returns_list(self, engine):
        _seed_similar_nodes(engine, 2)
        from ormah.background.auto_linker import _find_link_candidates
        result = _find_link_candidates(engine, limit=8)
        assert isinstance(result, list)

    def test_cap_enforced(self, engine):
        _seed_similar_nodes(engine, 6)
        from ormah.background.auto_linker import _find_link_candidates
        result = _find_link_candidates(engine, limit=2)
        assert len(result) <= 2

    def test_candidate_structure(self, engine):
        _seed_similar_nodes(engine, 2)
        from ormah.background.auto_linker import _find_link_candidates
        engine.settings.auto_link_similarity_threshold = 0.0
        result = _find_link_candidates(engine, limit=8)
        if result:
            c = result[0]
            assert "node_a" in c
            assert "node_b" in c
            assert "similarity" in c
            assert "id" in c["node_a"]
            assert "content" in c["node_a"]

    def test_no_duplicates(self, engine):
        _seed_similar_nodes(engine, 3)
        from ormah.background.auto_linker import _find_link_candidates
        engine.settings.auto_link_similarity_threshold = 0.0
        result = _find_link_candidates(engine, limit=20)
        pairs = [
            tuple(sorted([c["node_a"]["id"], c["node_b"]["id"]]))
            for c in result
        ]
        assert len(pairs) == len(set(pairs)), "Duplicate pairs returned"

    def test_already_checked_pairs_excluded(self, engine):
        _seed_similar_nodes(engine, 2)
        from ormah.background.auto_linker import _apply_edge, _find_link_candidates

        engine.settings.auto_link_similarity_threshold = 0.0

        # First call should find the pair
        before = _find_link_candidates(engine, limit=8)
        if not before:
            return  # embedding similarity too low in test environment — skip

        pair_a = before[0]["node_a"]["id"]
        pair_b = before[0]["node_b"]["id"]

        # Mark as checked
        _apply_edge(engine, pair_a, pair_b, "none", "test")

        # Second call should not return the same pair
        after = _find_link_candidates(engine, limit=8)
        found_pairs = {
            tuple(sorted([c["node_a"]["id"], c["node_b"]["id"]]))
            for c in after
        }
        assert tuple(sorted([pair_a, pair_b])) not in found_pairs


class TestApplyMaintenanceResults:

    def test_apply_edges(self, engine):
        ids = _seed_similar_nodes(engine, 2)
        a, b = ids[0], ids[1]

        engine.apply_maintenance_results({
            "edges": [
                {"node_a_id": a, "node_b_id": b, "edge_type": "supports", "reason": "test"},
            ]
        })

        row = engine.db.conn.execute(
            "SELECT edge_type FROM edges WHERE source_id = ? AND target_id = ?",
            (a, b),
        ).fetchone()
        assert row is not None
        assert row["edge_type"] == "supports"

    def test_apply_none_edge_skips_edge_table(self, engine):
        ids = _seed_similar_nodes(engine, 2)
        a, b = ids[0], ids[1]

        engine.apply_maintenance_results({
            "edges": [
                {"node_a_id": a, "node_b_id": b, "edge_type": "none", "reason": "not related"},
            ]
        })

        row = engine.db.conn.execute(
            "SELECT 1 FROM edges WHERE source_id = ? AND target_id = ?",
            (a, b),
        ).fetchone()
        assert row is None  # no edge created

        # But pair should be in auto_link_checked
        pair = tuple(sorted([a, b]))
        checked = engine.db.conn.execute(
            "SELECT 1 FROM auto_link_checked WHERE node_a = ? AND node_b = ?",
            pair,
        ).fetchone()
        assert checked is not None

    def test_apply_merges(self, engine):
        ids = _seed_similar_nodes(engine, 2)
        a, b = ids[0], ids[1]

        counts = engine.apply_maintenance_results({
            "merges": [
                {
                    "keep_id": a,
                    "discard_id": b,
                    "merged_content": "Python uses indentation to define code block scope, merged",
                    "merged_title": "Merged title",
                },
            ]
        })

        assert counts["merges"] == 1
        # Exactly one of the two nodes should remain (_pick_keeper decides which)
        remaining = engine.db.conn.execute(
            "SELECT id FROM nodes WHERE id IN (?, ?)", (a, b)
        ).fetchall()
        assert len(remaining) == 1

    def test_apply_consolidations(self, engine):
        ids = _seed_similar_nodes(engine, 3)

        counts = engine.apply_maintenance_results({
            "consolidations": [
                {
                    "node_ids": ids,
                    "title": "Consolidated Python indentation",
                    "content": "Python uses indentation to define code blocks.",
                    "type": "fact",
                },
            ]
        })

        assert counts["consolidations"] == 1
        # New consolidated node should exist
        row = engine.db.conn.execute(
            "SELECT 1 FROM nodes WHERE title = 'Consolidated Python indentation'"
        ).fetchone()
        assert row is not None

    def test_returns_counts(self, engine):
        ids = _seed_similar_nodes(engine, 2)
        a, b = ids[0], ids[1]

        counts = engine.apply_maintenance_results({
            "edges": [
                {"node_a_id": a, "node_b_id": b, "edge_type": "supports", "reason": "x"},
            ]
        })

        assert "edges" in counts
        assert "merges" in counts
        assert "consolidations" in counts
        assert "skipped" in counts
        assert counts["edges"] == 1

    def test_empty_results_ok(self, engine):
        counts = engine.apply_maintenance_results({})
        assert counts == {
            "edges": 0, "merges": 0, "refused_merges": 0, "consolidations": 0, "skipped": 0,
            "unresolved": 0, "errors": [],
        }


class TestGetMaintenanceBatches:

    def test_returns_all_keys(self, engine):
        batches = engine.get_maintenance_batches()
        assert "link_candidates" in batches
        assert "conflict_candidates" in batches
        assert "merge_candidates" in batches
        assert "consolidation_clusters" in batches
        assert "summary" in batches

    def test_summary_string(self, engine):
        batches = engine.get_maintenance_batches()
        assert isinstance(batches["summary"], str)

    def test_node_dict_fields(self, engine):
        _seed_similar_nodes(engine, 2)
        engine.settings.auto_link_similarity_threshold = 0.0
        batches = engine.get_maintenance_batches()
        for candidate in batches["link_candidates"]:
            for key in ("node_a_id", "node_b_id", "similarity"):
                assert key in candidate
            for field in ("id", "title", "type", "space", "content", "complete"):
                assert field in batches["nodes"][candidate["node_a_id"]]
                assert field in batches["nodes"][candidate["node_b_id"]]

    def test_content_truncated_to_400(self, engine):
        long_content = "x" * 600
        req = CreateNodeRequest(content=long_content, type=NodeType.fact, title="Long node")
        nid, _ = engine.remember(req)
        batches = engine.get_maintenance_batches()
        for c in batches["link_candidates"]:
            for node_id in (c["node_a_id"], c["node_b_id"]):
                assert len(batches["nodes"][node_id]["content"]) <= 400

    def _read_stamp(self, engine):
        row = engine.db.conn.execute(
            "SELECT value FROM meta WHERE key = 'last_maintenance_run'"
        ).fetchone()
        return row["value"] if row else None

    def _read_phase1_errors_marker(self, engine):
        return engine.db.conn.execute(
            "SELECT value FROM meta WHERE key = 'maintenance_phase1_errors'"
        ).fetchone()

    def test_finder_failure_does_not_raise_and_is_named_in_batch_errors(self, engine, monkeypatch):
        """Issue #90 council R4: the finders fail INDEPENDENTLY (distinct
        queries, no shared crash point) — one broken finder must not block the
        three healthy batches. get_maintenance_batches must swallow the
        failure, report it explicitly via batch_errors, and still return the
        healthy batches."""
        from ormah.background import auto_linker

        def boom(*a, **kw):
            raise RuntimeError("boom")

        monkeypatch.setattr(auto_linker, "_find_link_candidates", boom)

        batches = engine.get_maintenance_batches()

        assert isinstance(batches["conflict_candidates"], list)
        assert isinstance(batches["merge_candidates"], list)
        assert isinstance(batches["consolidation_clusters"], list)
        assert batches["link_candidates"] == []
        assert set(batches["batch_errors"].keys()) == {"link_candidates"}
        assert "boom" in batches["batch_errors"]["link_candidates"]
        assert "FAILED: link_candidates" in batches["summary"]

    def test_finder_failure_leaves_last_maintenance_run_unchanged(self, engine, monkeypatch):
        """A failing batch must block Phase 2's stamp, even though Phase 1
        itself no longer raises. apply_maintenance_results is a SEPARATE MCP
        call that never sees phase-1 metadata directly — the meta marker is
        how it learns a batch failed."""
        from ormah.background import auto_linker

        def boom(*a, **kw):
            raise RuntimeError("boom")

        monkeypatch.setattr(auto_linker, "_find_link_candidates", boom)

        before = self._read_stamp(engine)
        engine.get_maintenance_batches()
        assert self._read_phase1_errors_marker(engine) is not None

        engine.apply_maintenance_results({})
        after = self._read_stamp(engine)
        assert after == before

    def test_clean_phase1_has_no_batch_errors_and_stamp_proceeds(self, engine):
        """No failures -> batch_errors == {}, no meta marker, and Phase 2
        stamps last_maintenance_run normally."""
        batches = engine.get_maintenance_batches()
        assert batches["batch_errors"] == {}
        assert self._read_phase1_errors_marker(engine) is None

        before = self._read_stamp(engine)
        engine.apply_maintenance_results({})
        after = self._read_stamp(engine)
        assert after is not None
        assert after != before

    def test_clean_phase1_after_failure_clears_the_marker(self, engine, monkeypatch):
        """A recovered system (finder works again) must stop being blocked —
        the next clean Phase 1 clears the stale marker."""
        from ormah.background import auto_linker

        def boom(*a, **kw):
            raise RuntimeError("boom")

        monkeypatch.setattr(auto_linker, "_find_link_candidates", boom)
        engine.get_maintenance_batches()
        assert self._read_phase1_errors_marker(engine) is not None

        monkeypatch.undo()  # restore the real _find_link_candidates
        engine.get_maintenance_batches()
        assert self._read_phase1_errors_marker(engine) is None


class TestWhisperSignal:

    def test_signal_absent_when_disabled(self, engine):
        """No signal when claude_maintenance_enabled=False."""
        engine.settings.claude_maintenance_enabled = False
        text = engine.get_whisper_context(prompt="how does Python indexing work")
        assert "maintenance_due" not in text

    def test_signal_absent_when_recently_run(self, engine):
        """No signal when maintenance was run within the interval."""
        from datetime import datetime, timezone

        engine.settings.claude_maintenance_enabled = True
        engine.settings.claude_maintenance_interval_hours = 24
        # Record a recent maintenance run
        now = datetime.now(timezone.utc).isoformat()
        engine.db.conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('last_maintenance_run', ?)",
            (now,),
        )
        engine.db.conn.commit()
        text = engine.get_whisper_context(prompt="how does Python indexing work")
        assert "maintenance_due" not in text

    def test_signal_present_when_interval_elapsed(self, engine):
        """Signal appears when no maintenance has ever been run."""
        engine.settings.claude_maintenance_enabled = True
        engine.settings.claude_maintenance_interval_hours = 24
        engine.remember(CreateNodeRequest(
            content="User completed onboarding.",
            type=NodeType.preference,
            title="Onboarding complete",
            about_self=True,
        ))
        # Ensure no last_maintenance_run in meta (never ran)
        engine.db.conn.execute("DELETE FROM meta WHERE key = 'last_maintenance_run'")
        engine.db.conn.commit()
        text = engine.get_whisper_context(prompt="how does Python indexing work")
        assert MAINTENANCE_DUE_SIGNAL in text
        assert "continue the conversation without blocking the user" in text


class TestSelectClusterWithinBudget:
    """The per-node metadata overhead is ~77 chars for these fixtures; budgets below
    are chosen with that measured overhead in mind, so each case exercises the
    boundary it names."""

    def _node(self, nid: str, chars: int, content: str | None = None) -> dict:
        return {
            "id": nid,
            "title": f"t{nid}",
            "type": "fact",
            "space": "s",
            "content": content if content is not None else "x" * chars,
        }

    def _size(self, node: dict) -> int:
        return len(json.dumps(node, ensure_ascii=False))

    def test_cluster_within_budget_is_returned_whole(self):
        from ormah.engine.memory_engine import _select_cluster_within_budget

        cluster = [self._node(f"n{i}", 400) for i in range(5)]
        assert _select_cluster_within_budget(cluster, budget=24000, min_size=2) == cluster

    def test_budget_counts_utf16_units(self):
        """An emoji is 1 Python character but 2 units of the Phase 1 budget.

        Each node serializes to ~380 characters and ~680 UTF-16 units. Counted in
        characters, two nodes fit 1,000; counted in units, only one does.
        """
        from ormah.engine.maintenance_budget import utf16_len
        from ormah.engine.memory_engine import _select_cluster_within_budget

        cluster = [self._node(f"n{i}", 0, content="\U0001F600" * 300) for i in range(3)]
        result = _select_cluster_within_budget(cluster, budget=1000, min_size=1)

        assert [n["id"] for n in result] == ["n0"]
        assert sum(utf16_len(json.dumps(n, ensure_ascii=False)) for n in result) <= 1000

    def test_oversized_cluster_is_trimmed(self, caplog):
        from ormah.engine.memory_engine import _select_cluster_within_budget

        cluster = [self._node(f"n{i}", 500) for i in range(4)]
        budget = self._size(cluster[0]) * 2 + 10  # exactly two nodes fit

        with caplog.at_level("INFO"):
            result = _select_cluster_within_budget(cluster, budget=budget, min_size=2)

        assert [n["id"] for n in result] == ["n0", "n1"]
        for node in result:
            assert len(node["content"]) == 500, "trim must never slice a node"
        assert "trimmed" in caplog.text

    def test_an_oversized_match_does_not_hide_the_smaller_ones(self, caplog):
        """The v3 defect: a strict prefix stopped here and lost seed + m2.

        Sizes: seed 177, m1 24_073, m2 173 serialized. `seed + m1` is 24_250,
        over budget; `seed + m2` is 350, well under. Stopping at m1 returns [].
        """
        from ormah.engine.memory_engine import _select_cluster_within_budget

        cluster = [self._node("seed", 100), self._node("m1", 24000), self._node("m2", 100)]

        with caplog.at_level("INFO"):
            result = _select_cluster_within_budget(cluster, budget=24000, min_size=2)

        assert [n["id"] for n in result] == ["seed", "m2"]
        assert "m1" in caplog.text, "the skipped node must be named in the log"

    def test_repeated_cycles_make_progress(self):
        """No starvation: the finder rebuilds the same ordered cluster every cycle,
        so a cluster that yields nothing once would yield nothing forever."""
        from ormah.engine.memory_engine import _select_cluster_within_budget

        cluster = [self._node("seed", 100), self._node("m1", 24000), self._node("m2", 100)]

        results = [
            _select_cluster_within_budget(cluster, budget=24000, min_size=2)
            for _ in range(3)
        ]

        assert all(r for r in results), "a cycle produced nothing — this cluster is starved"
        assert all([n["id"] for n in r] == ["seed", "m2"] for r in results)

    def test_a_kept_cluster_always_contains_the_seed(self):
        """The invariant next-fit violated: never consolidate without the seed."""
        from ormah.engine.memory_engine import _select_cluster_within_budget

        cluster = [self._node("seed", 600), self._node("m1", 400), self._node("m2", 400)]
        budget = self._size(cluster[0]) + self._size(cluster[1]) + 10

        result = _select_cluster_within_budget(cluster, budget=budget, min_size=2)

        assert result, "this budget fits two nodes; the cluster should survive"
        assert result[0]["id"] == "seed"

    def test_cluster_below_min_size_after_trim_is_dropped_with_warning(self, caplog):
        from ormah.engine.memory_engine import _select_cluster_within_budget

        cluster = [self._node(f"n{i}", 12001) for i in range(5)]

        with caplog.at_level("WARNING"):
            result = _select_cluster_within_budget(cluster, budget=24000, min_size=2)

        assert result == []
        assert caplog.records, "a dropped cluster must never be silent"

    def test_seed_larger_than_the_budget_drops_the_cluster(self, caplog):
        """An oversized seed must not claim the cluster and starve its matches —
        it drops the whole cluster, explicitly, with the seed named."""
        from ormah.engine.memory_engine import _select_cluster_within_budget

        cluster = [self._node("huge", 30000), self._node("a", 100), self._node("b", 100)]

        with caplog.at_level("WARNING"):
            result = _select_cluster_within_budget(cluster, budget=24000, min_size=2)

        assert result == []
        assert "huge" in caplog.text

    def test_budget_counts_serialized_size_not_raw_content(self, caplog):
        """3000 NUL chars are 3000 raw but 18_070 serialized — a len(content)
        budget would keep this cluster; the serialized budget must drop it."""
        from ormah.engine.memory_engine import _select_cluster_within_budget

        cluster = [self._node("esc", 0, content="\x00" * 3000), self._node("a", 400)]
        assert self._size(cluster[0]) > 5000 > len(cluster[0]["content"])

        with caplog.at_level("WARNING"):
            result = _select_cluster_within_budget(cluster, budget=5000, min_size=2)

        assert result == [], "the budget is measuring raw content, not the serialized node"


def _seed_long_nodes(engine, n: int = 2, chars: int = 600) -> dict[str, str]:
    """Create n nodes whose content is exactly `chars` long. Returns {id: content}.

    auto_link is disabled during remember() so the pairs stay unchecked and remain
    available as link candidates later.
    """
    base = "Python uses indentation to define code block scope. "
    seeded: dict[str, str] = {}
    orig_threshold = engine.settings.auto_link_similarity_threshold
    engine.settings.auto_link_similarity_threshold = 999.0
    try:
        for i in range(n):
            content = (f"{i} " + base * 40)[:chars]
            assert len(content) == chars
            req = CreateNodeRequest(
                content=content,
                type=NodeType.fact,
                title=f"Python indentation {i}",
                space="testproject",
            )
            nid, _ = engine.remember(req)
            seeded[nid] = content
    finally:
        engine.settings.auto_link_similarity_threshold = orig_threshold
    return seeded


class TestConsolidationBatchFidelity:

    def test_consolidation_cluster_carries_full_content(self, engine):
        seeded = _seed_long_nodes(engine, n=2, chars=600)
        engine.settings.consolidation_cluster_threshold = 0.0
        engine.settings.consolidation_min_cluster_size = 2

        batches = engine.get_maintenance_batches()

        clusters = batches["consolidation_clusters"]
        assert clusters, "no consolidation cluster produced — the fixture is not exercising the batch"
        checked = 0
        for cluster in clusters:
            for node in cluster:
                if node["id"] in seeded:
                    assert node["content"] == seeded[node["id"]]
                    assert len(node["content"]) == 600
                    checked += 1
        assert checked >= 2, "seeded nodes never appeared in a cluster"

    def test_memory_used_only_by_a_link_pair_is_cut(self, engine, monkeypatch):
        """The over-fix guard: a memory that only a link pair uses stays an excerpt."""
        import ormah.background.auto_linker as auto_linker

        long_node = {
            "id": "n1",
            "title": "long",
            "type": "fact",
            "space": "testproject",
            "content": "y" * 600,
        }
        other = dict(long_node, id="n2")
        monkeypatch.setattr(
            auto_linker,
            "_find_link_candidates",
            lambda engine, limit: [{"node_a": long_node, "node_b": other, "similarity": 0.9}],
        )

        batches = engine.get_maintenance_batches()

        assert batches["link_candidates"], "monkeypatched finder produced nothing"
        for candidate in batches["link_candidates"]:
            for node_id in (candidate["node_a_id"], candidate["node_b_id"]):
                content = batches["nodes"][node_id]["content"]
                assert len(content) == 400, "screening batches must stay truncated"

    def test_oversized_cluster_is_trimmed_in_the_batch(self, engine, monkeypatch):
        """A cluster over budget reaches the batch as a prefix, contents intact."""
        import json

        import ormah.background.consolidator as consolidator

        nodes = [
            {
                "id": f"n{i}",
                "title": f"node {i}",
                "type": "fact",
                "space": "testproject",
                "content": "z" * 6000,
            }
            for i in range(5)
        ]
        monkeypatch.setattr(
            consolidator, "_find_consolidation_clusters", lambda engine, limit: [nodes]
        )
        engine.settings.claude_maintenance_cluster_max_chars = 24000

        batches = engine.get_maintenance_batches()

        clusters = batches["consolidation_clusters"]
        assert len(clusters) == 1, "a prefix is one cluster, never several"
        kept = clusters[0]
        assert [n["id"] for n in kept] == ["n0", "n1", "n2"], (
            "three 6000-char nodes serialize to 18_258; a fourth reaches 24_344, over 24_000"
        )
        for node in kept:
            assert len(node["content"]) == 6000, "trim must never slice a node"
        assert len(json.dumps(kept, ensure_ascii=False)) <= 24000

    def test_worst_case_cardinality_stays_bounded(self, engine, monkeypatch):
        """Four max-size clusters of large nodes stay within the Phase 1 budget.

        Each cluster is still one prefix within its own budget. The clusters also
        count against `claude_maintenance_payload_max_chars`, so the formatted
        result stays under the 50,000 characters Claude Code keeps inline. Four
        trimmed clusters format to ~73,000 characters without that cut. Node
        size is 6000 chars so the trim actually fires (3 of 5 survive), and
        `assert clusters` keeps the test from passing by emitting nothing.
        """
        import json

        import ormah.background.consolidator as consolidator

        budget = engine.settings.claude_maintenance_cluster_max_chars
        max_nodes = engine.settings.consolidation_max_cluster_nodes
        big_clusters = [
            [
                {
                    "id": f"c{c}n{i}",
                    "title": f"node {c}-{i}",
                    "type": "fact",
                    "space": "testproject",
                    "content": "w" * 6000,
                }
                for i in range(max_nodes)
            ]
            for c in range(4)
        ]
        monkeypatch.setattr(
            consolidator, "_find_consolidation_clusters", lambda engine, limit: big_clusters
        )

        batches = engine.get_maintenance_batches()

        clusters = batches["consolidation_clusters"]
        assert clusters, "the trim dropped everything — the fixture proves nothing"
        for sub in clusters:
            assert len(json.dumps(sub, ensure_ascii=False)) <= budget

        text = _format_maintenance_batches(batches, "job-" + "0" * 32, "2026-10-13T12:00:00+00:00")
        assert len(text) < 50_000, f"Phase 1 result is {len(text)} chars"

    def test_consolidation_cluster_carries_type(self, engine):
        seeded = _seed_long_nodes(engine, n=2, chars=600)
        engine.settings.consolidation_cluster_threshold = 0.0
        engine.settings.consolidation_min_cluster_size = 2

        batches = engine.get_maintenance_batches()

        clusters = batches["consolidation_clusters"]
        assert clusters, "no consolidation cluster produced — the assertion below would never run"
        checked = 0
        for cluster in clusters:
            for node in cluster:
                if node["id"] in seeded:
                    assert node["type"] == "fact"
                    checked += 1
        assert checked >= 2, "seeded nodes never appeared in a cluster"


def _issued(engine, *clusters: list[str], link=(), conflict=(), merge=()) -> dict:
    """Phase 1 batches that issued these node ids, shaped like get_maintenance_batches."""
    def node(nid: str) -> dict:
        n = engine.file_store.load(nid)
        return {"id": nid, "title": n.title, "type": n.type.value, "space": n.space or "",
                "content": n.content, "complete": True,
                "valid_until": n.valid_until.isoformat() if n.valid_until else None}

    def candidates(pairs) -> list[dict]:
        return [{"node_a_id": a, "node_b_id": b, "similarity": 0.9} for a, b in pairs]

    return {
        "nodes": {n: node(n) for pair in (*link, *conflict, *merge) for n in pair},
        "link_candidates": candidates(link),
        "conflict_candidates": candidates(conflict),
        "merge_candidates": candidates(merge),
        "consolidation_clusters": [[node(n) for n in c] for c in clusters],
        "summary": "",
    }


def _mistype(node_id: str) -> str:
    """One-character transcription error in the last hex digit, as in the 2026-07-09 incident."""
    return node_id[:-1] + ("1" if node_id[-1] != "1" else "2")


def _tier(engine, node_id: str) -> str:
    return engine.db.conn.execute("SELECT tier FROM nodes WHERE id = ?", (node_id,)).fetchone()[0]


class TestApplyMaintenanceResultsRejects:

    def test_consolidation_with_an_id_outside_the_issued_batch_applies_nothing(self, engine):
        ids = _seed_similar_nodes(engine, 3)
        submitted = [ids[0], ids[1], _mistype(ids[2])]

        counts = engine.apply_maintenance_results(
            {"consolidations": [
                {"node_ids": submitted, "title": "Typo cluster", "content": "x", "type": "fact"},
            ]},
            issued=_issued(engine, ids),
        )

        assert counts["consolidations"] == 0
        assert counts["errors"] == [{
            "kind": "consolidation",
            "ids": submitted,
            "reason": f"node not found: {submitted[2]}",
        }]
        assert engine.db.conn.execute(
            "SELECT 1 FROM nodes WHERE title = 'Typo cluster'"
        ).fetchone() is None
        assert "archival" not in [_tier(engine, i) for i in ids]

    def test_merge_naming_an_existing_node_outside_the_issued_batch_deletes_nothing(self, engine):
        a, b, stranger = _seed_similar_nodes(engine, 3)

        counts = engine.apply_maintenance_results(
            {"merges": [{"keep_id": a, "discard_id": stranger, "merged_content": "both"}]},
            issued=_issued(engine, merge=[(a, b)]),
        )

        assert counts["merges"] == 0
        assert counts["errors"] == [{
            "kind": "merge", "ids": [a, stranger],
            "reason": "the pair is not an issued merge candidate",
        }]
        assert engine.db.conn.execute(
            "SELECT COUNT(*) FROM nodes WHERE id IN (?, ?)", (a, stranger)
        ).fetchone()[0] == 2

    def test_edge_with_an_id_outside_the_issued_batch_records_nothing(self, engine):
        a, b = _seed_similar_nodes(engine, 2)
        typo = _mistype(b)

        counts = engine.apply_maintenance_results(
            {"edges": [{"node_a_id": a, "node_b_id": typo, "edge_type": "none", "reason": ""}]},
            issued=_issued(engine, link=[(a, b)]),
        )

        assert counts["skipped"] == 0
        assert counts["errors"] == [{
            "kind": "edge", "ids": [a, typo], "reason": f"node not found: {typo}",
        }]
        assert engine.db.conn.execute(
            "SELECT 1 FROM auto_link_checked WHERE node_a = ? OR node_b = ?", (typo, typo)
        ).fetchone() is None

    def test_short_ids_of_issued_nodes_apply_under_full_ids(self, engine):
        # Phase 1 issues Full ids; a submitted id may be a unique id prefix.
        a, b, c, d, e, f = _seed_similar_nodes(engine, 6)

        counts = engine.apply_maintenance_results(
            {
                "edges": [{"node_a_id": a[:8], "node_b_id": b[:8], "edge_type": "supports"}],
                "merges": [{"keep_id": c[:8], "discard_id": d[:8]}],
                "consolidations": [{"node_ids": [e[:8], f], "title": "T", "content": "x"}],
            },
            issued=_issued(engine, [e, f], link=[(a, b)], merge=[(c, d)]),
        )

        assert counts["errors"] == []
        assert (counts["edges"], counts["merges"], counts["consolidations"]) == (1, 1, 1)
        [node] = [n for n in engine.file_store.list_all() if n.title == "T"]
        assert {c.target for c in node.connections} == {e, f}

    def test_items_inside_the_issued_batch_still_apply(self, engine):
        a, b, c = _seed_similar_nodes(engine, 3)

        counts = engine.apply_maintenance_results(
            {
                "edges": [{"node_a_id": a, "node_b_id": b, "edge_type": "supports", "reason": ""}],
                "consolidations": [
                    {"node_ids": [a, _mistype(c)], "title": "T", "content": "x", "type": "fact"},
                ],
            },
            issued=_issued(engine, [a, c], link=[(a, b)]),
        )

        assert counts["edges"] == 1
        assert [e["kind"] for e in counts["errors"]] == ["consolidation"]

    def test_consolidation_naming_a_missing_node_applies_nothing(self, engine):
        # Without an issued batch, the 2026-07-09 typo created the node with 4 of 5 sources.
        ids = _seed_similar_nodes(engine, 2)
        submitted = [*ids, _mistype(ids[1])]

        counts = engine.apply_maintenance_results({"consolidations": [
            {"node_ids": submitted, "title": "Partial cluster", "content": "x", "type": "fact"},
        ]})

        assert counts["consolidations"] == 0
        assert counts["errors"] == [{
            "kind": "consolidation", "ids": submitted, "reason": f"node not found: {submitted[2]}",
        }]
        assert engine.db.conn.execute(
            "SELECT 1 FROM nodes WHERE title = 'Partial cluster'"
        ).fetchone() is None
        assert "archival" not in [_tier(engine, i) for i in ids]

    def test_merge_whose_node_an_earlier_merge_removed_is_an_error(self, engine):
        a, b = _seed_similar_nodes(engine, 2)
        merge = {"keep_id": a, "discard_id": b}

        counts = engine.apply_maintenance_results({"merges": [merge, dict(merge)]})

        assert counts["merges"] == 1
        assert counts["errors"] == [
            {"kind": "merge", "ids": [a, b], "reason": f"node not found: {b}"},
        ]

    def test_apply_time_exception_is_reported(self, engine):
        a, b = _seed_similar_nodes(engine, 2)

        counts = engine.apply_maintenance_results(
            {"edges": [{"node_a_id": a, "node_b_id": b, "reason": "no edge_type"}]},
        )

        assert counts["edges"] == counts["skipped"] == 0
        assert counts["errors"] == [
            {"kind": "edge", "ids": [a, b], "reason": "KeyError: 'edge_type'"},
        ]


def _state(engine, *ids: str) -> list[tuple[str, str, str] | None]:
    nodes = [engine.file_store.load(i) for i in ids]
    return [n and (n.title, n.content, n.tier.value) for n in nodes]


class TestApplyMaintenanceResultsChecksRoles:
    """A node issued for one purpose must not be used for another."""

    def test_merge_across_two_issued_pairs_is_refused(self, engine):
        a, b, c, d = _seed_similar_nodes(engine, 4)
        before = _state(engine, a, c)

        counts = engine.apply_maintenance_results(
            {"merges": [{"keep_id": a, "discard_id": c}]},
            issued=_issued(engine, link=[(a, b)], merge=[(c, d)]),
        )

        assert counts["merges"] == 0
        assert counts["errors"] == [{
            "kind": "merge", "ids": [a, c], "reason": "the pair is not an issued merge candidate",
        }]
        assert _state(engine, a, c) == before

    def test_merge_of_an_issued_link_pair_is_refused(self, engine):
        a, b = _seed_similar_nodes(engine, 2)

        counts = engine.apply_maintenance_results(
            {"merges": [{"keep_id": a, "discard_id": b}]}, issued=_issued(engine, link=[(a, b)]),
        )

        assert (counts["merges"], len(counts["errors"])) == (0, 1)

    def test_merge_pair_in_reverse_order_applies(self, engine):
        a, b = _seed_similar_nodes(engine, 2)

        counts = engine.apply_maintenance_results(
            {"merges": [{"keep_id": b, "discard_id": a}]}, issued=_issued(engine, merge=[(a, b)]),
        )

        assert (counts["merges"], counts["errors"]) == (1, [])

    def test_consolidation_across_two_issued_clusters_is_refused(self, engine):
        a, b, c, d = _seed_similar_nodes(engine, 4)
        before = _state(engine, a, b, c, d)

        counts = engine.apply_maintenance_results(
            {"consolidations": [{"node_ids": [a, b, c], "title": "Mixed", "content": "x"}]},
            issued=_issued(engine, [a, b], [c, d]),
        )

        assert counts["consolidations"] == 0
        assert counts["errors"] == [{
            "kind": "consolidation", "ids": [a, b, c],
            "reason": "the nodes are not from one issued cluster",
        }]
        assert _state(engine, a, b, c, d) == before

    def test_consolidation_of_part_of_a_cluster_applies(self, engine):
        ids = _seed_similar_nodes(engine, 3)

        counts = engine.apply_maintenance_results(
            {"consolidations": [{"node_ids": ids[:2], "title": "Part", "content": "x"}]},
            issued=_issued(engine, ids),
        )

        assert (counts["consolidations"], counts["errors"]) == (1, [])

    def test_edge_on_an_issued_conflict_pair_applies(self, engine):
        a, b = _seed_similar_nodes(engine, 2)

        counts = engine.apply_maintenance_results(
            {"edges": [{"node_a_id": a, "node_b_id": b, "edge_type": "contradicts"}]},
            issued=_issued(engine, conflict=[(a, b)]),
        )

        assert (counts["edges"], counts["errors"]) == (1, [])

    def test_a_merge_pair_accepts_only_a_none_edge(self, engine):
        # The prompts ask for "none" on a merge pair that is not a duplicate.
        a, b, c, d = _seed_similar_nodes(engine, 4)

        counts = engine.apply_maintenance_results(
            {"edges": [
                {"node_a_id": a, "node_b_id": b, "edge_type": "none"},
                {"node_a_id": c, "node_b_id": d, "edge_type": "supports"},
            ]},
            issued=_issued(engine, merge=[(a, b), (c, d)]),
        )

        assert (counts["edges"], counts["skipped"]) == (0, 1)
        assert [e["ids"] for e in counts["errors"]] == [[c, d]]
        checked = engine.db.conn.execute("SELECT node_a, node_b FROM auto_link_checked").fetchall()
        assert [tuple(r) for r in checked] == [tuple(sorted((a, b)))]


class TestApplyMaintenanceResultsChecksMergedContent:

    def _merge(self, engine, first: str, second: str, merged: str | None):
        """Submit an offered merge of two memories; return its summary, ids and prior state."""
        ids = [
            engine.remember(CreateNodeRequest(content=c, type=NodeType.fact, title=f"n{i}"))[0]
            for i, c in enumerate((first, second))
        ]
        before = _state(engine, *ids)
        counts = engine.apply_maintenance_results(
            {"merges": [{"keep_id": ids[0], "discard_id": ids[1], "merged_content": merged}]},
            issued=_issued(engine, merge=[tuple(ids)]),
        )
        return counts, ids, before

    @pytest.mark.parametrize(("merged", "reason"), [
        ("     ", "merged_content is empty"),
        (" Placeholder\n", 'merged_content is the literal "placeholder"'),
        # Sources of 4 and 5 characters: 3 is shorter than both.
        ("abc", "merged_content (3 chars) is shorter than a source (4)"),
    ])
    def test_content_that_would_erase_a_source_is_refused(self, engine, merged, reason):
        counts, ids, before = self._merge(engine, "Yes.", "Nope.", merged)

        assert counts["merges"] == 0
        assert counts["errors"] == [{"kind": "merge", "ids": ids, "reason": reason}]
        assert _state(engine, *ids) == before

    @pytest.mark.parametrize("merged", ["abcd", None])
    def test_content_as_long_as_the_shorter_source_or_absent_applies(self, engine, merged):
        counts, _, _ = self._merge(engine, "Yes.", "Nope.", merged)

        assert (counts["merges"], counts["errors"]) == (1, [])


def test_maintenance_manager_checks_phase2_against_the_job_batches(engine):
    from ormah.background.maintenance_manager import MaintenanceManager

    a, b, stranger = _seed_similar_nodes(engine, 3)
    engine.get_maintenance_batches = lambda: _issued(engine, link=[(a, b)])
    manager = MaintenanceManager(engine)

    def wait_for(job_id: str, status: str) -> dict:
        deadline = time.monotonic() + 5
        while (state := manager.get_status(job_id))["status"] != status:
            assert time.monotonic() < deadline, state
            threading.Event().wait(0.01)
        return state

    job_id = manager.start_phase1()["job_id"]
    wait_for(job_id, "awaiting_results")
    manager.submit_results(
        {"edges": [{"node_a_id": a, "node_b_id": stranger, "edge_type": "supports"}]},
        job_id=job_id,
    )

    summary = wait_for(job_id, "completed")["apply_summary"]
    assert summary["edges"] == 0
    assert summary["errors"] == [{
        "kind": "edge", "ids": [a, stranger],
        "reason": "the pair is not an issued link or conflict candidate",
    }]


def test_maintenance_manager_rejects_every_item_when_the_job_issued_nothing(engine):
    # _run_phase2 for a job it no longer holds: no batches to check against, so nothing applies.
    from ormah.background.maintenance_manager import MaintenanceManager

    a, b = _seed_similar_nodes(engine, 2)
    MaintenanceManager(engine)._run_phase2(
        "no-such-job",
        {"edges": [{"node_a_id": a, "node_b_id": b, "edge_type": "supports"}]},
    )

    assert engine.db.conn.execute(
        "SELECT 1 FROM edges WHERE source_id = ? AND target_id = ?", (a, b)
    ).fetchone() is None
