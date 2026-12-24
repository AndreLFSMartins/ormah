"""POST /admin/repair-merged-connections writes only when dry_run=false (#85)."""

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ormah.api.routes_admin import router as admin_router
from ormah.models.node import ConnectRequest, CreateNodeRequest, EdgeType

URL = "/admin/repair-merged-connections"


@pytest.fixture
def client(engine):
    app = FastAPI()
    app.include_router(admin_router)
    app.state.engine = engine
    return TestClient(app)


@pytest.fixture
def lost(engine):
    """A merge made before #85, which lost a connection. Returns the keeper and the target."""
    keep, gone, target = (
        engine.remember(CreateNodeRequest(content=f"The {t}.", title=t))[0]
        for t in ("keeper", "removed", "target")
    )
    engine.connect(ConnectRequest(source_id=gone, target_id=target, edge=EdgeType.supports))
    engine.execute_merge(keep, gone, keep_first=True)
    node = engine.file_store.load(keep)
    node.connections = []
    engine.builder.index_single(engine.file_store.save(node))
    row = engine.list_merges(1)[0]
    merged = {**json.loads(row["kept_node_merged"]), "connections": []}
    moved = [{"source_id": keep, "target_id": target, "edge_type": "supports"}]
    engine.db.conn.execute(
        "UPDATE merge_history SET kept_node_merged = ?, remapped_edges = ? WHERE id = ?",
        (json.dumps(merged), json.dumps(moved), row["id"]),
    )
    engine.db.conn.commit()
    return keep, target


def test_the_repair_route_is_a_dry_run_by_default(engine, client, lost):
    keep, target = lost

    dry = client.post(URL).json()

    assert dry["dry_run"] is True
    assert (keep, target) in {(e["source_id"], e["target_id"]) for e in dry["edges"]}
    assert engine.file_store.load(keep).connections == []

    applied = client.post(URL, params={"dry_run": "false"}).json()

    assert applied == {**dry, "dry_run": False}
    assert target in {c.target for c in engine.file_store.load(keep).connections}


def test_the_repair_route_names_a_file_that_will_not_parse(engine, client, lost):
    keep, _ = lost
    engine.file_store.save(engine.file_store.load(keep)).write_text("not a memory")

    response = client.post(URL, params={"dry_run": "false"})

    assert response.status_code == 409
    assert keep in response.json()["detail"]
