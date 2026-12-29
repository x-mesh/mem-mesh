"""The prompt hook injects only memories that can add something.

Two results used to be injected although they could not: answers this session
gave itself (already in the conversation), and the project's most recent
memories, which ``vector_search`` returns when no nearest neighbour belongs to
the project.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

import app.web.dashboard.route_modules.hooks as hooks_mod
from app.core.redaction import redact_secrets
from app.core.services.cache_manager import get_cache_manager
from app.core.services.hook import HookService
from app.core.services.unified_search import UnifiedSearchService
from app.web.dashboard.route_modules.hooks import router as hooks_router

_SESSION = "sess-now"
_PROMPT = "이전에 결정한 벡터 검색 방식이 무엇이었는지 다시 확인해줘 기억이 안 난다"
_ANSWER = (
    "벡터 검색은 sqlite-vec로 정했습니다.\n\n이유는 배포가 단순하고 별도 서버가 "
    "필요하지 않아서입니다. 대안이던 외부 벡터 서버는 쓰지 않습니다."
)
_LATER_ANSWER = (
    "임베딩 모델은 arctic으로 정했습니다. 한국어 질의에서 더 정확했고, 차원 수가 "
    "같아서 테이블을 다시 만들 필요가 없습니다."
)
_JSON_ANSWER = (
    '{"findings": [{"severity": "high", "file": "app/a.py", "line": 3, '
    '"claim": "프로젝트 필터가 검색 뒤에 적용되어 결과가 비는 문제가 있다"}]}'
)


def _app(hook_service):
    from app.web.common.dependencies import get_hook_service, get_pin_service
    from app.web.oauth.middleware import verify_hook_token

    app = FastAPI()
    app.include_router(hooks_router, prefix="/api")
    app.dependency_overrides[verify_hook_token] = lambda: None
    app.dependency_overrides[get_hook_service] = lambda: hook_service
    app.dependency_overrides[get_pin_service] = lambda: SimpleNamespace(
        get_pins=AsyncMock(return_value=[])
    )
    return app


def _memory(memory_id, content):
    return SimpleNamespace(
        id=memory_id,
        category="decision",
        content=content,
        created_at="2026-07-01",
        similarity_score=0.9,
    )


async def _injected_ids(monkeypatch, db, events, memories):
    """Record ``events``, submit ``_PROMPT``, return the injected memory ids."""
    hook_service = HookService(db)
    hook_service.writes_since_save = AsyncMock(return_value=0)
    hook_service.turns_since_save = AsyncMock(return_value=0)
    for session, event, text in events:
        await hook_service.record_event(
            project_id="mem-mesh",
            ide_session_id=session,
            event_name=event,
            assistant_message=text,
        )
    search = AsyncMock(return_value=SimpleNamespace(results=memories))
    monkeypatch.setattr(
        hooks_mod,
        "get_services",
        lambda: {
            "search_service": SimpleNamespace(db=None, search=search),
            "embedding_service": SimpleNamespace(is_ready=True),
        },
    )
    transport = ASGITransport(app=_app(hook_service))
    async with AsyncClient(transport=transport, base_url="http://t") as client:
        r = await client.post(
            "/api/hooks/claude/user-prompt-submit",
            json={"session_id": _SESSION, "cwd": "/tmp/mem-mesh", "prompt": _PROMPT},
        )
    assert r.status_code == 200
    assert search.await_args.kwargs["recent_fallback"] is False
    assert search.await_args.kwargs["limit"] == 3
    rows = await db.fetchall(
        "SELECT memory_id FROM injected_memories ORDER BY position"
    )
    assert ("Related Memories" in r.text) == bool(rows)
    return [row["memory_id"] for row in rows]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "events, saved, expected",
    [
        ([(_SESSION, "Stop", _ANSWER)], f"Q: 왜?\n\nA: {_ANSWER}", ["other"]),
        ([(_SESSION, "Stop", _ANSWER)], _ANSWER, ["other"]),
        (
            [(_SESSION, "SubagentStop", _ANSWER)],
            f"[Explore agent] {_ANSWER}",
            ["other"],
        ),
        (
            [(_SESSION, "Stop", _JSON_ANSWER)],
            hooks_mod._render_json_answer(f"Q: 리뷰\n\nA: {_JSON_ANSWER}"),
            ["other"],
        ),
        # A secret is masked before the save, so the raw answer differs.
        (
            [(_SESSION, "Stop", f"담당자 메일은 someone@example.com입니다. {_ANSWER}")],
            redact_secrets(
                f"Q: 왜?\n\nA: 담당자 메일은 someone@example.com입니다. {_ANSWER}"
            ),
            ["other"],
        ),
        (
            [(_SESSION, "Stop", _ANSWER)],
            f"Q: 고쳐\n\n직전 답변: 두 가지 안이 있습니다.\n\nA: {_ANSWER}",
            ["other"],
        ),
        (
            [(_SESSION, "SessionStart", None), (_SESSION, "Stop", _ANSWER)],
            f"Q: 왜?\n\nA: {_ANSWER}",
            ["other"],
        ),
        ([("sess-old", "Stop", _ANSWER)], f"Q: 왜?\n\nA: {_ANSWER}", ["own", "other"]),
        # A repeated SessionStart means the context was compacted and resumed.
        (
            [
                (_SESSION, "SessionStart", None),
                (_SESSION, "Stop", _ANSWER),
                (_SESSION, "SessionStart", None),
            ],
            f"Q: 왜?\n\nA: {_ANSWER}",
            ["own", "other"],
        ),
        (
            [
                (_SESSION, "SessionStart", None),
                (_SESSION, "Stop", _ANSWER),
                (_SESSION, "SessionStart", None),
                (_SESSION, "Stop", _LATER_ANSWER),
            ],
            f"Q: 모델은?\n\nA: {_LATER_ANSWER}",
            ["other"],
        ),
        # Too short to have been saved, so its text must not match anything.
        ([(_SESSION, "Stop", "벡터 검색")], _ANSWER, ["own", "other"]),
    ],
    ids=[
        "question-pair",
        "bare-answer",
        "subagent",
        "json-envelope",
        "redacted",
        "previous-answer-excerpt",
        "after-session-start",
        "other-session",
        "compacted",
        "after-compaction",
        "short-answer",
    ],
)
async def test_own_answers_are_not_injected(
    monkeypatch, temp_db, events, saved, expected
):
    ids = await _injected_ids(
        monkeypatch,
        temp_db,
        events,
        [_memory("own", saved), _memory("other", "다른 세션에서 정한 내용이다.")],
    )
    assert ids == expected


@pytest.mark.asyncio
async def test_failed_answer_lookup_keeps_the_injection(monkeypatch, temp_db, caplog):
    monkeypatch.setattr(
        HookService,
        "get_answers_in_context",
        AsyncMock(side_effect=RuntimeError("locked")),
    )

    ids = await _injected_ids(
        monkeypatch, temp_db, [], [_memory("other", "다른 세션에서 정한 내용이다.")]
    )

    assert ids == ["other"]
    assert "own-answer lookup failed" in caplog.text


async def _add_memory(db, memory_id, project_id, content, vector=None):
    await db.execute(
        "INSERT INTO memories (id, content, content_hash, project_id, category, "
        "source, embedding, tags, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, 'decision', 'test', ?, '[]', ?, ?)",
        (memory_id, content, memory_id, project_id, b"", *["2026-07-01T00:00:00Z"] * 2),
    )
    if vector is not None:
        await db.execute(
            "INSERT INTO memory_embeddings (memory_id, embedding) VALUES (?, ?)",
            (memory_id, vector.tobytes()),
        )
    db.connection.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["hybrid", "semantic"])
async def test_search_can_skip_the_recent_memory_fallback(
    temp_db, mock_embedding_service, mode
):
    """Another project owns every nearest neighbour, so the small project's
    memories come back only through the recency fallback. Turning it off drops
    them, a text match still counts, and neither call reads the other's cache."""
    get_cache_manager().clear_all_caches()
    near = np.zeros(mock_embedding_service.dimension, dtype=np.float32)
    near[0] = 1.0
    mock_embedding_service.to_bytes.return_value = near.tobytes()
    for i in range(40):
        await _add_memory(temp_db, f"big-{i}", "big", f"큰 프로젝트 {i}", near)
    await _add_memory(temp_db, "small-1", "small", "관련 없는 최근 메모리", -near)
    service = UnifiedSearchService(db=temp_db, embedding_service=mock_embedding_service)

    async def _ids(query, **kwargs):
        response = await service.search(
            query=query,
            project_id="small",
            limit=3,
            search_mode=mode,
            record_access=False,
            **kwargs,
        )
        return [r.id for r in response.results]

    assert await _ids("zebra") == ["small-1"]
    assert await _ids("zebra", recent_fallback=False) == []
    assert await _ids("zebra") == ["small-1"]

    await _add_memory(temp_db, "small-2", "small", "zebra 설정을 정했다", -near)
    get_cache_manager().clear_all_caches()
    expected = ["small-2"] if mode == "hybrid" else []
    assert await _ids("zebra", recent_fallback=False) == expected
    assert set(await _ids("zebra")) == {"small-1", "small-2"}
