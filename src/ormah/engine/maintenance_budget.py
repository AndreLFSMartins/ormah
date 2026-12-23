"""Character budget for the Phase 1 result of ``run_maintenance``.

Claude Code saves an MCP text result above 50,000 characters to a file, and the
maintenance agent has no tool to read that file. The engine therefore cuts the
four batches to one character budget before it issues them, so the batches the
server issues are the batches the agent sees.

Claude Code measures the result with JS ``.length``, so every size here is in
UTF-16 code units: a character outside the BMP (an emoji) counts 2. The field
caps are in the same unit, which keeps ``max_item_cost`` an upper bound.

The cost of an item is an upper bound of its formatted size in
``mcp_adapter._format_maintenance_batches``: it counts every issued field in full
(the formatter cuts nothing) plus a fixed overhead for the labels.
"""

from __future__ import annotations

from ormah.models.node import NodeType, normalize_space

TITLE_MAX_CHARS = 200
SPACE_MAX_CHARS = 64
CONTENT_MAX_CHARS = 400

# Ends every field the server cut, so a reader can tell an excerpt from a whole text.
CUT_MARKER = " … [cut]"

PAIR_BATCHES = ("link_candidates", "conflict_candidates", "merge_candidates")
CLUSTER_BATCH = "consolidation_clusters"
# The agent rewrites or contradicts a memory from these, so they carry it whole or not at all.
FULL_CONTENT_BATCHES = frozenset({"conflict_candidates", "merge_candidates"})

# Formatter labels, measured on the formatter with 3-digit counters. An empty
# space prints as "global", so the node overhead carries 6 extra characters.
_SECTION_OVERHEAD = {
    "nodes": 136,
    "link_candidates": 128,
    "conflict_candidates": 128,
    "merge_candidates": 184,
    "consolidation_clusters": 88,
}
_PAIR_OVERHEAD = 40
_NODE_OVERHEAD = 32
_CLUSTER_OVERHEAD = 32
_CLUSTER_NODE_OVERHEAD = 24

# Node ids are uuid4 strings; the type is a NodeType value.
_ID_MAX_CHARS = 36
_TYPE_MAX_CHARS = max(len(t.value) for t in NodeType)
_NODE_MAX_CHARS = (
    _ID_MAX_CHARS + _TYPE_MAX_CHARS + TITLE_MAX_CHARS + SPACE_MAX_CHARS + CONTENT_MAX_CHARS
)


def utf16_len(text: str) -> int:
    """Length of *text* as JS ``.length`` counts it."""
    return len(text) + sum(ord(ch) > 0xFFFF for ch in text)


def cut_utf16(text: str, limit: int) -> str:
    """The longest prefix of *text* whose ``utf16_len`` is at most *limit*."""
    units = 0
    for i, ch in enumerate(text):
        units += 2 if ord(ch) > 0xFFFF else 1
        if units > limit:
            return text[:i]
    return text


def evidence_node(node: dict) -> dict:
    """The fields of a memory that Phase 1 shows and Phase 2 compares, uncut.

    Phase 2 also compares ``valid_until``, which the agent text does not show.
    """
    return {
        "id": node.get("id", ""),
        "title": node.get("title") or "",
        "type": node.get("type", ""),
        "space": normalize_space(node.get("space")) or "",
        "content": node.get("content") or "",
    }


def cut_node(node: dict, content_limit: int | None = CONTENT_MAX_CHARS) -> dict:
    """*node* with its long fields cut and marked, and ``complete`` false if any was cut.

    The marker counts against the field cap. ``content_limit=None`` keeps the content whole.
    """
    shown = dict(node, complete=True)
    for field, limit in (
        ("title", TITLE_MAX_CHARS), ("space", SPACE_MAX_CHARS), ("content", content_limit)
    ):
        if limit is not None and utf16_len(node[field]) > limit:
            shown[field] = cut_utf16(node[field], limit - utf16_len(CUT_MARKER)) + CUT_MARKER
            shown["complete"] = False
    return shown


def _node_cost(node: dict) -> int:
    return sum(utf16_len(node[k]) for k in ("id", "title", "type", "space", "content"))


def _cluster_cost(cluster: list[dict]) -> int:
    return _CLUSTER_OVERHEAD + sum(_CLUSTER_NODE_OVERHEAD + _node_cost(n) for n in cluster)


def max_item_cost(cluster_max_nodes: int, cluster_max_chars: int | None = None) -> int:
    """Largest cost of one item whose fields are capped, its section headers included.

    That is a link pair or a cluster. A conflict or merge pair carries full content, so
    it has no cap: one that is larger than the whole budget is never issued.
    A cluster that carries full content has no content cap: *cluster_max_chars*
    bounds the JSON of its nodes, which is longer than the sum of their fields.
    """
    link_pair = (
        _SECTION_OVERHEAD["nodes"]
        + _SECTION_OVERHEAD["link_candidates"]
        + _PAIR_OVERHEAD
        + 2 * (_ID_MAX_CHARS + _NODE_OVERHEAD + _NODE_MAX_CHARS)
    )
    cluster_nodes = (
        cluster_max_nodes * _NODE_MAX_CHARS if cluster_max_chars is None else cluster_max_chars
    )
    cluster = (
        _SECTION_OVERHEAD[CLUSTER_BATCH]
        + _CLUSTER_OVERHEAD
        + cluster_max_nodes * _CLUSTER_NODE_OVERHEAD
        + cluster_nodes
    )
    return max(link_pair, cluster)


def _pair_key(pair: dict) -> tuple[str, str]:
    a, b = sorted((pair["node_a"]["id"], pair["node_b"]["id"]))
    return a, b


def fit_to_budget(batches: dict[str, list], budget: int) -> dict:
    """Return the batches cut to *budget* characters of estimated formatted size.

    The result holds each memory of the issued pairs once, in ``nodes`` (keyed by id);
    a pair names its two by ``node_a_id`` and ``node_b_id``. A memory of a conflict or
    merge pair is whole there; one that only link pairs use is cut to the field caps
    (see ``cut_node``). Clusters keep their nodes inline.

    Items are taken in turns (link, conflict, merge, cluster). An item that does not
    fit stays out and its batch goes on with the next one, so an oversized pair does
    not hide the smaller ones behind it.
    All occurrences of one unordered pair across the pair batches are emitted
    together or cut together, because one verdict marks the pair checked for all
    three finders. Order inside each batch is kept.
    """
    order = (*PAIR_BATCHES, CLUSTER_BATCH)
    groups: dict[tuple[str, str], list[tuple[str, int]]] = {}
    memories: dict[str, dict] = {}
    for name in PAIR_BATCHES:
        for i, pair in enumerate(batches[name]):
            groups.setdefault(_pair_key(pair), []).append((name, i))
            for node in (pair["node_a"], pair["node_b"]):
                memories.setdefault(node["id"], node)

    nodes: dict[str, dict] = {}
    emitted: dict[str, set[int]] = {name: set() for name in order}
    cursor = dict.fromkeys(order, 0)
    active = [name for name in order if batches[name]]
    remaining = budget
    while active:
        for name in list(active):
            items = batches[name]
            while cursor[name] < len(items) and cursor[name] in emitted[name]:
                cursor[name] += 1  # already emitted with its pair group
            if cursor[name] >= len(items):
                active.remove(name)
                continue
            i = cursor[name]
            cursor[name] += 1
            shown: dict[str, dict] = {}
            if name == CLUSTER_BATCH:
                occurrences = [(name, i)]
                cost = _cluster_cost(items[i])
            else:
                pair_ids = _pair_key(items[i])
                occurrences = groups[pair_ids]
                whole = any(b in FULL_CONTENT_BATCHES for b, _ in occurrences)
                for node_id in pair_ids:
                    node = memories[node_id]
                    shown[node_id] = (
                        dict(node, complete=True) if whole
                        else nodes.get(node_id) or cut_node(node)
                    )
                cost = len(occurrences) * (_PAIR_OVERHEAD + sum(map(utf16_len, pair_ids)))
                cost += 0 if nodes else _SECTION_OVERHEAD["nodes"]
                for node_id, node in shown.items():
                    # A node already in the table costs only what its full content adds.
                    listed = nodes.get(node_id)
                    cost += _node_cost(node) - _node_cost(listed) if listed else (
                        _NODE_OVERHEAD + _node_cost(node)
                    )
            cost += sum(_SECTION_OVERHEAD[b] for b in {b for b, _ in occurrences} if not emitted[b])
            if cost > remaining:
                continue
            remaining -= cost
            nodes.update(shown)
            for b, j in occurrences:
                emitted[b].add(j)

    def issued(name: str) -> list:
        items = [item for i, item in enumerate(batches[name]) if i in emitted[name]]
        if name == CLUSTER_BATCH:
            return items
        return [
            {
                "node_a_id": pair["node_a"]["id"],
                "node_b_id": pair["node_b"]["id"],
                "similarity": pair["similarity"],
            }
            for pair in items
        ]

    return {"nodes": nodes, **{name: issued(name) for name in order}}
