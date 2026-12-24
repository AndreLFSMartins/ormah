# Background Jobs

Verified against the current repository state on 2026-04-07.

Ormah uses APScheduler to run maintenance tasks that keep the derived graph and ranking state healthy over time.

## Scheduler

**Code**: `src/ormah/background/scheduler.py`

The scheduler is a `BackgroundScheduler` with a `120` second misfire grace window.

Registered jobs:

| Job | Default interval | LLM required? | Purpose |
|---|---:|:---:|---|
| `auto_linker` | 24h | yes | classify and create semantic edges |
| `decay_manager` | 24h | no | demote stale working memories |
| `conflict_detector` | 24h | yes | detect contradictions / evolutions |
| `duplicate_merger` | 24h | yes | detect near-duplicates |
| `auto_cluster` | 60m | no | assign spaces to unassigned nodes |
| `consolidator` | 24h | yes | synthesize working-memory clusters |
| `importance_scorer` | 120m | no | recompute importance |
| `index_updater` | 1m | no | incremental derived-index sync |

## Sleep-Cycle Order

When `/admin/tasks/run-all` is used, tasks run in this order:

```text
importance_scorer
-> index_updater
-> duplicate_merger
-> conflict_detector
-> auto_linker
-> auto_cluster
-> consolidator
-> decay_manager
```

## Auto-Linker

Auto-linker finds candidate pairs through embeddings, applies a cross-space penalty, and asks the LLM to classify the relationship.

Possible outcomes include:

- `supports`
- `part_of`
- `depends_on`
- `contradicts`
- `related_to`
- `none`

## Conflict Detector

**Code**: `src/ormah/background/conflict_detector.py`

The conflict detector:

1. samples belief-like nodes
2. finds semantically similar pairs
3. asks the LLM whether they truly conflict
4. distinguishes:
   - **evolution**: newer view supersedes older one
   - **tension**: simultaneous incompatible beliefs

Important correction:

- both `evolved_from` and `contradicts` edges are currently written with `weight=0.9`

The older `0.4` figure some docs mentioned belongs to spreading activation during search, not stored conflict edges.

## Duplicate Merger

Duplicate detection uses a composite score built from:

- embedding similarity
- title similarity
- token overlap

### Merge semantics

`MemoryEngine.execute_merge()` does **not** create a brand-new merged node.

Instead it:

1. chooses a keeper node, or keeps the one the maintenance agent named
2. snapshots both nodes for undo
3. gives the keeper the higher tier of the two; when that raises it, also the later usage clock of the two (`last_accessed`, `last_review`, `stability`), so the next decay run does not archive it again
4. gives the keeper the later `valid_until` of the two; if either has none, the keeper does not expire
5. optionally overwrites the keeper's title/content with merged content
6. copies the removed node's outgoing connections to the keeper's markdown, with their type, weight and reason, so a reindex keeps them. The keeper's own declaration wins over one of the same type to the same target. A connection between the two nodes is dropped, and so is one that already exists in the other direction
7. remaps the incoming edges from removed -> kept, in the index and in the neighbours' markdown
8. records merge history
9. soft-deletes the removed markdown node

In other words, duplicate merging keeps one existing node, updates it if needed, and removes the other; it does not create a separate canonical merged node.

`MemoryEngine.undo_merge()` restores both nodes. It refuses when the keeper was edited after the merge, or when a later merge used it: undo the later merge first. A link, an access, a score, a tier (with its archive date) or a space that the keeper got since is not an edit; undo keeps it. The connections copied from the removed node leave the keeper, also when a later merge pointed them at another node. The keeper's own connections stay, also when a later merge joined one with a copy; when the undo cannot tell the two apart, it keeps the connection. A tier that did not change since returns to the one before the merge. Undo also refuses when the merge released a locked space and the keeper got a new space since.

An undo that failed midway can be repeated. The repeat refuses when the removed node, which the failed attempt restored, was edited since, or when a later merge used it: undo the later merge first.

### Repair of connections lost by old merges

Merges made before #85 moved the removed node's outgoing connections in the index only, and the next reindex of the keeper deleted them. `POST /admin/repair-merged-connections` recovers them from `merge_history`, in markdown and index. It runs in the server, because a second process must not write to the same store. `<port>` is the port the server listens on.

```bash
# 1. Dry run (the default): writes nothing, lists what it would add
curl -fsS -X POST "http://127.0.0.1:<port>/admin/repair-merged-connections" > dry-run.json
# 2. Back up the memories
ormah backup create
# 3. Write
curl -fsS -X POST "http://127.0.0.1:<port>/admin/repair-merged-connections?dry_run=false"
```

Each entry in `edges` has the merge ID and date, both nodes with their titles, the edge type, weight and reason, and `in_index`. **Read the dry run before the real run.** For an old merge, the repair cannot tell a connection lost by this defect from one that a person removed on purpose, and the real run adds every entry in the list. A connection that a merge or an earlier repair did write to the keeper's file, or that a merge did not move because the two nodes were already linked, is not in the list: if it is missing now, it was removed on purpose. The oldest merges (no `remapped_edges`) did not record what they moved, so for them the list can include a connection that the merge skipped. `in_index: true` means that the edge is still in the index and only its markdown is missing: nobody removed it.

The repair follows a node through later merges to the one that kept it. It skips undone merges, endpoints that no longer exist, and connections that already exist in either direction, so a second run adds nothing. Each connection it writes gets a `repair_merged_connection` entry in the audit log, and the next run reads these entries. It stops before any write if a file it needs will not parse.

Undo of a repaired merge takes the connections off the keeper again. If an earlier merge into the removed node had lost them, run the repair again after the undo: it gives them to the restored node. If the merge has no snapshot of the keeper (made before #69), undo restores the removed node only, and the keeper keeps the repaired connections.

## Consolidator

Consolidator is different from duplicate merge.

It:

1. finds clusters of similar **working-tier** nodes
2. asks the LLM to synthesize a richer summary
3. creates a **new** consolidated node
4. links originals using `derived_from`
5. demotes originals to `archival`

So:

- duplicate merge -> keep one existing node
- consolidation -> create a new synthesized node

## Auto-Cluster

Auto-cluster is a simple heuristic job:

- looks for nodes with no space
- checks the spaces of connected neighbors
- uses majority vote
- writes that chosen space back to markdown and SQLite

It does not do embedding clustering or hierarchical clustering despite the name.

## Importance and Decay

- `importance_scorer` computes a normalized multi-signal importance value
- `decay_manager` uses FSRS-style retrievability alone to decide whether to demote working memories, anchored on `last_accessed` (the last use) rather than `last_review` (the last numeric stability update, which the reinforcement cooldown can leave a window behind)

Importance does not protect a node from decay. Cumulative signals such as access
and edge counts could otherwise push a stale node permanently above any threshold.
Archival is reversible dormancy, not deletion — a demoted node stays reachable by
deliberate recall. Use the `core` tier for permanent whisper eligibility. Importance
still decides which nodes survive when `core` is over its cap — see
[01 - Data Model](<./01 - Data Model.md>) for how `enforce_core_cap()` uses it.

### Importance Scorer

`importance_scorer` recomputes node importance from three dynamic signals:

1. **Access signal**: how often the node's use has been *confirmed*, based on `access_count`
2. **Edge signal**: how connected the node is in the graph, based on total edge count
3. **Recency signal**: how recently the node was touched, using half-life decay `exp(-ln(2) * days_ago / importance_recency_half_life_days)` — independent of FSRS stability, anchored on `last_accessed` (falling back to `last_review`)

With the default configuration, those signals are weighted almost evenly:

- access weight: `0.34`
- edge weight: `0.33`
- recency weight: `0.33`

Access and edge counts are log-normalized against reference values, then the weighted score is normalized into the `0.0-1.0` range. By default:

- access reference: `50`
- edge reference: `20`

The scorer runs every `120` minutes by default and only writes a new value when the change is meaningful.

This score is not static. **Confirmed use** updates `access_count` and `last_accessed` on every event, while `last_review` and `stability` move at most once per `fsrs_reinforcement_cooldown_days` (#221) — so a memory's importance changes over time as it is used, connected, or left untouched. Merely being surfaced does not: search results, UI search, whisper injection, and graph expansion write no lifecycle fields (issue #220). Confirmed use is a deliberate `recall_node`, or qualified positive feedback — `explicit`, `implicit`, or `auto_llm_judge`. Because `access_count` now counts confirmations rather than appearances, its values are far smaller than before, and `importance_access_reference` is calibrated against the old scale.

## Walkthrough Example

Imagine two memories:

- `Chose SQLite for Ormah`
- `We switched Ormah to Postgres`

Conflict detector flow:

1. finds them as a semantically similar pair
2. LLM judges whether they are really about the same subject
3. if the newer one supersedes the older one, it writes `evolved_from`
4. the stored edge weight is `0.9`

Now compare duplicate merge:

- `Chose SQLite for Ormah`
- `Ormah uses SQLite`

If judged duplicate:

1. a keeper node is chosen
2. its content may be rewritten to include the best wording from both
3. the other node is removed and edges are remapped

## Code Anchors

- `src/ormah/background/scheduler.py`
- `src/ormah/background/auto_linker.py`
- `src/ormah/background/conflict_detector.py`
- `src/ormah/background/duplicate_merger.py`
- `src/ormah/background/consolidator.py`
- `src/ormah/background/auto_cluster.py`
- `src/ormah/background/importance_scorer.py`
- `src/ormah/background/decay_manager.py`
