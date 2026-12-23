"""Phase 1 of run_maintenance stays inline: the result size has an upper bound."""

from __future__ import annotations

import re
import uuid

import pytest

from ormah.adapters.mcp_adapter import _format_maintenance_batches

INLINE_LIMIT = 50_000  # Claude Code saves a larger MCP text result to a file
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
PAIR_BATCHES = ("link_candidates", "conflict_candidates", "merge_candidates")


def _node(title_len: int = 60, content_len: int = 400, title: str | None = None) -> dict:
    return {
        "id": str(uuid.uuid4()),
        "title": title if title is not None else "t" * title_len,
        "type": "observation",
        "space": "ormah",
        "content": "c" * content_len,
    }


def _pair(a: dict | None = None, b: dict | None = None) -> dict:
    return {"node_a": a or _node(), "node_b": b or _node(), "similarity": 0.91}


def _cluster(n: int = 5) -> list[dict]:
    return [_node() for _ in range(n)]


def _non_bmp_node() -> dict:
    # Every field over its cap, in a character that JS ``.length`` counts as 2.
    return {"id": str(uuid.uuid4()), "title": "\U0001F600" * 300, "type": "fact",
            "space": "\U0001F600" * 100, "content": "\U0001F600" * 500}


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _patch_finders(monkeypatch, link=(), conflict=(), merge=(), clusters=()):
    from ormah.background import auto_linker, conflict_detector, consolidator, duplicate_merger

    monkeypatch.setattr(auto_linker, "_find_link_candidates", lambda engine, limit: list(link))
    monkeypatch.setattr(
        conflict_detector, "_find_conflict_candidates", lambda engine, limit: list(conflict)
    )
    monkeypatch.setattr(
        duplicate_merger, "_find_merge_candidates", lambda engine, limit: list(merge)
    )
    monkeypatch.setattr(
        consolidator, "_find_consolidation_clusters", lambda engine, limit: list(clusters)
    )


def _format(batches: dict) -> str:
    return _format_maintenance_batches(batches, "job-" + "0" * 32, "2026-10-13T12:00:00+00:00")


def _ids_in_batches(batches: dict) -> set[str]:
    ids = set()
    for name in PAIR_BATCHES:
        for c in batches[name]:
            ids.update((c["node_a_id"], c["node_b_id"]))
    for cluster in batches["consolidation_clusters"]:
        ids.update(n["id"] for n in cluster)
    return ids


def _full_backlog(monkeypatch) -> dict:
    """The worked example: 25 pairs per batch and 4 clusters of 5 nodes."""
    backlog = {
        "link": [_pair() for _ in range(25)],
        "conflict": [_pair() for _ in range(25)],
        "merge": [_pair() for _ in range(25)],
        "clusters": [_cluster() for _ in range(4)],
    }
    _patch_finders(monkeypatch, **backlog)
    return backlog


class TestPhase1ResultSize:

    def test_full_backlog_formats_under_inline_limit(self, engine, monkeypatch):
        _full_backlog(monkeypatch)

        text = _format(engine.get_maintenance_batches())

        assert len(text) < INLINE_LIMIT

    def test_text_and_issued_batches_hold_the_same_candidates(self, engine, monkeypatch):
        # Passes on the pre-fix code too (nothing was cut); guards a future formatter cut.
        _full_backlog(monkeypatch)

        batches = engine.get_maintenance_batches()
        text = _format(batches)

        assert set(UUID_RE.findall(text)) == _ids_in_batches(batches)

    def test_long_title_stays_under_inline_limit(self, engine, monkeypatch):
        backlog = _full_backlog(monkeypatch)
        backlog["link"][0] = _pair(a=_node(title="T" * 100_001))
        _patch_finders(monkeypatch, **backlog)

        text = _format(engine.get_maintenance_batches())

        assert len(text) < INLINE_LIMIT

    def test_small_backlog_is_not_cut(self, engine, monkeypatch):
        _patch_finders(
            monkeypatch, link=[_pair(), _pair()], merge=[_pair()], clusters=[_cluster(3)]
        )

        bounded = engine.get_maintenance_batches()
        engine.settings.claude_maintenance_payload_max_chars = 10**9
        unbounded = engine.get_maintenance_batches()

        assert bounded == unbounded
        assert bounded["summary"] == "2 link candidates, 1 merge candidates, 1 cluster(s)"


class TestBudgetAllocation:

    def test_tight_budget_gives_every_batch_some_work(self, engine, monkeypatch):
        _full_backlog(monkeypatch)
        engine.settings.claude_maintenance_payload_max_chars = 10_000

        batches = engine.get_maintenance_batches()

        for name in (*PAIR_BATCHES, "consolidation_clusters"):
            assert batches[name], f"{name} starved"
        assert sum(len(batches[name]) for name in PAIR_BATCHES) < 75

    def test_summary_counts_only_emitted_candidates(self, engine, monkeypatch):
        _full_backlog(monkeypatch)
        engine.settings.claude_maintenance_payload_max_chars = 9_500

        batches = engine.get_maintenance_batches()

        # A pair costs 112 plus 2 x 544 for its memories, a cluster 2,712; section headers 136
        # (memories), 128 (link, conflict), 184 (merge), 88 (clusters). Turn 1 costs 6,976;
        # turn 2 fits link and conflict, then 124 remain.
        assert batches["summary"] == (
            "2 link candidates, 2 conflict candidates, 1 merge candidates, 1 cluster(s)"
        )
        assert [len(batches[n]) for n in (*PAIR_BATCHES, "consolidation_clusters")] == [2, 2, 1, 1]

    def test_item_that_does_not_fit_stays_out_and_the_other_batches_continue(
        self, engine, monkeypatch
    ):
        big_cluster = [_node(title_len=200, content_len=500) for _ in range(5)]
        _patch_finders(
            monkeypatch,
            link=[_pair() for _ in range(5)],
            conflict=[_pair() for _ in range(5)],
            merge=[_pair() for _ in range(5)],
            clusters=[big_cluster],
        )
        # One turn of pairs costs 136 + 1,328 + 1,328 + 1,384; the cluster then needs 4,000 but
        # 3,700 remain, and the second turn of pairs needs 3 x 1,200 = 3,600.
        engine.settings.claude_maintenance_payload_max_chars = 4_176 + 3_700

        batches = engine.get_maintenance_batches()

        assert batches["consolidation_clusters"] == []
        assert [len(batches[n]) for n in PAIR_BATCHES] == [2, 2, 2]

    @pytest.mark.parametrize("budget", [1_600, 3_000])
    def test_pair_in_two_batches_is_emitted_or_cut_whole(self, engine, monkeypatch, budget):
        pair = _pair()
        _patch_finders(monkeypatch, link=[pair], merge=[dict(pair, score=0.9)])
        # The link occurrence with both headers costs 1,464; the merge one adds 184 + 112.
        engine.settings.claude_maintenance_payload_max_chars = budget

        batches = engine.get_maintenance_batches()

        in_link = len(batches["link_candidates"]) == 1
        in_merge = len(batches["merge_candidates"]) == 1
        assert in_link == in_merge
        assert in_link == (budget >= 1_760)


class TestPairEvidence:
    """A merge or conflict pair reaches the agent whole; every other cut is marked."""

    @staticmethod
    def _seed_near_duplicates(engine, copies: int = 2) -> dict[str, str]:
        from ormah.models.node import CreateNodeRequest, NodeType

        engine.settings.auto_link_similarity_threshold = 999.0  # remember() must not link them
        contents = [("Python indentation defines block scope. " * 60)[:1999] + end for end in "XYZ"[:copies]]
        return {
            engine.remember(CreateNodeRequest(
                content=content, type=NodeType.fact, title="Python indentation", space="lang",
            ))[0]: content
            for content in contents
        }

    @pytest.mark.parametrize("batch", ["conflict_candidates", "merge_candidates"])
    def test_real_pair_of_2000_characters_reaches_the_agent_whole(self, engine, batch):
        engine.settings.conflict_check_all_spaces = True
        contents = self._seed_near_duplicates(engine)

        batches = engine.get_maintenance_batches()
        text = _format(batches)

        assert set(contents) in [{c["node_a_id"], c["node_b_id"]} for c in batches[batch]]
        for node_id, content in contents.items():
            assert len(content) == 2_000
            node = batches["nodes"][node_id]
            assert (node["content"], node["space"], node["complete"]) == (content, "lang", True)
            assert content in text

    def test_memory_in_two_pairs_appears_once(self, engine, monkeypatch):
        shared = dict(_node(), content="shared body " * 100)
        first, second = _pair(a=shared), _pair(b=shared)
        _patch_finders(monkeypatch, merge=[first], conflict=[second])

        batches = engine.get_maintenance_batches()

        assert len(batches["nodes"]) == 3
        assert _format(batches).count(shared["content"].strip()) == 1

    def test_pairs_over_the_budget_stay_out_and_the_issued_ones_are_complete(
        self, engine, monkeypatch
    ):
        # Contents of 2 x 20,000, 2 x 2,000 and 2 x 2,000 against 6,000: only one small pair
        # fits, and the oversized pair in front does not keep it out.
        big, small, later = (
            _pair(a=_node(content_len=n), b=_node(content_len=n)) for n in (20_000, 2_000, 2_000)
        )
        _patch_finders(monkeypatch, merge=[big, small, later])
        engine.settings.claude_maintenance_payload_max_chars = 6_000

        batches = engine.get_maintenance_batches()

        assert [c["node_a_id"] for c in batches["merge_candidates"]] == [small["node_a"]["id"]]
        assert set(batches["nodes"]) == {small["node_a"]["id"], small["node_b"]["id"]}
        assert all(n["complete"] for n in batches["nodes"].values())

    def test_pair_left_out_for_its_size_comes_back_in_the_next_run(self, engine):
        self._seed_near_duplicates(engine, copies=3)  # three pairs, and the budget holds one
        engine.settings.claude_maintenance_payload_max_chars = 6_000

        def issued_pairs() -> set[frozenset[str]]:
            batches = engine.get_maintenance_batches()
            return {
                frozenset((c["node_a_id"], c["node_b_id"])) for c in batches["merge_candidates"]
            }

        seen: set[frozenset[str]] = set()
        for _ in range(3):
            pairs = issued_pairs()
            assert len(pairs) == 1 and not pairs & seen
            seen |= pairs
            [(a, b)] = pairs
            engine.apply_maintenance_results(
                {"edges": [{"node_a_id": a, "node_b_id": b, "edge_type": "none"}]}
            )
        assert issued_pairs() == set()

    @pytest.mark.parametrize("field,length", [("content", 600), ("title", 300), ("space", 100)])
    def test_cut_field_of_a_link_node_is_flagged_and_marked(
        self, engine, monkeypatch, field, length
    ):
        from ormah.engine.maintenance_budget import CUT_MARKER

        node = dict(_node(), **{field: "z" * length})
        pair = _pair(a=node)
        _patch_finders(monkeypatch, link=[pair])

        batches = engine.get_maintenance_batches()

        shown = batches["nodes"][node["id"]]
        assert shown["complete"] is False
        assert shown[field].endswith("z" + CUT_MARKER)
        assert batches["nodes"][pair["node_b"]["id"]]["complete"] is True
        assert shown[field] in _format(batches)

    def test_link_node_that_is_also_a_merge_source_is_sent_whole(self, engine, monkeypatch):
        shared = _node(content_len=900)
        _patch_finders(monkeypatch, link=[_pair(a=shared)], merge=[_pair(a=shared)])

        node = engine.get_maintenance_batches()["nodes"][shared["id"]]

        assert (node["content"], node["complete"]) == (shared["content"], True)

    def test_cut_title_of_a_cluster_node_is_flagged_and_marked(self, engine, monkeypatch):
        from ormah.engine.maintenance_budget import CUT_MARKER

        _patch_finders(monkeypatch, clusters=[[_node(title_len=300), _node()]])

        cut, whole = engine.get_maintenance_batches()["consolidation_clusters"][0]

        assert cut["title"].endswith(CUT_MARKER)
        assert (cut["complete"], whole["complete"]) == (False, True)


class TestFormattedSizeBound:
    """The estimate is an upper bound: the formatted sections never pass the budget."""

    @staticmethod
    def _worst_case_node(content_len: int) -> dict:
        # Empty title and space and a content the formatter prints whole maximize labels per char.
        return {"id": str(uuid.uuid4()), "title": "", "type": "fact", "space": "",
                "content": "c" * content_len}

    @pytest.mark.parametrize("budget", [5_000, 20_000, 45_000, 90_000])
    def test_sections_fit_the_budget(self, engine, monkeypatch, budget):
        def pair():
            return {"node_a": self._worst_case_node(300), "node_b": self._worst_case_node(300),
                    "similarity": -0.5}

        _patch_finders(
            monkeypatch,
            link=[pair() for _ in range(150)],
            conflict=[pair() for _ in range(150)],
            merge=[pair() for _ in range(150)],
            clusters=[[self._worst_case_node(200) for _ in range(5)] for _ in range(4)],
        )
        engine.settings.claude_maintenance_payload_max_chars = budget

        batches = engine.get_maintenance_batches()
        text = _format(batches)
        sections = text[text.index("## "):]

        assert len(batches["link_candidates"]) < 150  # the budget binds
        assert len(sections) <= budget

    @pytest.mark.parametrize("budget", [5_000, 45_000, 90_000])
    def test_non_bmp_sections_fit_the_budget_in_utf16_units(self, engine, monkeypatch, budget):
        # Claude Code measures the result with JS ``.length``, so the bound is in UTF-16 units.
        def pair():
            return {"node_a": _non_bmp_node(), "node_b": _non_bmp_node(), "similarity": 0.9}

        _patch_finders(
            monkeypatch,
            link=[pair() for _ in range(40)],
            conflict=[pair() for _ in range(40)],
            merge=[pair() for _ in range(40)],
            clusters=[[_non_bmp_node() for _ in range(5)] for _ in range(4)],
        )
        engine.settings.claude_maintenance_payload_max_chars = budget

        batches = engine.get_maintenance_batches()
        text = _format(batches)
        sections = text[text.index("## "):]

        assert batches["link_candidates"]  # the run still issues work
        assert _utf16_len(sections) <= budget

    def test_non_bmp_cluster_fits_the_validator_minimum(self, engine, monkeypatch):
        # The settings validator accepts a budget of max_item_cost: a cluster at the field
        # caps must fit it, or the consolidation batch never goes out.
        from ormah.engine.maintenance_budget import max_item_cost

        nodes = engine.settings.consolidation_max_cluster_nodes
        _patch_finders(monkeypatch, clusters=[[_non_bmp_node() for _ in range(nodes)]])
        engine.settings.claude_maintenance_payload_max_chars = max_item_cost(
            nodes, engine.settings.claude_maintenance_cluster_max_chars
        )

        assert len(engine.get_maintenance_batches()["consolidation_clusters"]) == 1


class TestOverheadCalibration:
    """The estimate of one item is never below what the formatter prints for it."""

    @staticmethod
    def _smallest_budget_that_emits_all(batches: dict) -> int:
        from ormah.engine.maintenance_budget import fit_to_budget

        def emits_all(budget: int) -> bool:
            cut = fit_to_budget(batches, budget)
            return all(len(cut[name]) == len(batches[name]) for name in batches)

        low, high = 0, 10**7
        while low < high:
            mid = (low + high) // 2
            low, high = (low, mid) if emits_all(mid) else (mid + 1, high)
        return low

    @pytest.mark.parametrize("count", [1, 100])
    @pytest.mark.parametrize("batch", [*PAIR_BATCHES, "consolidation_clusters"])
    def test_formatted_section_fits_its_estimate(self, batch, count):
        def node(content_len):
            return {"id": str(uuid.uuid4()), "title": "", "type": "fact", "space": "",
                    "content": "c" * content_len}

        if batch == "consolidation_clusters":
            items = [[node(200) for _ in range(5)] for _ in range(count)]
        else:
            items = [{"node_a": node(300), "node_b": node(300), "similarity": -0.5}
                     for _ in range(count)]
        batches = {name: [] for name in (*PAIR_BATCHES, "consolidation_clusters")}
        batches[batch] = items

        from ormah.engine.maintenance_budget import fit_to_budget

        estimate = self._smallest_budget_that_emits_all(batches)
        text = _format(dict(fit_to_budget(batches, 10**9), summary="x"))

        assert len(text[text.index("## "):]) <= estimate


class TestCutPairStaysPending:

    def test_cut_pair_group_returns_in_a_later_run(self, engine):
        """A link verdict on an emitted occurrence must not hide the merge occurrence."""
        from ormah.background.duplicate_merger import _find_merge_candidates
        from ormah.models.node import CreateNodeRequest, NodeType

        engine.settings.auto_link_similarity_threshold = 999.0  # remember() must not link them
        ids = [
            engine.remember(CreateNodeRequest(
                content="Python uses indentation to define code block scope.",
                type=NodeType.fact,
                title="Python indentation defines block scope",
            ))[0]
            for _ in range(2)
        ]
        engine.settings.auto_link_similarity_threshold = 0.0
        pair = tuple(sorted(ids))

        def pairs(batch: list[dict]) -> set[tuple[str, str]]:
            return {tuple(sorted((c["node_a_id"], c["node_b_id"]))) for c in batch}

        def apply_none(checked: set[tuple[str, str]]) -> None:
            engine.apply_maintenance_results({
                "edges": [
                    {"node_a_id": a, "node_b_id": b, "edge_type": "none", "reason": "phase 2"}
                    for a, b in checked
                ]
            })

        # Settle every other pair (the self node pairs with both), so this pair leads each batch.
        engine.settings.claude_maintenance_payload_max_chars = 10**9
        full = engine.get_maintenance_batches()
        apply_none(set().union(*(pairs(full[name]) for name in PAIR_BATCHES)) - {pair})
        full = engine.get_maintenance_batches()
        assert pairs(full["link_candidates"]) == {pair}
        assert pairs(full["merge_candidates"]) == {pair}

        # One occurrence with its section header fits; the whole group does not.
        engine.settings.claude_maintenance_payload_max_chars = 750
        issued = engine.get_maintenance_batches()
        apply_none(set().union(*(pairs(issued[name]) for name in PAIR_BATCHES)))

        assert pair in {
            tuple(sorted((c["node_a"]["id"], c["node_b"]["id"])))
            for c in _find_merge_candidates(engine, limit=25)
        }
