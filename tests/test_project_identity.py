import json
import shutil
import subprocess
from pathlib import Path

import pytest

from app.cli.project_identity import GIT_CONFIG_KEY, cmd_init, resolved_project_identity
from app.cli.prompts.renderers import (
    render_kiro_auto_create_pin,
    render_kiro_auto_save,
    render_kiro_load_context,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def _git(args: list[str], cwd: Path) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _init_repo(path: Path) -> None:
    path.mkdir()
    _git(["init", "-q"], path)


def test_init_defaults_to_git_root_basename(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    repo = tmp_path / "MyProject"
    _init_repo(repo)
    monkeypatch.chdir(repo)

    assert cmd_init(yes=True) == 0

    assert _git(["config", "--local", "--get", GIT_CONFIG_KEY], repo) == "my-project"
    out = capsys.readouterr().out
    assert "Project ID: my-project" in out
    assert f"Stored: git config {GIT_CONFIG_KEY}" in out


def _add_linked_worktree(repo: Path, worktree: Path) -> None:
    _git(
        ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q"]
        + ["--allow-empty", "-m", "init"],
        repo,
    )
    worktree.parent.mkdir(parents=True, exist_ok=True)
    _git(["worktree", "add", "-q", "-b", "fix/x", str(worktree)], repo)


def test_resolved_identity_in_linked_worktree_uses_repo_name(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("MEM_MESH_PROJECT_ID", raising=False)
    repo = tmp_path / "MyProject"
    _init_repo(repo)
    worktree = tmp_path / ".gk" / "worktree" / "MyProject" / "fix" / "x"
    _add_linked_worktree(repo, worktree)
    monkeypatch.chdir(worktree)

    identity = resolved_project_identity()

    assert identity.project_id == "my-project"
    assert identity.source == "fallback"


def test_init_from_cwd_overrides_existing_git_config(
    tmp_path: Path, monkeypatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    nested = repo / "Feature Work"
    nested.mkdir()
    _git(["config", "--local", GIT_CONFIG_KEY, "canonical"], repo)
    monkeypatch.chdir(nested)

    assert cmd_init(yes=True, from_cwd=True) == 0

    assert _git(["config", "--local", "--get", GIT_CONFIG_KEY], repo) == "feature-work"


def test_init_uses_explicit_project_id(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.chdir(repo)

    assert cmd_init(project_id="Explicit_Project", yes=True) == 0

    assert (
        _git(["config", "--local", "--get", GIT_CONFIG_KEY], repo) == "explicit-project"
    )


def test_init_refreshes_existing_kiro_behavior_hooks(
    tmp_path: Path, monkeypatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    hooks_dir = repo / ".kiro" / "hooks"
    hooks_dir.mkdir(parents=True)
    managed_hooks = {
        "auto-save-conversations.kiro.hook": render_kiro_auto_save,
        "auto-create-pin-on-task.kiro.hook": render_kiro_auto_create_pin,
        "load-project-context.kiro.hook": render_kiro_load_context,
    }
    for filename in managed_hooks:
        (hooks_dir / filename).write_text("stale\n", encoding="utf-8")
    manual = hooks_dir / "manual-review.kiro.hook"
    manual.write_text("manual\n", encoding="utf-8")
    monkeypatch.chdir(repo)

    assert cmd_init(project_id="renamed-project", yes=True) == 0

    for filename, renderer in managed_hooks.items():
        assert json.loads(
            (hooks_dir / filename).read_text(encoding="utf-8")
        ) == renderer("renamed-project")
    assert manual.read_text(encoding="utf-8") == "manual\n"


def test_init_outside_git_writes_project_file(tmp_path: Path, monkeypatch) -> None:
    project = tmp_path / "Plain Project"
    project.mkdir()
    monkeypatch.chdir(project)

    assert cmd_init(yes=True) == 0

    assert (project / ".mem-mesh" / "project-id").read_text(encoding="utf-8") == (
        "plain-project\n"
    )


def test_init_show_reports_effective_resolution_json(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _git(["config", "--local", GIT_CONFIG_KEY, "configured-project"], repo)
    monkeypatch.chdir(repo)

    assert cmd_init(show=True, json_mode=True) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "project_id": "configured-project",
        "source": "git config",
        "configured": True,
    }


def test_resolved_project_identity_prefers_env(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _git(["config", "--local", GIT_CONFIG_KEY, "configured-project"], repo)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("MEM_MESH_PROJECT_ID", "Env Project")

    identity = resolved_project_identity()

    assert identity.project_id == "env-project"
    assert identity.source == "env"


def _make_submodule_linked_worktree(tmp_path: Path) -> Path:
    sub = tmp_path / "subsrc"
    _init_repo(sub)
    _git(
        ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q"]
        + ["--allow-empty", "-m", "init"],
        sub,
    )
    parent = tmp_path / "super"
    _init_repo(parent)
    _git(
        ["-c", "protocol.file.allow=always", "submodule", "add", "-q"]
        + [str(sub), "MySub"],
        parent,
    )
    worktree = tmp_path / "wt" / "fix-branch"
    worktree.parent.mkdir()
    _git(["worktree", "add", "-q", "-b", "fix/x", str(worktree)], parent / "MySub")
    return worktree


def test_resolved_identity_in_submodule_linked_worktree_uses_submodule_name(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("MEM_MESH_PROJECT_ID", raising=False)
    worktree = _make_submodule_linked_worktree(tmp_path)
    monkeypatch.chdir(worktree)

    assert resolved_project_identity().project_id == "my-sub"
