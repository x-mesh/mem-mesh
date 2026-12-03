"""Enrichment kind in session-start surfacing and in the injected label.

The keyword category decides what may surface; the enrichment kind can only
remove a progress report ("task"/"note") from it. The injected line shows the
enrichment kind when it is a known kind.
"""

import os
import tempfile
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.database.base import Database
from app.core.services.enrich_store import EnrichmentStore
from app.core.services.recall import (
    display_category,
    render_memory_lines,
    surface_relevant_memories,
)


@asynccontextmanager
async def _temp_db():
    fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    db = Database(db_path)
    await db.connect()
    try:
        yield db
    finally:
        await db.close()
        for ext in ["", "-wal", "-shm"]:
            path = db_path + ext
            if os.path.exists(path):
                os.unlink(path)


def _hit(mid, category):
    return SimpleNamespace(
        id=mid,
        category=category,
        content=f"{mid} content",
        created_at="2026-11-01",
        similarity_score=0.9,
    )


async def _surface(db, hits):
    search = SimpleNamespace(
        db=db, search=AsyncMock(return_value=SimpleNamespace(results=hits))
    )
    out = await surface_relevant_memories(search, "p", query="q", limit=10)
    return [m["id"] for m in out]


@pytest.mark.asyncio
async def test_enrich_kind_only_demotes_progress_reports():
    async with _temp_db() as db:
        store = EnrichmentStore(db)
        await store.upsert(memory_id="report", title="t", display_kind="task")
        await store.upsert(memory_id="status", title="t", display_kind="note")
        await store.upsert(memory_id="real-bug", title="t", display_kind="bug")
        await store.upsert(memory_id="legacy", title="t", display_kind="task_done")
        # Stored bug relabelled decision: the label never admits a memory.
        await store.upsert(memory_id="promoted", title="t", display_kind="decision")

        ids = await _surface(
            db,
            [
                _hit("report", "decision"),
                _hit("status", "code_snippet"),
                _hit("real-bug", "decision"),
                _hit("legacy", "decision"),
                _hit("promoted", "bug"),
                _hit("plain", "incident"),
            ],
        )

        assert ids == ["real-bug", "legacy", "plain"]


@pytest.mark.parametrize(
    "category, kind, expected",
    [
        ("decision", "bug", "bug"),
        ("bug", "reference", "reference"),
        ("code_snippet", "task_completion", "code_snippet"),
        ("decision", None, "decision"),
        ("decision", " Note ", "note"),
    ],
)
def test_display_category(category, kind, expected):
    assert display_category(category, kind) == expected


@pytest.mark.asyncio
async def test_injected_line_shows_enrich_kind():
    async with _temp_db() as db:
        await EnrichmentStore(db).upsert(
            memory_id="m1", title="Root cause", display_kind="bug"
        )
        lines = await render_memory_lines(
            db,
            [
                {"id": "m1", "category": "decision", "content": "x"},
                {"id": "m2", "category": "decision", "content": "plain text."},
            ],
        )

        assert lines[0].startswith("- [bug] ")
        assert lines[1].startswith("- [decision] ")
