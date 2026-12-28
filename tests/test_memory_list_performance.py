"""List totals and tag/project aggregates must not read whole memory rows, and
the list must always leave its loading state."""

import asyncio
import json
import os
import subprocess
from pathlib import Path

import pytest
import pytest_asyncio

from app.core.database.base import Database
from app.core.services import recall
from app.core.services.stats import StatsService

ROOT = Path(__file__).resolve().parents[1]


@pytest_asyncio.fixture
async def db(tmp_path):
    database = Database(os.fspath(tmp_path / "list.db"), embedding_dim=3)
    await database.connect()
    yield database
    await database.close()


async def _add(db, mid, *, project_id="p", category="bug", status="canonical", tags=()):
    await db.execute(
        """
        INSERT INTO memories (
            id, content, content_hash, project_id, category, source,
            embedding, tags, status, created_at, updated_at, content_bytes
        )
        VALUES (?, 'c', ?, ?, ?, 'test', ?, ?, ?, '2026-01-01', '2026-01-01', 1)
        """,
        (mid, mid, project_id, category, b"1", json.dumps(list(tags)), status),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "filters",
    [
        None,
        {"project_id": "p"},
        {"project_id": ["p", "q"]},
        {"category": "bug"},
        {"category": ["bug", "idea"]},
        {"source": "test"},
        {"project_id": "p", "category": "bug", "source": "test"},
        {"created_range": ("2026-01-01", "2026-02-01")},
        {"project_id": "p", "created_range": ("2026-01-01", None)},
    ],
)
async def test_count_uses_covering_index(db, monkeypatch, filters):
    seen = []
    original = db.fetchone

    async def spy(query, params=()):
        seen.append((query, params))
        return await original(query, params)

    monkeypatch.setattr(db, "fetchone", spy)
    await db.count_memories(filters=filters)
    query, params = seen[-1]
    plan = await db.fetchall(f"EXPLAIN QUERY PLAN {query}", params)
    details = [row["detail"] for row in plan]
    assert all("COVERING INDEX" in detail for detail in details), details


@pytest.mark.asyncio
async def test_count_filters_and_status(db):
    await _add(db, "a")
    await _add(db, "b", category="idea", status=None)
    await _add(db, "c", project_id="q")
    await _add(db, "d", status="archived")

    assert await db.count_memories() == 3
    assert await db.count_memories({"category": "bug"}) == 2
    assert await db.count_memories({"category": ["bug", "idea"]}) == 3
    assert await db.count_memories({"project_id": "p", "source": "test"}) == 2


@pytest.mark.asyncio
async def test_project_list_keeps_created_at_order_without_sorting(db):
    plan = await db.fetchall(
        "EXPLAIN QUERY PLAN SELECT * FROM memories WHERE "
        "COALESCE(status, 'canonical') = 'canonical' AND project_id = ? "
        "ORDER BY created_at DESC LIMIT 50",
        ("p",),
    )
    assert not any("TEMP B-TREE" in row["detail"] for row in plan)


@pytest.mark.asyncio
async def test_project_names_match_project_detail(db):
    await _add(db, "a", tags=["x"])
    await _add(db, "b")
    await _add(db, "c", project_id=None)
    service = StatsService(db)

    names = await service.get_project_names()
    detail = await service.get_projects_detail()
    assert names == [{k: p[k] for k in ("id", "name", "memory_count")} for p in detail]


@pytest.mark.asyncio
async def test_stale_facets_are_served_then_refreshed(db, monkeypatch):
    await _add(db, "a", tags=["x"])
    assert await recall.fetch_tag_facets_cached(db) == [{"tag": "x", "count": 1}]

    await _add(db, "b", tags=["x"])
    assert (await recall.fetch_tag_facets_cached(db))[0]["count"] == 1

    monkeypatch.setattr(recall, "_FACET_FRESH_SECONDS", 0.0)
    assert (await recall.fetch_tag_facets_cached(db))[0]["count"] == 1
    await asyncio.gather(*recall._facet_refreshes.values())
    monkeypatch.setattr(recall, "_FACET_FRESH_SECONDS", 60.0)
    assert (await recall.fetch_tag_facets_cached(db))[0]["count"] == 2


@pytest.mark.asyncio
async def test_empty_facets_are_not_cached_and_scopes_are_separate(db):
    assert await recall.fetch_tag_facets_cached(db) == []
    await _add(db, "a", tags=["x"])
    assert await recall.fetch_tag_facets_cached(db) == [{"tag": "x", "count": 1}]
    assert await recall.fetch_tag_facets_cached(db, project_id="other") == []


@pytest.mark.asyncio
async def test_concurrent_facet_calls_share_one_query(db, monkeypatch):
    calls = 0

    async def slow(*args, **kwargs):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        return [{"tag": "x", "count": 1}]

    monkeypatch.setattr(recall, "fetch_tag_facets", slow)
    await asyncio.gather(*(recall.fetch_tag_facets_cached(db) for _ in range(5)))
    assert calls == 1


def test_list_shows_spinner_and_leaves_loading_state_on_failure():
    script = """
import assert from 'node:assert/strict';
globalThis.HTMLElement = class {};
globalThis.customElements = { define() {}, get() {} };
globalThis.WebSocket = class {};
const node = () => ({ style: {}, appendChild() {}, setAttribute() {} });
globalThis.document = {
  addEventListener() {}, removeEventListener() {},
  createElement: node, head: node(), body: node(),
};
globalThis.window = { location: { protocol: 'http:', host: 'x' }, addEventListener() {} };
const { MemoriesPage } = await import('./app/web/static/js/pages/memories.js');
const page = new MemoriesPage();
const list = { innerHTML: '' };
const footer = { innerHTML: '' };
page.querySelector = key => ({ '.mem-list': list, '.mem-footer': footer })[key] || null;
page.viewParams = { category: [] };
page.showToast = () => {};
console.error = () => {};
let fail;
const search = () => new Promise((_, reject) => { fail = reject; });
window.app = { apiClient: { searchMemories: search } };

let pending = page.loadMemories();
assert.match(list.innerHTML, /class="spinner"/);
fail(new Error('down'));
await pending;
assert.doesNotMatch(list.innerHTML, /spinner/);
assert.match(list.innerHTML, /mem-retry-btn/);

page.memories = [{ id: 'a' }];
page.hasMore = true;
page.page = 1;
pending = page.loadMemories();
assert.match(footer.innerHTML, /disabled>.*spinner/);
fail(new Error('down'));
await pending;
assert.equal(page.page, 0);
assert.match(footer.innerHTML, />Load more</);
process.exit(0);
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


async def _page_through(service, *, page_size, **params):
    seen = []
    while True:
        page = await service.search(
            "",
            limit=page_size,
            offset=len(seen),
            sort_by="created_at",
            temporal_mode="filter",
            **params,
        )
        seen.extend(page.results)
        # Same rule as the /memories page: Load more shows while this holds.
        if not page.results or len(seen) >= page.total:
            return [item.id for item in seen], page.total


@pytest.mark.asyncio
@pytest.mark.parametrize("direction", ["desc", "asc"])
async def test_date_range_pages_to_the_end(db, direction):
    from app.core.services.unified_search import UnifiedSearchService

    for day in range(1, 31):
        await _add(db, f"d{day:02d}")
        await db.execute(
            "UPDATE memories SET created_at = ? WHERE id = ?",
            (f"2026-03-{day:02d}T23:59:59.500000Z", f"d{day:02d}"),
        )
    ids, total = await _page_through(
        UnifiedSearchService(db, None),
        page_size=4,
        date_from="2026-03-05",
        date_to="2026-03-20",
        sort_direction=direction,
    )
    expected = [f"d{day:02d}" for day in range(5, 21)]
    assert ids == (expected if direction == "asc" else expected[::-1])
    assert total == 16


@pytest.mark.asyncio
async def test_time_range_pages_to_the_end_in_any_sort(db):
    from datetime import datetime, timedelta, timezone

    from app.core.services.unified_search import UnifiedSearchService

    now = datetime.now(timezone.utc)
    for i in range(12):
        await _add(db, f"n{i:02d}", category="task")
        await _add(db, f"o{i:02d}", category="bug")
        for prefix, age in (("n", timedelta(minutes=i)), ("o", timedelta(days=5))):
            stamp = (now - age).isoformat().replace("+00:00", "Z")
            await db.execute(
                "UPDATE memories SET created_at = ? WHERE id = ?",
                (stamp, f"{prefix}{i:02d}"),
            )
    service = UnifiedSearchService(db, None)
    ids, total = await _page_through(service, page_size=5, time_range="today")
    assert ids == [f"n{i:02d}" for i in range(12)]
    assert total == 12

    page = await service.search(
        "",
        limit=5,
        sort_by="category",
        sort_direction="asc",
        time_range="today",
        temporal_mode="filter",
    )
    assert len(page.results) == 5


@pytest.mark.asyncio
async def test_far_future_end_date_means_no_upper_bound(db):
    from app.core.services.unified_search import UnifiedSearchService

    await _add(db, "a")
    page = await UnifiedSearchService(db, None).search(
        "", date_to="9999-12-31", temporal_mode="filter"
    )
    assert [item.id for item in page.results] == ["a"]
