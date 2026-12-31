"""Cross-project search: one query spanning a coupled repo pair.

The council verdict behind this: no project_links table, no include_linked flag,
no RRF fusion of a "linked" corpus — just `WHERE project_id IN (...)`. These
tests pin the two things that can silently break: the SQL filter must widen to
the list, and the cache/metric key must not collide with a single-project search
(a `project_id="frontend"` hit must never be served to a [frontend, backend] query).
"""

import os
import struct
import tempfile
from contextlib import asynccontextmanager

import pytest

from app.core.database.base import Database, value_filter_clause
from app.core.services.cache_manager import get_cache_manager


@asynccontextmanager
async def _temp_db():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    db = Database(path, embedding_dim=3)
    await db.connect()
    try:
        yield db
    finally:
        await db.close()
        for ext in ["", "-wal", "-shm"]:
            if os.path.exists(path + ext):
                os.unlink(path + ext)


async def _add_memory(db, mid, project_id, content):
    await db.execute(
        """
        INSERT INTO memories (
            id, content, content_hash, project_id, category, source,
            embedding, tags, status, created_at, updated_at, content_bytes
        )
        VALUES (?, ?, ?, ?, 'decision', 'test', ?, '[]', 'canonical',
                '2026-01-01', '2026-01-01', 0)
        """,
        (mid, content, f"hash-{mid}", project_id, b"1"),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["frontend", ["frontend", "backend"]])
async def test_vector_candidates_scoped_before_limit(scope):
    async with _temp_db() as db:
        for i in range(12):
            mid = str(i)
            await _add_memory(db, mid, "frontend" if i >= 10 else "other", mid)
            await db.execute(
                "INSERT INTO memory_embeddings(memory_id,embedding) VALUES (?,?)",
                (mid, struct.pack("3f", i, 0, 0)),
            )
        rows = await db.vector_search(
            struct.pack("3f", 0, 0, 0),
            2,
            {"project_id": scope, "recent_fallback": False},
        )
        assert [row["id"] for row in rows] == ["10", "11"]


@pytest.mark.asyncio
async def test_hybrid_phrase_candidates_preserve_scope_and_exact_mode():
    from app.core.embeddings.service import EmbeddingService
    from app.core.services.unified_search import UnifiedSearchService

    async with _temp_db() as db:
        for mid, project in [("inside", "alpha"), ("outside", "beta")]:
            await _add_memory(
                db, mid, project, "중단된 요청은 재시도 대상에서 제외한다"
            )
        svc = UnifiedSearchService(db, EmbeddingService(preload=False))
        query = "중단된 요청은 재시도 횟수에 넣지 않기로 한 이유"
        filters = {"project_id": "alpha"}
        assert not (await svc._exact_search(query, filters, 5)).results
        relaxed = await svc._exact_search(query, filters, 5, phrase_query=query)
        assert [row.id for row in relaxed.results] == ["inside"]


def test_expansion_keeps_original_first_and_translation_order():
    from types import SimpleNamespace

    from app.core.services.unified_search import UnifiedSearchService

    service = SimpleNamespace(
        query_expander=None,
        enable_korean_optimization=True,
        _is_korean=lambda query: True,
        korean_translations={"비용": ["cost", "expense", "cost"]},
    )
    assert (
        UnifiedSearchService._expand_query(service, "비용 확인")
        == "비용 확인 cost expense"
    )


@pytest.mark.asyncio
async def test_legacy_fts_trigger_migration_skips_recall_and_tracks_edits():
    async with _temp_db() as db:
        await db.execute("DROP TRIGGER memories_au")
        await db.execute(
            "CREATE TRIGGER memories_au AFTER UPDATE ON memories BEGIN SELECT 1; END"
        )
        await db._initializer._create_fts_tables()
        await db._initializer._create_fts_tables()
        await _add_memory(db, "before", "alpha", "oldword")
        async with db.transaction():
            start = (await db.fetchone("SELECT total_changes()"))[0]
            await db.execute("UPDATE memories SET access_count=1 WHERE id='before'")
            assert (await db.fetchone("SELECT total_changes()"))[0] == start + 1
            await db.execute(
                "UPDATE memories SET id='after', content='newword', project_id='beta' WHERE id='before'"
            )
            row = await db.fetchone(
                "SELECT id,project_id FROM memories_fts WHERE memories_fts MATCH 'newword'"
            )
            assert tuple(row) == ("after", "beta")
            assert not await db.fetchall(
                "SELECT id FROM memories_fts WHERE memories_fts MATCH 'oldword'"
            )
            await db.execute("DELETE FROM memories WHERE id='after'")
            assert not await db.fetchall(
                "SELECT id FROM memories_fts WHERE memories_fts MATCH 'newword'"
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changed", [{"search_mode": "exact"}, {"source": "manual"}, {"tag": "release"}]
)
async def test_search_cache_isolated_by_request(changed):
    from unittest.mock import AsyncMock

    from app.core.embeddings.service import EmbeddingService
    from app.core.schemas.responses import SearchResponse, SearchResult
    from app.core.services.unified_search import UnifiedSearchService

    async with _temp_db() as db:
        svc = UnifiedSearchService(
            db,
            EmbeddingService(preload=False),
            enable_quality_features=False,
            enable_noise_filter=False,
        )
        svc.cache_manager.clear_all_caches()

        def response(mid):
            return SearchResponse(
                results=[
                    SearchResult(
                        id=mid,
                        project_id="alpha",
                        content="example.ts",
                        similarity_score=0.9,
                        created_at="2026-01-01",
                        category="task",
                        source="manual",
                    )
                ],
                total=1,
            )

        svc._hybrid_search = AsyncMock(
            side_effect=[response("first"), response("second")]
        )
        svc._exact_search = AsyncMock(return_value=response("second"))
        params = dict(search_mode="hybrid", read_view="raw", record_access=False)
        try:
            for args, expected in [
                (params, "first"),
                ({**params, **changed}, "second"),
                ({**params, **changed}, "second"),
            ]:
                found = await svc.search("example.ts", **args)
                assert found.results[0].id == expected
            assert svc._hybrid_search.await_count + svc._exact_search.await_count == 2
        finally:
            svc.cache_manager.clear_all_caches()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path", ["exact", "fuzzy", "text", "vector", "recent", "fallback", "prefix"]
)
async def test_source_and_literal_tag_before_limit(path):
    from app.core.embeddings.service import EmbeddingService
    from app.core.services.unified_search import UnifiedSearchService

    async with _temp_db() as db:
        for i, (source, tags) in enumerate(
            [("other", '["r_1"]'), ("manual", '["rx1"]'), ("manual", '["r_1"]')]
        ):
            mid = f"aaaaaaaa-{i}"
            await _add_memory(db, mid, "alpha", "sharedword")
            await db.execute(
                "UPDATE memories SET source=?, tags=? WHERE id=?", (source, tags, mid)
            )
            await db.execute(
                "INSERT INTO memory_embeddings(memory_id, embedding) VALUES (?,?)",
                (mid, struct.pack("3f", i, 0, 0)),
            )
        svc = UnifiedSearchService(db, EmbeddingService(preload=False))
        filters = {"source": "manual", "tag": "r_1"}
        if path in {"recent", "fallback", "vector"}:
            if path == "vector":
                rows = await db.vector_search(
                    struct.pack("3f", 0, 0, 0), 1, {**filters, "recent_fallback": False}
                )
            elif path == "recent":
                rows = await db.get_recent_memories(5, filters=filters)
            else:
                rows = await db._fallback_search(5, filters)
            ids = [row["id"] for row in rows]
        elif path == "prefix":
            found = await svc.search("aaaaaaaa", **filters, record_access=False)
            ids = [row.id for row in found.results]
        else:
            found = await getattr(svc, f"_{path}_search")("sharedword", filters, 5)
            ids = [row.id for row in found.results]
        assert ids == ["aaaaaaaa-2"]


def test_value_filter_clause_scalar_and_list():
    assert value_filter_clause("frontend", "project_id") == (
        "project_id = ?",
        ["frontend"],
    )
    cond, params = value_filter_clause(["frontend", "backend"], "project_id")
    assert cond == "project_id IN (?,?)"
    assert params == ["frontend", "backend"]
    # Empty / all-empty filters must not emit a clause (that would match nothing).
    assert value_filter_clause(None, "project_id") == ("", [])
    assert value_filter_clause([], "project_id") == ("", [])
    assert value_filter_clause(["", None], "project_id") == ("", [])


@pytest.mark.asyncio
async def test_recent_memories_filter_spans_both_projects():
    async with _temp_db() as db:
        await _add_memory(db, "f1", "frontend", "frontend auth token handling")
        await _add_memory(db, "b1", "backend", "backend auth token expiry")
        await _add_memory(db, "o1", "other", "unrelated project memory")

        both = await db.get_recent_memories(
            limit=10, filters={"project_id": ["frontend", "backend"]}
        )
        ids = {row["id"] for row in both}
        assert ids == {"f1", "b1"}  # 'other' must stay out

        single = await db.get_recent_memories(
            limit=10, filters={"project_id": "frontend"}
        )
        assert {row["id"] for row in single} == {"f1"}

        count = await db.count_memories(filters={"project_id": ["frontend", "backend"]})
        assert count == 2


@pytest.mark.asyncio
async def test_cross_project_cache_key_does_not_collide_with_single_project():
    """A [frontend, backend] search must not be served the cached result of a
    frontend-only search — the scope is part of the key."""

    from app.core.schemas.responses import SearchResponse, SearchResult

    cache = get_cache_manager()
    cache.clear_all_caches()

    single = SearchResponse(
        results=[
            SearchResult(
                id="f1",
                content="frontend only",
                similarity_score=1.0,
                created_at="2026-01-01",
                project_id="frontend",
                category="decision",
                source="test",
            )
        ],
        total=1,
    )
    await cache.cache_search_results(
        query="auth", results=single, project_id="frontend", category=None, limit=5
    )

    # Same query, cross-project scope → must be a MISS, not the frontend entry.
    hit = await cache.get_cached_search(
        query="auth", project_id="backend,frontend", category=None, limit=5
    )
    assert hit is None

    # The single-project key still resolves.
    same = await cache.get_cached_search(
        query="auth", project_id="frontend", category=None, limit=5
    )
    assert same is not None
    cache.clear_all_caches()


@pytest.mark.asyncio
async def test_unified_search_text_paths_bind_a_project_list():
    """Regression (review F1): UnifiedSearch's own inline SQL bound project_id as
    a scalar, so a list raised `type 'list' is not supported` — the FTS/exact/
    fuzzy contribution of a cross-project search died silently behind hybrid's
    vector half. use_unified_search=True is the default, so this IS the path."""

    from app.core.embeddings.service import EmbeddingService
    from app.core.services.unified_search import UnifiedSearchService

    async with _temp_db() as db:
        await _add_memory(db, "f1", "frontend", "auth token ttl on the client")
        await _add_memory(db, "b1", "backend", "auth token ttl on the server")
        await _add_memory(
            db, "o1", "billing", "refund policy has nothing to do with auth"
        )

        svc = UnifiedSearchService(db, EmbeddingService(preload=False))

        # Text-only modes exercise the inline SQL that used to break.
        for mode in ("exact", "fuzzy"):
            result = await svc.search(
                query="auth token",
                project_ids=["frontend", "backend"],
                search_mode=mode,
                limit=10,
            )
            projects = {r.project_id for r in result.results}
            assert projects <= {"frontend", "backend"}, f"{mode} leaked {projects}"


@pytest.mark.asyncio
async def test_id_prefix_shortcut_honours_the_cross_project_scope():
    """Regression (review F2): the memory-id fast path passed only project_id, so
    a query carrying an id token returned memories from outside the requested
    scope."""

    from app.core.embeddings.service import EmbeddingService
    from app.core.services.unified_search import UnifiedSearchService

    async with _temp_db() as db:
        await _add_memory(
            db, "aaaaaaaa-1111-4111-8111-111111111111", "billing", "out of scope memory"
        )
        svc = UnifiedSearchService(db, EmbeddingService(preload=False))

        result = await svc.search(
            query="see memory aaaaaaaa for details",
            project_ids=["frontend", "backend"],
            limit=5,
        )
        assert all(r.project_id != "billing" for r in result.results)
