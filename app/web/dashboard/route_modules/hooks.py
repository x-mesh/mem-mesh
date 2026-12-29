"""Claude Code HTTP hook endpoints.

Claude Code (>= v2.1.105) can POST lifecycle events straight to an HTTP
endpoint instead of running a `bash + jq + curl` script. These routes are the
server-side replacement for the shell hooks under ``app/cli/hooks/shell/``:
the same work (session resume injection, keyword-matched saves, reminders)
runs here, driven by the event stream rather than the client-side transcript
file — which is unreachable when mem-mesh runs remotely or in Docker.

Design rules:
* **Never break the caller.** Every handler returns HTTP 200; failures degrade
  to an empty response. A hook must not stall the user's session.
* **Strict output schema.** Claude Code validates the response body against
  the command-hook stdout schema and rejects unknown root keys or a ``null``
  ``hookSpecificOutput``. So a "do nothing" reply is an *empty body* (the
  status is logged, never sent), and context injection emits *only*
  ``hookSpecificOutput``.
* Embedding-dependent services (memory/search) are fetched lazily so a
  loading model yields graceful degradation instead of a 503.
"""

import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Response
from fastapi.responses import JSONResponse

from app.cli.hooks.keywords import match_category
from app.core import runtime_config as rc
from app.core.redaction import redact_secrets
from app.core.schemas.hooks import (
    HookEventBase,
    PostToolUsePayload,
    PreToolUsePayload,
    SessionStartPayload,
    StopPayload,
    SubagentStopPayload,
    TaskCompletedPayload,
    UserPromptSubmitPayload,
)
from app.core.schemas.requests import normalize_project_id
from app.core.services.hook import WRITE_TOOLS, HookService, injection_holdout
from app.core.services.pin import PinService
from app.core.services.session import SessionService

from ...common.dependencies import (
    get_hook_service,
    get_pin_service,
    get_session_service,
)
from ...lifespan import get_services
from ...oauth.middleware import verify_hook_token

logger = logging.getLogger(__name__)

# Every hook endpoint is guarded by the shared-secret hook token. The
# dependency is a no-op for local-dev (no token + loopback bind) and warns once
# (without rejecting) for a network-exposed server without a token. Applied at
# router level so reads and writes are covered uniformly (the original report
# flagged only writes, but context-injection reads share the same surface).
#
# The "exposed without a token" warning is owned by a single source on the
# actual (effective) bind host — middleware.warn_if_hook_exposed_without_token,
# called at server start (common/server.py) and on the first unauthenticated
# hook request (verify_hook_token). This module deliberately keeps no import-time
# warning of its own, so the allow-and-warn policy has a single source of truth
# on the effective bind host.
router = APIRouter(
    prefix="/hooks/claude",
    tags=["Claude Code Hooks"],
    dependencies=[Depends(verify_hook_token)],
)

# Memory categories the keyword matcher is allowed to auto-save (mirrors the
# CLAUDE.md M3 rule). ``task`` / ``git-history`` stay system-only.
_SAVE_CATEGORIES = {"bug", "decision", "incident", "idea", "code_snippet"}

# A scheduled/headless job (cron `claude -p`, an autopilot loop) opens a fresh
# session per run with a byte-identical prompt. One such loop produced ~35 Stop
# saves a day that were never injected back (2026-10). A person repeating a
# short instruction ("해봐") across sessions is not a job, hence the length
# floor; repeats inside one session are a person's workflow, hence counting
# only other sessions.
_JOB_PROMPT_MIN_CHARS = 200
_JOB_PROMPT_MIN_OTHER_SESSIONS = 2
_JOB_PROMPT_WINDOW = timedelta(days=3)

# "고쳐" / "응 커밋하고 PR 올려줘": an instruction this short names no subject, so
# the saved pair also carries the answer it replies to. In two weeks of prompts
# (2026-12) most up to 20 chars were of this kind; longer ones named their
# subject. Answers open with the finding and close with the question or options.
_SHORT_INSTRUCTION_MAX_CHARS = 20
_PREVIOUS_ANSWER_HEAD_CHARS = 400
_PREVIOUS_ANSWER_TAIL_CHARS = 200
# The Pin Gate marker many answers end with; it would fill the closing excerpt.
_PIN_MARKER_RE = re.compile(r"^(?:No pin created|Pin\b).*$", re.MULTILINE)

_MAX_CONTENT = 9500
_MIN_ANSWER_CHARS = 50
_ANSWER_OPENING_CHARS = 200
_SEARCH_KEYWORDS = (
    "이전",
    "지난",
    "결정",
    "기존",
    "왜",
    "변경",
    "remember",
    "previous",
    "decided",
    "why did",
    "last time",
    "before",
)

# Non-substantive system artifacts that pollute memory if saved verbatim:
# task-notification envelopes, tool-use ids, injected reminders. A turn whose
# text is dominated by these is skipped; when only the *question* is noise we
# drop the Q and keep the answer.
_NOISE_MARKERS = (
    "<task-notification>",
    "</task-notification>",
    "<task-id>",
    "<tool-use-id>",
    "<system-reminder>",
)

_DEFAULT_HOOK_CLIENT = "claude_code"
_DEFAULT_HOOK_SOURCE = "claude-code-http-hook"
_CLIENT_RE = re.compile(r"[^a-z0-9_]+")
_SOURCE_RE = re.compile(r"[^a-z0-9_.-]+")

# Cross-project inbox. A pin carrying this tag was written by ANOTHER project
# (x-kit's `/xm:toss`) to report a problem it found in this one. The tag string
# is a cross-repo contract: the sender pins it as `INBOX_PIN_TAG` in
# x-kit's `xm/lib/x-inbox/toss.mjs`. Changing it here without changing it there
# silently stops delivery — the pins keep arriving but stop being recognized.
INBOX_PIN_TAG = "inbox"
# Bodies rendered in full before collapsing to a "+N more" line. Keeps a large
# backlog from crowding out the rest of the injected context (which compact mode
# truncates at COMPACT_CONTEXT_CHARS anyway).
_INBOX_PREVIEW_LIMIT = 5
_INBOX_CONTENT_CHARS = 160

# Fence wrapper around a JSON body (```json ... ```), tolerated when detecting
# a known structured envelope below.
_FENCE_RE = re.compile(r"^\s*```[a-zA-Z]*\s*\n(.*)\n\s*```\s*$", re.DOTALL)
# Split point between the paired question and the assistant answer in the
# combined "Q: …\n\nA: …" content the stop hooks save.
_ANSWER_SPLIT = "\n\nA: "


def _structured_json_to_markdown(text: str) -> Optional[str]:
    """Render a review findings/verdicts JSON envelope as markdown, or None.

    Panel/review runs (notably through the codex/claude stop hooks, which save
    server-side) sometimes end the turn with a raw ``{"findings": [...]}`` or
    ``{"verdicts": [...]}`` object. Mirrors the jq transform in the kiro/agy
    stop-hook shell template. Unknown JSON shapes return None.
    """
    body = text.strip()
    fenced = _FENCE_RE.match(body)
    if fenced:
        body = fenced.group(1).strip()
    if not body.startswith("{"):
        return None
    try:
        data = json.loads(body, strict=False)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    findings = data.get("findings")
    if isinstance(findings, list) and findings:
        lines = [f"## Review findings ({len(findings)})", ""]
        for finding in findings:
            if not isinstance(finding, dict):
                return None
            severity = str(finding.get("severity") or "?")
            file_ = str(finding.get("file") or "?")
            line = finding.get("line")
            loc = f"{file_}:{line}" if line is not None else file_
            claim = str(
                finding.get("claim")
                or finding.get("summary")
                or finding.get("title")
                or ""
            )
            entry = f"- [{severity}] `{loc}` — {claim}"
            evidence = str(finding.get("evidence") or "")
            if evidence:
                flat = re.sub(r"[\r\n]+", " ", evidence)
                entry += f"\n  - evidence: {flat}"
            lines.append(entry)
        return "\n".join(lines)

    verdicts = data.get("verdicts")
    if isinstance(verdicts, list) and verdicts:
        lines = [f"## Panel verdicts ({len(verdicts)})", ""]
        for verdict in verdicts:
            if not isinstance(verdict, dict):
                return None
            stance = str(verdict.get("stance") or "?")
            ref = str(verdict.get("ref") or "?")
            reason = re.sub(r"[\r\n]+", " ", str(verdict.get("reason") or ""))
            lines.append(f"- [{stance}] `{ref}` — {reason}")
        return "\n".join(lines)
    return None


def _render_json_answer(content: str) -> str:
    """Rewrite a known JSON-envelope answer inside hook-save content as markdown.

    The content is either the bare assistant answer or the combined
    "Q: …\\n\\nA: …" pair — try the whole text first, then just the answer
    part. Non-envelope content passes through unchanged.
    """
    whole = _structured_json_to_markdown(content)
    if whole is not None:
        return whole
    # The question itself may contain a literal "\n\nA: " — try every
    # occurrence (first match that parses as an envelope wins) instead of
    # trusting the first one.
    idx = content.find(_ANSWER_SPLIT)
    while idx != -1:
        answer = content[idx + len(_ANSWER_SPLIT) :]
        rendered = _structured_json_to_markdown(answer)
        if rendered is not None:
            return content[: idx + len(_ANSWER_SPLIT)] + rendered
        idx = content.find(_ANSWER_SPLIT, idx + 1)
    return content


def _without_own_answers(memories: list, answers: list[str]) -> list:
    """Drop memories that hold one of ``answers`` as a hook save stored it.

    A saved memory has no session id, so the answer's opening text identifies
    it. The save rewrites JSON envelopes and masks secrets, so the same steps
    run here before the comparison.
    """
    openings = set()
    for answer in answers:
        if len(answer) < _MIN_ANSWER_CHARS:
            continue
        saved = redact_secrets(_render_json_answer(answer))
        openings.add("".join(saved[:_ANSWER_OPENING_CHARS].split()))
    openings.discard("")
    kept = []
    for memory in memories:
        text = "".join((getattr(memory, "content", "") or "").split())
        if not any(opening in text for opening in openings):
            kept.append(memory)
    return kept


def _previous_answer_excerpt(answer: Optional[str]) -> Optional[str]:
    """The opening and closing of the previous answer, or None if unusable.

    Blank lines are collapsed so the excerpt cannot contain ``_ANSWER_SPLIT``.
    """
    if not answer or _is_noise(answer):
        return None
    text = _structured_json_to_markdown(answer) or answer
    text = re.sub(r"\n\s*\n", "\n", _PIN_MARKER_RE.sub("", text)).strip()
    if len(text) > _PREVIOUS_ANSWER_HEAD_CHARS + _PREVIOUS_ANSWER_TAIL_CHARS:
        head = text[:_PREVIOUS_ANSWER_HEAD_CHARS].rstrip()
        tail = text[-_PREVIOUS_ANSWER_TAIL_CHARS:].lstrip()
        text = f"{head} … {tail}"
    return text or None


def _ok(status: str) -> Response:
    """An empty 200 — the valid "do nothing" reply for a hook.

    Claude Code rejects unknown root keys in hook output JSON, so the status
    string is never put in the body. It is exposed two ways instead: the server
    ``logger.debug`` line, and an ``X-Mem-Mesh-Hook-Status`` response header that
    the shell hooks capture into ``~/.mem-mesh/hooks.log`` — so a gate skip
    (e.g. "no keyword match") is debuggable client-side instead of looking like
    a silent success behind a bare 200. The header is metadata only (no content)
    and is collapsed to a single line so it stays a valid HTTP header value.
    """
    logger.debug("claude hook: %s", status)
    safe_status = " ".join(status.split())
    return Response(status_code=200, headers={"X-Mem-Mesh-Hook-Status": safe_status})


def _context(event_name: str, additional_context: str) -> JSONResponse:
    """A 200 carrying only ``hookSpecificOutput`` for context injection."""
    return JSONResponse(
        {
            "hookSpecificOutput": {
                "hookEventName": event_name,
                "additionalContext": additional_context,
            }
        }
    )


def _normalize_project_id(name: str) -> str:
    """Canonicalize a project id via the server-wide single source of truth.

    Delegates to :func:`app.core.schemas.requests.normalize_project_id` so the
    HTTP-hook path, the Pydantic-validated API/MCP path, and the work/search
    endpoints all converge on one id for the same repo. ``strict=False`` because
    a hook must never raise into the caller — an un-normalizable value degrades
    to ``"unknown"`` instead of a 422.

        ``term-mesh-wt-170638b5`` / ``term-mesh_wt_170638b5`` → ``term-mesh``
        ``/Users/me/work/oci-terraform`` → ``oci-terraform``
        ``oci_tools`` / ``OCI-Tools`` → ``oci-tools``
    """
    return normalize_project_id((name or "").strip() or None, strict=False) or "unknown"


# Worktree layouts whose directory name is a branch, not the repo:
#   git-kit      ~/.gk/worktree/<repo>/<branch...>
#   Claude Code  <repo>/.claude/worktrees/<name>
# Without this a worktree's memories land in a project named after the branch
# and never surface in the repo's own sessions.
_GK_WORKTREE_MARKER = (".gk", "worktree")
_CLAUDE_WORKTREE_MARKER = (".claude", "worktrees")


def _worktree_repo_name(cwd: str) -> Optional[str]:
    parts = [p for p in re.split(r"[\\/]+", cwd) if p]
    for i in range(len(parts) - 1):
        pair = (parts[i], parts[i + 1])
        if pair == _CLAUDE_WORKTREE_MARKER and i > 0 and len(parts) > i + 2:
            return parts[i - 1]
        if pair == _GK_WORKTREE_MARKER and len(parts) > i + 3:
            return parts[i + 2]
    return None


def _project_id(cwd: Optional[str], explicit: Optional[str]) -> str:
    """Resolve the project id from an explicit value or the cwd basename.

    HTTP hooks cannot run ``git rev-parse`` client-side, so the cwd basename
    is the fallback. For repos checked out at their own directory name (the
    common case) this matches the shell hooks' repository basename. A cwd inside
    a known worktree layout resolves to the repo it belongs to. The result is
    normalized so worktree / casing / separator variants of the same repo share
    one id.
    """
    if explicit:
        return _normalize_project_id(explicit)
    if cwd:
        name = _worktree_repo_name(cwd) or Path(cwd).name
        if name:
            return _normalize_project_id(name)
    return "unknown"


def _save_marker_present(text: str) -> bool:
    return "mcp__mem-mesh__add" in text or "mcp__mem-mesh__pin_add" in text


def _require_write_signal() -> bool:
    """Whether reminders must be backed by a real write before firing.

    Default on: a pin/save reminder is shown only when the session has an
    uncaptured write (an Edit/Write since the last save/pin), so pure
    question/analysis turns never nag. Set ``MEM_MESH_REMINDER_REQUIRE_WRITE=0``
    to restore the old absence-triggered behaviour.
    """
    return os.getenv("MEM_MESH_REMINDER_REQUIRE_WRITE", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _is_noise(text: Optional[str]) -> bool:
    """True if the text is a system artifact (task notifications, tool-use
    envelopes, injected reminders) rather than substantive content."""
    if not text:
        return False
    return any(marker in text for marker in _NOISE_MARKERS)


def _clean_client(value: Optional[str], default: str = _DEFAULT_HOOK_CLIENT) -> str:
    raw = (value or "").strip().lower().replace("-", "_")
    cleaned = _CLIENT_RE.sub("_", raw).strip("_")
    return cleaned[:64] if cleaned else default


def _clean_source(value: Optional[str], default: str = _DEFAULT_HOOK_SOURCE) -> str:
    raw = (value or "").strip().lower()
    cleaned = _SOURCE_RE.sub("-", raw).strip("-._")
    return cleaned[:96] if cleaned else default


def _payload_extra(payload: HookEventBase, key: str) -> Optional[str]:
    extra = getattr(payload, "model_extra", None) or {}
    value = extra.get(key)
    return str(value) if value is not None else None


def _hook_client(payload: HookEventBase) -> str:
    return _clean_client(payload.client or _payload_extra(payload, "client"))


def _hook_source(payload: HookEventBase) -> str:
    # Older Kiro/reflect command hooks sent "source"; SessionStart uses that
    # field for lifecycle reason, so only treat it as hook metadata elsewhere.
    legacy_source = None
    if not isinstance(payload, SessionStartPayload):
        legacy_source = _payload_extra(payload, "source")
    return _clean_source(payload.hook_source or legacy_source)


def _redact_optional(text: Optional[str]) -> Optional[str]:
    """Redact secrets/PII from an optional hook field, passing ``None`` through.

    ``redact_secrets`` already returns a falsy value unchanged, but keeping the
    ``None`` short-circuit here makes the "don't touch absent fields" contract
    explicit and skips a pointless regex pass on the common empty/absent case.
    """
    return redact_secrets(text) if text is not None else None


async def _record(
    hook_service: HookService,
    *,
    project_id: str,
    ide_session_id: Optional[str],
    event_name: str,
    client_type: Optional[str] = None,
    prompt: Optional[str] = None,
    assistant_message: Optional[str] = None,
    client_fired_at: Optional[float] = None,
) -> Optional[int]:
    """Best-effort event recording — never raises into the handler.

    ``prompt``/``assistant_message`` are redacted before persistence. The
    ``hook_events`` table accumulates whole user/assistant turns for the replay
    dataset, so a leaked key/token/email must be masked here (M4 security rule)
    to keep the stored corpus clean and usable for measurement. ``None`` fields
    pass through untouched.

    Returns the recorded event's turn index so a caller can tag same-turn side
    records (e.g. injection tracking) with it; ``None`` when no session id or the
    record failed.
    """
    if not ide_session_id:
        return None
    try:
        return await hook_service.record_event(
            project_id=project_id,
            ide_session_id=ide_session_id,
            event_name=event_name,
            client_type=client_type,
            prompt=_redact_optional(prompt),
            assistant_message=_redact_optional(assistant_message),
            client_fired_at=client_fired_at,
        )
    except Exception as e:  # noqa: BLE001 - hooks must not break the session
        logger.warning(f"hook event record failed ({event_name}): {e}")
        return None


async def _save_memory(
    project_id: str,
    content: str,
    category: str,
    *,
    tags: list[str],
    source: str = _DEFAULT_HOOK_SOURCE,
    client: str = _DEFAULT_HOOK_CLIENT,
) -> bool:
    """Save a memory via MemoryService if the embedding model is ready.

    Hook endpoints run this AFTER the response via BackgroundTasks: the save
    path goes through embedding inference and the single-writer SQLite queue,
    so under a concurrent batch (relay worker enrich/improve) its tail latency
    can exceed the shell hooks' curl --max-time and even Claude Code's hook
    timeout — which killed hooks and lost saves. Hooks never consume the save
    result, so answering first and saving after removes that failure mode
    structurally. Failures here still land in the log (best-effort contract).
    """
    services = get_services()
    memory_service = services.get("memory_service")
    embedding_service = services.get("embedding_service")
    if (
        memory_service is None
        or embedding_service is None
        or not embedding_service.is_ready
    ):
        logger.info("hook save skipped: memory service / embedding model not ready")
        return False
    try:
        # A known panel/review JSON envelope is rewritten as markdown first —
        # stored raw it is an unreadable one-line blob.
        content = _render_json_answer(content)
        # Redact secrets/PII before persisting. Hook saves capture whole
        # assistant turns, so a leaked key/token/email could otherwise land in
        # long-term memory. Redact first, then truncate, so a secret near the
        # length boundary cannot survive as a partial. Both Q and A are covered
        # because the caller passes the combined "Q: …\n\nA: …" string here.
        safe_content = redact_secrets(content)[:_MAX_CONTENT]
        await memory_service.create(
            content=safe_content,
            project_id=project_id,
            category=category,
            source=source,
            client=client,
            tags=tags,
        )
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning(f"hook memory save failed: {e}")
        return False


def _save_reminder_due(since: int, interval: int) -> bool:
    """Whether this turn carries the "N turns without a save" reminder.

    It fires on every ``interval``-th turn without a save. Firing on every turn
    past the first threshold repeated the same line until the next save.
    """
    return interval > 0 and since > 0 and since % interval == 0


# ───────────────────────── SessionStart ──────────────────────────


@router.post("/session-start")
async def session_start(
    payload: SessionStartPayload,
    hook_service: HookService = Depends(get_hook_service),
    session_service: SessionService = Depends(get_session_service),
) -> Response:
    """Inject mem-mesh session context, transcript-file-free.

    Continuation (post-compaction) is detected from the event stream: a
    SessionStart for a ``session_id`` we have already recorded means the
    context was compacted and resumed.
    """
    project_id = _project_id(payload.cwd, payload.project_id)
    ide_session_id = payload.session_id
    client = _hook_client(payload)

    is_continuation = False
    if ide_session_id:
        try:
            is_continuation = await hook_service.is_continuation(ide_session_id)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"continuation check failed: {e}")

    turn_index = await _record(
        hook_service,
        project_id=project_id,
        ide_session_id=ide_session_id,
        event_name="SessionStart",
        client_type=client,
    )

    # Resume session context + correlate the IDE session id.
    summary_lines: list[str] = []
    open_pin_texts: list[str] = []
    incoming_pins: list[dict] = []
    count_line: Optional[str] = None
    try:
        context = await session_service.resume_last_session(
            project_id=project_id, expand="smart", limit=10
        )
        if ide_session_id:
            await session_service.get_or_create_active_session(
                project_id=project_id,
                ide_session_id=ide_session_id,
                client_type=client,
            )
        if context is not None:
            # Always surface the pin counts so the agent reports them straight
            # from the injected context — the server already resumed here, so
            # no client-side session_resume call is needed. in_progress is
            # derived: total - open - completed (no dedicated field).
            total = getattr(context, "pins_count", 0)
            open_count = getattr(context, "open_pins", 0)
            completed_count = getattr(context, "completed_pins", 0)
            in_progress_count = max(0, total - open_count - completed_count)
            count_line = (
                f"- pins: {total} ({in_progress_count} in_progress, "
                f"{open_count} open, {completed_count} completed)"
            )
            pins = getattr(context, "pins", None) or []
            for p in pins:
                pin = p if isinstance(p, dict) else p.dict()
                if pin.get("status") in ("open", "in_progress"):
                    # Cross-project inbox items arrive as pins tagged INBOX_PIN_TAG
                    # (written by x-kit's /xm:toss). They are foreign work, not this
                    # project's own tasks: render them in their own "Incoming"
                    # section instead of the activity list, and keep them out of
                    # open_pin_texts so another project's bug report never steers
                    # this project's memory surfacing query.
                    if INBOX_PIN_TAG in (pin.get("tags") or []):
                        incoming_pins.append(pin)
                        continue
                    content = str(pin.get("content", "?"))[:100]
                    open_pin_texts.append(content)
                    client = pin.get("client") or ""
                    prefix = f"({client}) " if client else ""
                    summary_lines.append(f"- [pin] {prefix}{content}")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"session resume failed: {e}")

    # Close the read loop: surface curated memories relevant to open work.
    # resume_last_session returns pins only, so without this the stored-memory
    # corpus is never read back into the agent's context at session start
    # (prod dead_ratio ~0.999 — a write-only sink). Read-only: surfacing does
    # NOT bump access_count, so the recall metric stays an honest signal of
    # genuine reuse. Best-effort — never blocks the SessionStart response.
    memory_lines: list[str] = []
    if open_pin_texts:
        try:
            from app.core.services.recall import (
                render_memory_lines,
                surface_relevant_memories,
            )

            services = get_services()
            search_service = services.get("search_service")
            embedding_service = services.get("embedding_service")
            if search_service is not None and getattr(
                embedding_service, "is_ready", False
            ):
                mems = await surface_relevant_memories(
                    search_service, project_id, query=" ".join(open_pin_texts)
                )
                # Shared formatter (recall.render_memory_lines): normalize →
                # enrichment batch-merge → same "- [cat] (date) content" line.
                memory_lines = await render_memory_lines(
                    getattr(search_service, "db", None), mems
                )
                # Record what is actually injected (t8): render emits one line
                # per surfaced memory in order, so ``mems`` maps 1:1 to the
                # injected lines. Only recorded when a non-empty block will be
                # placed into additionalContext below (memory_lines truthy).
                if ide_session_id and memory_lines:
                    await hook_service.record_injected(
                        project_id=project_id,
                        ide_session_id=ide_session_id,
                        memory_ids=[m.get("id") for m in mems],
                        turn_index=turn_index or 0,
                        injected_via="session_start",
                    )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"relevant-memory surfacing failed: {e}")

    if count_line is not None:
        summary_lines.insert(0, count_line)
    if not summary_lines:
        summary_lines.append("No recent activity.")

    continuation_block = ""
    if is_continuation:
        continuation_block = (
            "\n### [IMPORTANT] Context Continuation Detected\n"
            "This session was compacted and resumed. Previous context may be lost.\n"
            "This hook already restored the mem-mesh session context shown here. "
            "If the earlier context held decisions, bugs, or design changes that "
            "were not saved, save them with `add` before continuing.\n"
        )

    # Team hub digest (best-effort, local read only — no network at session
    # start). worker prefetches the cached digest; here we just read it and, if
    # fresh + auto-share subscribed, render a "### Team Hub" section between
    # Relevant Memories and Rules. Absent/expired/unsubscribed → section omitted.
    team_hub_block = ""
    try:
        from app.core.services.federated_search import read_cached_team_digest

        db = getattr(get_services().get("search_service"), "db", None)
        if db is not None:
            digest = await read_cached_team_digest(db, project_id)
            if digest and digest.get("summary"):
                count = digest.get("source_count") or 0
                suffix = f" (based on {count} team memories)" if count else ""
                team_hub_block = "\n\n### Team Hub\n" f"- {digest['summary']}{suffix}"
    except Exception as e:  # noqa: BLE001 — session start must never fail
        logger.debug(f"team-hub digest injection skipped: {e}")

    rules_text = ""
    try:
        from app.cli.prompts.renderers import render_rules_text

        rules_text = render_rules_text(project_id)
    except Exception as e:  # noqa: BLE001
        logger.debug(f"rules text render skipped: {e}")

    # Cross-project inbox (best-effort). Rendered near the FRONT of the context:
    # compact mode truncates additionalContext at COMPACT_CONTEXT_CHARS, so a
    # section appended at the end would be invisible to compact-mode clients.
    # Wrapped in its own try/except for the same reason team_hub_block is — an
    # escaping exception here would abort the whole handler and drop the entire
    # injection, not just this section.
    incoming_block = ""
    try:
        if incoming_pins:
            shown = incoming_pins[:_INBOX_PREVIEW_LIMIT]
            lines = []
            for pin in shown:
                body = " ".join(str(pin.get("content", "?")).split())[
                    :_INBOX_CONTENT_CHARS
                ]
                lines.append(f"- {body}")
            overflow = len(incoming_pins) - len(shown)
            if overflow > 0:
                lines.append(f"- …외 {overflow}건")
            incoming_block = (
                f"\n### Incoming ({len(incoming_pins)})\n"
                "다른 프로젝트에서 보낸 리포트다. 처리하려면 `/xm:inbox`.\n"
                + "\n".join(lines)
                + "\n"
            )
    except Exception as e:  # noqa: BLE001 — session start must never fail
        logger.debug(f"incoming inbox injection skipped: {e}")

    context_str = (
        "## mem-mesh Session Context (Auto-injected)\n"
        f"{continuation_block}\n"
        + incoming_block
        + f"### Recent Activity ({project_id})\n"
        + "\n".join(summary_lines)
        + (
            "\n\n### Relevant Memories (auto-surfaced, read-only)\n"
            + "\n".join(memory_lines)
            if memory_lines
            else ""
        )
        + team_hub_block
        + (f"\n\n### Rules\n{rules_text}" if rules_text else "")
    )

    return _context("SessionStart", context_str)


# ─────────────────────── UserPromptSubmit ────────────────────────


@router.post("/user-prompt-submit")
async def user_prompt_submit(
    payload: UserPromptSubmitPayload,
    hook_service: HookService = Depends(get_hook_service),
    pin_service: PinService = Depends(get_pin_service),
) -> Response:
    """Keyword-matched memory search + save/pin reminders.

    The "N turns since save" reminder is derived from the event stream's
    ``saved_memory`` flags instead of re-parsing the transcript.
    """
    project_id = _project_id(payload.cwd, payload.project_id)
    ide_session_id = payload.session_id
    client = _hook_client(payload)
    prompt = payload.prompt or ""

    turn_index = await _record(
        hook_service,
        project_id=project_id,
        ide_session_id=ide_session_id,
        event_name="UserPromptSubmit",
        client_type=client,
        prompt=prompt,
        client_fired_at=payload.hook_fired_at,
    )

    parts: list[str] = []

    # Part 1: keyword-filtered memory search. Machine-generated prompts
    # (agent-completion envelopes, injected reminders) pass the length+keyword
    # gate yet carry no question to answer, and they arrive in bursts — several
    # agents finishing together — right when the embedding search is slowest
    # (hooks.log: p50 0.03s alone, 2.7s with 4+ concurrent prompts).
    if (
        len(prompt) >= 30
        and not _is_noise(prompt)
        and any(kw in prompt.lower() for kw in _SEARCH_KEYWORDS)
    ):
        services = get_services()
        search_service = services.get("search_service")
        embedding_service = services.get("embedding_service")
        if (
            search_service is not None
            and embedding_service is not None
            and embedding_service.is_ready
        ):
            try:
                threshold = float(os.getenv("MEM_MESH_SEARCH_THRESHOLD", "0.75"))
                limit = int(os.getenv("MEM_MESH_SEARCH_LIMIT", "3"))
                result = await search_service.search(
                    query=prompt[:200],
                    project_id=project_id,
                    category=None,
                    source=None,
                    tag=None,
                    limit=limit,
                    offset=0,
                    sort_by="relevance",
                    sort_direction="desc",
                    recency_weight=0.0,
                    search_mode="hybrid",
                    recent_fallback=False,
                )
                results = getattr(result, "results", None) or []
                relevant = [
                    r
                    for r in results
                    if (getattr(r, "similarity_score", 0) or 0) > threshold
                ]
                if relevant and ide_session_id:
                    try:
                        relevant = _without_own_answers(
                            relevant,
                            await hook_service.get_answers_in_context(ide_session_id),
                        )
                    except Exception as e:  # noqa: BLE001
                        logger.warning(f"own-answer lookup failed: {e}")
                if relevant:
                    # SearchResult 객체를 공유 포맷터(recall.render_memory_lines)로
                    # 넘긴다: 정규화(SearchResult→dict) → enrichment 배치 병합 →
                    # session_start과 동일한 포맷. 헤더는 이 훅이 소유.
                    from app.core.services.recall import (
                        filter_injectable,
                        render_memory_lines,
                    )

                    # Selection-stage stale gate (t12): drop client-verified stale
                    # memories before both render and record so the injection and
                    # the record_injected set stay 1:1 (aged anchors are kept and
                    # flagged by the formatter, not dropped here).
                    injected = await filter_injectable(
                        getattr(search_service, "db", None), relevant[:limit]
                    )
                    if injected:
                        # A/B baseline: a held-out turn is searched and recorded
                        # but its memories stay out of the context. Off (0) by
                        # default; MEM_MESH_INJECTION_HOLDOUT_RATE turns it on.
                        holdout = injection_holdout(
                            ide_session_id or "",
                            turn_index or 0,
                            float(os.getenv("MEM_MESH_INJECTION_HOLDOUT_RATE", "0")),
                        )
                        if not holdout:
                            bullets = await render_memory_lines(
                                getattr(search_service, "db", None), injected
                            )
                            lines = [
                                "## Related Memories (auto-retrieved)",
                                "",
                                *bullets,
                            ]
                            parts.append("\n".join(lines))
                        # Record only the threshold-passing, limit-capped,
                        # non-stale set (t8), flagged when it was held out.
                        if ide_session_id:
                            await hook_service.record_injected(
                                project_id=project_id,
                                ide_session_id=ide_session_id,
                                memory_ids=[getattr(r, "id", None) for r in injected],
                                turn_index=turn_index or 0,
                                injected_via="user_prompt_submit",
                                holdout=holdout,
                            )
            except Exception as e:  # noqa: BLE001
                logger.warning(f"hook memory search failed: {e}")

    # Write-signal gate: both reminders below are evidence-based, not
    # absence-based. A nag fires only when there is an uncaptured write (an
    # Edit/Write recorded since the last save/pin) — so a pure question/analysis
    # session never gets nagged. ``MEM_MESH_REMINDER_REQUIRE_WRITE=0`` disables
    # the gate (legacy absence-triggered behaviour). With no session id the
    # write count is unknowable, so the gate stays closed (suppress).
    require_write = _require_write_signal()
    writes_since = 0
    if ide_session_id:
        try:
            writes_since = await hook_service.writes_since_save(ide_session_id)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"writes-since-save check failed: {e}")
    work_done = (not require_write) or writes_since > 0

    # Part 2: save reminder driven by the event stream.
    if ide_session_id and work_done:
        try:
            interval = int(os.getenv("MEM_MESH_SAVE_REMINDER_TURNS", "5"))
            since = await hook_service.turns_since_save(ide_session_id)
            if _save_reminder_due(since, interval):
                parts.append(
                    f"mem-mesh에 {since}턴 동안 저장하지 않았습니다. 중요한 결정/"
                    "버그 수정/설계 변경이 있었다면 mcp__mem-mesh__add로 저장하세요."
                )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"turns-since-save check failed: {e}")

    # Part 3: pin tracking reminder.
    # "Tracked" = open OR in_progress (pin_add creates in_progress by default).
    # Gated on work_done so it nags only when code was edited without a pin —
    # the write∧no-tracking mismatch — never on a read-only turn.
    if len(prompt) >= 15 and work_done:
        try:
            tracked_pins = await pin_service.get_pins(
                project_id=project_id, status="in_progress", limit=1
            ) or await pin_service.get_pins(
                project_id=project_id, status="open", limit=1
            )
            if not tracked_pins:
                parts.append(
                    "현재 추적 중인 pin이 없습니다. 작업 요청이라면 pin_add를 호출하세요."
                )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"pin reminder check failed: {e}")

    if not parts:
        return _ok("user-prompt-submit: noop")

    return _context("UserPromptSubmit", "\n\n".join(parts))


# ───────────────────────── PreToolUse ────────────────────────────

# Contract surfaces: the files where "this has to change on both sides" actually
# lives. The path decides, not the model — a prose rule ("search the peer project
# when you touch a contract") is the same shape as the anchors rule, which sits at
# 0% compliance across 15k code-tied memories. The runtime fires on the path; the
# model's attention is never in the loop.
#
# Two rules, not a glob list. A glob list looked simpler and was wrong twice:
# '**/*auth*' fired on AUTHORS, AuthorCard.tsx and oauth-modal.js (a false fire
# inflates the very metric that decides whether this feature earns its keep), and
# '**/api/**' silently missed a repo whose api/ sits at the root, because fnmatch
# has no '**' and PurePath.full_match only exists on 3.13+.

# A directory anywhere in the path (root included) that means "contract".
# Exact segment match, so 'authors/' or 'apidocs/' do not qualify.
_CONTRACT_DIRS = frozenset(
    {
        "auth",
        "api",
        "routes",
        "schema",
        "schemas",
        "migrations",
        "contracts",
        "proto",
        "graphql",
        "openapi",
        "swagger",
    }
)

# Filename shapes that are a contract regardless of where they live. 'auth' needs
# a boundary after it (auth.py, auth-config.ts, auth_middleware.py) — without one,
# 'author' and 'authorize' come along for the ride.
_CONTRACT_FILE_RE = re.compile(
    r"""^(
        openapi.*         | swagger.*
      | schema(\..*|-.*|_.*)?
      | auth(\..*|-.*|_.*)
      | \.env(\..*)?
      | docker-compose(\..*)?
      | dockerfile(\..*)?
      | .*\.(proto|graphql)
    )$""",
    re.IGNORECASE | re.VERBOSE,
)


def _is_contract_path(file_path: str, globs: Optional[list[str]] = None) -> bool:
    """Does this path look like a cross-repo contract surface?

    ``globs`` (from the client's config) replaces the built-in rules entirely and
    is matched with fnmatch against both the full path and the bare filename.
    """
    if not file_path:
        return False
    path = PurePosixPath(file_path.replace("\\", "/"))

    patterns = [g for g in (globs or []) if g]
    if patterns:
        lowered = str(path).lower()
        name = path.name.lower()
        for pattern in patterns:
            lowered_pattern = pattern.lower()
            # fnmatch has no '**', so '**/contracts/**' cannot match a root-level
            # 'contracts/x.yaml' (nothing precedes the slash). Try the pattern
            # with its '**/' prefix stripped against the path too — that is the
            # root-level case — and against the bare filename for '**/.env*'.
            bare = (
                lowered_pattern[3:]
                if lowered_pattern.startswith("**/")
                else lowered_pattern
            )
            if (
                fnmatch(lowered, lowered_pattern)
                or fnmatch(lowered, bare)
                or fnmatch(name, bare)
            ):
                return True
        return False

    if _CONTRACT_DIRS.intersection(part.lower() for part in path.parts[:-1]):
        return True
    return bool(_CONTRACT_FILE_RE.match(path.name))


def _contract_query(file_path: str) -> str:
    """Turn a path into a search query: the filename plus its parent directories.

    'services/auth/openapi.yaml' → 'openapi auth services'. Crude on purpose —
    the peer corpus is small and the semantic index does the rest.
    """
    path = PurePosixPath(file_path.replace("\\", "/"))
    stem = path.stem or path.name
    parents = [p for p in path.parts[:-1] if p not in (".", "/", "")][-3:]
    tokens = [stem, *reversed(parents)]
    seen: list[str] = []
    for token in tokens:
        cleaned = re.sub(r"[^a-zA-Z0-9가-힣]+", " ", token).strip()
        if cleaned and cleaned not in seen:
            seen.append(cleaned)
    return " ".join(seen)[:200]


@router.post("/pre-tool-use")
async def pre_tool_use(
    payload: PreToolUsePayload,
    hook_service: HookService = Depends(get_hook_service),
) -> Response:
    """Inject peer-project memories before an edit to a contract surface.

    Fires only when the client configured peer projects AND the pending file
    matches a contract glob. Everything else is a no-op — the point is a rare,
    high-signal injection, not a standing recall surface (a permanent one is
    exactly what the earlier panel rejected as search pollution).
    """
    tool_name = (payload.tool_name or "").strip()
    if tool_name not in WRITE_TOOLS:
        return _ok(f"pre-tool-use: skip (non-write tool: {tool_name or 'none'})")

    # strict=False: peers come from a file in the user's repo, so a malformed id
    # is input, not a server fault. strict would raise ValueError here — outside
    # the try below — and a hook that 500s breaks this module's contract (every
    # handler returns 200 and degrades).
    peers = []
    for peer in (payload.peers or [])[:10]:
        canonical = normalize_project_id(peer, strict=False)
        if canonical and canonical not in peers:
            peers.append(canonical)
    if not peers:
        return _ok("pre-tool-use: skip (no peer projects configured)")

    file_path = (payload.file_path or "").strip()
    if not _is_contract_path(file_path, payload.globs):
        return _ok("pre-tool-use: skip (not a contract path)")

    project_id = _project_id(payload.cwd, payload.project_id)
    peers = [p for p in peers if p != project_id]
    if not peers:
        return _ok("pre-tool-use: skip (peer == current project)")

    ide_session_id = payload.session_id or ""
    client = _hook_client(payload)
    # Recorded whether or not anything is found: the firing count is half of the
    # kill-condition (globs that never fire mean the feature is dead weight).
    turn_index = await _record(
        hook_service,
        project_id=project_id,
        ide_session_id=ide_session_id,
        event_name="PreToolUse",
        client_type=client,
    )

    services = get_services()
    search_service = services.get("search_service")
    embedding_service = services.get("embedding_service")
    if (
        search_service is None
        or embedding_service is None
        or not embedding_service.is_ready
    ):
        return _ok("pre-tool-use: skip (search unavailable)")

    limit = int(os.getenv("MEM_MESH_CROSS_PROJECT_LIMIT", "3"))
    try:
        result = await search_service.search(
            query=_contract_query(file_path),
            project_ids=peers,
            limit=limit,
            search_mode="hybrid",
        )
        found = getattr(result, "results", None) or []
        if not found:
            return _ok("pre-tool-use: noop (no peer memories)")

        from app.core.services.recall import filter_injectable, render_memory_lines

        db = getattr(search_service, "db", None)
        injected = await filter_injectable(db, found[:limit])
        if not injected:
            return _ok("pre-tool-use: noop (all filtered)")

        bullets = await render_memory_lines(db, injected)
        header = (
            f"## Cross-project context — editing `{file_path}` "
            f"(peer: {', '.join(peers)})"
        )
        lines = [
            header,
            "",
            "This file is a contract surface. What the peer project recorded:",
            "",
            *bullets,
            "",
            "If the change alters a shared contract (API shape, env var, auth "
            "flow, port), it likely has to land on both sides.",
        ]
        if ide_session_id:
            await hook_service.record_injected(
                project_id=project_id,
                ide_session_id=ide_session_id,
                memory_ids=[getattr(r, "id", None) for r in injected],
                turn_index=turn_index or 0,
                injected_via="pre_tool_use",
            )
        return _context("PreToolUse", "\n".join(lines))
    except Exception as e:  # noqa: BLE001 — a hook must never raise into the caller
        logger.warning(f"pre-tool-use injection failed: {e}")
        return _ok("pre-tool-use: error (degraded)")


# ───────────────────────── PostToolUse ───────────────────────────


@router.post("/post-tool-use")
async def post_tool_use(
    payload: PostToolUsePayload,
    hook_service: HookService = Depends(get_hook_service),
) -> Response:
    """Record a write-signal so reminders fire on real edits, not on absence.

    Fired after every tool call (the client hook is matched to write tools, but
    we re-check server-side). Only file mutations are recorded; everything else
    is a no-op. The signal feeds :meth:`HookService.writes_since_save`, which
    gates the pin/save reminders in ``user_prompt_submit``.
    """
    tool_name = (payload.tool_name or "").strip()
    if tool_name not in WRITE_TOOLS:
        return _ok(f"post-tool-use: skip (non-write tool: {tool_name or 'none'})")

    ide_session_id = payload.session_id
    if not ide_session_id:
        return _ok("post-tool-use: skip (no session id)")

    project_id = _project_id(payload.cwd, payload.project_id)
    client = _hook_client(payload)
    try:
        await hook_service.record_write(
            project_id=project_id,
            ide_session_id=ide_session_id,
            tool_name=tool_name,
            client_type=client,
        )
    except Exception as e:  # noqa: BLE001 — a hook must never raise into the caller
        logger.warning(f"post-tool-use record failed: {e}")
        return _ok("post-tool-use: error (degraded)")

    return _ok(f"post-tool-use: recorded write ({tool_name})")


# ───────────────────────────── Stop ──────────────────────────────


@router.post("/stop")
async def stop(
    payload: StopPayload,
    background_tasks: BackgroundTasks,
    hook_service: HookService = Depends(get_hook_service),
) -> Response:
    """Keyword-matched structured save of the finished turn.

    The Q is paired from the event stream (the last recorded prompt for this
    session) so the saved memory keeps its question context without reading
    the transcript file. A short instruction also brings an excerpt of the
    answer it replies to.
    """
    if payload.stop_hook_active:
        return _ok("stop: skip (stop_hook_active)")

    message = payload.last_assistant_message or ""
    project_id = _project_id(payload.cwd, payload.project_id)
    ide_session_id = payload.session_id
    client = _hook_client(payload)
    source = _hook_source(payload)

    await _record(
        hook_service,
        project_id=project_id,
        ide_session_id=ide_session_id,
        event_name="Stop",
        client_type=client,
        assistant_message=message,
        client_fired_at=payload.hook_fired_at,
    )

    # Judge whether this session's injected memories were utilized (t9). Runs on
    # every Stop against the latest assistant message, before the save-gate
    # early-returns, so a short/keyword-less turn is still scored. judge_injected
    # swallows its own errors and touches only NULL rows; the call itself is
    # wrapped best-effort so a degraded/stub service can never break the Stop.
    if ide_session_id:
        try:
            await hook_service.judge_injected(ide_session_id, message)
        except Exception as e:  # noqa: BLE001 — a hook must never raise into the caller
            logger.warning(f"injected-memory judge call failed: {e}")

    if len(message) < _MIN_ANSWER_CHARS:
        return _ok("stop: skip (message too short)")
    if _save_marker_present(message):
        return _ok("stop: skip (already saved via MCP)")
    if _is_noise(message):
        return _ok("stop: skip (noise artifact)")

    category = match_category(message, os.getenv("MEM_MESH_HOOK_EXTRA_KEYWORDS", ""))
    if category not in _SAVE_CATEGORIES:
        return _ok(f"stop: skip (no keyword match: {category})")

    try:
        if await hook_service.reports_own_save(ide_session_id, project_id, message):
            return _ok("stop: skip (reports a memory saved via MCP this turn)")
    except Exception as e:  # noqa: BLE001 — a hook must never raise into the caller
        logger.warning(f"this-turn MCP save check failed: {e}")

    # Pair the question from the event stream. A noise-only question (task
    # notification / tool-use envelope) is dropped so it doesn't pollute the
    # saved memory; the answer is still kept on its own.
    question: Optional[str] = None
    if ide_session_id:
        try:
            question = await hook_service.get_last_prompt(
                ide_session_id, before=payload.hook_fired_at
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Q&A pairing failed: {e}")

    if question and len(question) >= _JOB_PROMPT_MIN_CHARS:
        try:
            others = await hook_service.count_other_sessions_with_prompt(
                project_id=project_id,
                prompt=question,
                exclude_session_id=ide_session_id,
                since=datetime.now(timezone.utc) - _JOB_PROMPT_WINDOW,
            )
        except Exception as e:  # noqa: BLE001 — a hook must never raise into the caller
            logger.warning(f"job-prompt repeat check failed: {e}")
            others = 0
        if others >= _JOB_PROMPT_MIN_OTHER_SESSIONS:
            return _ok(f"stop: skip (job prompt repeated in {others} other sessions)")

    content = message
    if question and not _is_noise(question):
        context = ""
        if ide_session_id and len(question.strip()) <= _SHORT_INSTRUCTION_MAX_CHARS:
            try:
                excerpt = _previous_answer_excerpt(
                    await hook_service.get_previous_answer(
                        ide_session_id, before=payload.hook_fired_at
                    )
                )
                if excerpt:
                    context = f"\n\n직전 답변: {excerpt}"
            except Exception as e:  # noqa: BLE001 — hooks must not break the session
                logger.warning(f"previous-answer lookup failed: {e}")
        content = f"Q: {question[:500]}{context}{_ANSWER_SPLIT}{message[:_MAX_CONTENT]}"

    background_tasks.add_task(
        _save_memory,
        project_id,
        content,
        category,
        tags=["auto-save", "keyword", category],
        source=source,
        client=client,
    )
    return _ok(f"stop: queued save as {category} (project={project_id})")


# ───────────────────────── SubagentStop ──────────────────────────


@router.post("/subagent-stop")
async def subagent_stop(
    payload: SubagentStopPayload,
    background_tasks: BackgroundTasks,
    hook_service: HookService = Depends(get_hook_service),
) -> Response:
    """Keyword-matched save of a notable subagent result."""
    if payload.stop_hook_active:
        return _ok("subagent-stop: skip (stop_hook_active)")

    message = payload.last_assistant_message or ""
    project_id = _project_id(payload.cwd, payload.project_id)
    client = _hook_client(payload)
    source = _hook_source(payload)

    await _record(
        hook_service,
        project_id=project_id,
        ide_session_id=payload.session_id,
        event_name="SubagentStop",
        client_type=client,
        assistant_message=message,
    )

    # Claude Code also fires SubagentStop, with no agent_type, for its own
    # internal agents: the idle recap (away_summary) and the compaction summary
    # ("<analysis>..."). Saving those duplicated the turn Stop already saved —
    # 2,029 "[unknown agent]" memories by 2026-10. Real subagents always carry
    # their type (Claude: general-purpose/Explore/fork, Codex: worker/default).
    agent_type = payload.agent_type
    if not agent_type:
        return _ok("subagent-stop: skip (no agent_type: host-internal agent)")

    min_len = rc.effective_int("hook_min_message_length")
    if len(message) < min_len:
        return _ok(f"subagent-stop: skip (message {len(message)} < {min_len} chars)")
    if _save_marker_present(message) or _is_noise(message):
        return _ok("subagent-stop: skip (save-marker or noise)")

    category = match_category(message, os.getenv("MEM_MESH_HOOK_EXTRA_KEYWORDS", ""))
    if category not in _SAVE_CATEGORIES:
        return _ok(f"subagent-stop: skip (no keyword match: {category})")

    background_tasks.add_task(
        _save_memory,
        project_id,
        f"[{agent_type} agent] {message}",
        category,
        tags=["auto-save", "subagent", category],
        source=source,
        client=client,
    )
    return _ok(f"subagent-stop: queued save as {category}")


# ───────────────────────── TaskCompleted ─────────────────────────


@router.post("/task-completed")
async def task_completed(
    payload: TaskCompletedPayload,
    background_tasks: BackgroundTasks,
    hook_service: HookService = Depends(get_hook_service),
) -> Response:
    """Save a completed team task to mem-mesh."""
    if not payload.task_subject:
        return _ok("task-completed: skip (no task subject)")

    project_id = _project_id(payload.cwd, payload.project_id)
    client = _hook_client(payload)
    source = _hook_source(payload)

    await _record(
        hook_service,
        project_id=project_id,
        ide_session_id=payload.session_id,
        event_name="TaskCompleted",
        client_type=client,
    )

    lines = [f"## Task Completed: {payload.task_subject}"]
    if payload.task_description:
        lines.append(f"\n{payload.task_description}")
    if payload.teammate_name:
        lines.append(f"\nCompleted by: {payload.teammate_name}")

    background_tasks.add_task(
        _save_memory,
        project_id,
        "\n".join(lines)[:5000],
        "task",
        tags=["auto-save", "task-completed"],
        source=source,
        client=client,
    )
    return _ok("task-completed: queued save")
