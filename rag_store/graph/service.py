"""Neo4j-backed graph store: entities, `:DIRECTED` edges, traversal and search.

This is the third backend next to the Milvus vector store and the MinIO object
store. It speaks LightRAG's schema on purpose (see `rag_store.graph.contracts`)
so the gateway can serve a graph an existing RAG pipeline already populates
instead of introducing a parallel one.

Safety rules this module keeps:

* **The workspace label is never string-interpolated without escaping.** Cypher
  cannot parameterise a label, so it is backtick-escaped and every value is a
  parameter. A malicious workspace name cannot inject a query.
* **Writes are batched.** A large import is one `UNWIND` round trip bounded by
  `NEO4J_BATCH_SIZE`, not one transaction per node.
* **Reads are bounded.** Every listing takes a `limit` and reports `truncated`
  rather than silently returning a prefix.
"""
from __future__ import annotations

import logging
from typing import Any, Iterable

from neo4j import Driver, GraphDatabase
from neo4j.exceptions import AuthError, Neo4jError, ServiceUnavailable

from rag_store.sdk.settings import Settings, load_settings

logger = logging.getLogger(__name__)

# Properties promoted to typed columns in the contracts. Everything else is
# carried through `extra` so a caller's custom property is not lost.
NODE_KNOWN = ("entity_type", "description", "source_id", "file_path")
EDGE_KNOWN = ("description", "keywords", "weight", "source_id")


class GraphStoreError(RuntimeError):
    """A graph failure with a message the caller can act on."""


def _escape_label(label: str) -> str:
    """Escape a label for backtick quoting.

    A backtick inside an identifier is escaped by doubling it. This is the only
    safe way to name a label in Cypher, which has no bind parameters for them.
    """
    return label.replace("`", "``")


class GraphStore:
    def __init__(self, settings: Settings | None = None,
                 driver: Driver | None = None):
        self.settings = settings or load_settings()
        self._driver = driver
        self._owns_driver = driver is None

    # ------------------------------------------------------------ client
    def driver(self) -> Driver:
        if self._driver is None:
            self._driver = GraphDatabase.driver(
                self.settings.neo4j_uri,
                auth=(self.settings.neo4j_user, self.settings.neo4j_password),
                # A gateway must fail fast when the graph is down instead of
                # holding an HTTP request open for a minute.
                connection_timeout=5,
                max_connection_lifetime=300)
        return self._driver

    def close(self) -> None:
        if self._driver is not None and self._owns_driver:
            self._driver.close()
            self._driver = None

    def _session(self, database: str | None = None):
        """A session bound to one Neo4j database.

        The driver pool is shared — a driver is not tied to a database — so
        switching databases costs a session, not a connection pool. That is why
        database-level isolation is cheap here and multi-*instance* would not be.
        """
        return self.driver().session(
            database=database or self.settings.neo4j_database)

    @property
    def label(self) -> str:
        """The configured workspace label, backtick-escaped."""
        return self._label(None)

    def _label(self, workspace: str | None) -> str:
        """The workspace label for one call, backtick-escaped.

        `workspace` is a request parameter (`?workspace=`), so it reaches Cypher
        as a label — the one identifier position with no bind parameters. It is
        escaped the same way the configured name is; a caller cannot break out
        of the backticks.

        An unset `workspace` means the configured one. A request may only pick
        a label *inside the Neo4j database it was granted*; the database is the
        isolation unit (see `docs/权限说明.md` §6.2), so this does not widen a
        grant — it stops the gateway from hiding labels the grant already
        covers.
        """
        name = (workspace or "").strip() or self.settings.graph_workspace
        return _escape_label(name)

    def label_for(self, workspace: str | None) -> str:
        """The effective workspace name (unescaped) for one call."""
        return (workspace or "").strip() or self.settings.graph_workspace

    # ------------------------------------------------------------ health
    def health(self, *, database: str | None = None,
               workspace: str | None = None) -> dict:
        name = self.label_for(workspace)
        base = {"uri": self.settings.neo4j_uri or "",
                "database": database or self.settings.neo4j_database,
                "workspace": name}
        if not self.settings.neo4j_uri:
            return {"status": "error", "error": "NEO4J_URI is not configured", **base}
        label = self._label(workspace)
        try:
            with self._session(database) as session:
                # Both counts are inside the workspace label. The edge count
                # used to match `()-[r:DIRECTED]-()` across the whole database,
                # so it read 293 where this workspace held 1: a page deciding
                # "is there a graph?" on `edge_count > 0` was answering for a
                # different graph. `WHERE a <> b` drops self-loops, matching
                # `list_edges`; `count(DISTINCT r)` collapses the undirected
                # mirror row, which `OPTIONAL MATCH` keeps at 0 for an empty
                # workspace instead of returning no row.
                record = session.run(
                    f"MATCH (n:`{label}`) WITH count(n) AS nodes "
                    f"OPTIONAL MATCH (a:`{label}`)-[r:DIRECTED]-(b:`{label}`) "
                    f"WHERE a <> b "
                    f"RETURN nodes, count(DISTINCT r) AS edges"
                ).single()
                nodes = int(record["nodes"]) if record else 0
                edges = int(record["edges"]) if record else 0
                # The labels this connection can see. Neo4j's `db.labels()` is
                # per database, which is exactly the scope of one grant.
                workspaces = sorted(row[0] for row in
                                    session.run("CALL db.labels() YIELD label RETURN label"))
            return {"status": "connected", "node_count": nodes,
                    "edge_count": edges, "workspaces": workspaces, **base}
        except (ServiceUnavailable, AuthError, Neo4jError, OSError) as exc:
            # Reported, not raised: /health must answer even when the graph is
            # down, so the caller sees which backend is the broken one.
            return {"status": "error", "error": str(exc)[:300], **base}

    # -------------------------------------------------------------- read
    def _node_payload(self, node) -> dict:
        props = dict(node)
        entity_id = props.pop("entity_id", None)
        payload = {"entity_id": entity_id or "",
                   "labels": list(getattr(node, "labels", [])),
                   "extra": {}}
        for key in NODE_KNOWN:
            payload[key] = props.pop(key, "" if key != "entity_type" else "")
        # Whatever is left is caller-owned; keep it verbatim.
        payload["extra"] = {k: _plain(v) for k, v in props.items()}
        return payload

    def _edge_payload(self, rel) -> dict:
        props = dict(rel)
        # Edges are undirected, so the relationship's physical start/end is not
        # meaningful. The writer's direction, when it gave one, is stored as
        # `source`/`target` props; fall back to the physical ends for edges
        # written before that was recorded.
        payload = {"source": props.pop("source", None)
                   or dict(rel.start_node).get("entity_id", ""),
                   "target": props.pop("target", None)
                   or dict(rel.end_node).get("entity_id", ""),
                   "extra": {}}
        for key in EDGE_KNOWN:
            payload[key] = props.pop(key, 0.0 if key == "weight" else "")
        payload["weight"] = float(payload.get("weight") or 0.0)
        payload["extra"] = {k: _plain(v) for k, v in props.items()}
        return payload

    def get_node(self, entity_id: str, *,
                 database: str | None = None,
                 workspace: str | None = None) -> dict | None:
        label = self._label(workspace)
        try:
            with self._session(database) as session:
                record = session.run(
                    f"MATCH (n:`{label}` {{entity_id: $entity_id}}) RETURN n",
                    entity_id=entity_id).single()
                return self._node_payload(record["n"]) if record else None
        except Neo4jError as exc:
            raise GraphStoreError(f"Neo4j get_node failed for {entity_id}: {exc}") from exc

    def list_nodes(self, *, entity_type: str = "", limit: int = 100,
                   cursor: str = "", database: str | None = None,
                   workspace: str | None = None,
                   order: str = "entity_id") -> dict:
        """A page of nodes, ordered by `entity_id` (or by degree, descending).

        Cursor pagination rather than `SKIP`: `SKIP n` walks n rows per page
        and degrades as the graph grows, while an `entity_id > $after` bound
        uses the index LightRAG creates.

        `order="degree"` answers "which entities appear most", the first screen
        of a graph view. Degree ordering cannot use `entity_id > $after` as its
        cursor without walking every node (a node's degree is not part of that
        index), so it is a bounded single page: `truncated` says whether more
        exist, and `next_cursor` is `None` — an honest "no cursor" beats one
        that silently pages over a different order.
        """
        label = self._label(workspace)
        name = self.label_for(workspace)
        if order == "degree":
            return self._list_nodes_by_degree(
                label=label, name=name, entity_type=entity_type,
                limit=limit, database=database)
        where = ["n.entity_id > $after"] if cursor else []
        params: dict[str, Any] = {"limit": limit + 1, "after": cursor}
        if entity_type:
            where.append("n.entity_type = $entity_type")
            params["entity_type"] = entity_type
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        query = (f"MATCH (n:`{label}`) {clause} RETURN n "
                 f"ORDER BY n.entity_id LIMIT $limit")
        try:
            with self._session(database) as session:
                nodes = [self._node_payload(r["n"]) for r in session.run(query, **params)]
        except Neo4jError as exc:
            raise GraphStoreError(f"Neo4j list_nodes failed: {exc}") from exc
        truncated = len(nodes) > limit
        nodes = nodes[:limit]
        return {"workspace": name, "count": len(nodes),
                "truncated": truncated, "nodes": nodes,
                "next_cursor": nodes[-1]["entity_id"] if truncated and nodes else None}

    def _list_nodes_by_degree(self, *, label: str, name: str, entity_type: str,
                              limit: int, database: str | None) -> dict:
        """Nodes ordered by how many relationships touch them, descending.

        The match is scoped into the workspace on both ends (`(n)-[r]-(m:
        label)`), which also keeps a cross-workspace edge out of the count: an
        entity's degree here is the degree a reader of this workspace can see.
        """
        where = "WHERE n.entity_type = $entity_type " if entity_type else ""
        params: dict[str, Any] = {"limit": limit + 1}
        if entity_type:
            params["entity_type"] = entity_type
        query = (f"MATCH (n:`{label}`) {where}"
                 f"OPTIONAL MATCH (n)-[r:DIRECTED]-(m:`{label}`) "
                 f"WITH n, count(DISTINCT r) AS degree "
                 f"RETURN n ORDER BY degree DESC, n.entity_id ASC LIMIT $limit")
        try:
            with self._session(database) as session:
                nodes = [self._node_payload(r["n"]) for r in session.run(query, **params)]
        except Neo4jError as exc:
            raise GraphStoreError(f"Neo4j list_nodes(by degree) failed: {exc}") from exc
        truncated = len(nodes) > limit
        nodes = nodes[:limit]
        return {"workspace": name, "count": len(nodes),
                "truncated": truncated, "nodes": nodes, "next_cursor": None}

    def list_edges(self, *, limit: int = 100, cursor: str = "",
                   database: str | None = None,
                   workspace: str | None = None) -> dict:
        """A page of relationships, ordered by `(source, target)`.

        The cursor is `"<source>\\x1f<target>"`, the pair rather than one id,
        because ordering is on the pair: a source with many outgoing edges
        spans several pages and resuming at the source alone would repeat them.
        """
        label = self._label(workspace)
        name = self.label_for(workspace)
        params: dict[str, Any] = {"limit": limit + 1}
        # Edges are undirected (LightRAG's contract), so the pattern is too. An
        # undirected match yields every relationship twice — once per
        # orientation — so the endpoints are folded to a canonical `(lo, hi)`
        # pair and `WITH DISTINCT r` collapses the mirror row. `a <> b` drops
        # self-loops, which LightRAG does not write.
        #
        # Ordering and the cursor are on the canonical pair, not on the stored
        # direction: the cursor must resume on a total order, and the stored
        # direction is presentation only.
        after = ""
        if cursor and "\x1f" in cursor:
            after_source, after_target = cursor.split("\x1f", 1)
            after = ("WHERE lo.entity_id > $after_source "
                     "OR (lo.entity_id = $after_source AND hi.entity_id > $after_target) ")
            params["after_source"] = after_source
            params["after_target"] = after_target
        query = (f"MATCH (a:`{label}`)-[r:DIRECTED]-(b:`{label}`) WHERE a <> b "
                 f"WITH DISTINCT r, "
                 f"  CASE WHEN a.entity_id <= b.entity_id THEN a ELSE b END AS lo, "
                 f"  CASE WHEN a.entity_id <= b.entity_id THEN b ELSE a END AS hi "
                 f"{after}"
                 f"RETURN coalesce(r.source, lo.entity_id) AS source, "
                 f"       coalesce(r.target, hi.entity_id) AS target, "
                 f"       lo.entity_id AS lo, hi.entity_id AS hi, r "
                 f"ORDER BY lo, hi LIMIT $limit")
        try:
            with self._session(database) as session:
                rows = list(session.run(query, **params))
        except Neo4jError as exc:
            raise GraphStoreError(f"Neo4j list_edges failed: {exc}") from exc
        truncated = len(rows) > limit
        rows = rows[:limit]
        edges = []
        for row in rows:
            props = dict(row["r"])
            payload = {"source": row["source"], "target": row["target"], "extra": {}}
            # The stored direction is reported above; it must not also leak
            # into `extra`, or a round trip returns properties the caller never
            # wrote.
            props.pop("source", None)
            props.pop("target", None)
            for key in EDGE_KNOWN:
                payload[key] = props.pop(key, 0.0 if key == "weight" else "")
            payload["weight"] = float(payload.get("weight") or 0.0)
            payload["extra"] = {k: _plain(v) for k, v in props.items()}
            edges.append(payload)
        next_cursor = (f"{rows[-1]['lo']}\x1f{rows[-1]['hi']}"
                       if truncated and rows else None)
        return {"workspace": name, "count": len(edges),
                "truncated": truncated, "edges": edges, "next_cursor": next_cursor}

    def neighbors(self, entity_id: str, *, limit: int = 100,
                  database: str | None = None,
                  workspace: str | None = None) -> dict:
        """Every relationship touching `entity_id`, either direction."""
        label = self._label(workspace)
        name = self.label_for(workspace)
        # Undirected (LightRAG's contract). The writer's original direction is
        # stored on the relationship, so it is reported when present; a
        # relationship without those props is the same from both ends, hence
        # "both".
        #
        # Both ends are labelled. Leaving the far end unlabelled let a traversal
        # walk into another workspace that shares the database and report its
        # entity as a neighbour — the one read that ignored the workspace
        # boundary the rest of the module keeps.
        query = (f"MATCH (n:`{label}` {{entity_id: $entity_id}})"
                 f"-[r:DIRECTED]-(m:`{label}`) "
                 f"RETURN n.entity_id AS center, m.entity_id AS neighbor, r, "
                 f"coalesce(r.source, n.entity_id) AS source, "
                 f"coalesce(r.target, m.entity_id) AS target "
                 f"LIMIT $limit")
        try:
            with self._session(database) as session:
                rows = list(session.run(query, entity_id=entity_id, limit=limit + 1))
        except Neo4jError as exc:
            raise GraphStoreError(f"Neo4j neighbors failed for {entity_id}: {exc}") from exc
        truncated = len(rows) > limit
        rows = rows[:limit]
        out = []
        for row in rows:
            props = dict(row["r"])
            edge = {"source": row["source"], "target": row["target"], "extra": {}}
            # The direction is reported as `direction`; the two properties that
            # carry it must not also appear in `extra`.
            props.pop("source", None)
            props.pop("target", None)
            for key in EDGE_KNOWN:
                edge[key] = props.pop(key, 0.0 if key == "weight" else "")
            edge["weight"] = float(edge.get("weight") or 0.0)
            edge["extra"] = {k: _plain(v) for k, v in props.items()}
            # "out"/"in" come from the direction the writer stored, not from
            # the physical edge. Undirected edges carry no meaningful direction.
            direction = ("out" if row["source"] == entity_id
                         else "in" if row["target"] == entity_id else "both")
            out.append({"neighbor": row["neighbor"], "direction": direction,
                        "edge": edge})
        return {"workspace": name, "entity_id": entity_id,
                "count": len(out), "truncated": truncated, "neighbors": out}

    def subgraph(self, entity_id: str, *, depth: int = 1, limit: int = 200,
                 database: str | None = None,
                 workspace: str | None = None) -> dict:
        """The node plus everything within `depth` hops.

        Variable-length Cypher (`*1..n`) cannot take a bound, so `depth` is
        validated by the caller and interpolated as an integer literal.
        """
        label = self._label(workspace)
        name = self.label_for(workspace)
        # Like `neighbors`, the far end is labelled so a hop cannot leave the
        # workspace through an edge that happens to point elsewhere.
        query = (f"MATCH path = (n:`{label}` {{entity_id: $entity_id}})"
                 f"-[:DIRECTED*1..{int(depth)}]-(m:`{label}`) "
                 f"WITH n, m, relationships(path) AS rels LIMIT $limit "
                 f"RETURN n, m, rels")
        try:
            with self._session(database) as session:
                rows = list(session.run(query, entity_id=entity_id, limit=limit))
        except Neo4jError as exc:
            raise GraphStoreError(f"Neo4j subgraph failed for {entity_id}: {exc}") from exc
        nodes: dict[str, dict] = {}
        edges: dict[tuple[str, str], dict] = {}
        for row in rows:
            for node in (row["n"], row["m"]):
                payload = self._node_payload(node)
                nodes.setdefault(payload["entity_id"], payload)
            for rel in row["rels"]:
                edge = self._edge_payload(rel)
                edges.setdefault((edge["source"], edge["target"]), edge)
        truncated = len(rows) >= limit
        return {"workspace": name, "entity_id": entity_id,
                "depth": int(depth), "nodes": list(nodes.values()),
                "edges": list(edges.values()), "truncated": truncated}

    def search(self, query: str, *, limit: int = 20,
               database: str | None = None,
               workspace: str | None = None) -> dict:
        """Substring match over `entity_id` and `description`.

        Deliberately not the full-text index: LightRAG owns that index and
        creates it with a CJK analyzer, so reusing it here would make the
        gateway's semantics depend on an index it did not create. A scoring
        full-text search is a separate feature.

        `score` is a match rank, not a similarity: 1.0 when the query appears in
        `entity_id`, 0.5 when it appears only in `description`. Results are
        ordered by `entity_id` so repeated calls return the same page.
        """
        label = self._label(workspace)
        name = self.label_for(workspace)
        cypher = (f"MATCH (n:`{label}`) "
                  f"WHERE toLower(n.entity_id) CONTAINS toLower($q) "
                  f"OR toLower(coalesce(n.description, '')) CONTAINS toLower($q) "
                  f"RETURN n.entity_id AS entity_id, coalesce(n.entity_type, '') AS entity_type, "
                  f"coalesce(n.description, '') AS description "
                  f"ORDER BY entity_id LIMIT $limit")
        try:
            with self._session(database) as session:
                rows = list(session.run(cypher, q=query, limit=limit + 1))
        except Neo4jError as exc:
            raise GraphStoreError(f"Neo4j search failed: {exc}") from exc
        # One extra row is requested only to tell "there are more matches" from
        # "that is all". Reporting it as `total` made `total` say limit+1 for
        # any truncated result, which read as "limit+1 matches" and never
        # matched the length of `hits`.
        truncated = len(rows) > limit
        rows = rows[:limit]
        hits = [{"entity_id": r["entity_id"],
                 "score": 1.0 if query.lower() in r["entity_id"].lower() else 0.5,
                 "entity_type": r["entity_type"],
                 "description": r["description"]} for r in rows]
        return {"workspace": name, "query": query,
                "total": len(hits), "truncated": truncated, "hits": hits}

    # ------------------------------------------------------------- write
    def upsert_nodes(self, nodes: Iterable[dict], *,
                     database: str | None = None,
                     workspace: str | None = None) -> int:
        label = self._label(workspace)
        rows = []
        for node in nodes:
            entity_id = (node.get("entity_id") or "").strip()
            if not entity_id:
                raise GraphStoreError("every node needs an entity_id")
            props = {"entity_id": entity_id}
            for key in NODE_KNOWN:
                value = node.get(key)
                if value not in (None, ""):
                    props[key] = value
            props.update(node.get("extra") or {})
            rows.append({"entity_id": entity_id, "props": props})
        if not rows:
            return 0
        # One transaction per batch: a large import is not thousands of
        # round trips, and a failure leaves a whole batch intact.
        batch = max(1, int(self.settings.neo4j_batch_size))
        written = 0
        try:
            with self._session(database) as session:
                for start in range(0, len(rows), batch):
                    chunk = rows[start:start + batch]
                    session.run(
                        f"UNWIND $rows AS row "
                        f"MERGE (n:`{label}` {{entity_id: row.entity_id}}) "
                        f"SET n += row.props",
                        rows=chunk).consume()
                    written += len(chunk)
        except Neo4jError as exc:
            raise GraphStoreError(f"Neo4j upsert_nodes failed: {exc}") from exc
        logger.info("Neo4j nodes upserted count=%d label=%s", written,
                    self.label_for(workspace))
        return written

    def upsert_edges(self, edges: Iterable[dict], *,
                     database: str | None = None,
                     workspace: str | None = None) -> int:
        label = self._label(workspace)
        rows = []
        for edge in edges:
            source = (edge.get("source") or "").strip()
            target = (edge.get("target") or "").strip()
            if not source or not target:
                raise GraphStoreError("every edge needs a source and a target")
            props = {}
            for key in EDGE_KNOWN:
                value = edge.get(key)
                if value not in (None, ""):
                    props[key] = value
            props.update(edge.get("extra") or {})
            rows.append({"src": source, "tgt": target, "props": props})
        if not rows:
            return 0
        batch = max(1, int(self.settings.neo4j_batch_size))
        written = 0
        try:
            with self._session(database) as session:
                for start in range(0, len(rows), batch):
                    chunk = rows[start:start + batch]
                    # Edges are undirected, matching LightRAG's BaseGraphStorage
                    # ("all operations related to edges in graph should be
                    # undirected"). A directional `MERGE (a)-[r]->(b)` stores
                    # A->B and B->A as two relationships, which doubled every
                    # edge LightRAG wrote through the gateway and made a lookup
                    # from the "wrong" end miss.
                    #
                    # The merge is written canonically: endpoints are sorted, so
                    # `(lo)-[r]-(hi)` always matches the same one relationship no
                    # matter which end the caller named. `MERGE` with an
                    # undirected pattern and both nodes bound is idempotent —
                    # re-writing A->B then B->A leaves a single relationship.
                    # ENDs stay inside the label so a traversal cannot walk
                    # into another workspace.
                    result = session.run(
                        f"UNWIND $rows AS row "
                        f"WITH row, CASE WHEN row.src <= row.tgt "
                        f"          THEN row.src ELSE row.tgt END AS lo, "
                        f"          CASE WHEN row.src <= row.tgt "
                        f"          THEN row.tgt ELSE row.src END AS hi "
                        f"MATCH (a:`{label}` {{entity_id: lo}}) "
                        f"MATCH (b:`{label}` {{entity_id: hi}}) "
                        f"MERGE (a)-[r:DIRECTED]-(b) "
                        f"SET r += row.props, r.source = row.src, r.target = row.tgt "
                        f"RETURN count(r) AS n", rows=chunk).single()
                    written += int(result["n"]) if result else 0
        except Neo4jError as exc:
            raise GraphStoreError(f"Neo4j upsert_edges failed: {exc}") from exc
        logger.info("Neo4j edges upserted count=%d label=%s", written,
                    self.label_for(workspace))
        return written

    def delete_node(self, entity_id: str, *,
                    database: str | None = None,
                    workspace: str | None = None) -> int:
        label = self._label(workspace)
        try:
            with self._session(database) as session:
                # DETACH removes the node's edges with it; leaving dangling
                # rels would corrupt every later traversal.
                record = session.run(
                    f"MATCH (n:`{label}` {{entity_id: $entity_id}}) "
                    f"DETACH DELETE n RETURN count(n) AS removed",
                    entity_id=entity_id).single()
        except Neo4jError as exc:
            raise GraphStoreError(f"Neo4j delete_node failed for {entity_id}: {exc}") from exc
        return int(record["removed"]) if record else 0

    def delete_edge(self, source: str, target: str, *,
                    database: str | None = None,
                    workspace: str | None = None) -> int:
        label = self._label(workspace)
        try:
            with self._session(database) as session:
                # Undirected: the pair is one relationship regardless of which
                # end the caller names, matching how `upsert_edges` stores it.
                record = session.run(
                    f"MATCH (a:`{label}` {{entity_id: $source}})"
                    f"-[r:DIRECTED]-(b:`{label}` {{entity_id: $target}}) "
                    f"DELETE r RETURN count(r) AS removed",
                    source=source, target=target).single()
        except Neo4jError as exc:
            raise GraphStoreError(
                f"Neo4j delete_edge failed for {source}->{target}: {exc}") from exc
        return int(record["removed"]) if record else 0

    def delete_by_source(self, source_id: str, *,
                         database: str | None = None,
                         workspace: str | None = None) -> dict:
        """Delete every node whose `source_id` matches, and every edge they touch.

        This is the inverse of ingestion: one document contributes entities
        (and relations) tagged with its id, and removing the document has to
        remove exactly those. Deleting by id one at a time cannot do it — the
        client does not know which ids belong to the document, and paging the
        whole graph to find out can end early and still report success.

        Both deletes are one statement, so there is no window where the nodes
        are gone and their edges still point at them. Edges are matched
        undirected and only inside the workspace label, so a node in another
        workspace cannot be pulled in through a shared edge.
        """
        label = self._label(workspace)
        name = self.label_for(workspace)
        source_id = (source_id or "").strip()
        if not source_id:
            raise GraphStoreError("source_id must not be empty")
        try:
            with self._session(database) as session:
                record = session.run(
                    f"MATCH (n:`{label}`) WHERE n.source_id = $source_id "
                    # Collect first: `count(r)` after a DELETE would count the
                    # rows that remain, not the ones removed.
                    f"WITH collect(n) AS doomed "
                    f"OPTIONAL MATCH (doomed)-[r:DIRECTED]-(:`{label}`) "
                    f"WITH doomed, collect(DISTINCT r) AS rels "
                    f"FOREACH (r IN rels | DELETE r) "
                    f"FOREACH (n IN doomed | DETACH DELETE n) "
                    f"RETURN size(doomed) AS nodes, size(rels) AS edges",
                    source_id=source_id).single()
        except Neo4jError as exc:
            raise GraphStoreError(
                f"Neo4j delete_by_source failed for {source_id}: {exc}") from exc
        nodes = int(record["nodes"]) if record else 0
        edges = int(record["edges"]) if record else 0
        logger.info("Neo4j source deleted source_id=%s nodes=%d edges=%d label=%s",
                    source_id, nodes, edges, name)
        return {"workspace": name, "source_id": source_id,
                "nodes_deleted": nodes, "edges_deleted": edges}


def _plain(value: Any) -> Any:
    """Neo4j property values as JSON-native types."""
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return str(value)
