"""Tests for conversation ingestion: dry_run, confidence, truncation."""

from __future__ import annotations

import json
import shutil
from unittest.mock import patch

import pytest

from ormah.engine import memory_engine
from ormah.models.node import NodeType

_LLM_PATCH = "ormah.background.llm_client.ingest_llm_generate"


class TestExtractionSchema:
    def test_extraction_passes_strict_schema(self, monkeypatch, engine):
        captured = {}

        def spy(settings, prompt, json_mode=True, **kwargs):
            captured.update(kwargs)
            return '{"memories": []}'

        monkeypatch.setattr(_LLM_PATCH, spy)
        engine._extract_memories_llm("some conversation text")
        assert (
            captured["response_format"]["json_schema"]["schema"]
            is memory_engine._INGEST_RESPONSE_SCHEMA
        )

    def test_fenced_json_with_inner_code_fence_is_parsed(self, engine):
        """Regression: a memory 'content' that quotes a ```-fenced code block must not
        truncate extraction. The old local ``_extract_json`` used a NON-GREEDY fence regex
        that cut the (valid) JSON at the first inner ``` -> 'Unterminated string' -> the
        method returned an error string -> the session_watcher cursor stalled on any coding
        session. Routing through the robust ``llm_client.extract_json`` (raw_decode-based)
        must recover the full document."""
        inner = json.dumps({
            "memories": [{
                "type": "procedure",
                "content": "Run the repro: ```python\nfoo()\n``` then check the output",
                "title": "Repro snippet",
                "tags": ["repro"],
                "about_self": False,
                "confidence": 0.8,
            }]
        })
        # The model wraps its (valid) JSON in a ```json fence, as claude -p often does.
        raw = "Here you go:\n\n```json\n" + inner + "\n```\n"
        with patch(_LLM_PATCH, return_value=raw):
            result = engine._extract_memories_llm("some conversation text")
        assert isinstance(result, list), f"expected parsed list, got error string: {result!r}"
        assert len(result) == 1
        assert result[0]["type"] == "procedure"
        assert "```python" in result[0]["content"]

    def test_null_optional_fields_do_not_crash_ingestion(self, engine):
        """The fallback (`result`) extraction path is not --json-schema-constrained, so a
        null for tags/about_self/confidence is genuinely plausible. None of the three is
        inside the loop's try/except (only node_type is) — a raw None must not raise, or
        the exception propagates as an error string and the session_watcher cursor never
        advances (infinite reprocess of the same slice)."""
        fake_llm_response = json.dumps({
            "memories": [
                {
                    "content": "x",
                    "type": "fact",
                    "title": "t",
                    "tags": None,
                    "about_self": None,
                    "confidence": None,
                },
            ]
        })
        with patch(_LLM_PATCH, return_value=fake_llm_response):
            result = engine.ingest_conversation(
                content="A conversation long enough to pass the length gate." * 3,
            )

        assert isinstance(result, list)
        assert len(result) == 1
        node = engine.file_store.load(result[0]["node_id"])
        assert node is not None
        assert node.confidence == 0.7
        assert "auto-ingested" in node.tags

    def test_null_content_is_skipped_not_crashed(self, engine):
        """content:null hits the same crash mode as the other three fields: `.get("content",
        "")` only applies its default on a MISSING key, not a null value, so `None.strip()`
        raises. Must instead be treated like empty content: skipped, no crash, cursor OK."""
        fake_llm_response = json.dumps({
            "memories": [
                {"content": None, "type": "fact", "title": "t"},
            ]
        })
        with patch(_LLM_PATCH, return_value=fake_llm_response):
            result = engine.ingest_conversation(
                content="A conversation long enough to pass the length gate." * 3,
            )

        assert result == []  # skipped, not crashed

    def test_zero_confidence_is_not_clobbered_to_default(self, engine):
        """confidence:0.0 is a legitimate, falsy value — must survive the `is None` check
        (an `or`-default would wrongly replace it with 0.7)."""
        fake_llm_response = json.dumps({
            "memories": [
                {"content": "x", "type": "fact", "title": "t", "confidence": 0.0},
            ]
        })
        with patch(_LLM_PATCH, return_value=fake_llm_response):
            result = engine.ingest_conversation(
                content="A conversation long enough to pass the length gate." * 3,
            )

        assert len(result) == 1
        node = engine.file_store.load(result[0]["node_id"])
        assert node.confidence == 0.0


@pytest.mark.integration
@pytest.mark.skipif(shutil.which("claude") is None, reason="claude CLI not installed")
def test_real_claude_cli_extraction_returns_well_formed_memories(engine):
    """Real claude_cli round-trip: mandatory schema must survive an actual `claude -p`
    call and produce a well-formed {"memories": [...]} structure (or a valid empty one)."""
    engine.settings.ingest_llm_provider = "claude_cli"
    engine.settings.ingest_llm_model = "claude-haiku-4-5-20251001"

    conversation = (
        "User: I've decided to use SQLite instead of Postgres for this project's local "
        "index, because the app is single-user and local-first, and I don't want to run "
        "a separate database server.\n"
        "Assistant: Got it, SQLite it is."
    )
    extracted = engine._extract_memories_llm(conversation)
    if isinstance(extracted, str):
        pytest.skip(f"claude CLI returned no usable output: {extracted}")

    assert isinstance(extracted, list)
    for mem in extracted:
        assert isinstance(mem, dict)
        assert isinstance(mem.get("content"), str) and mem["content"]
        assert mem.get("type") in {t.value for t in NodeType}


class TestIngestDryRun:
    def test_dry_run_returns_extracted_without_storing(self, engine):
        """dry_run=True should return extracted memories without calling remember()."""
        fake_llm_response = json.dumps(
            {
                "memories": [
                    {
                        "content": "User prefers dark mode for all editors",
                        "type": "preference",
                        "title": "Dark mode preference",
                        "tags": ["ui"],
                        "about_self": True,
                    },
                    {
                        "content": "Project uses FastAPI for the backend",
                        "type": "fact",
                        "title": "FastAPI backend",
                        "tags": ["architecture"],
                        "about_self": False,
                    },
                ]
            }
        )
        with patch(_LLM_PATCH, return_value=fake_llm_response):
            result = engine.ingest_conversation(
                content="A long enough conversation about preferences and architecture decisions." * 5,
                dry_run=True,
            )

        assert isinstance(result, list)
        assert len(result) == 2
        # Dry run results should NOT have node_id (nothing was stored)
        assert "node_id" not in result[0]
        # But should have content, title, type
        assert result[0]["title"] == "Dark mode preference"
        assert result[0]["type"] == "preference"
        assert result[0]["content"] == "User prefers dark mode for all editors"
        assert "auto-ingested" in result[0]["tags"]

    def test_dry_run_does_not_create_nodes(self, engine):
        """Verify no nodes are created during dry_run."""
        fake_llm_response = json.dumps(
            {
                "memories": [
                    {
                        "content": "Test memory that should not be stored",
                        "type": "fact",
                        "title": "Test memory",
                        "tags": [],
                    },
                ]
            }
        )
        # Count nodes before
        before = engine.db.conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]

        with patch(_LLM_PATCH, return_value=fake_llm_response):
            engine.ingest_conversation(
                content="Some conversation content." * 10,
                dry_run=True,
            )

        # Count nodes after — should be the same (only self node)
        after = engine.db.conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
        assert after == before


class TestIngestConfidence:
    def test_auto_ingested_memories_get_default_confidence(self, engine):
        """Auto-ingested memories should default to confidence=0.7."""
        fake_llm_response = json.dumps(
            {
                "memories": [
                    {
                        "content": "The project is called ormah",
                        "type": "fact",
                        "title": "Project name",
                        "tags": ["project"],
                    },
                ]
            }
        )
        with patch(_LLM_PATCH, return_value=fake_llm_response):
            result = engine.ingest_conversation(
                content="A conversation about the project." * 10,
            )

        assert isinstance(result, list)
        assert len(result) == 1
        node_id = result[0]["node_id"]

        # Load the node and check confidence
        node = engine.file_store.load(node_id)
        assert node is not None
        assert node.confidence == 0.7

    def test_llm_specified_confidence_preserved(self, engine):
        """If the LLM specifies confidence, it should be used."""
        fake_llm_response = json.dumps(
            {
                "memories": [
                    {
                        "content": "User might prefer vim keybindings",
                        "type": "preference",
                        "title": "Possible vim preference",
                        "tags": [],
                        "confidence": 0.4,
                    },
                ]
            }
        )
        with patch(_LLM_PATCH, return_value=fake_llm_response):
            result = engine.ingest_conversation(
                content="A conversation about editor preferences." * 10,
            )

        assert len(result) == 1
        node = engine.file_store.load(result[0]["node_id"])
        assert node.confidence == 0.4

    def test_dry_run_includes_confidence(self, engine):
        """dry_run results should include the confidence value."""
        fake_llm_response = json.dumps(
            {
                "memories": [
                    {
                        "content": "Some fact",
                        "type": "fact",
                        "title": "A fact",
                        "tags": [],
                    },
                ]
            }
        )
        with patch(_LLM_PATCH, return_value=fake_llm_response):
            result = engine.ingest_conversation(
                content="A conversation." * 10,
                dry_run=True,
            )

        assert result[0]["confidence"] == 0.7


class TestIngestTruncation:
    def test_content_truncated_to_setting(self, engine):
        """A single oversized turn (no line breaks) larger than ingest_max_content_chars is
        truncated to that hard cap rather than sent whole (chunking replaced whole-payload
        truncation; a single line still can't exceed the hard cap)."""
        engine.settings.ingest_max_content_chars = 2000
        engine.settings.ingest_chunk_chars = 2000
        marker = "ZQZQ"
        long_content = marker * 2000  # 8000 chars total, single line (no newlines)

        captured_prompt = {}

        def fake_llm(settings, prompt, **kwargs):
            captured_prompt["prompt"] = prompt
            return json.dumps({"memories": []})

        with patch(_LLM_PATCH, side_effect=fake_llm):
            engine.ingest_conversation(content=long_content)

        # The conversation text in the prompt should be truncated to 2000 chars
        # which means 500 full markers (each is 4 chars)
        prompt = captured_prompt["prompt"]
        marker_count = prompt.count(marker)
        assert marker_count == 500


def test_extraction_schema_and_prompt_wire_provenance():
    from ormah.engine import memory_engine as me
    item = me._INGEST_RESPONSE_SCHEMA["properties"]["memories"]["items"]
    assert item["properties"]["provenance"]["enum"] == ["material", "product"]
    assert "provenance" in item["required"]
    from ormah.ingest_prompt import _INGEST_LLM_RULES
    rules = _INGEST_LLM_RULES
    assert "material" in rules and "product" in rules
    assert '"provenance"' in rules  # appears in the output-format section


def _canned(provenance):
    m = {"content": "x" * 60, "type": "fact", "title": "t",
         "tags": [], "about_self": False, "confidence": 0.9, "provenance": provenance}
    if provenance is None:
        m.pop("provenance")
    return [m]


@pytest.mark.parametrize("gate,enforce,prov,kept", [
    (True,  True,  "material", False),   # enforced -> dropped
    (True,  False, "material", True),    # shadow (default) -> kept, would-drop only
    (True,  True,  "product",  True),
    (True,  True,  None,       True),    # missing label -> keep (errs toward Product)
    (True,  True,  "garbage",  True),    # unknown label -> keep
    (False, False, "material", True),    # kill-switch off -> keep
])
def test_relevance_gate_drop(engine, monkeypatch, gate, enforce, prov, kept):
    engine.settings.ingest_relevance_gate = gate
    engine.settings.ingest_relevance_gate_enforce = enforce
    monkeypatch.setattr(type(engine), "_extract_memories_llm", lambda self, c: _canned(prov))
    out = engine.ingest_conversation("hello world " * 20, dry_run=True)
    assert (len(out) == 1) is kept


def test_dropped_material_is_recorded(engine, monkeypatch, tmp_path):
    from ormah.engine import relevance_quarantine as q
    monkeypatch.setattr(q, "quarantine_path", lambda s: tmp_path / "q.jsonl")
    engine.settings.ingest_relevance_gate = True
    monkeypatch.setattr(type(engine), "_extract_memories_llm", lambda self, c: _canned("material"))
    engine.ingest_conversation("hello world " * 20, dry_run=False, space="proj")
    assert len(list(q.iter_dropped(engine.settings))) == 1


def test_dropped_material_records_effective_provider_and_model(engine, monkeypatch, tmp_path):
    """provider/model in the ledger must be the EFFECTIVE (resolved) values used by the
    actual extraction call, not the (usually empty) ingest_llm_provider/model override
    fields -- those fall back to llm_provider/llm_model when unset."""
    from ormah.engine import relevance_quarantine as q
    monkeypatch.setattr(q, "quarantine_path", lambda s: tmp_path / "q.jsonl")
    engine.settings.ingest_relevance_gate = True
    engine.settings.ingest_llm_provider = ""
    engine.settings.ingest_llm_model = ""
    engine.settings.llm_provider = "claude_cli"
    engine.settings.llm_model = "claude-haiku-4-5-20251001"
    monkeypatch.setattr(type(engine), "_extract_memories_llm", lambda self, c: _canned("material"))
    engine.ingest_conversation("hello world " * 20, dry_run=False, space="proj")
    rows = list(q.iter_dropped(engine.settings))
    assert len(rows) == 1
    assert rows[0]["provider"] == "claude_cli"
    assert rows[0]["model"] == "claude-haiku-4-5-20251001"


def test_quarantine_write_failure_fails_open_and_keeps_material(engine, monkeypatch):
    """Fail-open (council fix): a drop must only happen WITH a recovery record. If the
    ledger write fails while enforcing, the Material candidate is KEPT (not dropped) and
    the sibling from the same batch is not lost either; no exception propagates."""
    from ormah.engine import relevance_quarantine as q

    def _boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(q, "record_dropped", _boom)
    engine.settings.ingest_relevance_gate = True
    engine.settings.ingest_relevance_gate_enforce = True
    material = _canned("material")[0]
    product = _canned("product")[0]
    product["content"] = "y" * 60  # distinct content from the material candidate
    monkeypatch.setattr(
        type(engine), "_extract_memories_llm", lambda self, c: [material, product]
    )
    created = engine.ingest_conversation("hello world " * 20, dry_run=False, space="proj")
    # does not raise (implicit); material kept (fail-open) AND sibling product not lost
    assert len(created) == 2
    titles = {c["title"] for c in created}
    assert titles == {material["title"], product["title"]}


def test_enforce_true_drops_material_with_successful_record(engine, monkeypatch, tmp_path):
    """enforce=True + a successful ledger write -> the memory is actually dropped."""
    from ormah.engine import relevance_quarantine as q
    monkeypatch.setattr(q, "quarantine_path", lambda s: tmp_path / "q.jsonl")
    engine.settings.ingest_relevance_gate = True
    engine.settings.ingest_relevance_gate_enforce = True
    monkeypatch.setattr(type(engine), "_extract_memories_llm", lambda self, c: _canned("material"))
    created = engine.ingest_conversation("hello world " * 20, dry_run=False, space="proj")
    assert created == []
    assert len(list(q.iter_dropped(engine.settings))) == 1


def test_shadow_mode_default_keeps_material_and_records(engine, monkeypatch, tmp_path):
    """Default (no enforce set) is SHADOW: Material is kept in output but still recorded
    to the quarantine ledger so the label can be validated against real data."""
    from ormah.engine import relevance_quarantine as q
    monkeypatch.setattr(q, "quarantine_path", lambda s: tmp_path / "q.jsonl")
    engine.settings.ingest_relevance_gate = True
    assert engine.settings.ingest_relevance_gate_enforce is False
    monkeypatch.setattr(type(engine), "_extract_memories_llm", lambda self, c: _canned("material"))
    created = engine.ingest_conversation("hello world " * 20, dry_run=False, space="proj")
    assert len(created) == 1
    assert len(list(q.iter_dropped(engine.settings))) == 1


def test_enforce_true_dry_run_drops_from_preview_without_ledger_write(engine, monkeypatch, tmp_path):
    """enforce=True + dry_run: the Material candidate is absent from the preview, but the
    ledger is never touched during a dry run (dry_run never writes)."""
    from ormah.engine import relevance_quarantine as q
    monkeypatch.setattr(q, "quarantine_path", lambda s: tmp_path / "q.jsonl")
    engine.settings.ingest_relevance_gate = True
    engine.settings.ingest_relevance_gate_enforce = True
    monkeypatch.setattr(type(engine), "_extract_memories_llm", lambda self, c: _canned("material"))
    out = engine.ingest_conversation("hello world " * 20, dry_run=True, space="proj")
    assert out == []
    assert list(q.iter_dropped(engine.settings)) == []


def test_shadow_mode_dry_run_keeps_in_preview_without_ledger_write(engine, monkeypatch, tmp_path):
    """Shadow (default) + dry_run: the Material candidate stays in the preview and the
    ledger is never touched during a dry run."""
    from ormah.engine import relevance_quarantine as q
    monkeypatch.setattr(q, "quarantine_path", lambda s: tmp_path / "q.jsonl")
    engine.settings.ingest_relevance_gate = True
    monkeypatch.setattr(type(engine), "_extract_memories_llm", lambda self, c: _canned("material"))
    out = engine.ingest_conversation("hello world " * 20, dry_run=True, space="proj")
    assert len(out) == 1
    assert list(q.iter_dropped(engine.settings)) == []


def test_enforce_setting_drops_material_without_a_code_guard(engine, monkeypatch, tmp_path):
    """Lean path (ADR-0002, 2026-07-20): there is no _RELEVANCE_ENFORCE_AVAILABLE code
    guard anymore. The runtime setting alone flips enforcement — set it and Material is
    actually dropped (with a best-effort ledger record), flipped only after a shadow run
    is reviewed on real data."""
    from ormah.engine import relevance_quarantine as q
    monkeypatch.setattr(q, "quarantine_path", lambda s: tmp_path / "q.jsonl")
    engine.settings.ingest_relevance_gate = True
    engine.settings.ingest_relevance_gate_enforce = True
    monkeypatch.setattr(type(engine), "_extract_memories_llm", lambda self, c: _canned("material"))
    created = engine.ingest_conversation("hello world " * 20, dry_run=False, space="proj")
    assert created == []
    assert len(list(q.iter_dropped(engine.settings))) == 1


def test_extraction_runs_unlocked_and_dedup_stores_under_one_acquisition(engine):
    """The change, stated structurally: the LLM extraction stops holding L_mem, and the
    dedup check moves inside the same acquisition as the write it guards (#240)."""
    from tests.test_background.lock_probe import install_probe

    fake_llm_response = json.dumps({
        "memories": [{
            "content": "The team standardized on FastAPI for every new backend service",
            "type": "fact",
            "title": "FastAPI standard",
            "tags": [],
            "about_self": False,
        }]
    })

    probe = install_probe(engine)
    lock_held_during_extract = []
    lock_held_during_dedup = []

    real_extract = engine._extract_memories_llm
    real_is_duplicate = engine._is_duplicate_memory

    def watched_extract(content):
        lock_held_during_extract.append(probe.held)
        return real_extract(content)

    def watched_is_duplicate(content):
        lock_held_during_dedup.append(probe.held)
        return real_is_duplicate(content)

    engine._extract_memories_llm = watched_extract
    engine._is_duplicate_memory = watched_is_duplicate

    with patch(_LLM_PATCH, return_value=fake_llm_response):
        created = engine.ingest_conversation(
            content="A long enough conversation about backend architecture." * 5)

    assert created, "nothing was ingested — the fixture stopped exercising the store path"
    assert lock_held_during_extract == [False], "L_mem was held across the LLM extraction"
    assert lock_held_during_dedup, "the dedup check never ran"
    assert all(lock_held_during_dedup), "the dedup check ran outside the lock that guards the write"


def test_concurrent_ingests_of_the_same_content_create_one_node(engine):
    """Two ingests racing on the same content must still produce one node (#240).

    The barrier sits in the *extraction* phase, which this change makes unlocked, so both
    threads finish extracting before either reaches its apply step. That is the window the
    in-lock dedup revalidation has to close.
    """
    import threading

    fake_llm_response = json.dumps({
        "memories": [{
            "content": "The team standardized on FastAPI for every new backend service",
            "type": "fact",
            "title": "FastAPI standard",
            "tags": [],
            "about_self": False,
        }]
    })

    barrier = threading.Barrier(2)
    real_extract = engine._extract_memories_llm

    def synced_extract(content):
        result = real_extract(content)
        barrier.wait(timeout=10.0)  # both threads leave extraction together
        return result

    engine._extract_memories_llm = synced_extract
    errors: list[BaseException] = []

    def run():
        try:
            with patch(_LLM_PATCH, return_value=fake_llm_response):
                engine.ingest_conversation(
                    content="A long enough conversation about backend architecture." * 5)
        except BaseException as exc:  # noqa: BLE001 — the test asserts on what was raised
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20.0)

    assert not errors, f"an ingest raised: {errors}"
    assert not any(t.is_alive() for t in threads)
    rows = engine.db.conn.execute(
        "SELECT COUNT(*) AS c FROM nodes WHERE title = 'FastAPI standard'"
    ).fetchone()
    assert rows["c"] == 1


def _has_self_edge(engine, node_id):
    return engine.db.conn.execute(
        "SELECT 1 FROM edges WHERE source_id = ? AND target_id = ? AND edge_type = 'defines'",
        (engine.user_node_id, node_id),
    ).fetchone() is not None


class TestIngestAboutSelf:
    """The Extractor over-labels, so only person/preference keep about_self."""

    def _ingest(self, engine, memory, **kwargs):
        memory = {
            "content": "The ormah server listens on port 8787",
            "title": "Ormah server port",
            "tags": ["ormah"],
            **memory,
        }
        with patch(_LLM_PATCH, return_value=json.dumps({"memories": [memory]})):
            result = engine.ingest_conversation(content="A conversation." * 10, **kwargs)
        assert len(result) == 1
        return result[0]

    @pytest.mark.parametrize("node_type", ["fact", "decision", "procedure", "not-a-type"])
    @pytest.mark.parametrize(
        "label",
        [{"about_self": True}, {"tags": ["ormah", "about_self"]}],
        ids=["flag", "tag"],
    )
    def test_other_types_are_stored_without_the_label(self, engine, node_type, label):
        memory = {"type": node_type, **label}
        dry = self._ingest(engine, memory, space="proj", dry_run=True)
        node_id = self._ingest(engine, memory, space="proj")["node_id"]

        node = engine.file_store.load(node_id)
        assert node.tags == ["ormah", "auto-ingested"]
        assert node.space == "proj"
        assert node.space_locked is False
        assert not _has_self_edge(engine, node_id)
        assert dry["about_self"] is False
        assert dry["tags"] == node.tags

    @pytest.mark.parametrize("node_type", ["person", "preference"])
    @pytest.mark.parametrize(
        "label",
        [{"about_self": True}, {"tags": ["ormah", "about_self"]}],
        ids=["flag", "tag"],
    )
    def test_person_and_preference_keep_the_label(self, engine, node_type, label):
        memory = {"type": node_type, **label}
        dry = self._ingest(engine, memory, space="proj", dry_run=True)
        node_id = self._ingest(engine, memory, space="proj")["node_id"]

        node = engine.file_store.load(node_id)
        assert node.tags.count("about_self") == 1
        assert node.space is None
        assert node.space_locked is True
        assert _has_self_edge(engine, node_id)
        assert dry["about_self"] is True
        assert dry["tags"] == node.tags

    @pytest.mark.parametrize("value", [False, "false"])
    def test_an_unlabelled_preference_stays_unlabelled(self, engine, value):
        memory = {"type": "preference", "about_self": value}
        dry = self._ingest(engine, memory, dry_run=True)
        node_id = self._ingest(engine, memory)["node_id"]

        assert "about_self" not in engine.file_store.load(node_id).tags
        assert not _has_self_edge(engine, node_id)
        assert dry["about_self"] is False

    def test_the_prompt_asks_for_the_label_only_on_person_and_preference(self, engine):
        with patch(_LLM_PATCH, return_value='{"memories": []}') as llm:
            engine.ingest_conversation(content="A conversation." * 10)

        prompt = llm.call_args.args[1]
        assert '"about_self": true only when "type" is "person" or "preference"' in prompt
        assert "Set about_self=true" not in prompt
