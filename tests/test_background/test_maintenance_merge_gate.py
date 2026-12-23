"""Phase 2 of run_maintenance rejects a merge that the Phase 1 assignment does not support.

Worked example (2026-10-18): Phase 1 offered the merge pair (A, B). Node C was only a
consolidation cluster member. The agent submitted keep=A, discard=C,
merged_content="placeholder". The server applied it: one node was deleted and the
survivor's body became the literal "placeholder".
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

import pytest

from ormah.background.maintenance_manager import MaintenanceManager
from ormah.models.node import CreateNodeRequest, NodeType, UpdateNodeRequest

GOOD_CONTENT = (
    "The nightly export job writes one compressed archive per day to the shared bucket. "
    "Both source notes say this, so the merge keeps one copy of the fact."
)


def _seed(engine, *contents: str) -> list[str]:
    """Create one node per content and return their ids, with auto-link off."""
    ids = []
    orig = engine.settings.auto_link_similarity_threshold
    engine.settings.auto_link_similarity_threshold = 999.0
    try:
        for i, content in enumerate(contents):
            nid, _ = engine.remember(
                CreateNodeRequest(content=content, type=NodeType.fact, title=f"node {i}")
            )
            ids.append(nid)
    finally:
        engine.settings.auto_link_similarity_threshold = orig
    return ids


def _shown(engine, node_id: str) -> dict:
    """The node as Phase 1 shows it when it cuts nothing."""
    node = engine.file_store.load(node_id)
    return {"id": node_id, "title": node.title, "type": node.type.value,
            "space": node.space or "", "content": node.content, "complete": True,
            "valid_until": node.valid_until.isoformat() if node.valid_until else None}


def _issued(engine, *merge_pairs: tuple[str, str], cluster: tuple[str, ...] = ()) -> dict:
    return {
        "link_candidates": [],
        "conflict_candidates": [],
        "merge_candidates": [
            {"node_a_id": a, "node_b_id": b, "similarity": 0.84} for a, b in merge_pairs
        ],
        "nodes": {n: _shown(engine, n) for pair in merge_pairs for n in pair},
        "consolidation_clusters": [[_shown(engine, n) for n in cluster]] if cluster else [],
    }


EXPIRY = datetime(2031, 5, 1, 12, tzinfo=timezone.utc)


def _remove_expiry(engine, node_id: str) -> None:
    """Edit the file and rebuild the index: no request sets valid_until back to none."""
    node = engine.file_store.load(node_id)
    node.valid_until = None
    engine.file_store.save(node)
    engine.rebuild_index()


def _state(engine, node_id: str) -> tuple[str, str] | None:
    node = engine.file_store.load(node_id)
    return None if node is None else (node.title, node.content)


@pytest.fixture
def three(engine):
    """keep and other form the offered pair; outsider is only in a cluster."""
    keep, other, outsider = _seed(
        engine,
        "The nightly export job writes a compressed archive to the shared bucket each day.",
        "The nightly export job uploads one archive per day to the shared storage bucket.",
        "The release checklist needs a signed tag and a changelog entry before a version "
        "is published to the package index.",
    )
    return keep, other, outsider


class TestMergeGate:

    def test_the_2026_10_18_merge_is_rejected_and_changes_nothing(self, engine, three):
        keep, other, outsider = three
        before = {n: _state(engine, n) for n in three}

        counts = engine.apply_maintenance_results(
            {"merges": [{"keep_id": keep, "discard_id": outsider,
                         "merged_title": "nightly export writes one archive per day",
                         "merged_content": "placeholder"}]},
            issued=_issued(engine, (keep, other), cluster=(outsider,)),
        )

        assert counts["merges"] == 0
        assert len(counts["errors"]) == 1
        assert {n: _state(engine, n) for n in three} == before

    def test_ids_outside_the_offered_pair_are_rejected_even_with_good_content(
        self, engine, three
    ):
        keep, other, outsider = three
        before = {n: _state(engine, n) for n in three}

        counts = engine.apply_maintenance_results(
            {"merges": [{"keep_id": keep, "discard_id": outsider,
                         "merged_title": "t", "merged_content": GOOD_CONTENT}]},
            issued=_issued(engine, (keep, other), cluster=(outsider,)),
        )

        assert (counts["merges"], len(counts["errors"])) == (0, 1)
        assert {n: _state(engine, n) for n in three} == before

    @pytest.mark.parametrize(
        "content", ["", "   \n", "placeholder", "Placeholder", "  PLACEHOLDER\n"]
    )
    def test_empty_or_placeholder_content_is_rejected(self, engine, three, content):
        keep, other, _ = three
        before = (_state(engine, keep), _state(engine, other))

        counts = engine.apply_maintenance_results(
            {"merges": [{"keep_id": keep, "discard_id": other,
                         "merged_title": "t", "merged_content": content}]},
            issued=_issued(engine, (keep, other)),
        )

        assert (counts["merges"], len(counts["errors"])) == (0, 1)
        assert (_state(engine, keep), _state(engine, other)) == before

    @pytest.mark.parametrize("content", ["    \n", "placeholder", "  Placeholder\n"])
    def test_empty_or_placeholder_content_is_rejected_when_no_shorter_than_a_source(
        self, engine, content
    ):
        # Four-character sources: the content above is not shorter than either, so
        # only the empty/placeholder rule can reject it.
        keep, other = _seed(engine, "Yes.", "Nope")
        before = (_state(engine, keep), _state(engine, other))

        counts = engine.apply_maintenance_results(
            {"merges": [{"keep_id": keep, "discard_id": other,
                         "merged_title": "t", "merged_content": content}]},
            issued=_issued(engine, (keep, other)),
        )

        assert (counts["merges"], len(counts["errors"])) == (0, 1)
        assert (_state(engine, keep), _state(engine, other)) == before

    def test_content_shorter_than_the_shorter_source_is_rejected(self, engine, three):
        keep, other, _ = three
        shorter = min(len(engine.file_store.load(n).content) for n in (keep, other))
        before = (_state(engine, keep), _state(engine, other))

        counts = engine.apply_maintenance_results(
            {"merges": [{"keep_id": keep, "discard_id": other,
                         "merged_title": "t", "merged_content": "x" * (shorter - 1)}]},
            issued=_issued(engine, (keep, other)),
        )

        assert (counts["merges"], len(counts["errors"])) == (0, 1)
        assert (_state(engine, keep), _state(engine, other)) == before

    def test_content_as_long_as_the_shorter_source_is_applied(self, engine, three):
        keep, other, _ = three
        shorter = min(len(engine.file_store.load(n).content) for n in (keep, other))

        counts = engine.apply_maintenance_results(
            {"merges": [{"keep_id": keep, "discard_id": other,
                         "merged_title": "t", "merged_content": "x" * shorter}]},
            issued=_issued(engine, (keep, other)),
        )

        assert (counts["merges"], len(counts["errors"])) == (1, 0)

    def test_offered_pair_in_reverse_order_is_applied(self, engine, three):
        keep, other, _ = three

        counts = engine.apply_maintenance_results(
            {"merges": [{"keep_id": other, "discard_id": keep,
                         "merged_title": "merged", "merged_content": GOOD_CONTENT}]},
            issued=_issued(engine, (keep, other)),
        )

        assert (counts["merges"], len(counts["errors"])) == (1, 0)
        survivors = [n for n in (keep, other) if engine.file_store.load(n) is not None]
        assert len(survivors) == 1
        assert _state(engine, survivors[0]) == ("merged", GOOD_CONTENT)

    def test_offered_pair_given_by_short_ids_is_applied(self, engine, three):
        # A merge may name a node by a unique id prefix; Phase 1 issues Full ids.
        keep, other, _ = three

        counts = engine.apply_maintenance_results(
            {"merges": [{"keep_id": keep[:8], "discard_id": other[:8],
                         "merged_title": "merged", "merged_content": GOOD_CONTENT}]},
            issued=_issued(engine, (keep, other)),
        )

        assert (counts["merges"], len(counts["errors"])) == (1, 0)

    def test_a_rejected_merge_does_not_stop_the_rest_of_the_submission(self, engine):
        a, b, c, d = _seed(
            engine,
            "Alpha memory about the first topic, long enough to be a real source node.",
            "Beta memory about the first topic, long enough to be a real source node too.",
            "Gamma memory about the second topic, long enough to be a real source node.",
            "Delta memory about the second topic, long enough to be a real source node.",
        )

        counts = engine.apply_maintenance_results(
            {
                "edges": [{"node_a_id": c, "node_b_id": d, "edge_type": "supports",
                           "reason": "x"}],
                "merges": [
                    {"keep_id": a, "discard_id": c, "merged_title": "t",
                     "merged_content": "placeholder"},
                    {"keep_id": a, "discard_id": b, "merged_title": "first topic",
                     "merged_content": GOOD_CONTENT},
                ],
                "consolidations": [{"node_ids": [c, d], "title": "second topic",
                                    "content": "Gamma and Delta both cover the second topic.",
                                    "type": "fact"}],
            },
            # c and d are issued twice: as a link pair for the edge, as a cluster for the consolidation.
            issued={
                **_issued(engine, (a, b), cluster=(c, d)),
                "link_candidates": _issued(engine, (c, d))["merge_candidates"],
            },
        )

        assert (
            counts["edges"], counts["merges"], counts["consolidations"], len(counts["errors"])
        ) == (1, 1, 1, 1)
        assert engine.file_store.load(c) is not None

    def test_without_an_assignment_the_content_checks_still_apply(self, engine, three):
        keep, other, _ = three

        counts = engine.apply_maintenance_results(
            {"merges": [{"keep_id": keep, "discard_id": other,
                         "merged_title": "t", "merged_content": "placeholder"}]},
        )

        assert (counts["merges"], len(counts["errors"])) == (0, 1)
        assert engine.file_store.load(keep) is not None
        assert engine.file_store.load(other) is not None

    def test_a_merge_without_merged_content_keeps_todays_behavior(self, engine, three):
        keep, other, _ = three

        counts = engine.apply_maintenance_results(
            {"merges": [{"keep_id": keep, "discard_id": other}]},
            issued=_issued(engine, (keep, other)),
        )

        assert (counts["merges"], len(counts["errors"])) == (1, 0)


class TestMergeSourcesMatchPhase1:

    @staticmethod
    def _submit(engine, keep, other, issued) -> dict:
        return engine.apply_maintenance_results(
            {"merges": [{"keep_id": keep, "discard_id": other, "merged_title": "merged",
                         "merged_content": GOOD_CONTENT}]},
            issued=issued,
        )

    @staticmethod
    def _assert_refused(engine, counts, nodes, before, expected_reason):
        assert (counts["merges"], counts["refused_merges"]) == (0, 1)
        assert [e["reason"] for e in counts["errors"]] == [expected_reason]
        assert [engine.file_store.load(n) for n in nodes] == before
        checked = engine.db.conn.execute("SELECT COUNT(*) FROM auto_link_checked").fetchone()[0]
        assert checked == 0

    @pytest.mark.parametrize("position", [0, 1])
    @pytest.mark.parametrize("field,value", [
        ("title", "a new title"),
        ("content", "The nightly export job was replaced by a stream."),
        ("type", NodeType.decision),
        ("space", "another-space"),
    ])
    def test_a_source_changed_after_phase1_is_refused(
        self, engine, three, position, field, value
    ):
        pair = three[:2]
        issued = _issued(engine, pair)
        engine.update_node(pair[position], UpdateNodeRequest(**{field: value}))
        before = [engine.file_store.load(n) for n in pair]

        counts = self._submit(engine, *pair, issued)

        self._assert_refused(
            engine, counts, pair, before, f"{pair[position]} changed after Phase 1 ({field})"
        )

    @pytest.mark.parametrize("position", [0, 1])
    def test_a_source_invalidated_after_phase1_is_refused(self, engine, three, position):
        """The merge would clear the date: the later validity of the two is no expiry."""
        pair = three[:2]
        issued = _issued(engine, pair)
        engine.mark_outdated(pair[position])
        before = [engine.file_store.load(n) for n in pair]
        assert before[position].valid_until is not None

        counts = self._submit(engine, *pair, issued)

        self._assert_refused(
            engine, counts, pair, before, f"{pair[position]} changed after Phase 1 (valid_until)"
        )

    @pytest.mark.parametrize("position", [0, 1])
    def test_a_source_whose_expiry_was_removed_after_phase1_is_refused(
        self, engine, three, position
    ):
        pair = three[:2]
        engine.update_node(pair[position], UpdateNodeRequest(valid_until=EXPIRY))
        issued = _issued(engine, pair)
        _remove_expiry(engine, pair[position])
        before = [engine.file_store.load(n) for n in pair]
        assert before[position].valid_until is None

        counts = self._submit(engine, *pair, issued)

        self._assert_refused(
            engine, counts, pair, before, f"{pair[position]} changed after Phase 1 (valid_until)"
        )

    @pytest.mark.parametrize("spelling", [
        "2031-05-01T12:00:00+00:00",
        "2031-05-01T12:00:00Z",
        "2031-05-01T12:00:00.000000+00:00",
        "2031-05-01T09:00:00-03:00",
        "2031-05-01T12:00:00",
    ])
    def test_the_same_expiry_in_another_format_is_not_a_change(self, engine, three, spelling):
        pair = three[:2]
        engine.update_node(pair[0], UpdateNodeRequest(valid_until=EXPIRY))
        issued = _issued(engine, pair)
        issued["nodes"][pair[0]]["valid_until"] = spelling

        counts = self._submit(engine, *pair, issued)

        assert (counts["merges"], counts["refused_merges"], counts["errors"]) == (1, 0, [])

    def test_a_source_not_shown_in_full_is_refused(self, engine, three):
        pair = three[:2]
        issued = _issued(engine, pair)
        issued["nodes"][pair[1]]["complete"] = False
        before = [engine.file_store.load(n) for n in pair]

        counts = self._submit(engine, *pair, issued)

        self._assert_refused(
            engine, counts, pair, before, f"{pair[1]} was not shown in full in Phase 1"
        )

    def test_a_merge_written_before_an_earlier_merge_rewrote_its_keeper_is_refused(
        self, engine, three
    ):
        """The second merged_content does not hold what the first merge added."""
        keep, first, second = three
        counts = engine.apply_maintenance_results(
            {"merges": [
                {"keep_id": keep, "discard_id": first, "merged_content": GOOD_CONTENT},
                {"keep_id": keep, "discard_id": second, "merged_content": GOOD_CONTENT + "!"},
            ]},
            issued=_issued(engine, (keep, first), (keep, second)),
        )

        assert (counts["merges"], counts["refused_merges"]) == (1, 1)
        assert engine.file_store.load(keep).content == GOOD_CONTENT
        assert engine.file_store.load(second) is not None


class TestRefusedMergeKeepsNoVerdict:
    """The memo that hides a judged pair is shared by the link, conflict and merge finders."""

    @staticmethod
    def _offered(engine, a, b) -> bool:
        from ormah.background.duplicate_merger import _find_merge_candidates

        pairs = [{c["node_a"]["id"], c["node_b"]["id"]} for c in _find_merge_candidates(engine, 25)]
        return {a, b} in pairs

    @staticmethod
    def _submit(engine, a, b, edge_type, *, merge_issued=True) -> dict:
        issued = _issued(engine, (a, b))
        issued["conflict_candidates"] = issued["merge_candidates"]
        if not merge_issued:
            issued["merge_candidates"] = []
        return engine.apply_maintenance_results(
            {"edges": [{"node_a_id": a, "node_b_id": b, "edge_type": edge_type}],
             "merges": [{"keep_id": a, "discard_id": b, "merged_content": "placeholder"}]},
            issued=issued,
        )

    @pytest.mark.parametrize("merge_issued", [True, False])
    @pytest.mark.parametrize("edge_type", ["none", "evolved_from"])
    def test_a_pair_judged_in_the_same_submission_is_offered_again(
        self, engine, three, edge_type, merge_issued
    ):
        a, b, _ = three
        assert self._offered(engine, a, b)

        counts = self._submit(engine, a, b, edge_type, merge_issued=merge_issued)

        assert (counts["merges"], counts["refused_merges"]) == (0, 1)
        assert counts["edges"] == (edge_type != "none")
        assert self._offered(engine, a, b)

    @pytest.mark.parametrize("unreadable", [False, True])
    def test_a_source_without_a_readable_file_is_refused_and_leaves_no_verdict(
        self, engine, three, unreadable
    ):
        """The index still holds the source, so its id resolves."""
        a, b, _ = three
        issued = _issued(engine, (a, b))
        path = engine.file_store._locate(b)
        if unreadable:
            path.write_text("---\nid: [unclosed\n---\nbody")
        else:
            path.unlink()

        counts = engine.apply_maintenance_results(
            {"edges": [{"node_a_id": a, "node_b_id": b, "edge_type": "none"}],
             "merges": [{"keep_id": a, "discard_id": b, "merged_content": GOOD_CONTENT}]},
            issued=issued,
        )

        assert (counts["merges"], counts["refused_merges"]) == (0, 1)
        assert b in counts["errors"][0]["reason"]
        checked = engine.db.conn.execute("SELECT COUNT(*) FROM auto_link_checked").fetchone()[0]
        assert checked == 0

    def test_a_verdict_from_an_earlier_run_stays(self, engine, three):
        a, b, _ = three
        engine.apply_maintenance_results(
            {"edges": [{"node_a_id": a, "node_b_id": b, "edge_type": "none"}]}
        )
        assert not self._offered(engine, a, b)

        counts = self._submit(engine, a, b, "none")

        assert counts["refused_merges"] == 1
        assert not self._offered(engine, a, b)


class _ObservedManager(MaintenanceManager):
    """Expose phase completion as events, so the test waits on a condition."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.prepared = threading.Event()
        self.finished = threading.Event()

    def _run_phase1(self, job_id):
        try:
            super()._run_phase1(job_id)
        finally:
            self.prepared.set()

    def _run_phase2(self, job_id, results):
        try:
            super()._run_phase2(job_id, results)
        finally:
            self.finished.set()


def test_phase2_checks_merges_against_the_batches_phase1_issued(engine, three, monkeypatch):
    from ormah.background import auto_linker, conflict_detector, consolidator, duplicate_merger

    keep, other, outsider = three
    pair = {"node_a": {"id": keep, "title": "a", "type": "fact", "space": None,
                       "content": "a"},
            "node_b": {"id": other, "title": "b", "type": "fact", "space": None,
                       "content": "b"},
            "similarity": 0.84}
    monkeypatch.setattr(auto_linker, "_find_link_candidates", lambda engine, limit: [])
    monkeypatch.setattr(conflict_detector, "_find_conflict_candidates", lambda engine, limit: [])
    monkeypatch.setattr(duplicate_merger, "_find_merge_candidates", lambda engine, limit: [pair])
    monkeypatch.setattr(consolidator, "_find_consolidation_clusters", lambda engine, limit: [])
    manager = _ObservedManager(engine)

    grant = manager.start_phase1()
    assert manager.prepared.wait(5)
    manager.submit_results(
        {"merges": [{"keep_id": keep, "discard_id": outsider, "merged_title": "t",
                     "merged_content": GOOD_CONTENT}]},
        job_id=grant["job_id"],
    )
    assert manager.finished.wait(5)

    status = manager.get_status(grant["job_id"])
    assert status["status"] == "completed"
    assert (status["apply_summary"]["merges"], len(status["apply_summary"]["errors"])) == (0, 1)
    assert status["apply_summary"]["refused_merges"] == 1
    assert engine.file_store.load(outsider) is not None


@pytest.mark.parametrize("edited", [False, True])
def test_phase2_applies_an_issued_merge_only_while_its_sources_are_unchanged(
    engine, three, monkeypatch, edited
):
    """The whole route: the finder's rows, the job's batches, and the check against them."""
    from ormah.background import duplicate_merger

    keep, other, _ = three
    rows = {
        r["id"]: dict(r)
        for r in engine.db.conn.execute("SELECT id, title, type, space, content FROM nodes")
    }
    pair = {"node_a": rows[keep], "node_b": rows[other], "similarity": 0.84}
    monkeypatch.setattr(duplicate_merger, "_find_merge_candidates", lambda engine, limit: [pair])
    manager = _ObservedManager(engine)
    grant = manager.start_phase1()
    assert manager.prepared.wait(5)
    if edited:
        engine.update_node(other, UpdateNodeRequest(content="Edited while the agent was reading."))

    manager.submit_results(
        {"merges": [{"keep_id": keep, "discard_id": other, "merged_content": GOOD_CONTENT}]},
        job_id=grant["job_id"],
    )
    assert manager.finished.wait(5)

    summary = manager.get_status(grant["job_id"])["apply_summary"]
    assert (summary["merges"], summary["refused_merges"]) == ((0, 1) if edited else (1, 0))


def _run_real_phases(engine, keep: str, other: str, between) -> dict:
    """Phase 1 with the real finder, then *between*, then Phase 2 with one merge of the pair."""
    manager = _ObservedManager(engine)
    grant = manager.start_phase1()
    assert manager.prepared.wait(30)
    batches = manager.get_status(grant["job_id"])["batches"]
    assert {keep, other} in [{c["node_a_id"], c["node_b_id"]} for c in batches["merge_candidates"]]
    between()
    manager.submit_results(
        {"merges": [{"keep_id": keep, "discard_id": other, "merged_content": GOOD_CONTENT}]},
        job_id=grant["job_id"],
    )
    assert manager.finished.wait(30)
    return manager.get_status(grant["job_id"])["apply_summary"]


class TestExpiryAcrossTheRealPhases:
    """Nothing is patched: the finder, the index rows, the job's batches and the files are real."""

    @pytest.fixture
    def pair(self, engine) -> list[str]:
        body = "The nightly export job writes one compressed archive per day to the shared bucket"
        return _seed(engine, f"{body}.", f"{body} too.")

    @pytest.mark.parametrize("position", [0, 1])
    @pytest.mark.parametrize("expiry,change", [
        (None, "invalidate"), (EXPIRY, "invalidate"), (EXPIRY, "remove"),
    ])
    def test_a_changed_expiry_is_refused(self, engine, pair, position, expiry, change):
        changed = pair[position]
        if expiry is not None:
            engine.update_node(changed, UpdateNodeRequest(valid_until=expiry))
        before = []

        def between():
            if change == "invalidate":
                engine.mark_outdated(changed)
            else:
                _remove_expiry(engine, changed)
            before.extend(engine.file_store.load(n) for n in pair)

        summary = _run_real_phases(engine, *pair, between)

        assert (summary["merges"], summary["refused_merges"]) == (0, 1)
        assert [e["reason"] for e in summary["errors"]] == [
            f"{changed} changed after Phase 1 (valid_until)"
        ]
        assert [engine.file_store.load(n) for n in pair] == before
        assert engine.db.conn.execute("SELECT COUNT(*) FROM auto_link_checked").fetchone()[0] == 0

    @pytest.mark.parametrize("expiry", [
        EXPIRY,
        EXPIRY.replace(microsecond=120),
        EXPIRY.replace(tzinfo=None),
        EXPIRY.astimezone(timezone(timedelta(hours=-3))),
    ])
    def test_an_expiry_from_before_phase1_that_did_not_change_is_applied(
        self, engine, pair, expiry
    ):
        for node_id in pair:
            engine.update_node(node_id, UpdateNodeRequest(valid_until=expiry))

        summary = _run_real_phases(engine, *pair, lambda: None)

        assert (summary["merges"], summary["refused_merges"], summary["errors"]) == (1, 0, [])
