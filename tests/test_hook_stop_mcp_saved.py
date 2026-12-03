"""Stop skips the auto-save when the answer reports this turn's MCP save.

An MCP tool call never appears in the assistant's text, so the text marker check
alone let the turn's report ("saved 02f2a10b and completed the pin") be saved a
second time. The server now skips when the answer quotes the id of a non-hook
memory written in the same project since the turn's prompt.
"""

import os
import tempfile
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

import app.web.dashboard.route_modules.hooks as hooks_mod
from app.core.database.base import Database
from app.core.services.hook import HookService
from app.web.dashboard.route_modules.hooks import router as hooks_router

_ANSWER = (
    "버그 원인을 확인했고 다음과 같이 해결했다. 메모리 저장과 pin 완료까지 "
    "마쳤으며 회귀 테스트도 수정해 통과를 확인했다."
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


def _app(hook_service):
    from app.web.common.dependencies import get_hook_service
    from app.web.oauth.middleware import verify_hook_token

    app = FastAPI()
    app.include_router(hooks_router, prefix="/api")
    app.dependency_overrides[verify_hook_token] = lambda: None
    app.dependency_overrides[get_hook_service] = lambda: hook_service
    return app


async def _memory(db, *, offset_s, tags=None, project="mem-mesh", zulu=False):
    when = datetime.now(timezone.utc) + timedelta(seconds=offset_s)
    stamp = when.isoformat().replace("+00:00", "Z") if zulu else when.isoformat()
    mid = str(uuid4())
    await db.execute(
        "INSERT INTO memories (id, content, content_hash, project_id, category, "
        "source, tags, embedding, created_at, updated_at) "
        "VALUES (?, 'c', ?, ?, 'bug', 'mcp', ?, ?, ?, ?)",
        (mid, f"h-{mid}", project, tags, b"\x00" * 4, stamp, stamp),
    )
    db.connection.commit()
    return mid


async def _mcp_save_after_prompt(db):
    return await _memory(db, offset_s=2, tags='["bug"]'), True


async def _zulu_mcp_save_after_prompt(db):
    return await _memory(db, offset_s=2, zulu=True), True


async def _unquoted_save_after_prompt(db):
    # Another session saved in this project during the turn; this answer does
    # not report it, so the turn is still saved.
    return await _memory(db, offset_s=2, tags='["bug"]'), False


async def _hook_auto_save_after_prompt(db):
    return await _memory(db, offset_s=2, tags='["auto-save", "keyword", "bug"]'), True


async def _mcp_save_before_prompt(db):
    return await _memory(db, offset_s=-60, tags='["bug"]'), True


async def _mcp_save_in_other_project(db):
    return await _memory(db, offset_s=2, project="other"), True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "history, expect_save",
    [
        (_mcp_save_after_prompt, False),
        (_zulu_mcp_save_after_prompt, False),
        (_unquoted_save_after_prompt, True),
        (_hook_auto_save_after_prompt, True),
        (_mcp_save_before_prompt, True),
        (_mcp_save_in_other_project, True),
    ],
    ids=[
        "mcp-this-turn",
        "zulu-timestamp",
        "not-quoted",
        "hook-save",
        "earlier-turn",
        "other-project",
    ],
)
async def test_stop_skips_when_answer_reports_mcp_save(
    monkeypatch, history, expect_save
):
    saved: list[str] = []

    async def _capture_save(*args, **kwargs):
        saved.extend(v for v in (*args, *kwargs.values()) if isinstance(v, str))

    monkeypatch.setattr(hooks_mod, "_save_memory", _capture_save)
    async with _temp_db() as db:
        hook_service = HookService(db)
        await hook_service.record_event(
            project_id="mem-mesh",
            ide_session_id="current",
            event_name="UserPromptSubmit",
            prompt="버그를 고치고 메모리에 저장해줘",
        )
        mid, quoted = await history(db)
        message = f"{_ANSWER} 저장한 메모리: {mid[:8]}" if quoted else _ANSWER
        transport = ASGITransport(app=_app(hook_service))
        async with AsyncClient(transport=transport, base_url="http://t") as client:
            r = await client.post(
                "/api/hooks/claude/stop",
                json={
                    "session_id": "current",
                    "cwd": "/tmp/mem-mesh",
                    "stop_hook_active": False,
                    "last_assistant_message": message,
                },
            )

    status = r.headers.get("X-Mem-Mesh-Hook-Status", "")
    assert r.status_code == 200
    if expect_save:
        assert "queued save" in status, status
        assert saved
    else:
        assert "reports a memory saved via MCP this turn" in status, status
        assert not saved
