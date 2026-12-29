"""Stop saves the previous answer's gist next to a short instruction.

"고쳐" alone does not say what was fixed: the problem was described in the
answer before it. A short question is therefore saved together with an excerpt
of that answer. The answer of the turn being saved is already on record when
the lookup runs, so it must never be picked as the previous one.
"""

import os
import tempfile
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

import app.web.dashboard.route_modules.hooks as hooks_mod
from app.core.database.base import Database
from app.core.services.hook import HookService
from app.core.services.quality_gate import is_conversation_dump
from app.web.dashboard.route_modules.hooks import router as hooks_router

_SESSION = "sess-prev"
_PROBLEM = "재시작하면 세션 목록이 비는 문제가 있습니다. 원인은 캐시 키 충돌입니다."
_LATER_ANSWER = "다음 턴의 답변입니다. 배포 상태를 확인했습니다."
_RESULT = (
    "버그를 수정했고 테스트가 통과했다. 직전 답변 저장 회귀 테스트용 본문이며 "
    "키워드 매칭을 위해 오류 해결을 포함한다."
)
_LABEL = "직전 답변: "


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


def _prompt(text, fired=None):
    return {"event_name": "UserPromptSubmit", "prompt": text, "client_fired_at": fired}


def _answer(text, fired=None, event="Stop"):
    return {"event_name": event, "assistant_message": text, "client_fired_at": fired}


async def _saved_content(monkeypatch, events, *, fired=None, prepare=None):
    """Replay ``events``, send the Stop for ``_RESULT``, return what it saves."""
    saved: list[str] = []

    async def _capture_save(project_id, content, category, **kwargs):
        saved.append(content)

    monkeypatch.setattr(hooks_mod, "_save_memory", _capture_save)
    async with _temp_db() as db:
        hook_service = HookService(db)
        for event in events:
            await hook_service.record_event(
                project_id="mem-mesh", ide_session_id=_SESSION, **event
            )
        if prepare:
            prepare(hook_service)
        body = {
            "session_id": _SESSION,
            "cwd": "/tmp/mem-mesh",
            "stop_hook_active": False,
            "last_assistant_message": _RESULT,
        }
        if fired is not None:
            body["hook_fired_at"] = fired
        transport = ASGITransport(app=_app(hook_service))
        async with AsyncClient(transport=transport, base_url="http://t") as client:
            r = await client.post("/api/hooks/claude/stop", json=body)
        assert r.status_code == 200
    assert len(saved) == 1, r.headers.get("X-Mem-Mesh-Hook-Status")
    return saved[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "events, fired",
    [
        ([_prompt("왜 비어?"), _answer(_PROBLEM), _prompt("고쳐")], None),
        (
            [
                _prompt("왜 비어?", 100.0),
                _answer(_PROBLEM, 110.0),
                _prompt("고쳐", 120.0),
            ],
            130.0,
        ),
        # The Stop reached the server after the next turn was already recorded.
        (
            [
                _prompt("왜 비어?", 100.0),
                _answer(_PROBLEM, 110.0),
                _prompt("고쳐", 120.0),
                _prompt("배포는?", 140.0),
                _answer(_LATER_ANSWER, 150.0),
            ],
            130.0,
        ),
        (
            [
                _answer(_PROBLEM),
                _answer("하위 에이전트의 보고입니다.", event="SubagentStop"),
                _prompt("고쳐"),
            ],
            None,
        ),
    ],
    ids=["unstamped", "stamped", "late-stop", "subagent-between"],
)
async def test_short_instruction_saves_previous_answer(monkeypatch, events, fired):
    content = await _saved_content(monkeypatch, events, fired=fired)

    assert content == f"Q: 고쳐\n\n{_LABEL}{_PROBLEM}\n\nA: {_RESULT}"
    assert is_conversation_dump(content)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "events, question",
    [
        ([_prompt("고쳐")], "고쳐"),
        (
            [
                _answer(_PROBLEM),
                _prompt("캐시 키에 프로젝트 이름을 넣어서 충돌을 없애줘"),
            ],
            "캐시 키에 프로젝트 이름을 넣어서 충돌을 없애줘",
        ),
        (
            [
                _answer("<task-notification>done</task-notification>"),
                _prompt("고쳐"),
            ],
            "고쳐",
        ),
    ],
    ids=["first-turn", "long-question", "noise-answer"],
)
async def test_plain_pair_is_kept(monkeypatch, events, question):
    content = await _saved_content(monkeypatch, events)

    assert content == f"Q: {question}\n\nA: {_RESULT}"


@pytest.mark.asyncio
async def test_long_previous_answer_keeps_opening_and_closing(monkeypatch):
    previous = (
        f"{_PROBLEM}\n\n"
        + "중간 설명입니다. " * 200
        + "\n\nA: 안으로 고칠까요?\n\nNo pin created: 확인만 했습니다."
    )
    content = await _saved_content(monkeypatch, [_answer(previous), _prompt("응")])

    excerpt = content.split(_LABEL, 1)[1].split("\n\nA: ", 1)[0]
    assert excerpt.startswith(_PROBLEM)
    assert excerpt.endswith("A: 안으로 고칠까요?")
    assert len(excerpt) <= 610
    assert content.endswith(f"\n\nA: {_RESULT}")


@pytest.mark.asyncio
async def test_lookup_failure_still_saves_the_pair(monkeypatch):
    def _break(hook_service):
        hook_service.get_previous_answer = AsyncMock(side_effect=RuntimeError("db"))

    content = await _saved_content(
        monkeypatch, [_answer(_PROBLEM), _prompt("고쳐")], prepare=_break
    )

    assert content == f"Q: 고쳐\n\nA: {_RESULT}"
