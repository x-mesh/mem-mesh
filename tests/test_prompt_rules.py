"""Prompt rule renderer contracts."""

import re
import subprocess
import sys
from pathlib import Path

import pytest

import app.cli.install_hooks as install_hooks
import app.cli.main as cli_main
from app.cli.install_hooks import _sync_claude_rules
from app.cli.prompts.behaviors import (
    PROMPT_CONTENT_HASH,
    PROMPT_VERSION,
    compute_content_hash,
)
from app.cli.prompts.renderers import render_claude_project_rules, render_rules_text

HANGUL_RE = re.compile(r"[\uac00-\ud7a3]")


def assert_no_hangul(text: str) -> None:
    assert HANGUL_RE.search(text) is None


def test_rules_text_includes_pin_gate_contract() -> None:
    text = render_rules_text("demo-project")

    assert "Pin Gate" in text
    assert "Pin created: <id>" in text
    assert 'project_id="demo-project"' in text
    assert_no_hangul(text)


def test_rules_ask_for_a_marker_only_when_a_pin_is_created() -> None:
    """A "No pin created" line on every pin-less answer is noise, not a signal."""
    from pathlib import Path

    rules = render_rules_text("demo-project")
    block = render_claude_project_rules("demo-project")
    web_rules = Path(__file__).resolve().parents[1] / "app" / "web" / "rules"
    docs = [
        (web_rules / name).read_text(encoding="utf-8")
        for name in ("DEFAULT_PROMPT.md", "modules/core.md", "modules/pins.md")
    ]

    for text in (rules, block, *docs):
        assert "Pin created: <id>" in text
        assert "No pin created" not in text
        assert "exactly one" not in text


def test_managed_block_session_gate_agrees_with_the_session_rule() -> None:
    """The gate and core rule 2 sit in one block and must not disagree.

    The gate said "call session_resume at session start" while rule 2 said the
    hook already resumed the session and not to call it.
    """
    block = render_claude_project_rules("demo-project")
    gate = next(
        line for line in block.splitlines() if line.startswith("1. Session Gate")
    )

    assert "at session start" not in gate
    assert "only when" in gate
    assert 'session_resume(project_id="demo-project", expand="smart")' in gate
    assert "Do NOT call session_resume just to fetch them" in block


def test_rules_keep_unfinished_pins_in_progress() -> None:
    rules = render_rules_text("demo-project")
    block = render_claude_project_rules("demo-project")

    for text in (rules, block):
        assert "never complete" in text
        assert "in_progress" in text
    assert "do not leave an active pin before the final response" not in rules
    assert "before the final response" not in block


def test_claude_project_rules_render_managed_block() -> None:
    text = render_claude_project_rules("demo-project")

    assert f"<!-- mem-mesh-hooks:BEGIN v{PROMPT_VERSION} -->" in text
    assert f"<!-- mem-mesh-hooks:END v{PROMPT_VERSION} -->" in text
    assert "mem-mesh hooks sync-project --target claude" in text
    assert 'session_resume(project_id="demo-project", expand="smart")' in text
    assert "pin_complete" in text
    assert_no_hangul(text)


def test_sync_claude_rules_preserves_existing_content(tmp_path: Path) -> None:
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text("# Existing Rules\n\nKeep this section.\n", encoding="utf-8")

    _sync_claude_rules(tmp_path, "demo-project")
    first = claude_md.read_text(encoding="utf-8")

    assert "# Existing Rules" in first
    assert "Keep this section." in first
    assert first.count("mem-mesh-hooks:BEGIN") == 1
    assert "demo-project" in first

    _sync_claude_rules(tmp_path, "other-project")
    second = claude_md.read_text(encoding="utf-8")

    assert "# Existing Rules" in second
    assert "Keep this section." in second
    assert second.count("mem-mesh-hooks:BEGIN") == 1
    assert "other-project" in second
    assert "demo-project" not in second


def test_mem_mesh_hooks_rules_prints_plain_rules(capsys) -> None:
    cli_main.main(["hooks", "rules", "--project-id", "demo-project"])

    assert capsys.readouterr().out == render_rules_text("demo-project") + "\n"


def test_mem_mesh_hooks_rules_prints_claude_block(capsys) -> None:
    cli_main.main(
        ["hooks", "rules", "--project-id", "demo-project", "--format", "claude"]
    )

    assert capsys.readouterr().out == render_claude_project_rules("demo-project") + "\n"


def test_standalone_hooks_rules_prints_plain_rules(capsys) -> None:
    install_hooks.main(["rules", "--project-id", "demo-project"])

    assert capsys.readouterr().out == render_rules_text("demo-project") + "\n"


def test_local_cli_hooks_rules_omits_version_banner() -> None:
    repo_root = Path(__file__).resolve().parents[1]

    result = subprocess.run(
        [
            sys.executable,
            "local_cli.py",
            "hooks",
            "rules",
            "--project-id",
            "demo-project",
        ],
        cwd=repo_root,
        text=True,
        capture_output=True,
        check=True,
    )

    assert result.stdout == render_rules_text("demo-project") + "\n"


def test_dashboard_hook_rules_render_matches_cli_plain() -> None:
    from app.web.dashboard.routes import _render_hook_rules

    payload = _render_hook_rules("DemoProject", "plain")

    assert payload["source"] == "mem-mesh-hooks"
    assert payload["prompt_version"] == PROMPT_VERSION
    assert payload["project_id"] == "demo-project"
    assert payload["content"] == render_rules_text("demo-project")


def test_dashboard_hook_rules_render_matches_cli_claude() -> None:
    from app.web.dashboard.routes import _render_hook_rules

    payload = _render_hook_rules("demo-project", "claude")

    assert payload["format"] == "claude"
    assert payload["content"] == render_claude_project_rules("demo-project")


def test_dashboard_hook_rules_render_rejects_unknown_format() -> None:
    from app.web.dashboard.routes import _render_hook_rules

    with pytest.raises(ValueError, match="format"):
        _render_hook_rules("demo-project", "cursor")


def test_prompt_content_hash_guards_rule_drift() -> None:
    """Drift guard: a change to the canonical rule content must be deliberate.

    If this fails, CORE_RULES / SAVE_CRITERIA / PIN_CRITERIA / SESSION_CONFIG
    changed without refreshing the pinned fingerprint. Decide:
      - intended   -> bump PROMPT_VERSION and set PROMPT_CONTENT_HASH to the new value
      - accidental -> revert the edit
    """
    current = compute_content_hash()
    assert current == PROMPT_CONTENT_HASH, (
        "Prompt rule content drifted from PROMPT_CONTENT_HASH. If intended, bump "
        f"PROMPT_VERSION (now {PROMPT_VERSION}) and set "
        f'PROMPT_CONTENT_HASH = "{current}".'
    )
