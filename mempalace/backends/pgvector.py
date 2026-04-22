"""PostgreSQL + pgvector backend for MemPalace."""

from __future__ import annotations

import json
import os
from typing import Any, Optional

from chromadb.utils.embedding_functions import DefaultEmbeddingFunction
from pgvector.psycopg import register_vector
from psycopg import connect
from psycopg.rows import dict_row

from .base import (
    BaseBackend,
    BaseCollection,
    GetResult,
    PalaceNotFoundError,
    PalaceRef,
    QueryResult,
    UnsupportedFilterError,
    _IncludeSpec,
)
from .chroma import _normalize_get_collection_args


def _json_dump(value: Optional[dict]) -> str:
    return json.dumps(value or {}, ensure_ascii=False)


def _coerce_metadata(v: Any) -> dict:
    if isinstance(v, dict):
        return v
    if isinstance(v, str):
        try:
            parsed = json.loads(v)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def _compile_where(where: Optional[dict]) -> tuple[str, list[Any]]:
    """Compile a minimal Chroma-like where filter into SQL over metadata JSONB."""
    if not where:
        return "", []
    if not isinstance(where, dict):
        raise UnsupportedFilterError("where must be a dict")

    if "$and" in where:
        clauses: list[str] = []
        params: list[Any] = []
        children = where.get("$and")
        if not isinstance(children, list):
            raise UnsupportedFilterError("$and must be a list")
        for child in children:
            child_sql, child_params = _compile_where(child)
            if child_sql:
                clauses.append(f"({child_sql})")
                params.extend(child_params)
        return (" AND ".join(clauses), params) if clauses else ("", [])

    if "$or" in where:
        clauses = []
        params = []
        children = where.get("$or")
        if not isinstance(children, list):
            raise UnsupportedFilterError("$or must be a list")
        for child in children:
            child_sql, child_params = _compile_where(child)
            if child_sql:
                clauses.append(f"({child_sql})")
                params.extend(child_params)
        return (" OR ".join(clauses), params) if clauses else ("", [])

    clauses = []
    params = []
    for key, value in where.items():
        if key.startswith("$"):
            raise UnsupportedFilterError(f"operator {key!r} not supported by pgvector backend")
        clauses.append("metadata ->> %s = %s")
        params.extend([str(key), str(value)])
    return " AND ".join(clauses), params


class PgvectorCollection(BaseCollection):
    """Collection adapter backed by PostgreSQL + pgvector."""

    def __init__(self, dsn: str, schema: str, palace_id: str, collection_name: str):
        self._dsn = dsn
        self._schema = schema
        self._palace_id = palace_id
        self._collection_name = collection_name
        self._embed = DefaultEmbeddingFunction()
        self._table = f"{schema}.mempalace_embeddings"
        self._ensure_schema()

    def _conn(self):
        conn = connect(self._dsn, row_factory=dict_row)
        register_vector(conn)
        return conn

    def _ensure_schema(self) -> None:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute("CREATE SCHEMA IF NOT EXISTS " + self._schema)
            cur.execute("CREATE EXTENSION IF NOT EXISTS vector")
            cur.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {self._table} (
                    palace_id TEXT NOT NULL,
                    collection_name TEXT NOT NULL,
                    id TEXT NOT NULL,
                    document TEXT NOT NULL,
                    metadata JSONB NOT NULL DEFAULT '{{}}'::jsonb,
                    embedding VECTOR(384) NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (palace_id, collection_name, id)
                )
                """
            )
            cur.execute(
                f"""
                CREATE INDEX IF NOT EXISTS idx_mempalace_scope
                ON {self._table} (palace_id, collection_name)
                """
            )
            cur.execute(
                f"""
                CREATE INDEX IF NOT EXISTS idx_mempalace_wing
                ON {self._table} ((metadata->>'wing'))
                """
            )
            cur.execute(
                f"""
                CREATE INDEX IF NOT EXISTS idx_mempalace_room
                ON {self._table} ((metadata->>'room'))
                """
            )
            conn.commit()

    def _prepare_embeddings(
        self, documents: list[str], embeddings: Optional[list[list[float]]]
    ) -> list[list[float]]:
        if embeddings is not None:
            return embeddings
        return self._embed(documents)

    def add(self, *, documents, ids, metadatas=None, embeddings=None) -> None:
        vectors = self._prepare_embeddings(documents, embeddings)
        metas = metadatas or [{} for _ in ids]
        with self._conn() as conn, conn.cursor() as cur:
            for did, doc, meta, vector in zip(ids, documents, metas, vectors):
                cur.execute(
                    f"""
                    INSERT INTO {self._table}
                    (palace_id, collection_name, id, document, metadata, embedding)
                    VALUES (%s, %s, %s, %s, %s::jsonb, %s)
                    """,
                    (self._palace_id, self._collection_name, did, doc, _json_dump(meta), vector),
                )
            conn.commit()

    def upsert(self, *, documents, ids, metadatas=None, embeddings=None) -> None:
        vectors = self._prepare_embeddings(documents, embeddings)
        metas = metadatas or [{} for _ in ids]
        with self._conn() as conn, conn.cursor() as cur:
            for did, doc, meta, vector in zip(ids, documents, metas, vectors):
                cur.execute(
                    f"""
                    INSERT INTO {self._table}
                    (palace_id, collection_name, id, document, metadata, embedding)
                    VALUES (%s, %s, %s, %s, %s::jsonb, %s)
                    ON CONFLICT (palace_id, collection_name, id)
                    DO UPDATE SET
                      document = EXCLUDED.document,
                      metadata = EXCLUDED.metadata,
                      embedding = EXCLUDED.embedding,
                      updated_at = NOW()
                    """,
                    (self._palace_id, self._collection_name, did, doc, _json_dump(meta), vector),
                )
            conn.commit()

    def query(
        self,
        *,
        query_texts=None,
        query_embeddings=None,
        n_results=10,
        where=None,
        where_document=None,
        include=None,
    ) -> QueryResult:
        if where_document is not None:
            raise UnsupportedFilterError("where_document is not supported by pgvector backend")
        if (query_texts is None) == (query_embeddings is None):
            raise ValueError("query requires exactly one of query_texts or query_embeddings")

        vectors = query_embeddings if query_embeddings is not None else self._embed(query_texts or [])
        spec = _IncludeSpec.resolve(include, default_distances=True)
        if not vectors:
            return QueryResult.empty(num_queries=1, embeddings_requested=spec.embeddings)

        where_sql, where_params = _compile_where(where)
        ids_out: list[list[str]] = []
        docs_out: list[list[str]] = []
        metas_out: list[list[dict]] = []
        dists_out: list[list[float]] = []
        embs_out: list[list[list[float]]] = []

        with self._conn() as conn, conn.cursor() as cur:
            for vec in vectors:
                sql = (
                    f"""
                    SELECT id, document, metadata, embedding::text AS embedding_txt,
                           (embedding <=> %s::vector) AS distance
                    FROM {self._table}
                    WHERE palace_id = %s AND collection_name = %s
                    """
                )
                params: list[Any] = [vec, self._palace_id, self._collection_name]
                if where_sql:
                    sql += " AND " + where_sql
                    params.extend(where_params)
                sql += " ORDER BY distance ASC LIMIT %s"
                params.append(n_results)
                cur.execute(sql, params)
                rows = cur.fetchall()

                ids_out.append([r["id"] for r in rows])
                docs_out.append([r["document"] for r in rows] if spec.documents else [])
                metas_out.append([_coerce_metadata(r["metadata"]) for r in rows] if spec.metadatas else [])
                dists_out.append([float(r["distance"]) for r in rows] if spec.distances else [])
                if spec.embeddings:
                    parsed_embeddings = []
                    for row in rows:
                        raw = row["embedding_txt"] or "[]"
                        parsed_embeddings.append(
                            [float(x) for x in raw.strip("[]").split(",") if x.strip()]
                        )
                    embs_out.append(parsed_embeddings)

        return QueryResult(
            ids=ids_out,
            documents=docs_out,
            metadatas=metas_out,
            distances=dists_out,
            embeddings=embs_out if spec.embeddings else None,
        )

    def get(
        self,
        *,
        ids=None,
        where=None,
        where_document=None,
        limit=None,
        offset=None,
        include=None,
    ) -> GetResult:
        if where_document is not None:
            raise UnsupportedFilterError("where_document is not supported by pgvector backend")
        spec = _IncludeSpec.resolve(include, default_distances=False)

        sql = (
            f"""
            SELECT id, document, metadata, embedding::text AS embedding_txt
            FROM {self._table}
            WHERE palace_id = %s AND collection_name = %s
            """
        )
        params: list[Any] = [self._palace_id, self._collection_name]

        if ids:
            sql += " AND id = ANY(%s)"
            params.append(ids)

        where_sql, where_params = _compile_where(where)
        if where_sql:
            sql += " AND " + where_sql
            params.extend(where_params)

        sql += " ORDER BY id"
        if limit is not None:
            sql += " LIMIT %s"
            params.append(limit)
        if offset is not None:
            sql += " OFFSET %s"
            params.append(offset)

        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()

        out_ids = [r["id"] for r in rows]
        out_docs = [r["document"] for r in rows] if spec.documents else []
        out_meta = [_coerce_metadata(r["metadata"]) for r in rows] if spec.metadatas else []
        out_embeddings = None
        if spec.embeddings:
            out_embeddings = []
            for row in rows:
                raw = row["embedding_txt"] or "[]"
                out_embeddings.append([float(x) for x in raw.strip("[]").split(",") if x.strip()])

        return GetResult(ids=out_ids, documents=out_docs, metadatas=out_meta, embeddings=out_embeddings)

    def delete(self, *, ids=None, where=None) -> None:
        sql = f"DELETE FROM {self._table} WHERE palace_id = %s AND collection_name = %s"
        params: list[Any] = [self._palace_id, self._collection_name]

        if ids:
            sql += " AND id = ANY(%s)"
            params.append(ids)
        where_sql, where_params = _compile_where(where)
        if where_sql:
            sql += " AND " + where_sql
            params.extend(where_params)

        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(sql, params)
            conn.commit()

    def count(self) -> int:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT COUNT(*) AS c FROM {self._table} WHERE palace_id = %s AND collection_name = %s",
                (self._palace_id, self._collection_name),
            )
            row = cur.fetchone()
            return int(row["c"]) if row else 0


class PgvectorBackend(BaseBackend):
    """PostgreSQL + pgvector backend."""

    name = "pgvector"
    capabilities = frozenset(
        {
            "supports_embeddings_in",
            "supports_embeddings_passthrough",
            "supports_embeddings_out",
            "supports_metadata_filters",
            "server_mode",
        }
    )

    def __init__(self):
        from ..config import MempalaceConfig

        cfg = MempalaceConfig()
        self._dsn = cfg.pg_dsn
        self._schema = cfg.pg_schema

    def get_collection(self, *args, **kwargs) -> PgvectorCollection:
        palace_ref, collection_name, create, _options = _normalize_get_collection_args(args, kwargs)

        if not self._dsn:
            raise ValueError("pgvector backend selected but no pg DSN configured")
        if not create:
            # In pgvector mode we allow logical palaces that do not exist yet.
            # Query/get on empty collection will naturally return empty results.
            pass

        palace_id = palace_ref.id or palace_ref.local_path
        if not palace_id:
            raise PalaceNotFoundError("pgvector backend requires a palace id")

        return PgvectorCollection(
            dsn=self._dsn,
            schema=self._schema,
            palace_id=palace_id,
            collection_name=collection_name,
        )

    @classmethod
    def detect(cls, path: str) -> bool:
        # pgvector is not auto-detectable from local files.
        _ = path
        return False

