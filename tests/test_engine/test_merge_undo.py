"""Tests for execute_merge and undo_merge operations."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from ormah.background.auto_cluster import run_auto_cluster
from ormah.background.decay_manager import run_decay
from ormah.models.node import (
    Connection,
    ConnectRequest,
    CreateNodeRequest,
    EdgeType,
    NodeType,
    Tier,
    UpdateNodeRequest,
)
from ormah.store.markdown import parse_node
from tests.confirmed_use_helpers import reinforce


def _create_node(engine, title="Test", content="Test content", node_type=NodeType.fact, **kwargs):
    """Helper to create a node, returns (id, slug)."""
    req = CreateNodeRequest(content=content, type=node_type, title=title, tags=["test"], **kwargs)
    return engine.remember(req, agent_id="test")


# --- Basic merge ---

def test_merge_keeps_higher_tier_node(engine):
    """When merging nodes of different tiers, the higher-tier node is kept."""
    id_a, _ = _create_node(engine, title="Core fact", content="Important info")
    id_b, _ = _create_node(engine, title="Working fact", content="Less important info")

    # Promote node A to core
    node_a = engine.file_store.load(id_a)
    from ormah.models.node import Tier
    node_a.tier = Tier.core
    engine.file_store.save(node_a)
    engine.db.conn.execute("UPDATE nodes SET tier = 'core' WHERE id = ?", (id_a,))
    engine.db.conn.commit()

    result = engine.execute_merge(id_a, id_b)

    assert id_a in result
    assert "kept" in result
    assert engine.file_store.load(id_a) is not None
    assert engine.file_store.load(id_b) is None


def test_merge_keeps_longer_content_same_tier(engine):
    """When tiers match, the node with more content is kept."""
    id_a, _ = _create_node(engine, title="Short", content="Short.")
    id_b, _ = _create_node(engine, title="Long", content="This is a much longer description with detail.")

    engine.execute_merge(id_a, id_b)

    assert engine.file_store.load(id_b) is not None
    assert engine.file_store.load(id_a) is None


def test_merge_applies_llm_content(engine):
    """Merged content/title from LLM is applied to the kept node."""
    id_a, _ = _create_node(engine, title="Python", content="Python is a language.")
    id_b, _ = _create_node(engine, title="Python lang", content="Python is popular.")

    engine.execute_merge(
        id_a, id_b,
        merged_content="Python is a popular programming language.",
        merged_title="Python Programming Language",
    )

    kept = engine.file_store.load(id_a) or engine.file_store.load(id_b)
    assert kept is not None
    assert kept.content == "Python is a popular programming language."
    assert kept.title == "Python Programming Language"


def test_merge_combines_tags(engine):
    """Tags from the removed node are merged into the kept node."""
    id_a, _ = _create_node(engine, title="A", content="Content A long enough")
    id_b, _ = _create_node(engine, title="B", content="Content B")

    # Add unique tags to B
    node_b = engine.file_store.load(id_b)
    node_b.tags.append("unique-tag")
    engine.file_store.save(node_b)

    engine.execute_merge(id_a, id_b)

    kept = engine.file_store.load(id_a)
    assert kept is not None
    assert "unique-tag" in kept.tags


# --- Edge remapping ---

def test_merge_remaps_edges(engine):
    """Edges from the removed node are remapped to the kept node."""
    id_a, _ = _create_node(engine, title="Kept", content="This node will be kept because longer")
    id_b, _ = _create_node(engine, title="Removed", content="Shorter content")
    id_c, _ = _create_node(engine, title="Neighbor", content="A neighbor node")

    # Create edge: B -> C
    engine.connect(ConnectRequest(
        source_id=id_b, target_id=id_c, edge=EdgeType.supports, weight=0.8
    ))

    engine.execute_merge(id_a, id_b)

    # Edge should now be A -> C (remapped)
    edges = engine.db.conn.execute(
        "SELECT * FROM edges WHERE source_id = ? AND target_id = ? AND edge_type = 'supports'",
        (id_a, id_c),
    ).fetchall()
    assert len(edges) >= 1


def test_merge_skips_self_loop_edges(engine):
    """When remapping creates a self-loop, the edge is dropped."""
    id_a, _ = _create_node(engine, title="A", content="Longer content for keeping")
    id_b, _ = _create_node(engine, title="B", content="Short content")

    # Create edge: B -> A (after merge, would become A -> A)
    engine.connect(ConnectRequest(
        source_id=id_b, target_id=id_a, edge=EdgeType.related_to, weight=0.5
    ))

    engine.execute_merge(id_a, id_b)

    # No self-loop should exist
    self_loops = engine.db.conn.execute(
        "SELECT * FROM edges WHERE source_id = ? AND target_id = ?",
        (id_a, id_a),
    ).fetchall()
    assert len(self_loops) == 0


def test_merge_skips_duplicate_edges(engine):
    """When remapping would duplicate an existing edge, it's skipped."""
    id_a, _ = _create_node(engine, title="A", content="Longer content for keeping")
    id_b, _ = _create_node(engine, title="B", content="Short content")
    id_c, _ = _create_node(engine, title="C", content="Neighbor node content")

    # Both A and B have supports edges to C
    engine.connect(ConnectRequest(
        source_id=id_a, target_id=id_c, edge=EdgeType.supports, weight=0.9
    ))
    engine.connect(ConnectRequest(
        source_id=id_b, target_id=id_c, edge=EdgeType.supports, weight=0.7
    ))

    engine.execute_merge(id_a, id_b)

    # Should only have one supports edge from A to C (not two)
    edges = engine.db.conn.execute(
        "SELECT * FROM edges WHERE source_id = ? AND target_id = ? AND edge_type = 'supports'",
        (id_a, id_c),
    ).fetchall()
    assert len(edges) == 1


# --- Merge history ---

def test_merge_creates_history_entry(engine):
    """execute_merge creates a record in merge_history."""
    id_a, _ = _create_node(engine, title="A", content="Content A")
    id_b, _ = _create_node(engine, title="B", content="Content B")

    engine.execute_merge(id_a, id_b)

    merges = engine.list_merges()
    assert len(merges) == 1
    assert merges[0]["undone_at"] is None


# --- Undo merge ---

def test_undo_restores_removed_node(engine):
    """Undoing a merge restores the removed node."""
    id_a, _ = _create_node(engine, title="A", content="Longer content for keeping")
    id_b, _ = _create_node(engine, title="B", content="Short content")

    original_b = engine.file_store.load(id_b)

    engine.execute_merge(id_a, id_b)
    assert engine.file_store.load(id_b) is None

    merge = engine.list_merges()[0]
    engine.undo_merge(merge["id"])

    restored = engine.file_store.load(id_b)
    assert restored is not None
    assert restored.content == original_b.content
    assert restored.title == original_b.title


def test_undo_restores_original_edges(engine):
    """Undoing a merge restores the removed node's original edges."""
    id_a, _ = _create_node(engine, title="A", content="Longer content for keeping")
    id_b, _ = _create_node(engine, title="B", content="Short content")
    id_c, _ = _create_node(engine, title="C", content="Neighbor node content")

    # Create edge: B -> C
    engine.connect(ConnectRequest(
        source_id=id_b, target_id=id_c, edge=EdgeType.supports, weight=0.8
    ))

    engine.execute_merge(id_a, id_b)

    merge = engine.list_merges()[0]
    engine.undo_merge(merge["id"])

    # Original edge B -> C should be restored
    edges = engine.db.conn.execute(
        "SELECT * FROM edges WHERE source_id = ? AND target_id = ? AND edge_type = 'supports'",
        (id_b, id_c),
    ).fetchall()
    assert len(edges) >= 1


def test_undo_removes_remapped_edges(engine):
    """Undoing a merge removes edges that were remapped during the merge."""
    id_a, _ = _create_node(engine, title="A", content="Longer content for keeping")
    id_b, _ = _create_node(engine, title="B", content="Short content")
    id_c, _ = _create_node(engine, title="C", content="Neighbor node content")

    # Create edge: B -> C (will be remapped to A -> C during merge)
    engine.connect(ConnectRequest(
        source_id=id_b, target_id=id_c, edge=EdgeType.supports, weight=0.8
    ))

    # Verify no A -> C supports edge before merge
    pre_edges = engine.db.conn.execute(
        "SELECT * FROM edges WHERE source_id = ? AND target_id = ? AND edge_type = 'supports'",
        (id_a, id_c),
    ).fetchall()
    assert len(pre_edges) == 0

    engine.execute_merge(id_a, id_b)

    # A -> C should exist after merge (remapped)
    post_edges = engine.db.conn.execute(
        "SELECT * FROM edges WHERE source_id = ? AND target_id = ? AND edge_type = 'supports'",
        (id_a, id_c),
    ).fetchall()
    assert len(post_edges) >= 1

    merge = engine.list_merges()[0]
    engine.undo_merge(merge["id"])

    # Remapped A -> C should be gone
    after_undo = engine.db.conn.execute(
        "SELECT * FROM edges WHERE source_id = ? AND target_id = ? AND edge_type = 'supports'",
        (id_a, id_c),
    ).fetchall()
    assert len(after_undo) == 0


def test_undo_does_not_delete_a_preexisting_collided_edge(engine):
    """Undo must not delete an edge undo never created (Codex council finding, #123).

    C declares BOTH C->A and C->B with the SAME edge_type in its own markdown. During the
    merge, the remap loop for B->A skips the INSERT because C->A already exists (the
    "already exists in either direction" check). undo_merge must not delete that
    pre-existing C->A row just because it appears, remapped, in original_edges — it was
    never inserted by execute_merge.
    """
    from ormah.models.node import Connection

    original_threshold = engine.settings.auto_link_similarity_threshold
    engine.settings.auto_link_similarity_threshold = 999.0
    try:
        id_a, _ = _create_node(
            engine, title="Kept", content="This node is kept because its content is much longer"
        )
        id_b, _ = _create_node(engine, title="Removed", content="Short")
        id_c, _ = _create_node(engine, title="Third", content="An unrelated third node entirely")
    finally:
        engine.settings.auto_link_similarity_threshold = original_threshold

    # C -> A (weight 0.8) and C -> B (weight 0.6), same edge_type — the collision.
    node_c = engine.file_store.load(id_c)
    node_c.connections.append(Connection(target=id_a, edge=EdgeType.supports, weight=0.8))
    node_c.connections.append(Connection(target=id_b, edge=EdgeType.supports, weight=0.6))
    engine.file_store.save(node_c)
    engine.builder.index_single(engine.file_store._path_for(node_c))

    def c_to_a():
        return engine.db.conn.execute(
            "SELECT weight FROM edges WHERE source_id = ? AND target_id = ? "
            "AND edge_type = 'supports'",
            (id_c, id_a),
        ).fetchall()

    before = c_to_a()
    assert len(before) == 1, "sanity: C -> A exists before the merge"

    engine.execute_merge(id_a, id_b)
    assert len(c_to_a()) == 1, "C -> A must survive the merge"

    merge = engine.list_merges()[0]
    engine.undo_merge(merge["id"])

    after = c_to_a()
    assert len(after) == 1, (
        "undo deleted a pre-existing edge it never created: C -> A existed before the merge "
        "and execute_merge skipped remapping it (already exists), but undo removed it anyway"
    )
    assert after[0]["weight"] == 0.8, "C -> A came back with the wrong weight"


def test_undo_falls_back_when_remapped_edges_is_null(engine):
    """Merge history rows written before this change (remapped_edges NULL) still undo
    correctly: undo falls back to deriving the remapped key from original_edges."""
    id_a, _ = _create_node(engine, title="A", content="Longer content for keeping")
    id_b, _ = _create_node(engine, title="B", content="Short content")
    id_c, _ = _create_node(engine, title="C", content="Neighbor node content")

    # Create edge: B -> C (will be remapped to A -> C during merge)
    engine.connect(ConnectRequest(
        source_id=id_b, target_id=id_c, edge=EdgeType.supports, weight=0.8
    ))

    engine.execute_merge(id_a, id_b)

    post_edges = engine.db.conn.execute(
        "SELECT * FROM edges WHERE source_id = ? AND target_id = ? AND edge_type = 'supports'",
        (id_a, id_c),
    ).fetchall()
    assert len(post_edges) >= 1, "sanity: A -> C exists after merge (remapped)"

    merge = engine.list_merges()[0]

    # Simulate a merge_history row written before this change.
    engine.db.conn.execute(
        "UPDATE merge_history SET remapped_edges = NULL WHERE id = ?", (merge["id"],)
    )
    engine.db.conn.commit()

    engine.undo_merge(merge["id"])

    after_undo = engine.db.conn.execute(
        "SELECT * FROM edges WHERE source_id = ? AND target_id = ? AND edge_type = 'supports'",
        (id_a, id_c),
    ).fetchall()
    assert len(after_undo) == 0, "fallback path must still remove the remapped edge"


def test_undo_prefix_match(engine):
    """undo_merge supports prefix matching on merge IDs."""
    id_a, _ = _create_node(engine, title="A", content="Content A")
    id_b, _ = _create_node(engine, title="B", content="Content B")

    engine.execute_merge(id_a, id_b)

    merge = engine.list_merges()[0]
    prefix = merge["id"][:8]
    result = engine.undo_merge(prefix)

    assert "Undone" in result


def test_double_undo_rejected(engine):
    """Undoing an already-undone merge returns an error."""
    id_a, _ = _create_node(engine, title="A", content="Content A")
    id_b, _ = _create_node(engine, title="B", content="Content B")

    engine.execute_merge(id_a, id_b)

    merge = engine.list_merges()[0]
    engine.undo_merge(merge["id"])

    result = engine.undo_merge(merge["id"])
    assert "already undone" in result


def test_undo_marks_undone_at(engine):
    """After undo, the merge_history entry has undone_at set."""
    id_a, _ = _create_node(engine, title="A", content="Content A")
    id_b, _ = _create_node(engine, title="B", content="Content B")

    engine.execute_merge(id_a, id_b)

    merge = engine.list_merges()[0]
    engine.undo_merge(merge["id"])

    updated = engine.list_merges()[0]
    assert updated["undone_at"] is not None


# --- Error cases ---

def test_merge_missing_node_returns_error(engine):
    """Merging with a non-existent node returns an error string."""
    id_a, _ = _create_node(engine, title="A", content="Content A")

    result = engine.execute_merge(id_a, "nonexistent-id")
    assert "not found" in result


def test_undo_missing_merge_returns_error(engine):
    """Undoing a non-existent merge returns an error string."""
    result = engine.undo_merge("nonexistent-id")
    assert "not found" in result


# --- #123: reindex no longer destroys incoming edges through the merge path ---

def test_merge_preserves_third_party_incoming_edge(engine):
    """A third node pointing AT the kept node must survive the merge (#123).

    The merge path calls index_single(kept). Before #123 that destroyed every edge pointing
    at kept, and merge_nodes hand-restored them. This test is what makes deleting that
    workaround a proof rather than an assumption: no existing merge test creates D -> kept,
    so the suite could stay green while exactly this edge was lost.
    """
    from ormah.models.node import Connection

    id_a, _ = _create_node(engine, title="Kept", content="This node will be kept because longer")
    id_b, _ = _create_node(engine, title="Removed", content="Shorter content")
    id_d, _ = _create_node(engine, title="Third", content="An unrelated third node")

    # D -> kept, declared in D's own markdown so it carries a reason.
    node_d = engine.file_store.load(id_d)
    node_d.connections.append(
        Connection(target=id_a, edge=EdgeType.supports, weight=0.8, reason="third party")
    )
    engine.file_store.save(node_d)
    engine.builder.index_single(engine.file_store._path_for(node_d))

    def third_party():
        return engine.db.conn.execute(
            "SELECT source_id, target_id, edge_type, weight, reason, created FROM edges "
            "WHERE source_id = ? AND target_id = ?",
            (id_d, id_a),
        ).fetchall()

    before = third_party()
    assert len(before) == 1, "sanity: D -> kept must exist before the merge"

    engine.execute_merge(id_a, id_b)

    after = third_party()
    assert len(after) == 1, "merge destroyed the third-party incoming edge (#123)"
    assert after[0]["edge_type"] == "supports"
    assert after[0]["weight"] == 0.8
    assert after[0]["reason"] == "third party"
    assert after[0]["created"] == before[0]["created"], "the row was recreated, not preserved"


def test_merge_retargets_neighbour_markdown_when_the_remap_is_skipped(engine):
    """A neighbour's markdown must be retargeted even when its DB row remap is skipped.

    Before #123's builder fix, index_single(kept) wiped the kept node's incoming edges, so
    the "edge already exists" check in the remap loop never matched and affected_node_ids
    always picked up the neighbour. With the fix, those edges survive the reindex — so when
    the neighbour ALSO already declares a direct edge to the kept node, the check now fires
    and skips the DB insert. If affected_node_ids is only populated after that check, the
    neighbour is never queued for a markdown rewrite, and its markdown keeps a Connection
    pointing at the soft-deleted removed node — a dangling target that resurrects a stale
    edge on a rebuild from disk or an undo.
    """
    from ormah.models.node import Connection

    original_threshold = engine.settings.auto_link_similarity_threshold
    engine.settings.auto_link_similarity_threshold = 999.0
    try:
        id_a, _ = _create_node(
            engine, title="Kept", content="This node will be kept because much longer"
        )
        id_b, _ = _create_node(engine, title="Removed", content="Shorter content")
        id_c, _ = _create_node(engine, title="Neighbour", content="A third node")
    finally:
        engine.settings.auto_link_similarity_threshold = original_threshold

    # C already points at both A (kept) and B (about to be removed).
    node_c = engine.file_store.load(id_c)
    node_c.connections.append(
        Connection(target=id_a, edge=EdgeType.supports, weight=0.8, reason="c to a")
    )
    node_c.connections.append(
        Connection(target=id_b, edge=EdgeType.supports, weight=0.6, reason="c to b")
    )
    engine.file_store.save(node_c)
    engine.builder.index_single(engine.file_store._path_for(node_c))

    engine.execute_merge(id_a, id_b)

    targets = [c.target for c in engine.file_store.load(id_c).connections]
    assert id_b not in targets, "neighbour markdown still points at the soft-deleted node"
    assert id_a in targets, "neighbour markdown was never retargeted to the kept node"


def test_merge_does_not_duplicate_a_collided_neighbour_connection(engine):
    """A neighbour that already declares both C->kept and C->removed with the same edge type
    must not end up with two connections to kept after the merge (#123).

    Before the fix, execute_merge's neighbour markdown pass blindly retargets every
    connection whose target is `removed`, so C ends up declaring `C -> A` twice with the
    same edge type (once pre-existing, once retargeted from `C -> B`). execute_merge itself
    does not reindex C, so this is invisible until the next incremental_update(): reindexing
    C clears its outgoing edges and reinserts from markdown via INSERT OR REPLACE on
    (source_id, target_id, edge_type) — last one wins, silently overwriting the pre-existing
    0.8-weight edge with the retargeted 0.6-weight one.
    """
    from ormah.models.node import Connection

    original_threshold = engine.settings.auto_link_similarity_threshold
    engine.settings.auto_link_similarity_threshold = 999.0
    try:
        id_a, _ = _create_node(
            engine, title="Kept", content="This node will be kept because it is much longer"
        )
        id_b, _ = _create_node(engine, title="Removed", content="Short")
        id_c, _ = _create_node(engine, title="Third", content="An unrelated third node entirely")
    finally:
        engine.settings.auto_link_similarity_threshold = original_threshold

    # C declares C -> A (supports, 0.8) and C -> B (supports, 0.6) — same edge type, so
    # retargeting the B connection collides with the pre-existing A connection.
    node_c = engine.file_store.load(id_c)
    node_c.connections.append(Connection(target=id_a, edge=EdgeType.supports, weight=0.8))
    node_c.connections.append(Connection(target=id_b, edge=EdgeType.supports, weight=0.6))
    engine.file_store.save(node_c)
    engine.builder.index_single(engine.file_store._path_for(node_c))

    engine.execute_merge(id_a, id_b)

    # This is the step that surfaces the clobber in production: the 60s index updater
    # reindexes any markdown file that changed, including C's rewritten markdown.
    engine.builder.incremental_update()

    after = engine.file_store.load(id_c)
    a_connections = [c for c in after.connections if c.target == id_a]
    assert len(a_connections) == 1, (
        f"C's markdown should have exactly one connection to A, got {len(a_connections)}"
    )

    row = engine.db.conn.execute(
        "SELECT weight FROM edges WHERE source_id = ? AND target_id = ? AND edge_type = ?",
        (id_c, id_a, EdgeType.supports.value),
    ).fetchone()
    assert row is not None, "C -> A supports edge should exist"
    assert row["weight"] == 0.8, (
        f"C -> A supports edge should keep its original weight 0.8, got {row['weight']}"
    )


def test_merge_retargets_a_neighbour_connection_whose_edge_type_does_not_collide(engine):
    """A neighbour connection to `removed` must still be retargeted when its edge type does
    not collide with any connection the neighbour already has pointing at `kept` (#123).

    Pins that the collision-avoidance fix does not over-correct into dropping every
    retarget: C -> B (contradicts) has no matching C -> A (contradicts), so it must survive
    as its own retargeted edge, distinct from the pre-existing C -> A (supports).
    """
    from ormah.models.node import Connection

    original_threshold = engine.settings.auto_link_similarity_threshold
    engine.settings.auto_link_similarity_threshold = 999.0
    try:
        id_a, _ = _create_node(
            engine, title="Kept", content="This node will be kept because it is much longer"
        )
        id_b, _ = _create_node(engine, title="Removed", content="Short")
        id_c, _ = _create_node(engine, title="Third", content="An unrelated third node entirely")
    finally:
        engine.settings.auto_link_similarity_threshold = original_threshold

    # C declares C -> A (supports, 0.8) and C -> B (contradicts, 0.6) — different edge
    # types, so no collision: both must survive after the merge.
    node_c = engine.file_store.load(id_c)
    node_c.connections.append(Connection(target=id_a, edge=EdgeType.supports, weight=0.8))
    node_c.connections.append(Connection(target=id_b, edge=EdgeType.contradicts, weight=0.6))
    engine.file_store.save(node_c)
    engine.builder.index_single(engine.file_store._path_for(node_c))

    engine.execute_merge(id_a, id_b)
    engine.builder.incremental_update()

    after = engine.file_store.load(id_c)
    a_edges = {c.edge for c in after.connections if c.target == id_a}
    assert EdgeType.supports in a_edges, "C -> A supports should still exist"
    assert EdgeType.contradicts in a_edges, "C -> A contradicts should have been retargeted from B"

    supports_row = engine.db.conn.execute(
        "SELECT weight FROM edges WHERE source_id = ? AND target_id = ? AND edge_type = ?",
        (id_c, id_a, EdgeType.supports.value),
    ).fetchone()
    contradicts_row = engine.db.conn.execute(
        "SELECT weight FROM edges WHERE source_id = ? AND target_id = ? AND edge_type = ?",
        (id_c, id_a, EdgeType.contradicts.value),
    ).fetchone()
    assert supports_row is not None and supports_row["weight"] == 0.8
    assert contradicts_row is not None and contradicts_row["weight"] == 0.6


def test_merge_coalesces_duplicate_removed_connections_to_the_last_declaration(engine):
    """When a neighbour declares the SAME edge type toward `removed` twice, the retarget must
    keep the LAST declaration, matching what _index_file_edges makes effective (#123).

    `_index_file_edges` writes edges with INSERT OR REPLACE on
    (source_id, target_id, edge_type), so when a markdown file declares the same
    (target, edge_type) pair twice, the LAST declaration wins at reindex time. C has no
    connection to A at all here — only two declarations of C -> B, same edge type, different
    weights — so the retargeted C -> A connection must carry the weight of the second
    (last) one, not the first.
    """
    from ormah.models.node import Connection

    original_threshold = engine.settings.auto_link_similarity_threshold
    engine.settings.auto_link_similarity_threshold = 999.0
    try:
        id_a, _ = _create_node(
            engine, title="Kept", content="This node will be kept because it is much longer"
        )
        id_b, _ = _create_node(engine, title="Removed", content="Short")
        id_c, _ = _create_node(engine, title="Third", content="An unrelated third node entirely")
    finally:
        engine.settings.auto_link_similarity_threshold = original_threshold

    # C declares C -> B (supports, 0.8) then C -> B (supports, 0.6) — same edge type, no
    # connection to A at all. Last declaration (0.6) is the effective one.
    node_c = engine.file_store.load(id_c)
    node_c.connections.append(Connection(target=id_b, edge=EdgeType.supports, weight=0.8))
    node_c.connections.append(Connection(target=id_b, edge=EdgeType.supports, weight=0.6))
    engine.file_store.save(node_c)
    engine.builder.index_single(engine.file_store._path_for(node_c))

    engine.execute_merge(id_a, id_b)

    # This is the step that surfaces the wrong winner in production: the 60s index updater
    # reindexes any markdown file that changed, including C's rewritten markdown.
    engine.builder.incremental_update()

    after = engine.file_store.load(id_c)
    a_connections = [c for c in after.connections if c.target == id_a]
    assert len(a_connections) == 1, (
        f"C's markdown should have exactly one connection to A, got {len(a_connections)}"
    )
    assert a_connections[0].weight == 0.6, (
        f"C -> A should carry the LAST declaration's weight 0.6, got {a_connections[0].weight}"
    )

    row = engine.db.conn.execute(
        "SELECT weight FROM edges WHERE source_id = ? AND target_id = ? AND edge_type = ?",
        (id_c, id_a, EdgeType.supports.value),
    ).fetchone()
    assert row is not None, "C -> A supports edge should exist"
    assert row["weight"] == 0.6, (
        f"C -> A supports edge should carry the last declaration's weight 0.6, got {row['weight']}"
    )


def test_merge_keeps_the_preexisting_declaration_when_duplicates_collide(engine):
    """When a neighbour already declares the edge type toward `kept`, that pre-existing
    declaration wins over BOTH duplicate declarations toward `removed`, no matter which of
    the duplicates would otherwise be the last one (#123).

    C declares C -> A (supports, 0.9) first, then two C -> B (supports) declarations. The
    pre-existing C -> A connection must survive with its own weight 0.9; both C -> B
    declarations are dropped entirely, not coalesced into a competing retarget.
    """
    from ormah.models.node import Connection

    original_threshold = engine.settings.auto_link_similarity_threshold
    engine.settings.auto_link_similarity_threshold = 999.0
    try:
        id_a, _ = _create_node(
            engine, title="Kept", content="This node will be kept because it is much longer"
        )
        id_b, _ = _create_node(engine, title="Removed", content="Short")
        id_c, _ = _create_node(engine, title="Third", content="An unrelated third node entirely")
    finally:
        engine.settings.auto_link_similarity_threshold = original_threshold

    # C declares C -> A (supports, 0.9), then C -> B (supports, 0.8), then C -> B
    # (supports, 0.6). The pre-existing C -> A declaration must win.
    node_c = engine.file_store.load(id_c)
    node_c.connections.append(Connection(target=id_a, edge=EdgeType.supports, weight=0.9))
    node_c.connections.append(Connection(target=id_b, edge=EdgeType.supports, weight=0.8))
    node_c.connections.append(Connection(target=id_b, edge=EdgeType.supports, weight=0.6))
    engine.file_store.save(node_c)
    engine.builder.index_single(engine.file_store._path_for(node_c))

    engine.execute_merge(id_a, id_b)
    engine.builder.incremental_update()

    after = engine.file_store.load(id_c)
    a_connections = [c for c in after.connections if c.target == id_a]
    assert len(a_connections) == 1, (
        f"C's markdown should have exactly one connection to A, got {len(a_connections)}"
    )
    assert a_connections[0].weight == 0.9, (
        f"C -> A should keep its pre-existing weight 0.9, got {a_connections[0].weight}"
    )

    row = engine.db.conn.execute(
        "SELECT weight FROM edges WHERE source_id = ? AND target_id = ? AND edge_type = ?",
        (id_c, id_a, EdgeType.supports.value),
    ).fetchone()
    assert row is not None, "C -> A supports edge should exist"
    assert row["weight"] == 0.9, (
        f"C -> A supports edge should keep the pre-existing weight 0.9, got {row['weight']}"
    )


# --- about_self label ---

_LONG = "The kept node wins because its content is the longer one of the two."


def _labelled(engine, content, *, ingested, node_type=NodeType.fact, about_self=True):
    node_id, _ = engine.remember(CreateNodeRequest(
        content=content,
        type=node_type,
        about_self=about_self,
        tags=["auto-ingested"] if ingested else [],
    ))
    return node_id


def _self_label(engine, node_id):
    """(has the tag, has the defines edge from self)."""
    edge = engine.db.conn.execute(
        "SELECT 1 FROM edges WHERE source_id = ? AND target_id = ? AND edge_type = 'defines'",
        (engine.user_node_id, node_id),
    ).fetchone()
    return "about_self" in engine.file_store.load(node_id).tags, edge is not None


@pytest.mark.parametrize(
    "kept_type, removed_ingested, carried",
    [
        (NodeType.fact, True, False),
        (NodeType.fact, False, True),
        (NodeType.preference, True, True),
        (NodeType.person, True, True),
    ],
)
@pytest.mark.parametrize("kept_ingested", [True, False])
def test_merge_carries_the_self_label_only_when_it_is_valid(
    engine, kept_type, removed_ingested, carried, kept_ingested
):
    kept = _labelled(
        engine, _LONG, ingested=kept_ingested, node_type=kept_type, about_self=False
    )
    removed = _labelled(engine, "Short.", ingested=removed_ingested)

    engine.execute_merge(kept, removed)

    assert engine.file_store.load(removed) is None
    assert _self_label(engine, kept) == (carried, carried)
    engine.builder.full_rebuild()  # the markdown must agree with the index
    assert _self_label(engine, kept) == (carried, carried)


@pytest.mark.parametrize("node_type", [NodeType.fact, NodeType.preference])
def test_merge_leaves_an_explicit_label_on_the_kept_node(engine, node_type):
    """Also after a second merge: absorbing an ingested node must not void the label."""
    kept = _labelled(engine, _LONG, ingested=False, node_type=node_type)
    removed = _labelled(engine, "Short.", ingested=True)

    engine.execute_merge(kept, removed)
    assert _self_label(engine, kept) == (True, True)

    longer = _labelled(engine, _LONG * 2, ingested=True, about_self=False)
    engine.execute_merge(kept, longer)
    assert _self_label(engine, longer) == (True, True)


@pytest.mark.parametrize("removed_labelled", [True, False])
def test_merge_drops_an_invalid_label_from_the_kept_node(engine, removed_labelled):
    kept = _labelled(engine, _LONG, ingested=True)
    removed = _labelled(engine, "Short.", ingested=True, about_self=removed_labelled)
    assert _self_label(engine, kept) == (True, True)

    engine.execute_merge(kept, removed)

    assert engine.file_store.load(removed) is None
    assert _self_label(engine, kept) == (False, False)
    engine.builder.full_rebuild()
    assert _self_label(engine, kept) == (False, False)


def test_a_label_carried_from_an_ingested_node_stays_marked_as_ingested(engine):
    preference = _labelled(
        engine, _LONG, ingested=False, node_type=NodeType.preference, about_self=False
    )
    removed = _labelled(engine, "Short.", ingested=True)
    engine.execute_merge(preference, removed)

    fact = _labelled(engine, _LONG * 2, ingested=False, about_self=False)
    engine.execute_merge(preference, fact)

    assert _self_label(engine, fact) == (False, False)


@pytest.mark.parametrize("only", ["tag", "edge"])
def test_merge_carries_tag_and_edge_together_when_the_source_has_only_one(engine, only):
    kept = _labelled(engine, _LONG, ingested=False, about_self=False)
    removed, _ = engine.remember(CreateNodeRequest(
        content="Short.", tags=["about_self"] if only == "tag" else []
    ))
    if only == "edge":
        engine.connect(ConnectRequest(
            source_id=engine.user_node_id, target_id=removed, edge=EdgeType.defines
        ))

    engine.execute_merge(kept, removed)

    assert _self_label(engine, kept) == (True, True)
    engine.builder.full_rebuild()
    assert _self_label(engine, kept) == (True, True)


@pytest.mark.parametrize("on_kept", [True, False])
def test_merge_carries_a_self_edge_that_only_the_markdown_still_has(engine, on_kept):
    kept = _labelled(engine, _LONG, ingested=False, about_self=False)
    removed = _labelled(engine, "Short.", ingested=False, about_self=False)
    linked = kept if on_kept else removed
    engine.connect(ConnectRequest(
        source_id=engine.user_node_id, target_id=linked, edge=EdgeType.defines
    ))
    engine.update_node(linked, UpdateNodeRequest(title="Edited"))
    self_node = engine.file_store.load(engine.user_node_id)
    assert (linked, EdgeType.defines) in {(c.target, c.edge) for c in self_node.connections}

    engine.execute_merge(kept, removed)

    assert engine.file_store.load(removed) is None
    assert _self_label(engine, kept) == (True, True)
    engine.builder.full_rebuild()
    assert _self_label(engine, kept) == (True, True)


def test_a_dropped_self_edge_does_not_return_through_another_edge_from_self(engine):
    """The markdown rewrite for that other edge must not retarget the defines entry."""
    kept = _labelled(engine, _LONG, ingested=False, about_self=False)
    removed = _labelled(engine, "Short.", ingested=True)
    engine.connect(ConnectRequest(
        source_id=engine.user_node_id, target_id=removed, edge=EdgeType.related_to
    ))

    engine.execute_merge(kept, removed)
    engine.builder.full_rebuild()

    assert _self_label(engine, kept) == (False, False)
    self_node = engine.file_store.load(engine.user_node_id)
    assert (kept, EdgeType.related_to) in {(c.target, c.edge) for c in self_node.connections}


def test_merging_into_the_self_node_does_not_label_it(engine):
    removed = _labelled(engine, "User's name is Alice.", ingested=False)

    engine.execute_merge(engine.user_node_id, removed)

    assert engine.file_store.load(removed) is None
    assert _self_label(engine, engine.user_node_id) == (False, False)


@pytest.mark.parametrize("self_first", [True, False])
def test_merge_keeps_the_self_node_even_when_the_other_node_ranks_higher(engine, self_first):
    self_id = engine.user_node_id
    other_label = _labelled(engine, "Prefers tabs.", ingested=False, node_type=NodeType.preference)
    person = _labelled(
        engine,
        engine.file_store.load(self_id).content + " " + _LONG,
        ingested=True,
        node_type=NodeType.person,
    )
    assert engine.file_store.load(person).tier == engine.file_store.load(self_id).tier

    engine.execute_merge(*((self_id, person) if self_first else (person, self_id)))

    assert engine.file_store.load(self_id) is not None
    assert engine.file_store.load(person) is None
    assert _self_label(engine, other_label) == (True, True)
    engine.builder.full_rebuild()
    assert _self_label(engine, other_label) == (True, True)


def test_a_dropped_label_leaves_the_other_self_edges_in_the_markdown(engine):
    other = _labelled(engine, "Prefers tabs.", ingested=False, node_type=NodeType.preference)
    kept = _labelled(engine, _LONG, ingested=False, about_self=False)
    removed = _labelled(engine, "Short.", ingested=True)
    # Another edge from self makes the merge rewrite the self node's file.
    engine.connect(ConnectRequest(
        source_id=engine.user_node_id, target_id=removed, edge=EdgeType.related_to
    ))

    engine.execute_merge(kept, removed)
    engine.builder.full_rebuild()

    assert _self_label(engine, kept) == (False, False)
    assert _self_label(engine, other) == (True, True)


def test_dropping_an_invalid_label_unlocks_the_space_it_had_locked(engine):
    kept = _labelled(engine, _LONG, ingested=True)
    removed = _labelled(engine, "Short.", ingested=True, about_self=False)
    assert engine.file_store.load(kept).space_locked is True

    engine.execute_merge(kept, removed)

    assert engine.file_store.load(kept).space_locked is False
    row = engine.db.conn.execute("SELECT space_locked FROM nodes WHERE id = ?", (kept,)).fetchone()
    assert row["space_locked"] == 0


# --- The caller names the keeper ---

def _set_tier(engine, node_id, tier):
    node = engine.file_store.load(node_id)
    node.tier = tier
    engine.builder.index_single(engine.file_store.save(node))


def _dump(engine, node_id):
    """The stored node without `updated`, which every mutation stamps."""
    dump = engine.file_store.load(node_id).model_dump(mode="json")
    del dump["updated"]
    return dump


def _merge_id(result):
    return result.split("Merge ID: ")[1].strip()


def test_phase2_merge_keeps_the_node_named_in_keep_id(engine):
    """A outranks B by tier and by length, so the quality rule alone would keep A."""
    id_a, _ = _create_node(engine, title="A", content="A long core memory about the export job.")
    id_b, _ = _create_node(engine, title="B", content="Export job.")
    _set_tier(engine, id_a, Tier.core)

    counts = engine.apply_maintenance_results(
        {"merges": [{"keep_id": id_b, "discard_id": id_a}]}
    )

    assert (counts["merges"], counts["errors"]) == (1, [])
    assert engine.file_store.load(id_b).content == "Export job."
    assert engine.file_store.load(id_a) is None


def test_keep_first_never_removes_the_self_node(engine):
    id_b, _ = _create_node(engine, title="B", content="A long memory about the user. " * 20)

    engine.execute_merge(id_b, engine.user_node_id, keep_first=True)

    assert engine.file_store.load(engine.user_node_id) is not None
    assert engine.file_store.load(id_b) is None


def _set(engine, node_id, **fields):
    """Write stored fields that no request can set, in the file and in the row."""
    node = engine.file_store.load(node_id)
    for name, value in fields.items():
        setattr(node, name, value)
    engine.builder.index_single(engine.file_store.save(node))


def _days_ago(days):
    return datetime.now(timezone.utc) - timedelta(days=days)


def _stale_keeper_and_source(engine, source_tier):
    """The agent keeps a stale archival memory and discards one of *source_tier* in use."""
    source, _ = _create_node(engine, title="Source", content="A memory in use.")
    keep, _ = _create_node(engine, title="Keep", content="A stale memory.")
    _set(engine, source, tier=source_tier, last_accessed=_days_ago(1),
         last_review=_days_ago(2), stability=9.0)
    _set(engine, keep, tier=Tier.archival, archived_at=_days_ago(300),
         last_accessed=_days_ago(400), last_review=_days_ago(401), stability=1.0)
    return keep, source


def _tier_in_index(engine, node_id):
    return engine.db.conn.execute(
        "SELECT tier FROM nodes WHERE id = ?", (node_id,)
    ).fetchone()["tier"]


def _core_count(engine):
    return engine.db.conn.execute(
        "SELECT COUNT(*) FROM nodes WHERE tier = 'core'"
    ).fetchone()[0]


def test_a_working_memory_merged_into_an_archival_keep_id_survives_the_next_decay(engine):
    keep, source = _stale_keeper_and_source(engine, Tier.working)
    run_decay(engine)
    assert _tier_in_index(engine, source) == "working"

    counts = engine.apply_maintenance_results(
        {"merges": [{"keep_id": keep, "discard_id": source}]}
    )
    run_decay(engine)

    assert (counts["merges"], counts["errors"]) == (1, [])
    assert _tier_in_index(engine, keep) == "working"
    kept = engine.file_store.load(keep)
    assert (kept.tier, kept.archived_at) == (Tier.working, None)


def test_a_core_memory_merged_into_an_archival_keep_id_adds_no_core_node(engine):
    keep, source = _stale_keeper_and_source(engine, Tier.core)
    core = _core_count(engine)

    engine.execute_merge(keep, source, keep_first=True)

    assert _tier_in_index(engine, keep) == "core"
    assert _core_count(engine) == core


def test_a_raised_keeper_keeps_the_later_clock_of_the_two(engine):
    keep, source = _stale_keeper_and_source(engine, Tier.working)
    used, reviewed = _days_ago(0.1), _days_ago(0.2)
    _set(engine, keep, last_accessed=used, last_review=reviewed, stability=20.0)

    engine.execute_merge(keep, source, keep_first=True)

    kept = engine.file_store.load(keep)
    assert kept.tier is Tier.working
    assert (kept.last_accessed, kept.last_review, kept.stability) == (used, reviewed, 20.0)


def test_a_raised_keeper_survives_decay_when_its_source_had_no_stability(engine):
    """Decay reads a stability of 0 as the initial one, so the keeper must not get less."""
    keep, source = _stale_keeper_and_source(engine, Tier.working)
    _set(engine, source, stability=0.0, last_accessed=_days_ago(0.5))
    _set(engine, keep, stability=0.1)
    run_decay(engine)
    assert _tier_in_index(engine, source) == "working"

    engine.execute_merge(keep, source, keep_first=True)
    run_decay(engine)

    assert _tier_in_index(engine, keep) == "working"


def test_the_self_node_kept_against_keep_id_takes_the_higher_tier(engine):
    self_id = engine.user_node_id
    named, _ = _create_node(engine, title="Named", content="A core memory about the user.")
    _set_tier(engine, named, Tier.core)
    _set_tier(engine, self_id, Tier.working)

    engine.execute_merge(named, self_id, keep_first=True)

    assert engine.file_store.load(named) is None
    assert engine.file_store.load(self_id).tier is Tier.core


def test_a_source_of_a_lower_tier_leaves_the_tier_and_clock_of_keep_id(engine):
    stale, used = _stale_keeper_and_source(engine, Tier.working)
    fields = ("tier", "archived_at", "last_accessed", "last_review", "stability")
    before = _dump(engine, used)

    engine.execute_merge(used, stale, keep_first=True)

    after = _dump(engine, used)
    assert [after[f] for f in fields] == [before[f] for f in fields]


# --- The kept node gets the later validity ---

_PAST = datetime(2020, 1, 1, tzinfo=timezone.utc)
_FUTURE = datetime(2999, 1, 1, tzinfo=timezone.utc)


def _keeper_and_source_valid_until(engine, keep_until, source_until, keep_tier=Tier.working):
    """Two preferences. The agent keeps the first."""
    keep, _ = _create_node(
        engine, title="Keep", content="Prefers tabs.", node_type=NodeType.preference)
    source, _ = _create_node(
        engine, title="Source", content="Likes tabs.", node_type=NodeType.preference)
    _set(engine, keep, tier=keep_tier, valid_until=keep_until)
    _set(engine, source, tier=Tier.working, valid_until=source_until)
    return keep, source


def test_a_valid_preference_merged_into_an_expired_keep_id_stays_searchable(engine):
    keep, source = _keeper_and_source_valid_until(engine, _PAST, None, keep_tier=Tier.archival)
    before = _dump(engine, keep), _dump(engine, source)
    assert engine.has_searchable_preferences()

    merge_id = _merge_id(engine.execute_merge(keep, source, keep_first=True))

    assert engine.has_searchable_preferences()
    assert engine.file_store.load(keep).valid_until is None
    _assert_undone(engine, merge_id, keep, source, before)
    assert engine.file_store.load(keep).valid_until == _PAST


@pytest.mark.parametrize("keep_until, source_until, expected", [
    (_PAST, None, None),
    (None, _PAST, None),
    (_PAST, _FUTURE, _FUTURE),
    (_FUTURE, _PAST, _FUTURE),
])
def test_the_kept_node_gets_the_later_validity_at_equal_tiers(
    engine, keep_until, source_until, expected
):
    keep, source = _keeper_and_source_valid_until(engine, keep_until, source_until)

    engine.execute_merge(keep, source, keep_first=True)

    assert engine.file_store.load(keep).valid_until == expected
    row = engine.db.conn.execute(
        "SELECT valid_until FROM nodes WHERE id = ?", (keep,)
    ).fetchone()["valid_until"]
    assert row == (expected and expected.isoformat())


def test_the_later_validity_compares_a_date_without_a_timezone(engine):
    keep, source = _keeper_and_source_valid_until(engine, _PAST.replace(tzinfo=None), _FUTURE)
    stored = engine.file_store._locate(keep).read_text()
    assert "2020-01-01T00:00:00" in stored and "2020-01-01T00:00:00Z" not in stored

    engine.execute_merge(keep, source, keep_first=True)

    assert engine.file_store.load(keep).valid_until == _FUTURE


def test_undo_refuses_a_validity_set_after_the_merge(engine):
    keep, source = _keeper_and_source_valid_until(engine, _PAST, None)
    merge_id = _merge_id(engine.execute_merge(keep, source, keep_first=True))
    engine.mark_outdated(keep)
    outdated = engine.file_store.load(keep)

    result = engine.undo_merge(merge_id)

    assert "(valid_until)" in result and "Nothing was undone" in result
    assert engine.file_store.load(keep) == outdated
    assert engine.file_store.load(source) is None


# --- Undo restores the keeper ---

def _merge_with_content(engine):
    """Keeper K links to R and to C; R brings a tag. Returns the ids and the dumps."""
    keep, _ = _create_node(engine, title="Keeper", content="The keeper's own text.")
    gone, _ = _create_node(engine, title="Removed", content="The removed text.")
    other, _ = _create_node(engine, title="Other", content="An unrelated neighbour.")
    for target in (gone, other):
        engine.connect(ConnectRequest(source_id=keep, target_id=target, edge=EdgeType.supports))
    engine.update_node(gone, UpdateNodeRequest(tags=["test", "from-removed"]))
    before = _dump(engine, keep), _dump(engine, gone)
    result = engine.execute_merge(
        keep, gone, merged_content="Both texts, merged.", merged_title="Merged", keep_first=True
    )
    assert engine.file_store.load(keep).content == "Both texts, merged."
    return keep, gone, other, before, _merge_id(result)


def test_undo_restores_both_originals(engine):
    keep, gone, other, before, merge_id = _merge_with_content(engine)

    engine.undo_merge(merge_id)

    assert (_dump(engine, keep), _dump(engine, gone)) == before
    row = engine.db.conn.execute(
        "SELECT title, content FROM nodes WHERE id = ?", (keep,)
    ).fetchone()
    assert tuple(row) == ("Keeper", "The keeper's own text.")
    targets = {
        r["target_id"] for r in engine.db.conn.execute(
            "SELECT target_id FROM edges WHERE source_id = ? AND edge_type = 'supports'", (keep,)
        )
    }
    assert targets == {gone, other}


def test_undo_refuses_when_the_keeper_was_edited_after_the_merge(engine):
    keep, gone, _, _, merge_id = _merge_with_content(engine)
    engine.update_node(keep, UpdateNodeRequest(content="A later edit."))
    edited = engine.file_store.load(keep).model_dump(mode="json")

    result = engine.undo_merge(merge_id)

    assert "content" in result and "Nothing was undone" in result
    assert engine.file_store.load(keep).model_dump(mode="json") == edited
    assert engine.file_store.load(gone) is None
    undone = engine.db.conn.execute(
        "SELECT undone_at FROM merge_history WHERE id = ?", (merge_id,)
    ).fetchone()[0]
    assert undone is None


def test_undo_refuses_when_the_keeper_was_edited_while_the_merge_embedded_it(engine, monkeypatch):
    """The editor writes the file after the merge saved it and before the history row."""
    index_embedding = engine._index_embedding

    def edit_then_embed(node):
        if node.content == "Both texts, merged.":
            edited = engine.file_store.load(node.id)
            edited.title = "An external edit"
            engine.file_store.save(edited)
        index_embedding(node)

    monkeypatch.setattr(engine, "_index_embedding", edit_then_embed)
    keep, gone, _, _, merge_id = _merge_with_content(engine)

    result = engine.undo_merge(merge_id)

    assert "(title)" in result and "Nothing was undone" in result
    assert engine.file_store.load(keep).title == "An external edit"
    assert engine.file_store.load(gone) is None


def _interrupt_undo(engine, monkeypatch, keep, merge_id):
    """Run an undo that fails right after it saved the restored keeper."""
    index_single = engine.builder.index_single

    def fail_on_keeper(path):
        if parse_node(path.read_text()).id == keep:
            raise OSError("disk error")
        return index_single(path)

    with monkeypatch.context() as patch:
        patch.setattr(engine.builder, "index_single", fail_on_keeper)
        with pytest.raises(OSError, match="disk error"):
            engine.undo_merge(merge_id)


@pytest.mark.parametrize("rewritten", [True, False])
def test_undo_completes_after_an_attempt_that_failed_on_the_keeper(
    engine, monkeypatch, rewritten
):
    """Without merged content only the connections tell the merged keeper from the original."""
    keep, _ = _create_node(engine, title="Keeper", content="The keeper's own text.")
    gone, _ = _create_node(engine, title="Removed", content="The removed text.")
    engine.connect(ConnectRequest(source_id=keep, target_id=gone, edge=EdgeType.supports))
    before = _dump(engine, keep), _dump(engine, gone)
    merge_id = _merge_id(engine.execute_merge(
        keep, gone, merged_content="Both texts, merged." if rewritten else None, keep_first=True
    ))
    _interrupt_undo(engine, monkeypatch, keep, merge_id)

    result = engine.undo_merge(merge_id)

    assert result.startswith("Undone merge"), result
    assert (_dump(engine, keep), _dump(engine, gone)) == before
    row = engine.db.conn.execute("SELECT content FROM nodes WHERE id = ?", (keep,)).fetchone()
    assert row["content"] == "The keeper's own text."
    assert engine.db.conn.execute(
        "SELECT COUNT(*) FROM edges WHERE source_id = ? AND target_id = ? "
        "AND edge_type = 'supports'", (keep, gone)
    ).fetchone()[0] == 1
    assert engine.db.conn.execute(
        "SELECT undone_at FROM merge_history WHERE id = ?", (merge_id,)
    ).fetchone()[0] is not None


def test_undo_refuses_an_edit_made_after_a_failed_attempt(engine, monkeypatch):
    keep, _, _, _, merge_id = _merge_with_content(engine)
    _interrupt_undo(engine, monkeypatch, keep, merge_id)
    engine.update_node(keep, UpdateNodeRequest(title="A later edit"))

    result = engine.undo_merge(merge_id)

    assert "Nothing was undone" in result
    assert engine.file_store.load(keep).title == "A later edit"


@pytest.mark.parametrize("fields", [("content",), ("content", "title", "tags")])
def test_undo_refuses_when_a_person_put_original_values_back(engine, fields):
    """No undo ran, so original values on the keeper are an edit, even all of them."""
    keep, gone, _, before, merge_id = _merge_with_content(engine)
    node = engine.file_store.load(keep)
    for field in fields:
        setattr(node, field, before[0][field])
    engine.file_store.save(node)

    result = engine.undo_merge(merge_id)

    assert "Nothing was undone" in result
    assert engine.file_store.load(gone) is None


def test_undo_keeps_what_the_keeper_gained_without_an_edit(engine):
    """A background link, an access or a new score is not an edit of the memory."""
    keep, gone, other, before, merge_id = _merge_with_content(engine)
    late, _ = _create_node(engine, title="Late", content="A memory linked later.")
    engine.connect(ConnectRequest(source_id=keep, target_id=late, edge=EdgeType.related_to))
    node = engine.file_store.load(keep)
    node.access_count = 7
    node.importance = 0.9
    engine.file_store.save(node)

    engine.undo_merge(merge_id)

    restored = engine.file_store.load(keep)
    assert restored.content == before[0]["content"]
    assert (restored.access_count, restored.importance) == (7, 0.9)
    assert {gone, other, late} <= {c.target for c in restored.connections}


def test_undo_does_not_bring_back_a_connection_dropped_after_the_merge(engine):
    keep, gone, other, _, merge_id = _merge_with_content(engine)
    node = engine.file_store.load(keep)
    node.connections = [c for c in node.connections if c.target != other]
    engine.file_store.save(node)

    engine.undo_merge(merge_id)

    targets = {c.target for c in engine.file_store.load(keep).connections}
    assert gone in targets and other not in targets


def test_undo_waits_for_the_later_merge_that_removed_the_keeper(engine):
    keep, gone, other, before, first = _merge_with_content(engine)
    second = _merge_id(engine.execute_merge(other, keep, keep_first=True))

    refused = engine.undo_merge(first)

    assert second in refused and "Nothing was undone" in refused
    assert engine.file_store.load(gone) is None

    engine.undo_merge(second)
    engine.undo_merge(first)
    assert (_dump(engine, keep), _dump(engine, gone)) == before


def test_merges_into_one_keeper_are_undone_latest_first(engine):
    keep, gone, other, before, first = _merge_with_content(engine)
    second = _merge_id(engine.execute_merge(keep, other, keep_first=True))

    refused = engine.undo_merge(first)

    assert second in refused and "Nothing was undone" in refused
    assert engine.undo_merge(second).startswith("Undone merge")
    assert engine.undo_merge(first).startswith("Undone merge")
    assert (_dump(engine, keep), _dump(engine, gone)) == before


def test_undo_restores_the_removed_node_when_the_keeper_was_deleted(engine):
    keep, gone, _, before, merge_id = _merge_with_content(engine)
    engine.delete_node(keep)

    engine.undo_merge(merge_id)

    assert engine.file_store.load(keep) is None
    assert _dump(engine, gone) == before[1]


def test_undo_of_a_row_without_a_keeper_snapshot_restores_the_removed_node_only(engine):
    keep, gone, _, before, merge_id = _merge_with_content(engine)
    engine.update_node(keep, UpdateNodeRequest(content="A later edit."))
    with engine.db.transaction() as conn:
        conn.execute(
            "UPDATE merge_history SET kept_node_snapshot = NULL, kept_node_merged = NULL "
            "WHERE id = ?", (merge_id,),
        )

    result = engine.undo_merge(merge_id)

    assert result.startswith("Undone merge")
    assert engine.file_store.load(keep).content == "A later edit."
    assert _dump(engine, gone) == before[1]


# --- A change with no edit does not block the undo ---

def _assert_undone(engine, merge_id, keep, gone, before, **kept_live):
    """Both originals are back, except the *kept_live* fields of the keeper."""
    result = engine.undo_merge(merge_id)
    assert result.startswith("Undone merge"), result
    assert _dump(engine, keep) == {**before[0], **kept_live}
    assert _dump(engine, gone) == before[1]


def test_undo_restores_the_tier_and_clock_of_a_raised_keeper(engine):
    keep, source = _stale_keeper_and_source(engine, Tier.working)
    before = _dump(engine, keep), _dump(engine, source)
    merge_id = _merge_id(engine.execute_merge(keep, source, keep_first=True))
    assert engine.file_store.load(keep).tier is Tier.working

    _assert_undone(engine, merge_id, keep, source, before)


def test_undo_after_decay_archived_the_keeper_keeps_it_archival(engine):
    keep, gone, _, before, merge_id = _merge_with_content(engine)
    _set(engine, keep, last_accessed=_days_ago(90))
    run_decay(engine)
    now = _dump(engine, keep)
    assert now["tier"] == "archival" and now["archived_at"] is not None

    _assert_undone(engine, merge_id, keep, gone, before, **{
        f: now[f] for f in ("tier", "archived_at", "last_accessed")
    })


def test_undo_after_a_confirmed_use_promoted_the_keeper_keeps_it_working(engine):
    """The promoted keeper must not get the archive date it had before the merge."""
    keep, _ = _create_node(engine, title="Keeper", content="The keeper's own text.")
    gone, _ = _create_node(engine, title="Removed", content="The removed text.")
    for node_id in (keep, gone):
        _set(engine, node_id, tier=Tier.archival, archived_at=_days_ago(30))
    before = _dump(engine, keep), _dump(engine, gone)
    merge_id = _merge_id(
        engine.execute_merge(keep, gone, merged_content="Both.", keep_first=True)
    )
    reinforce(engine, keep)
    now = _dump(engine, keep)
    assert (now["tier"], now["archived_at"]) == ("working", None)

    _assert_undone(engine, merge_id, keep, gone, before, **{
        f: now[f] for f in
        ("tier", "archived_at", "last_accessed", "access_count", "stability", "last_review")
    })


def test_undo_after_auto_cluster_gave_the_keeper_a_space_keeps_the_space(engine):
    keep, gone, other, before, merge_id = _merge_with_content(engine)
    engine.update_node(other, UpdateNodeRequest(space="project-x"))
    run_auto_cluster(engine)
    assert engine.file_store.load(keep).space == "project-x"

    _assert_undone(engine, merge_id, keep, gone, before, space="project-x")


def test_undo_keeps_the_archive_date_of_a_raised_keeper_that_decayed_again(engine):
    """Its tier equals the one before the merge; only the archive date tells them apart."""
    keep, source = _stale_keeper_and_source(engine, Tier.working)
    old = engine.file_store.load(keep).archived_at
    merge_id = _merge_id(engine.execute_merge(keep, source, keep_first=True))
    _set(engine, keep, last_accessed=_days_ago(90))
    run_decay(engine)
    archived = engine.file_store.load(keep).archived_at
    assert archived is not None and archived != old

    assert engine.undo_merge(merge_id).startswith("Undone merge")

    kept = engine.file_store.load(keep)
    assert (kept.tier, kept.archived_at) == (Tier.archival, archived)


def test_a_raised_keeper_that_keeps_a_later_tier_also_keeps_the_raised_clock(engine):
    """Working with the clock from before the merge, the next decay would archive it."""
    keep, source = _stale_keeper_and_source(engine, Tier.core)
    merge_id = _merge_id(engine.execute_merge(keep, source, keep_first=True))
    engine.update_node(keep, UpdateNodeRequest(tier=Tier.working))

    assert engine.undo_merge(merge_id).startswith("Undone merge")
    run_decay(engine)

    assert _tier_in_index(engine, keep) == "working"


def test_undo_refuses_a_keeper_that_was_consolidated_after_the_merge(engine):
    keep, gone, other, _, merge_id = _merge_with_content(engine)
    engine._mark_superseded(keep, other)
    engine.update_node(keep, UpdateNodeRequest(tier=Tier.archival))
    consolidated = engine.file_store.load(keep)

    result = engine.undo_merge(merge_id)

    assert "(superseded_by)" in result and "Nothing was undone" in result
    assert engine.file_store.load(keep) == consolidated
    assert engine.file_store.load(gone) is None


@pytest.mark.parametrize("new_space", [None, "project-x"])
def test_undo_refuses_only_when_a_released_space_was_filled(engine, new_space):
    """The merge drops the keeper's invalid self label and the lock that came with it."""
    keep = _labelled(engine, _LONG, ingested=True)
    gone = _labelled(engine, "Short.", ingested=True, about_self=False)
    before = _dump(engine, keep), _dump(engine, gone)
    merge_id = _merge_id(engine.execute_merge(keep, gone))
    assert before[0]["space_locked"] and not engine.file_store.load(keep).space_locked
    if new_space is None:
        _assert_undone(engine, merge_id, keep, gone, before)
        return
    neighbour, _ = _create_node(engine, title="N", content="A neighbour.", space=new_space)
    engine.connect(ConnectRequest(source_id=keep, target_id=neighbour))
    run_auto_cluster(engine)
    filled = engine.file_store.load(keep)
    assert filled.space == new_space

    result = engine.undo_merge(merge_id)

    assert "locked space" in result and "Nothing was undone" in result
    assert engine.file_store.load(keep) == filled
    assert engine.file_store.load(gone) is None


@pytest.mark.parametrize("source_tier", [Tier.working, Tier.archival])
def test_a_retry_keeps_the_tier_that_changed_after_the_failed_attempt(
    engine, monkeypatch, source_tier
):
    """Promoted after the attempt, a keeper that the merge raised has the merge's tier again."""
    keep, source = _stale_keeper_and_source(engine, source_tier)
    merge_id = _merge_id(engine.execute_merge(
        keep, source, merged_content="Both texts, merged.", keep_first=True
    ))
    _interrupt_undo(engine, monkeypatch, keep, merge_id)
    assert engine.file_store.load(keep).tier is Tier.archival
    engine.update_node(keep, UpdateNodeRequest(tier=Tier.working))

    result = engine.undo_merge(merge_id)

    assert result.startswith("Undone merge"), result
    kept = engine.file_store.load(keep)
    assert (kept.content, kept.tier, kept.archived_at) == ("A stale memory.", Tier.working, None)


def test_a_retry_restores_the_tier_when_the_attempt_never_reached_the_keeper(
    engine, monkeypatch
):
    keep, source = _stale_keeper_and_source(engine, Tier.working)
    before = _dump(engine, keep), _dump(engine, source)
    merge_id = _merge_id(engine.execute_merge(keep, source, keep_first=True))
    _interrupt_undo(engine, monkeypatch, source, merge_id)
    assert engine.file_store.load(keep).tier is Tier.working

    _assert_undone(engine, merge_id, keep, source, before)


# --- A retry does not overwrite the removed node that the failed attempt restored ---

def test_a_retry_refuses_when_the_restored_node_was_edited(engine, monkeypatch):
    keep, gone, _, _, merge_id = _merge_with_content(engine)
    _interrupt_undo(engine, monkeypatch, keep, merge_id)
    engine.update_node(gone, UpdateNodeRequest(content="An edit after the failed attempt."))
    nodes = engine.file_store.load(keep), engine.file_store.load(gone)

    result = engine.undo_merge(merge_id)

    assert "(content)" in result and gone in result and "Nothing was undone" in result
    assert (engine.file_store.load(keep), engine.file_store.load(gone)) == nodes
    assert engine.list_merges()[0]["undone_at"] is None


def test_a_retry_keeps_what_the_restored_node_gained_without_an_edit(engine, monkeypatch):
    keep, gone, other, before, merge_id = _merge_with_content(engine)
    _interrupt_undo(engine, monkeypatch, keep, merge_id)
    engine.connect(ConnectRequest(source_id=gone, target_id=other, edge=EdgeType.related_to))
    reinforce(engine, gone)
    engine.update_node(gone, UpdateNodeRequest(tier=Tier.archival, space="project-x"))
    live = _dump(engine, gone)

    result = engine.undo_merge(merge_id)

    assert result.startswith("Undone merge"), result
    assert _dump(engine, gone) == live
    assert _dump(engine, keep) == before[0]


def test_a_retry_refuses_when_the_restored_node_cannot_be_read(engine, monkeypatch):
    keep, gone, _, _, merge_id = _merge_with_content(engine)
    _interrupt_undo(engine, monkeypatch, keep, merge_id)
    path = engine.file_store._locate(gone)
    path.write_text("---\nid: [unclosed\n---\nAn edit.")

    result = engine.undo_merge(merge_id)

    assert "Nothing was undone" in result
    assert path.read_text().endswith("An edit.")


@pytest.mark.parametrize("keeper_snapshot", [True, False])
@pytest.mark.parametrize("fails_on_keeper", [True, False])
@pytest.mark.parametrize("later_role", ["removed", "kept"])
def test_a_retry_waits_for_the_later_merge_that_used_the_restored_node(
    engine, monkeypatch, later_role, fails_on_keeper, keeper_snapshot
):
    """The first attempt restores the removed node, then a later merge uses it."""
    keep, gone, _, before, first = _merge_with_content(engine)
    third, _ = _create_node(engine, title="Third", content="A node with no connection.")
    # The attempt fails with the keeper restored, or before it touched the keeper.
    _interrupt_undo(engine, monkeypatch, keep if fails_on_keeper else gone, first)
    if not keeper_snapshot:
        with engine.db.transaction() as conn:
            conn.execute(
                "UPDATE merge_history SET kept_node_snapshot = NULL, kept_node_merged = NULL "
                "WHERE id = ?", (first,),
            )
    pair = (third, gone) if later_role == "removed" else (gone, third)
    second = _merge_id(engine.execute_merge(*pair, keep_first=True))
    nodes = [engine.file_store.load(n) for n in (keep, gone, third)]

    refused = engine.undo_merge(first)

    assert f"merge {second} used the removed node after it; undo that merge first." in refused
    assert "Nothing was undone" in refused
    assert [engine.file_store.load(n) for n in (keep, gone, third)] == nodes
    assert {m["id"]: m["undone_at"] for m in engine.list_merges()} == {first: None, second: None}

    assert engine.undo_merge(second).startswith("Undone merge")
    assert engine.undo_merge(first).startswith("Undone merge")
    assert _dump(engine, gone) == before[1]
    if keeper_snapshot:
        assert _dump(engine, keep) == before[0]


# --- A merge that fails before its history row ---

def _keeper_in_index(engine, keep):
    """The row, tags, vector and outgoing edges of the keeper."""
    conn = engine.db.conn
    return [
        [tuple(r) for r in conn.execute(sql, (keep,))]
        for sql in (
            "SELECT title, content, tier, space, superseded_by FROM nodes WHERE id = ?",
            "SELECT tag FROM node_tags WHERE node_id = ? ORDER BY tag",
            "SELECT embedding FROM node_vectors WHERE id = ?",
            "SELECT target_id, edge_type, weight FROM edges WHERE source_id = ? ORDER BY target_id",
        )
    ]


def _raise_merge_error(*_):
    raise OSError("merge step failed")


@pytest.mark.parametrize("step", ["index_single", "embedding", "transaction", "history_row"])
def test_a_merge_that_fails_before_its_history_row_leaves_both_originals(
    engine, monkeypatch, step
):
    keep, _ = _create_node(engine, title="Keeper", content="The keeper's own text.")
    gone, _ = _create_node(engine, title="Removed", content="The removed text.")
    engine.connect(ConnectRequest(source_id=keep, target_id=gone, edge=EdgeType.supports))
    engine.update_node(gone, UpdateNodeRequest(tags=["test", "from-removed"]))
    before = _dump(engine, keep), _dump(engine, gone)
    indexed = _keeper_in_index(engine, keep)
    assert all(indexed)

    def merge():
        return engine.execute_merge(
            keep, gone, merged_content="Both texts, merged.", merged_title="Merged",
            keep_first=True,
        )

    index_embedding = engine._index_embedding

    def fail_on_the_merged_text(node):
        if node.title == "Merged":
            _raise_merge_error()
        index_embedding(node)

    with monkeypatch.context() as patch:
        if step == "index_single":
            patch.setattr(engine.builder, "index_single", _raise_merge_error)
        elif step == "embedding":
            patch.setattr(engine, "_index_embedding", fail_on_the_merged_text)
        elif step == "transaction":
            patch.setattr(engine.builder, "_remove_node", _raise_merge_error)
        else:
            engine.db.conn.execute(
                "CREATE TRIGGER fail_history BEFORE INSERT ON merge_history "
                "BEGIN SELECT RAISE(ABORT, 'merge step failed'); END"
            )
        with pytest.raises((OSError, sqlite3.IntegrityError), match="merge step failed"):
            merge()
    engine.db.conn.execute("DROP TRIGGER IF EXISTS fail_history")

    assert (_dump(engine, keep), _dump(engine, gone)) == before
    assert _keeper_in_index(engine, keep) == indexed
    assert engine.list_merges() == []

    _assert_undone(engine, _merge_id(merge()), keep, gone, before)


def test_the_keeper_restored_after_a_failed_merge_is_newer_than_the_merged_file(
    engine, monkeypatch
):
    """Sync keeps the later `updated`: a copy of the merged file must not win."""
    keep, _ = _create_node(engine, title="Keeper", content="The keeper's own text.")
    gone, _ = _create_node(engine, title="Removed", content="The removed text.")
    merged = []

    def fail_after_save(path):
        merged.append(parse_node(path.read_text()))
        raise OSError("merge step failed")

    monkeypatch.setattr(engine.builder, "index_single", fail_after_save)
    with pytest.raises(OSError, match="merge step failed"):
        engine.execute_merge(keep, gone, merged_content="Merged.", keep_first=True)

    restored = engine.file_store.load(keep)
    assert merged[0].content == "Merged."
    assert restored.content == "The keeper's own text."
    assert restored.updated > merged[0].updated


def test_a_failed_merge_leaves_an_edit_made_to_the_keeper_since_its_save(engine, monkeypatch):
    keep, _ = _create_node(engine, title="Keeper", content="The keeper's own text.")
    gone, _ = _create_node(engine, title="Removed", content="The removed text.")

    def edit_then_fail(node):
        edited = engine.file_store.load(node.id)
        edited.content += " An external edit."
        engine.file_store.save(edited)
        raise OSError("merge step failed")

    monkeypatch.setattr(engine, "_index_embedding", edit_then_fail)
    with pytest.raises(OSError, match="merge step failed"):
        engine.execute_merge(keep, gone, merged_content="Merged.", keep_first=True)

    assert engine.file_store.load(keep).content == "Merged. An external edit."
    assert engine.file_store.load(gone) is not None


def test_a_failed_restore_of_the_keeper_does_not_hide_the_merge_error(
    engine, monkeypatch, caplog
):
    keep, _ = _create_node(engine, title="Keeper", content="The keeper's own text.")
    gone, _ = _create_node(engine, title="Removed", content="The removed text.")
    save = engine.file_store.save

    def save_only_the_merged(node):
        if node.content != "Merged.":
            raise OSError("restore failed")
        return save(node)

    monkeypatch.setattr(engine.file_store, "save", save_only_the_merged)
    monkeypatch.setattr(engine.builder, "index_single", _raise_merge_error)
    with pytest.raises(OSError, match="merge step failed"):
        engine.execute_merge(keep, gone, merged_content="Merged.", keep_first=True)

    assert f"Could not restore the kept node {keep}" in caplog.text


# --- The removed node's outgoing connections live in the keeper's markdown (#85) ---

def _nodes(engine, *titles):
    """One unrelated memory per title; the auto-linker adds no edge of type supports."""
    return [_create_node(engine, title=t, content=f"The text of {t}.")[0] for t in titles]


def _support(engine, source, target, weight=0.8):
    engine.connect(ConnectRequest(
        source_id=source, target_id=target, edge=EdgeType.supports, weight=weight
    ))


def _merge(engine, keep, gone):
    return _merge_id(engine.execute_merge(keep, gone, keep_first=True))


def _supports(engine, source):
    """The supports connections of *source*, in its file and in the index."""
    declared = sorted(
        (c.target, c.weight) for c in engine.file_store.load(source).connections
        if c.edge == EdgeType.supports
    )
    indexed = sorted(
        tuple(r) for r in engine.db.conn.execute(
            "SELECT target_id, weight FROM edges WHERE source_id = ? AND edge_type = 'supports'",
            (source,),
        )
    )
    return declared, indexed


def _both(*connections):
    """The same connections in the file and in the index."""
    return sorted(connections), sorted(connections)


@pytest.mark.parametrize("reindex", ["update", "second_merge", "full_rebuild"])
def test_a_merged_connection_survives_a_reindex_of_the_keeper(engine, reindex):
    keep, gone, target, second = _nodes(engine, "Keeper", "Removed", "Target", "Second")
    _support(engine, gone, target)

    _merge(engine, keep, gone)
    assert _supports(engine, keep) == _both((target, 0.8))

    if reindex == "update":
        engine.update_node(keep, UpdateNodeRequest(tier=Tier.archival))
    elif reindex == "second_merge":
        _merge(engine, keep, second)
    else:
        engine.rebuild_index()
    assert _supports(engine, keep) == _both((target, 0.8))


def test_a_merged_connection_keeps_its_reason(engine):
    keep, gone, target = _nodes(engine, "Keeper", "Removed", "Target")
    node = engine.file_store.load(gone)
    node.connections.append(
        Connection(target=target, edge=EdgeType.supports, weight=0.8, reason="Same source.")
    )
    engine.builder.index_single(engine.file_store.save(node))

    _merge(engine, keep, gone)

    assert "Same source." in {c.reason for c in engine.file_store.load(keep).connections}


def test_a_connection_that_only_the_index_has_is_written_to_the_keeper(engine):
    """A keeper of an earlier merge can hold an edge that its own file never got."""
    keep, gone, target = _nodes(engine, "Keeper", "Removed", "Target")
    engine.db.conn.execute(
        "INSERT INTO edges (source_id, target_id, edge_type, weight, created) "
        "VALUES (?, ?, 'supports', 0.8, '2026-01-01T00:00:00+00:00')", (gone, target),
    )
    engine.db.conn.commit()

    _merge(engine, keep, gone)

    assert _supports(engine, keep) == _both((target, 0.8))


def test_the_keepers_own_declaration_wins_over_the_removed_nodes(engine):
    keep, gone, target, other = _nodes(engine, "Keeper", "Removed", "Target", "Other")
    _support(engine, keep, target, 0.9)
    _support(engine, gone, target, 0.7)
    _support(engine, gone, other, 0.6)

    _merge(engine, keep, gone)

    assert _supports(engine, keep) == _both((target, 0.9), (other, 0.6))


def test_a_connection_between_the_merged_nodes_is_not_copied(engine):
    keep, gone, target = _nodes(engine, "Keeper", "Removed", "Target")
    _support(engine, gone, keep)
    _support(engine, gone, target)

    _merge(engine, keep, gone)

    assert _supports(engine, keep) == _both((target, 0.8))


def test_a_connection_that_exists_in_the_other_direction_is_not_copied(engine):
    keep, gone, target = _nodes(engine, "Keeper", "Removed", "Target")
    _support(engine, target, keep, 0.9)
    _support(engine, gone, target, 0.7)

    _merge(engine, keep, gone)
    engine.rebuild_index()

    assert _supports(engine, keep) == ([], [])
    assert _supports(engine, target) == _both((keep, 0.9))


def test_undo_returns_a_copied_connection_to_the_removed_node(engine):
    keep, gone, own, target = _nodes(engine, "Keeper", "Removed", "Own", "Target")
    _support(engine, keep, own, 0.9)
    _support(engine, gone, target)
    before = _dump(engine, keep), _dump(engine, gone)

    merge_id = _merge(engine, keep, gone)
    assert _supports(engine, keep) == _both((own, 0.9), (target, 0.8))

    _assert_undone(engine, merge_id, keep, gone, before)
    for _ in range(2):
        assert _supports(engine, keep) == _both((own, 0.9))
        assert _supports(engine, gone) == _both((target, 0.8))
        engine.rebuild_index()


@pytest.mark.parametrize("undo_later_first", [False, True])
def test_undo_drops_a_copied_connection_that_a_later_merge_retargeted(engine, undo_later_first):
    """Merging the target rewrites the keeper's file. Its own connection stays retargeted."""
    keep, gone, target, heir, own = _nodes(
        engine, "Keeper", "Removed", "Target", "Heir", "Own"
    )
    _support(engine, keep, own, 0.9)
    _support(engine, gone, target)
    merge_id = _merge(engine, keep, gone)
    later = _merge(engine, heir, target)
    assert _supports(engine, keep) == _both((own, 0.9), (heir, 0.8))
    if undo_later_first:
        engine.undo_merge(later)

    assert engine.undo_merge(merge_id).startswith("Undone merge")

    assert _supports(engine, keep) == _both((own, 0.9))


def test_undo_keeps_the_keepers_own_connection_that_a_later_merge_retargeted(engine):
    keep, gone, target, heir = _nodes(engine, "Keeper", "Removed", "Target", "Heir")
    _support(engine, keep, target)
    _support(engine, gone, target)
    merge_id = _merge(engine, keep, gone)
    _merge(engine, heir, target)

    engine.undo_merge(merge_id)

    assert _supports(engine, keep) == _both((heir, 0.8))


def test_undo_keeps_a_later_connection_that_the_merge_did_not_copy(engine):
    """The merge skipped it, because the target already linked to the keeper."""
    keep, gone, target = _nodes(engine, "Keeper", "Removed", "Target")
    _support(engine, target, keep, 0.9)
    _support(engine, gone, target)
    merge_id = _merge(engine, keep, gone)
    _support(engine, keep, target)

    engine.undo_merge(merge_id)

    assert (target, 0.8) in _supports(engine, keep)[0]


@pytest.mark.parametrize("own_first", [False, True])
def test_undo_keeps_an_own_connection_that_a_later_merge_joined_with_the_copy(engine, own_first):
    keep, gone, target, heir = _nodes(engine, "Keeper", "Removed", "Target", "Heir")
    _support(engine, gone, target)
    if own_first:
        _support(engine, keep, heir)
    merge_id = _merge(engine, keep, gone)
    if not own_first:
        _support(engine, keep, heir)
    _merge(engine, heir, target)
    assert _supports(engine, keep) == _both((heir, 0.8))

    assert engine.undo_merge(merge_id).startswith("Undone merge")

    assert _supports(engine, keep) == _both((heir, 0.8))
    engine.rebuild_index()
    assert _supports(engine, keep) == _both((heir, 0.8))


def test_undo_drops_a_retargeted_copy_whose_index_row_the_later_merge_skipped(engine):
    """The heir links to the keeper: only the file of the keeper is retargeted."""
    keep, gone, target, heir = _nodes(engine, "Keeper", "Removed", "Target", "Heir")
    _support(engine, heir, keep, 0.9)
    _support(engine, gone, target)
    merge_id = _merge(engine, keep, gone)
    _merge(engine, heir, target)
    assert _supports(engine, keep) == ([(heir, 0.8)], [])

    engine.undo_merge(merge_id)

    assert _supports(engine, keep) == ([], [])


@pytest.mark.parametrize("undo_later_first", [False, True])
@pytest.mark.parametrize("own_weight", [0.8, 0.9])
@pytest.mark.parametrize("copy_joins_first", [False, True])
def test_undo_returns_the_own_connection_that_two_later_merges_joined_with_the_copy(
    engine, monkeypatch, copy_joins_first, own_weight, undo_later_first
):
    keep, gone, own, target, heir = _nodes(
        engine, "Keeper", "Removed", "Own", "Target", "Heir"
    )
    # At the weight of the copy, the two connections are equal in every field.
    reason = None if own_weight == 0.8 else "The keeper's reason."
    node = engine.file_store.load(keep)
    node.connections.append(
        Connection(target=own, edge=EdgeType.supports, weight=own_weight, reason=reason)
    )
    engine.builder.index_single(engine.file_store.save(node))
    _support(engine, gone, target)
    merge_id = _merge(engine, keep, gone)
    order = (target, own) if copy_joins_first else (own, target)
    later = [_merge(engine, heir, n) for n in order]
    if undo_later_first:
        for m in reversed(later):
            assert engine.undo_merge(m).startswith("Undone merge")
    now = own if undo_later_first else heir

    _interrupt_undo(engine, monkeypatch, keep, merge_id)
    assert engine.undo_merge(merge_id).startswith("Undone merge")

    for _ in range(2):
        assert _supports(engine, keep) == _both((now, own_weight))
        assert reason in {
            c.reason for c in engine.file_store.load(keep).connections
            if (c.target, c.edge) == (now, EdgeType.supports)
        }
        engine.rebuild_index()


@pytest.mark.parametrize("recorded", [True, False])
def test_undo_returns_a_connection_added_after_the_merge_and_joined_with_the_copy(
    engine, recorded
):
    keep, gone, target, added = _nodes(engine, "Keeper", "Removed", "Target", "Added")
    _support(engine, gone, target)
    merge_id = _merge(engine, keep, gone)
    _support(engine, keep, added, 0.9)
    _merge(engine, target, added)
    assert _supports(engine, keep) == _both((target, 0.8))
    if not recorded:
        engine.db.conn.execute("UPDATE merge_history SET neighbour_connections = NULL")
        engine.db.conn.commit()

    engine.undo_merge(merge_id)

    assert _supports(engine, keep) == _both((target, 0.9))


def test_undo_returns_the_own_connection_that_had_joined_another_own_one(engine):
    keep, gone, target, first, second = _nodes(
        engine, "Keeper", "Removed", "Target", "First", "Second"
    )
    _support(engine, keep, first, 0.9)
    _support(engine, keep, second, 0.7)
    _support(engine, gone, target)
    merge_id = _merge(engine, keep, gone)
    _merge(engine, first, second)
    _merge(engine, target, first)
    assert _supports(engine, keep) == _both((target, 0.8))

    engine.undo_merge(merge_id)

    assert _supports(engine, keep) == _both((target, 0.9))


def test_undo_does_not_return_an_own_connection_removed_after_it_was_joined(engine):
    keep, gone, own, target, heir = _nodes(
        engine, "Keeper", "Removed", "Own", "Target", "Heir"
    )
    _support(engine, keep, own, 0.9)
    _support(engine, gone, target)
    merge_id = _merge(engine, keep, gone)
    _merge(engine, heir, target)
    _merge(engine, heir, own)
    _drop_supports(engine, keep)

    engine.undo_merge(merge_id)

    assert _supports(engine, keep) == ([], [])


def test_undo_keeps_a_connection_added_where_the_retargeted_copy_was(engine):
    keep, gone, target, heir = _nodes(engine, "Keeper", "Removed", "Target", "Heir")
    _support(engine, gone, target)
    merge_id = _merge(engine, keep, gone)
    engine.undo_merge(_merge(engine, heir, target))
    _support(engine, keep, target)

    engine.undo_merge(merge_id)

    assert _supports(engine, keep) == _both((target, 0.8))


@pytest.mark.parametrize("own_connection", [False, True])
def test_undo_after_a_later_merge_without_a_neighbour_record(engine, own_connection):
    """The index rows of the later merge still tell most copies. A doubtful one stays."""
    keep, gone, target, heir = _nodes(engine, "Keeper", "Removed", "Target", "Heir")
    _support(engine, gone, target)
    merge_id = _merge(engine, keep, gone)
    if own_connection:
        _support(engine, keep, heir)
    _merge(engine, heir, target)
    engine.db.conn.execute("UPDATE merge_history SET neighbour_connections = NULL")
    engine.db.conn.commit()

    assert engine.undo_merge(merge_id).startswith("Undone merge")

    assert _supports(engine, keep) == (_both((heir, 0.8)) if own_connection else ([], []))


def _merge_with_a_failed_neighbour_record(engine, keep, gone):
    engine.db.conn.execute(
        "CREATE TRIGGER fail_record BEFORE UPDATE OF neighbour_connections ON merge_history "
        "BEGIN SELECT RAISE(ABORT, 'record failed'); END"
    )
    try:
        merge_id = _merge(engine, keep, gone)
    finally:
        engine.db.conn.execute("DROP TRIGGER fail_record")
    assert engine.list_merges(1)[0]["neighbour_connections"] is None
    return merge_id


def test_a_merge_finishes_when_its_neighbour_record_fails(engine, caplog):
    keep, gone, own, target, neighbour = _nodes(
        engine, "Keeper", "Removed", "Own", "Target", "Neighbour"
    )
    _support(engine, keep, own, 0.9)
    _support(engine, gone, target)
    _support(engine, neighbour, gone, 0.7)
    before = _dump(engine, keep), _dump(engine, gone)

    merge_id = _merge_with_a_failed_neighbour_record(engine, keep, gone)

    assert [m["id"] for m in engine.list_merges()] == [merge_id]
    assert engine.file_store.load(gone) is None
    assert _supports(engine, keep) == _both((own, 0.9), (target, 0.8))
    assert _supports(engine, neighbour) == _both((keep, 0.7))
    assert any(merge_id in r.getMessage() for r in caplog.records if r.levelname == "WARNING")

    _assert_undone(engine, merge_id, keep, gone, before)
    assert _supports(engine, keep) == _both((own, 0.9))
    assert _supports(engine, gone) == _both((target, 0.8))


@pytest.mark.parametrize("undo_later_first", [False, True])
def test_undo_drops_a_copy_that_a_later_merge_retargeted_when_its_record_failed(
    engine, undo_later_first
):
    keep, gone, target, heir, own = _nodes(
        engine, "Keeper", "Removed", "Target", "Heir", "Own"
    )
    _support(engine, keep, own, 0.9)
    _support(engine, gone, target)
    merge_id = _merge(engine, keep, gone)
    later = _merge_with_a_failed_neighbour_record(engine, heir, target)
    assert _supports(engine, keep) == _both((own, 0.9), (heir, 0.8))
    if undo_later_first:
        assert engine.undo_merge(later).startswith("Undone merge")

    assert engine.undo_merge(merge_id).startswith("Undone merge")

    assert _supports(engine, keep) == _both((own, 0.9))


def test_a_failed_merge_leaves_the_keeper_its_original_connections(engine):
    keep, gone, own, target = _nodes(engine, "Keeper", "Removed", "Own", "Target")
    _support(engine, keep, own, 0.9)
    _support(engine, gone, target)
    engine.db.conn.execute(
        "CREATE TRIGGER fail_history BEFORE INSERT ON merge_history "
        "BEGIN SELECT RAISE(ABORT, 'merge step failed'); END"
    )

    with pytest.raises(sqlite3.IntegrityError, match="merge step failed"):
        _merge(engine, keep, gone)

    assert _supports(engine, keep) == _both((own, 0.9))
    assert _supports(engine, gone) == _both((target, 0.8))


# --- The repair of merges made before #85 ---

def _old_merge(engine, keep, gone, *, keeper_snapshot=False):
    """A merge made before #85, after a reindex of the keeper.

    *keeper_snapshot* tells a merge made after #69 from one made before it.
    """
    connections = [c for c in engine.file_store.load(keep).connections if c.target != gone]
    merge_id = _merge(engine, keep, gone)
    node = engine.file_store.load(keep)
    node.connections = connections
    engine.builder.index_single(engine.file_store.save(node))
    row = engine.list_merges(1)[0]
    merged = {
        **json.loads(row["kept_node_merged"]),
        "connections": [c.model_dump(mode="json") for c in connections],
    }
    remapped = json.loads(row["remapped_edges"]) + [
        {"source_id": keep, "target_id": e["target_id"], "edge_type": e["edge_type"]}
        for e in json.loads(row["original_edges"])
        if e["source_id"] == gone and e["target_id"] != keep
    ]
    values = (
        (row["kept_node_snapshot"], json.dumps(merged), json.dumps(remapped))
        if keeper_snapshot else (None, None, None)
    )
    engine.db.conn.execute(
        "UPDATE merge_history SET kept_node_snapshot = ?, kept_node_merged = ?, "
        "remapped_edges = ? WHERE id = ?", (*values, merge_id),
    )
    engine.db.conn.commit()
    return merge_id


def _store_state(engine):
    files = {p.name: p.read_bytes() for p in engine.file_store.list_paths()}
    edges = {tuple(r) for r in engine.db.conn.execute("SELECT * FROM edges")}
    return files, edges


def _supports_added(report):
    return sorted(
        (e["merge_id"], e["source_id"], e["target_id"], e["weight"])
        for e in report["edges"] if e["edge_type"] == "supports"
    )


def test_the_repair_adds_only_the_connections_that_merges_lost(engine):
    gone, middle, keep = _nodes(engine, "Removed", "Middle", "Keeper")
    target, moved, heir, deleted, undone = _nodes(
        engine, "Target", "Moved", "Heir", "Deleted", "Undone"
    )
    _support(engine, gone, target, 0.8)
    _support(engine, gone, moved, 0.7)
    _support(engine, gone, deleted, 0.6)
    _support(engine, undone, target, 0.5)
    _support(engine, undone, heir, 0.4)
    first = _old_merge(engine, middle, gone)
    _old_merge(engine, keep, middle)
    _old_merge(engine, heir, moved)
    engine.undo_merge(_old_merge(engine, keep, undone))
    engine.delete_node(deleted)
    assert _supports(engine, keep) == ([], [])
    before = _store_state(engine)

    dry = engine.repair_merged_connections()

    assert _store_state(engine) == before
    assert _supports_added(dry) == sorted(
        [(first, keep, target, 0.8), (first, keep, heir, 0.7)]
    )

    applied = engine.repair_merged_connections(dry_run=False)

    assert applied == {**dry, "dry_run": False}
    assert _supports(engine, keep) == _both((target, 0.8), (heir, 0.7))
    assert _supports(engine, undone) == _both((target, 0.5), (heir, 0.4))
    repaired = _store_state(engine)
    assert engine.repair_merged_connections(dry_run=False)["edges"] == []
    assert _store_state(engine) == repaired
    engine.rebuild_index()
    assert _supports(engine, keep) == _both((target, 0.8), (heir, 0.7))


def test_the_repair_leaves_a_connection_that_exists_in_either_direction(engine):
    keep, gone, declared, reverse = _nodes(engine, "Keeper", "Removed", "Declared", "Reverse")
    _support(engine, gone, declared, 0.6)
    _support(engine, gone, reverse, 0.6)
    _support(engine, gone, keep, 0.6)
    _old_merge(engine, keep, gone)
    _support(engine, keep, declared, 0.9)
    _support(engine, reverse, keep, 0.9)

    report = engine.repair_merged_connections(dry_run=False)

    assert _supports_added(report) == []
    assert _supports(engine, keep) == _both((declared, 0.9))


def test_the_repair_writes_an_edge_that_only_the_index_still_has(engine):
    """The next reindex of the keeper would delete it. The report tells it from a missing one."""
    keep, gone, target, missing = _nodes(engine, "Keeper", "Removed", "Target", "Missing")
    _support(engine, gone, target)
    _support(engine, gone, missing)
    _old_merge(engine, keep, gone)
    engine.db.conn.execute(
        "INSERT INTO edges (source_id, target_id, edge_type, weight, created) "
        "VALUES (?, ?, 'supports', 0.8, '2026-01-01T00:00:00+00:00')", (keep, target),
    )
    engine.db.conn.commit()

    report = engine.repair_merged_connections(dry_run=False)

    in_index = {
        e["target_id"]: e["in_index"] for e in report["edges"] if e["edge_type"] == "supports"
    }
    assert in_index == {target: True, missing: False}
    assert _supports(engine, keep) == _both((target, 0.8), (missing, 0.8))


def test_two_merges_that_lost_opposite_connections_add_one(engine):
    keep, gone, other, other_gone = _nodes(engine, "Keeper", "Removed", "Other", "Other removed")
    _support(engine, gone, other, 0.8)
    _support(engine, other_gone, keep, 0.7)
    first = _old_merge(engine, keep, gone)
    _old_merge(engine, other, other_gone)

    report = engine.repair_merged_connections(dry_run=False)

    assert _supports_added(report) == [(first, keep, other, 0.8)]


def _drop_supports(engine, source):
    """A person removes the supports connections of *source* on purpose."""
    node = engine.file_store.load(source)
    node.connections = [c for c in node.connections if c.edge != EdgeType.supports]
    engine.builder.index_single(engine.file_store.save(node))
    assert _supports(engine, source) == ([], [])


@pytest.mark.parametrize("target_merged", [False, True])
def test_the_repair_leaves_out_a_connection_removed_after_the_merge_wrote_it(
    engine, target_merged
):
    keep, gone, target, heir = _nodes(engine, "Keeper", "Removed", "Target", "Heir")
    _support(engine, gone, target)
    _merge(engine, keep, gone)
    if target_merged:
        _merge(engine, heir, target)
    assert _supports(engine, keep) == _both((heir if target_merged else target, 0.8))
    _drop_supports(engine, keep)

    report = engine.repair_merged_connections(dry_run=False)

    assert _supports_added(report) == []
    assert _supports(engine, keep) == ([], [])


@pytest.mark.parametrize("target_merged", [False, True])
def test_the_repair_leaves_out_a_connection_that_a_later_merge_wrote(engine, target_merged):
    """The first merge left it in the index only, and the second one put it in a file."""
    keep, middle, gone, target, heir = _nodes(
        engine, "Keeper", "Middle", "Removed", "Target", "Heir"
    )
    _support(engine, gone, target)
    _old_merge(engine, middle, gone, keeper_snapshot=True)
    engine.db.conn.execute(
        "INSERT INTO edges (source_id, target_id, edge_type, weight, created) "
        "VALUES (?, ?, 'supports', 0.8, '2026-01-01T00:00:00+00:00')", (middle, target),
    )
    engine.db.conn.commit()
    if target_merged:
        _merge(engine, heir, target)
    _merge(engine, keep, middle)
    assert _supports(engine, keep) == _both((heir if target_merged else target, 0.8))
    _drop_supports(engine, keep)

    report = engine.repair_merged_connections(dry_run=False)

    assert _supports_added(report) == []
    assert _supports(engine, keep) == ([], [])


@pytest.mark.parametrize("target_merged", [False, True])
@pytest.mark.parametrize("keeper_snapshot", [False, True])
def test_the_repair_recovers_a_written_connection_that_a_later_merge_lost(
    engine, keeper_snapshot, target_merged
):
    keep, middle, gone, target, heir = _nodes(
        engine, "Keeper", "Middle", "Removed", "Target", "Heir"
    )
    _support(engine, gone, target)
    _merge(engine, middle, gone)
    if target_merged:
        _merge(engine, heir, target)
    second = _old_merge(engine, keep, middle, keeper_snapshot=keeper_snapshot)
    assert _supports(engine, keep) == ([], [])

    report = engine.repair_merged_connections(dry_run=False)

    now = heir if target_merged else target
    assert _supports_added(report) == [(second, keep, now, 0.8)]
    assert _supports(engine, keep) == _both((now, 0.8))


@pytest.mark.parametrize("target_merged", ["never", "before the repair", "after the repair"])
@pytest.mark.parametrize("keeper_snapshot", [False, True])
def test_the_repair_leaves_out_a_connection_removed_after_a_repair_wrote_it(
    engine, keeper_snapshot, target_merged
):
    keep, gone, target, heir = _nodes(engine, "Keeper", "Removed", "Target", "Heir")
    _support(engine, gone, target)
    _old_merge(engine, keep, gone, keeper_snapshot=keeper_snapshot)
    if target_merged == "before the repair":
        _merge(engine, heir, target)
    engine.repair_merged_connections(dry_run=False)
    if target_merged == "after the repair":
        _merge(engine, heir, target)
    now = target if target_merged == "never" else heir
    assert _supports(engine, keep) == _both((now, 0.8))
    _drop_supports(engine, keep)

    report = engine.repair_merged_connections(dry_run=False)

    assert _supports_added(report) == []
    assert _supports(engine, keep) == ([], [])


@pytest.mark.parametrize("opposite", [False, True])
def test_the_repair_leaves_out_a_removed_connection_that_two_merges_had_lost(engine, opposite):
    """The repair wrote it once, for the first merge. It stands for the second one too."""
    keep, gone, other, second = _nodes(engine, "Keeper", "Removed", "Other", "Second removed")
    _support(engine, gone, other)
    _support(engine, second, keep if opposite else other)
    _old_merge(engine, keep, gone)
    _old_merge(engine, other if opposite else keep, second)
    engine.repair_merged_connections(dry_run=False)
    assert _supports(engine, keep) == _both((other, 0.8))
    _drop_supports(engine, keep)

    report = engine.repair_merged_connections(dry_run=False)

    assert _supports_added(report) == []
    assert _supports(engine, keep) == ([], [])


def test_the_repair_recovers_a_repaired_connection_that_a_later_merge_lost(engine):
    keep, middle, gone, target = _nodes(engine, "Keeper", "Middle", "Removed", "Target")
    _support(engine, gone, target)
    _old_merge(engine, middle, gone)
    engine.repair_merged_connections(dry_run=False)
    second = _old_merge(engine, keep, middle)
    assert _supports(engine, keep) == ([], [])

    report = engine.repair_merged_connections(dry_run=False)

    assert _supports_added(report) == [(second, keep, target, 0.8)]


def test_undo_takes_a_repaired_connection_off_the_keeper(engine):
    keep, gone, target = _nodes(engine, "Keeper", "Removed", "Target")
    _support(engine, gone, target)
    before = _dump(engine, keep), _dump(engine, gone)
    merge_id = _old_merge(engine, keep, gone, keeper_snapshot=True)
    engine.repair_merged_connections(dry_run=False)
    assert _supports(engine, keep) == _both((target, 0.8))

    _assert_undone(engine, merge_id, keep, gone, before)


@pytest.mark.parametrize("step", ["history_row", "index_single"])
def test_undo_takes_off_a_connection_repaired_by_the_retry_of_a_failed_repair(
    engine, monkeypatch, step
):
    keep, gone, target = _nodes(engine, "Keeper", "Removed", "Target")
    _support(engine, gone, target)
    before = _dump(engine, keep), _dump(engine, gone)
    merge_id = _old_merge(engine, keep, gone, keeper_snapshot=True)

    with monkeypatch.context() as patch:
        if step == "index_single":
            patch.setattr(engine.builder, "index_single", _raise_merge_error)
        else:
            engine.db.conn.execute(
                "CREATE TRIGGER fail_history BEFORE UPDATE OF kept_node_merged ON merge_history "
                "BEGIN SELECT RAISE(ABORT, 'merge step failed'); END"
            )
        with pytest.raises((OSError, sqlite3.IntegrityError), match="merge step failed"):
            engine.repair_merged_connections(dry_run=False)
    engine.db.conn.execute("DROP TRIGGER IF EXISTS fail_history")
    failed = _supports(engine, keep)

    retry = engine.repair_merged_connections(dry_run=False)

    _assert_undone(engine, merge_id, keep, gone, before)
    assert failed == ([], [])
    assert _supports_added(retry) == [(merge_id, keep, target, 0.8)]


def test_undo_takes_off_what_a_repair_wrote_before_and_after_a_failed_save(engine, monkeypatch):
    first, gone, second, other, target = _nodes(
        engine, "First", "Removed", "Second", "Other", "Target"
    )
    _support(engine, gone, target)
    _support(engine, other, target, 0.6)
    first_merge = _old_merge(engine, first, gone, keeper_snapshot=True)
    second_merge = _old_merge(engine, second, other, keeper_snapshot=True)
    save = engine.file_store.save

    def fail_on_the_second(node):
        if node.id == second:
            raise OSError("save failed")
        return save(node)

    with monkeypatch.context() as patch:
        patch.setattr(engine.file_store, "save", fail_on_the_second)
        with pytest.raises(OSError, match="save failed"):
            engine.repair_merged_connections(dry_run=False)
    assert _supports(engine, first) == _both((target, 0.8))
    assert _supports(engine, second) == ([], [])

    retry = engine.repair_merged_connections(dry_run=False)

    assert _supports_added(retry) == [(second_merge, second, target, 0.6)]
    assert _supports(engine, second) == _both((target, 0.6))
    engine.undo_merge(second_merge)
    engine.undo_merge(first_merge)
    assert _supports(engine, second) == ([], [])
    assert _supports(engine, first) == ([], [])


@pytest.mark.parametrize("keeper_snapshot", [False, True])
def test_undo_takes_off_a_connection_repaired_from_an_earlier_merge_of_the_chain(
    engine, keeper_snapshot
):
    keep, middle, gone, target = _nodes(engine, "Keeper", "Middle", "Removed", "Target")
    _support(engine, gone, target)
    _old_merge(engine, middle, gone, keeper_snapshot=keeper_snapshot)
    before = _dump(engine, keep), _dump(engine, middle)
    merge_id = _merge(engine, keep, middle)
    engine.repair_merged_connections(dry_run=False)
    assert _supports(engine, keep) == _both((target, 0.8))

    _assert_undone(engine, merge_id, keep, middle, before)

    engine.repair_merged_connections(dry_run=False)
    assert _supports(engine, middle) == _both((target, 0.8))
    assert _supports(engine, keep) == ([], [])


def test_undo_without_a_keeper_snapshot_leaves_a_repaired_connection_in_file_and_index(engine):
    keep, gone, target = _nodes(engine, "Keeper", "Removed", "Target")
    _support(engine, gone, target)
    merge_id = _old_merge(engine, keep, gone)
    engine.repair_merged_connections(dry_run=False)

    engine.undo_merge(merge_id)

    assert _supports(engine, keep) == _both((target, 0.8))
    assert _supports(engine, gone) == _both((target, 0.8))


@pytest.mark.parametrize("target_merged", [False, True])
def test_undo_of_an_old_merge_keeps_a_connection_that_no_repair_wrote(engine, target_merged):
    """The merge lost its copy, so the same connection there now is the keeper's own."""
    keep, gone, target, heir = _nodes(engine, "Keeper", "Removed", "Target", "Heir")
    _support(engine, gone, target)
    merge_id = _old_merge(engine, keep, gone, keeper_snapshot=True)
    if target_merged:
        _merge(engine, heir, target)
    now = heir if target_merged else target
    _support(engine, keep, now)

    engine.undo_merge(merge_id)

    assert (now, 0.8) in _supports(engine, keep)[0]


@pytest.mark.parametrize("merged_before_repair", [False, True])
def test_undo_takes_off_a_repaired_connection_whose_target_was_merged(
    engine, merged_before_repair
):
    keep, gone, target, heir = _nodes(engine, "Keeper", "Removed", "Target", "Heir")
    _support(engine, gone, target)
    merge_id = _old_merge(engine, keep, gone, keeper_snapshot=True)
    if merged_before_repair:
        _merge(engine, heir, target)
    engine.repair_merged_connections(dry_run=False)
    if not merged_before_repair:
        _merge(engine, heir, target)
    assert _supports(engine, keep) == _both((heir, 0.8))

    engine.undo_merge(merge_id)

    assert _supports(engine, keep) == ([], [])


@pytest.mark.parametrize("target_merged", [False, True])
def test_the_repair_leaves_out_a_connection_that_the_merge_did_not_move(engine, target_merged):
    """The target linked to the keeper then. That link was removed on purpose since."""
    keep, gone, target, heir = _nodes(engine, "Keeper", "Removed", "Target", "Heir")
    _support(engine, target, keep)
    _support(engine, gone, target)
    _merge(engine, keep, gone)
    if target_merged:
        _merge(engine, heir, target)
    _drop_supports(engine, heir if target_merged else target)

    report = engine.repair_merged_connections(dry_run=False)

    assert _supports_added(report) == []
    assert _supports(engine, keep) == ([], [])


def test_the_repair_leaves_out_a_connection_that_an_old_merge_skipped(engine):
    """An old merge recorded what it moved: the target it skipped is not there."""
    keep, gone, skipped, lost = _nodes(engine, "Keeper", "Removed", "Skipped", "Lost")
    _support(engine, skipped, keep)
    _support(engine, gone, skipped)
    _support(engine, gone, lost)
    merge_id = _old_merge(engine, keep, gone, keeper_snapshot=True)
    remapped = [
        e for e in json.loads(engine.list_merges(1)[0]["remapped_edges"])
        if e["target_id"] != skipped
    ]
    engine.db.conn.execute(
        "UPDATE merge_history SET remapped_edges = ? WHERE id = ?",
        (json.dumps(remapped), merge_id),
    )
    engine.db.conn.commit()
    _drop_supports(engine, skipped)

    report = engine.repair_merged_connections(dry_run=False)

    assert _supports_added(report) == [(merge_id, keep, lost, 0.8)]
    assert _supports(engine, keep) == _both((lost, 0.8))
