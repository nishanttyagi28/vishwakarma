"""Worktree isolation + PR bundle tests (V2-001), using real temp git repos."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from forge.chief import ChiefEngineer, Roadmap, TaskSpec
from forge.cli import EXIT_ERROR, execute_result
from forge.config import load_config
from forge.journal import DecisionJournal
from forge.ledger import APPROVED, BLOCKED_HUMAN, KIND_WORKTREE, TaskLedger
from forge.model.fake import FakeModel
from forge.permissions import PermissionChecker
from forge.prompting import PromptRegistry
from forge.worktree import (
    WorktreeError,
    WorktreeManager,
    _parse_legacy_merge_tree,
    validate_ref,
    validate_task_id,
)
from tests.test_chief import (
    WS,
    build_grants,
    pa_script,
    reviewer_script,
    specialist_script,
)

CHECK_CALC_GATE = (
    '{python} -c "import pathlib,sys; '
    "sys.exit(0 if pathlib.Path('src/calc.py').exists() else 1)\""
)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        shell=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.returncode == 0, f"git {args} failed: {proc.stdout} {proc.stderr}"
    return proc


def _init_git(repo: Path) -> None:
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial commit")


def _init_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    (repo / ".gitignore").write_text(".forge/\n", encoding="utf-8", newline="\n")
    (repo / "README.md").write_text("hello\n", encoding="utf-8", newline="\n")
    _init_git(repo)
    return repo


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")


def _make_env(
    tmp_path: Path,
    *,
    worktree_isolation: bool = False,
    git: bool = True,
    gate_command: str | None = None,
    grants: dict | None = None,
    extra_workspaces: dict[str, Path] | None = None,
) -> dict:
    root = tmp_path / WS
    (root / "docs").mkdir(parents=True)
    _write(root / "docs" / "SPEC.md", "feat: calc add\n")
    if git:
        _write(root / ".gitignore", ".forge/\n")
        _init_git(root)
    workspace_paths = {WS: str(root)}
    if extra_workspaces:
        workspace_paths.update(
            {name: str(path) for name, path in extra_workspaces.items()}
        )
    config_path = tmp_path / "forge.yaml"
    config_data = {
        "org": "T",
        "version": "0.0.0",
        "workspaces": workspace_paths,
        "model": {"default": "m", "lightweight": "m"},
        "limits": {
            "max_steps_per_run": 12,
            "max_revisions_per_task": 1,
            "max_retries_per_run": 1,
        },
        "gates": {
            WS: [{
                "name": "check-calc",
                "command": gate_command or '{python} -c "print(1)"',
                "workspace": WS,
            }]
        },
    }
    config_path.write_text(yaml.safe_dump(config_data), encoding="utf-8")
    config = load_config(config_path)
    active_grants = grants or build_grants()
    checker = PermissionChecker(active_grants, workspace_paths)
    db_path = tmp_path / "forge.sqlite3"
    ledger = TaskLedger(db_path, max_revisions=1)
    registry = PromptRegistry(tmp_path / "prompts.db", max_revisions=2)
    journal = DecisionJournal(tmp_path / "journal.db")
    models = {"prompt_architect": FakeModel(pa_script())}
    chief = ChiefEngineer(
        config, ledger, registry, journal, checker, models,
        transcript_dir=tmp_path / "runs", max_steps_per_run=12,
        worktree_isolation=worktree_isolation,
    )
    return {
        "chief": chief,
        "ledger": ledger,
        "registry": registry,
        "journal": journal,
        "config": config,
        "models": models,
        "root": root,
        "config_path": config_path,
        "db_path": db_path,
    }


def _spec(task_id: str) -> TaskSpec:
    return TaskSpec(
        id=task_id, title=f"implement {task_id}", role="backend",
        scope="src/", exclusions="no frontend files", acceptance="gates pass",
    )


# --- WorktreeManager unit tests -------------------------------------------------


def test_create_worktree_branch_and_cleanup(tmp_path):
    repo = _init_repo(tmp_path)
    manager = WorktreeManager(repo)
    handle = manager.create("T-1")
    assert handle.task_id == "T-1"
    assert handle.branch == "forge/task-T-1"
    assert handle.repo_root == repo.resolve()
    assert handle.path == manager.worktree_path("T-1")
    assert handle.path == (repo / ".forge" / "worktrees" / "T-1").resolve()
    assert handle.path.is_dir()
    assert (handle.path / "README.md").read_text(encoding="utf-8") == "hello\n"
    assert manager.branch_name("T-1") == "forge/task-T-1"
    listing = _git(repo, "worktree", "list", "--porcelain").stdout
    assert str(handle.path).replace("\\", "/") in listing.replace("\\", "/")

    manager.cleanup("T-1")
    assert not handle.path.exists()
    # branch kept by default, cleanup is idempotent
    assert "forge/task-T-1" in _git(repo, "branch", "--list", "forge/task-T-1").stdout
    manager.cleanup("T-1")

    # branch still exists, so re-creating the same task is refused
    with pytest.raises(WorktreeError, match="branch"):
        manager.create("T-1")

    # delete_branch removes it and is also idempotent
    manager.cleanup("T-1", delete_branch=True)
    assert _git(repo, "branch", "--list", "forge/task-T-1").stdout.strip() == ""
    manager.cleanup("T-1", delete_branch=True)
    manager.cleanup("does-not-exist", delete_branch=True)


def test_cleanup_handles_manually_removed_worktree_directory(tmp_path):
    repo = _init_repo(tmp_path)
    manager = WorktreeManager(repo)
    handle = manager.create("T-2")
    shutil.rmtree(handle.path)
    manager.cleanup("T-2", delete_branch=True)
    assert not handle.path.exists()
    assert _git(repo, "branch", "--list", "forge/task-T-2").stdout.strip() == ""


def test_custom_worktrees_directory_is_configurable(tmp_path):
    repo = _init_repo(tmp_path)
    custom = tmp_path / "outside-worktrees"
    manager = WorktreeManager(repo, worktrees_dir=custom)
    handle = manager.create("C-1")
    assert handle.path == (custom / "C-1").resolve()
    assert handle.path.is_dir()
    manager.cleanup("C-1", delete_branch=True)


@pytest.mark.parametrize(
    "bad_id",
    [
        "",
        "has space",
        "path/sep",
        "path\\sep",
        "../escape",
        "a..b",
        "-leading",
        "a;b",
        "a&b",
        "a|b",
        "a$b",
        "a`b",
        "a\nb",
        "a:b",
        "a.b~",
        "a@b",
    ],
)
def test_invalid_task_ids_are_rejected_before_git(tmp_path, bad_id):
    repo = _init_repo(tmp_path)
    manager = WorktreeManager(repo)
    with pytest.raises(WorktreeError):
        validate_task_id(bad_id)
    with pytest.raises(WorktreeError):
        manager.create(bad_id)
    with pytest.raises(WorktreeError):
        manager.cleanup(bad_id)
    with pytest.raises(WorktreeError):
        manager.diff_summary(bad_id)
    with pytest.raises(WorktreeError):
        manager.check_conflicts(bad_id)


@pytest.mark.parametrize(
    "bad_ref",
    ["", "has space", "refs/heads/main", "a\\b", "../x", "-bad", "a;b", "HEAD~1", "a..b"],
)
def test_invalid_refs_are_rejected(tmp_path, bad_ref):
    repo = _init_repo(tmp_path)
    manager = WorktreeManager(repo)
    with pytest.raises(WorktreeError):
        validate_ref(bad_ref)
    with pytest.raises(WorktreeError):
        manager.create("R-1", base_ref=bad_ref)


def test_create_errors_for_non_repo_existing_worktree_and_unknown_ref(tmp_path):
    not_repo = tmp_path / "not-a-repo"
    not_repo.mkdir()
    with pytest.raises(WorktreeError, match="not a git repository"):
        WorktreeManager(not_repo).create("T-1")
    with pytest.raises(WorktreeError, match="not a git repository"):
        WorktreeManager(tmp_path / "missing").create("T-1")

    repo = _init_repo(tmp_path)
    manager = WorktreeManager(repo)
    with pytest.raises(WorktreeError, match="unknown git ref"):
        manager.create("T-1", base_ref="no-such-ref")

    handle = manager.create("T-1")
    with pytest.raises(WorktreeError, match="already exists"):
        manager.create("T-1")
    assert handle.path.exists()

    manual = repo / ".forge" / "worktrees" / "manual"
    manual.mkdir(parents=True)
    with pytest.raises(WorktreeError, match="already exists"):
        manager.create("manual")


def test_diff_summary_includes_uncommitted_and_untracked_without_main_mutation(
    tmp_path,
):
    repo = _init_repo(tmp_path)
    manager = WorktreeManager(repo)
    handle = manager.create("D-1")
    _write(handle.path / "README.md", "hello\nworld\n")
    _write(handle.path / "src" / "new.py", "a = 1\nb = 2\n")

    summary = manager.diff_summary("D-1")
    assert set(summary.files_changed) == {"README.md", "src/new.py"}
    assert summary.insertions == 3
    assert summary.deletions == 0
    assert "+world" in summary.unified_diff
    assert "+a = 1" in summary.unified_diff
    assert summary.base_commit

    # main tree and its index are untouched
    assert (repo / "README.md").read_text(encoding="utf-8") == "hello\n"
    assert not (repo / "src").exists()
    assert _git(repo, "status", "--porcelain").stdout.strip() == ""
    assert _git(repo, "diff", "--cached", "--name-only").stdout.strip() == ""
    manager.cleanup("D-1", delete_branch=True)


def test_diff_summary_includes_committed_branch_changes(tmp_path):
    repo = _init_repo(tmp_path)
    manager = WorktreeManager(repo)
    handle = manager.create("D-2")
    _write(handle.path / "committed.txt", "one\ntwo\n")
    _git(handle.path, "add", "committed.txt")
    _git(handle.path, "commit", "-m", "task commit")
    _write(handle.path / "README.md", "hello\tchanged\n")

    summary = manager.diff_summary("D-2")
    assert set(summary.files_changed) == {"committed.txt", "README.md"}
    assert summary.insertions == 3
    assert summary.deletions == 1
    assert "committed.txt" in summary.unified_diff
    manager.cleanup("D-2", delete_branch=True)


def test_dirty_main_tree_is_preserved(tmp_path):
    repo = _init_repo(tmp_path)
    _write(repo / "README.md", "dirty main tree\n")
    manager = WorktreeManager(repo)
    handle = manager.create("DIRTY-1")
    # worktree is based on HEAD, not the main working tree's dirty content
    assert (handle.path / "README.md").read_text(encoding="utf-8") == "hello\n"
    _write(handle.path / "README.md", "task edit\n")
    summary = manager.diff_summary("DIRTY-1")
    assert summary.insertions == 1 and summary.deletions == 1
    assert (repo / "README.md").read_text(encoding="utf-8") == "dirty main tree\n"
    status = _git(repo, "status", "--porcelain").stdout
    assert "README.md" in status
    assert ".forge" not in status
    manager.cleanup("DIRTY-1", delete_branch=True)
    assert (repo / "README.md").read_text(encoding="utf-8") == "dirty main tree\n"


def test_diff_summary_errors_for_missing_worktree_and_unknown_base(tmp_path):
    repo = _init_repo(tmp_path)
    manager = WorktreeManager(repo)
    with pytest.raises(WorktreeError, match="does not exist"):
        manager.diff_summary("NOPE")
    manager.create("D-3")
    with pytest.raises(WorktreeError, match="unknown git ref"):
        manager.diff_summary("D-3", base_ref="missing-ref")
    manager.cleanup("D-3", delete_branch=True)


def test_conflict_detection_divergent_changes_without_main_mutation(tmp_path):
    repo = _init_repo(tmp_path)
    _write(repo / "app.txt", "base\n")
    _git(repo, "add", "app.txt")
    _git(repo, "commit", "-m", "add app")
    manager = WorktreeManager(repo)
    handle = manager.create("C-1")
    _write(handle.path / "app.txt", "task change\n")
    _git(handle.path, "add", "app.txt")
    _git(handle.path, "commit", "-m", "task changes app")

    _write(repo / "app.txt", "main change\n")
    _git(repo, "add", "app.txt")
    _git(repo, "commit", "-m", "main changes app")

    head_before = _git(repo, "rev-parse", "HEAD").stdout.strip()
    status_before = _git(repo, "status", "--porcelain").stdout
    content_before = (repo / "app.txt").read_text(encoding="utf-8")
    index_before = _git(repo, "diff", "--cached", "--name-only").stdout

    result = manager.check_conflicts("C-1")
    assert result.has_conflicts is True
    assert "app.txt" in result.conflicting_files
    assert "CONFLICT" in result.detail or "app.txt" in result.detail

    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == head_before
    assert _git(repo, "status", "--porcelain").stdout == status_before
    assert (repo / "app.txt").read_text(encoding="utf-8") == content_before
    assert _git(repo, "diff", "--cached", "--name-only").stdout == index_before
    assert (repo / "app.txt").read_text(encoding="utf-8") == "main change\n"

    # legacy fallback parser/method also detects the same conflict
    target_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    legacy = manager._legacy_conflicts(target_sha, "forge/task-C-1")
    assert legacy.has_conflicts is True
    assert "app.txt" in legacy.conflicting_files
    manager.cleanup("C-1", delete_branch=True)


def test_conflict_detection_no_conflict_and_errors(tmp_path):
    repo = _init_repo(tmp_path)
    manager = WorktreeManager(repo)
    with pytest.raises(WorktreeError, match="task branch"):
        manager.check_conflicts("MISSING")
    handle = manager.create("C-2")
    _write(handle.path / "task-only.txt", "task\n")
    _git(handle.path, "add", "task-only.txt")
    _git(handle.path, "commit", "-m", "task adds file")
    _write(repo / "main-only.txt", "main\n")
    _git(repo, "add", "main-only.txt")
    _git(repo, "commit", "-m", "main adds other file")

    result = manager.check_conflicts("C-2")
    assert result.has_conflicts is False
    assert result.conflicting_files == []
    with pytest.raises(WorktreeError, match="unknown git ref"):
        manager.check_conflicts("C-2", target_ref="no-such-ref")
    manager.cleanup("C-2", delete_branch=True)


def test_conflict_detection_includes_uncommitted_worktree_edits(tmp_path):
    repo = _init_repo(tmp_path)
    _write(repo / "app.txt", "base\n")
    _git(repo, "add", "app.txt")
    _git(repo, "commit", "-m", "add app")
    manager = WorktreeManager(repo)
    handle = manager.create("C-U1")
    _write(handle.path / "app.txt", "task uncommitted change\n")
    _write(handle.path / "untracked.txt", "new file\n")

    _write(repo / "app.txt", "main change\n")
    _git(repo, "add", "app.txt")
    _git(repo, "commit", "-m", "main changes app")

    main_head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    main_status = _git(repo, "status", "--porcelain").stdout
    main_index = _git(repo, "diff", "--cached", "--name-only").stdout
    main_content = (repo / "app.txt").read_text(encoding="utf-8")
    branch_tip = _git(repo, "rev-parse", "forge/task-C-U1").stdout.strip()
    worktree_status = _git(handle.path, "status", "--porcelain").stdout
    worktree_index = _git(
        handle.path, "diff", "--cached", "--name-only"
    ).stdout
    worktree_content = (handle.path / "app.txt").read_text(encoding="utf-8")

    result = manager.check_conflicts("C-U1")
    assert result.has_conflicts is True
    assert "app.txt" in result.conflicting_files

    # main tree, main index and HEAD are untouched
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == main_head
    assert _git(repo, "status", "--porcelain").stdout == main_status
    assert _git(repo, "diff", "--cached", "--name-only").stdout == main_index
    assert (repo / "app.txt").read_text(encoding="utf-8") == main_content
    # task branch tip is untouched (still no task commit)
    assert _git(repo, "rev-parse", "forge/task-C-U1").stdout.strip() == branch_tip
    # worktree index and files are untouched
    assert _git(handle.path, "status", "--porcelain").stdout == worktree_status
    assert _git(handle.path, "diff", "--cached", "--name-only").stdout == worktree_index
    assert (handle.path / "app.txt").read_text(encoding="utf-8") == worktree_content
    manager.cleanup("C-U1", delete_branch=True)


def test_conflict_detection_ignores_non_conflicting_uncommitted_edits(tmp_path):
    repo = _init_repo(tmp_path)
    _write(repo / "app.txt", "line1\nline2\nline3\n")
    _git(repo, "add", "app.txt")
    _git(repo, "commit", "-m", "add app")
    manager = WorktreeManager(repo)
    handle = manager.create("C-U2")
    _write(handle.path / "app.txt", "task-line1\nline2\nline3\n")
    _write(handle.path / "untracked.txt", "hello\n")

    _write(repo / "other.txt", "main\n")
    _git(repo, "add", "other.txt")
    _git(repo, "commit", "-m", "main adds other file")

    result = manager.check_conflicts("C-U2")
    assert result.has_conflicts is False
    assert result.conflicting_files == []
    assert _git(repo, "status", "--porcelain").stdout == ""
    manager.cleanup("C-U2", delete_branch=True)


def test_conflict_detection_falls_back_to_branch_when_worktree_missing(tmp_path):
    repo = _init_repo(tmp_path)
    _write(repo / "app.txt", "base\n")
    _git(repo, "add", "app.txt")
    _git(repo, "commit", "-m", "add app")
    manager = WorktreeManager(repo)
    handle = manager.create("C-U3")
    _write(handle.path / "app.txt", "task change\n")
    _git(handle.path, "add", "app.txt")
    _git(handle.path, "commit", "-m", "task changes app")
    manager.cleanup("C-U3")

    _write(repo / "app.txt", "main change\n")
    _git(repo, "add", "app.txt")
    _git(repo, "commit", "-m", "main changes app")

    result = manager.check_conflicts("C-U3")
    assert result.has_conflicts is True
    assert "app.txt" in result.conflicting_files
    manager.cleanup("C-U3", delete_branch=True)


def test_merge_tree_parsers_handle_edge_cases():
    legacy = (
        "changed in both\n"
        "  base   100644 df967b96a579e45a18b8251732d16804b2e56a55 f.txt\n"
        "  our    100644 ba2906d0666cf726c7eaadd2cd3db615dedfdf3a f.txt\n"
        "  their  100644 f1b4bf686ec09d39b46b118a0786bc7d8c7ef309 f.txt\n"
        "@@ -1 +1,5 @@\n"
        "+<<<<<<< .our\n"
        " main\n"
        "+=======\n"
        "+task\n"
        "+>>>>>>> .their\n"
    )
    assert _parse_legacy_merge_tree(legacy) == ["f.txt"]
    assert _parse_legacy_merge_tree(
        "changed in both\n  our 100644 aaa x.txt\n  their 100644 bbb x.txt\n"
    ) == []
    assert WorktreeManager._parse_modern_merge_tree("treeoid\n") == []
    assert WorktreeManager._parse_modern_merge_tree(
        "treeoid\n\nCONFLICT (content): Merge conflict in a.txt\n"
    ) == ["a.txt"]


# --- ChiefEngineer worktree isolation integration -------------------------------


def test_chief_isolated_sequential_task_uses_worktree(tmp_path):
    ctx = _make_env(tmp_path, worktree_isolation=True, gate_command=CHECK_CALC_GATE)
    chief, ledger, models, root = (
        ctx["chief"], ctx["ledger"], ctx["models"], ctx["root"]
    )
    models["backend"] = FakeModel(specialist_script())
    models["qa"] = FakeModel(reviewer_script("CLEAN"))

    outcomes = chief.run_roadmap(Roadmap(tasks=[_spec("T-1")]))
    assert outcomes[0].status == APPROVED
    assert not (root / "src" / "calc.py").exists()
    worktree = root / ".forge" / "worktrees" / "T-1"
    assert (worktree / "src" / "calc.py").read_text(encoding="utf-8") == (
        "def add(a, b):\n    return a + b\n"
    )
    assert _git(root, "status", "--porcelain").stdout.strip() == ""
    assert "forge/task-T-1" in _git(root, "branch", "--list", "forge/task-T-1").stdout

    handoffs = ledger.handoffs_for("T-1")
    worktree_events = [h for h in handoffs if h.kind == KIND_WORKTREE]
    create = [h for h in worktree_events if h.detail.get("action") == "create"]
    assert create and create[0].detail["branch"] == "forge/task-T-1"
    assert create[0].detail["worktree_path"] == str(worktree.resolve())
    updates = [h for h in worktree_events if h.detail.get("action") == "update"]
    assert updates
    meta = updates[-1].detail
    assert meta["branch"] == "forge/task-T-1"
    assert meta["files_changed"] == ["src/calc.py"]
    assert meta["insertions"] == 2
    assert meta["deletions"] == 0
    assert meta["has_conflicts"] is False
    assert meta["repo_root"] == str(root.resolve())
    # handoff chain remains a connected parent chain
    for previous, following in zip(handoffs, handoffs[1:], strict=False):
        assert following.parent_id == previous.id

    WorktreeManager(root).cleanup("T-1", delete_branch=True)


def test_chief_isolated_remaps_nested_and_preserves_outside_workspaces(tmp_path):
    root = tmp_path / WS
    outside = tmp_path / "returnproof"
    grants = build_grants()
    grants["backend"].fs.read.append("smoke:")
    grants["backend"].fs.write.append("smoke:")
    ctx = _make_env(
        tmp_path,
        worktree_isolation=True,
        gate_command=CHECK_CALC_GATE,
        grants=grants,
        extra_workspaces={"smoke": root / "fixtures" / "smoke", "outside": outside},
    )
    chief, models, root = ctx["chief"], ctx["models"], ctx["root"]

    manager = WorktreeManager(root)
    probe = manager.create("MAP-1")
    try:
        _checker, mapping = chief._workspace_context(probe)
    finally:
        manager.cleanup("MAP-1", delete_branch=True)
    assert mapping[WS] == str(probe.path.resolve())
    assert mapping["smoke"] == str(
        (probe.path / "fixtures" / "smoke").resolve()
    )
    assert mapping["outside"] == str(outside.resolve())

    src_write = json.dumps({
        "thought": "write calc",
        "action": {"tool": "fs.write", "args": {
            "path": f"{WS}:src/calc.py",
            "content": "def add(a, b):\n    return a + b\n",
        }},
    })
    smoke_write = json.dumps({
        "thought": "write smoke",
        "action": {"tool": "fs.write", "args": {
            "path": "smoke:solution.py",
            "content": "def add(a, b):\n    return a + b\n",
        }},
    })
    final = json.dumps({
        "thought": "done",
        "final": {
            "summary": "implemented", "files_changed": [f"{WS}:src/calc.py"],
            "tests_run": [], "self_assessment": "ok", "open_issues": [],
        },
    })
    models["backend"] = FakeModel([src_write, smoke_write, final])
    models["qa"] = FakeModel(reviewer_script("CLEAN"))

    outcomes = chief.run_roadmap(Roadmap(tasks=[_spec("WS-MAP")]))
    assert outcomes[0].status == APPROVED
    worktree = root / ".forge" / "worktrees" / "WS-MAP"
    assert (worktree / "fixtures" / "smoke" / "solution.py").read_text(
        encoding="utf-8"
    ) == "def add(a, b):\n    return a + b\n"
    assert not (root / "fixtures" / "smoke" / "solution.py").exists()
    assert _git(root, "status", "--porcelain").stdout.strip() == ""
    WorktreeManager(root).cleanup("WS-MAP", delete_branch=True)


def test_chief_isolated_parallel_roadmap_runs_per_task_worktrees(tmp_path):
    ctx = _make_env(tmp_path, worktree_isolation=True, gate_command=CHECK_CALC_GATE)
    chief, ledger, root, config = (
        ctx["chief"], ctx["ledger"], ctx["root"], ctx["config"]
    )
    config.limits.max_parallel_workers = 2

    def factory(_task_id: str):
        return {
            "prompt_architect": FakeModel(pa_script()),
            "backend": FakeModel(specialist_script()),
            "qa": FakeModel(reviewer_script("CLEAN")),
        }

    outcomes = chief.run_roadmap(
        Roadmap(tasks=[_spec("P-1"), _spec("P-2")]),
        models_for_task=factory,
    )
    assert [o.task_id for o in outcomes] == ["P-1", "P-2"]
    assert all(o.status == APPROVED for o in outcomes)
    assert not (root / "src" / "calc.py").exists()
    for task_id in ("P-1", "P-2"):
        worktree = root / ".forge" / "worktrees" / task_id
        assert (worktree / "src" / "calc.py").is_file()
        assert "forge/task-" + task_id in _git(
            root, "branch", "--list", f"forge/task-{task_id}"
        ).stdout
        updates = [
            h.detail for h in ledger.handoffs_for(task_id)
            if h.kind == KIND_WORKTREE and h.detail.get("action") == "update"
        ]
        assert updates and updates[-1]["files_changed"] == ["src/calc.py"]
        WorktreeManager(root).cleanup(task_id, delete_branch=True)


def test_chief_without_isolation_keeps_existing_behaviour(tmp_path):
    ctx = _make_env(tmp_path, worktree_isolation=False, gate_command=CHECK_CALC_GATE)
    chief, ledger, models, root = (
        ctx["chief"], ctx["ledger"], ctx["models"], ctx["root"]
    )
    models["backend"] = FakeModel(specialist_script())
    models["qa"] = FakeModel(reviewer_script("CLEAN"))

    outcomes = chief.run_roadmap(Roadmap(tasks=[_spec("OLD-1")]))
    assert outcomes[0].status == APPROVED
    assert (root / "src" / "calc.py").is_file()
    assert not (root / ".forge").exists()
    assert all(
        h.kind != KIND_WORKTREE for h in ledger.handoffs_for("OLD-1")
    )


def test_chief_isolation_cleans_up_on_specialist_failure(tmp_path):
    ctx = _make_env(tmp_path, worktree_isolation=True, gate_command=CHECK_CALC_GATE)
    chief, ledger, models, root = (
        ctx["chief"], ctx["ledger"], ctx["models"], ctx["root"]
    )
    models["backend"] = FakeModel(["garbage"] * 5)
    models["qa"] = FakeModel(reviewer_script("CLEAN"))

    outcomes = chief.run_roadmap(Roadmap(tasks=[_spec("F-1")]))
    assert outcomes[0].status == BLOCKED_HUMAN
    assert not (root / ".forge" / "worktrees" / "F-1").exists()
    assert _git(root, "branch", "--list", "forge/task-F-1").stdout.strip() == ""
    assert not (root / "src" / "calc.py").exists()
    cleanup = [
        h for h in ledger.handoffs_for("F-1")
        if h.kind == KIND_WORKTREE and h.detail.get("action") == "cleanup"
    ]
    assert cleanup and cleanup[0].detail["delete_branch"] is True


def test_chief_isolation_cleans_up_on_revision_budget_exhaustion(tmp_path):
    ctx = _make_env(tmp_path, worktree_isolation=True, gate_command=CHECK_CALC_GATE)
    chief, ledger, models, root = (
        ctx["chief"], ctx["ledger"], ctx["models"], ctx["root"]
    )
    models["backend"] = FakeModel(specialist_script() * 3)
    models["qa"] = FakeModel(reviewer_script("ISSUES", ["bad"]) * 3)

    outcomes = chief.run_roadmap(Roadmap(tasks=[_spec("RB-1")]))
    assert outcomes[0].status == BLOCKED_HUMAN
    assert outcomes[0].detail == "revision budget exhausted"
    assert not (root / ".forge" / "worktrees" / "RB-1").exists()
    assert _git(root, "branch", "--list", "forge/task-RB-1").stdout.strip() == ""
    cleanup = [
        h for h in ledger.handoffs_for("RB-1")
        if h.kind == KIND_WORKTREE and h.detail.get("action") == "cleanup"
    ]
    assert cleanup and cleanup[-1].detail["reason"] == "revision budget exhausted"


def test_chief_isolation_creation_failure_escalates_and_blocks(tmp_path):
    ctx = _make_env(tmp_path, worktree_isolation=True, git=False)
    chief, ledger, models, root = (
        ctx["chief"], ctx["ledger"], ctx["models"], ctx["root"]
    )
    models["backend"] = FakeModel(specialist_script())
    models["qa"] = FakeModel(reviewer_script("CLEAN"))

    outcomes = chief.run_roadmap(Roadmap(tasks=[_spec("NF-1")]))
    assert outcomes[0].status == BLOCKED_HUMAN
    assert "not a git repository" in outcomes[0].detail
    handoffs = ledger.handoffs_for("NF-1")
    assert any(
        h.kind == "failure" and h.detail.get("stage") == "worktree creation"
        for h in handoffs
    )
    assert ledger.status_of("NF-1") == BLOCKED_HUMAN
    assert not (root / "src" / "calc.py").exists()


class _DivergeAfterCreate(WorktreeManager):
    """Test manager: after creating a worktree, main advances on the same file."""

    def create(self, task_id, base_ref="HEAD"):  # type: ignore[override]
        handle = super().create(task_id, base_ref)
        _write(self.repo_root / "src" / "calc.py", "main branch change\n")
        self._run_git(["add", "src/calc.py"])
        self._run_git(["commit", "-m", "main diverges"])
        return handle


def _conflict_specialist_script():
    write = json.dumps({
        "thought": "write",
        "action": {"tool": "fs.write", "args": {
            "path": f"{WS}:src/calc.py",
            "content": "def add(a, b):\n    return a + b\n",
        }},
    })
    add = json.dumps({
        "thought": "stage",
        "action": {"tool": "shell.run", "args": {"command": "git add src/calc.py"}},
    })
    commit = json.dumps({
        "thought": "commit",
        "action": {"tool": "shell.run", "args": {"command": "git commit -m task-change"}},
    })
    final = json.dumps({
        "thought": "done",
        "final": {
            "summary": "implemented add", "files_changed": [f"{WS}:src/calc.py"],
            "tests_run": [], "self_assessment": "ok", "open_issues": [],
        },
    })
    return [write, add, commit, final]


def test_chief_isolation_conflict_rolls_back_and_preserves_main(tmp_path):
    grants = build_grants()
    grants["backend"].shell_allow = ["git status", "git add", "git commit"]
    ctx = _make_env(
        tmp_path, worktree_isolation=True, gate_command=CHECK_CALC_GATE, grants=grants
    )
    chief, ledger, models, root = (
        ctx["chief"], ctx["ledger"], ctx["models"], ctx["root"]
    )
    _write(root / "src" / "calc.py", "base\n")
    _git(root, "add", "src/calc.py")
    _git(root, "commit", "-m", "seed conflict file")
    chief.worktree_manager = _DivergeAfterCreate(root)
    models["backend"] = FakeModel(_conflict_specialist_script())
    models["qa"] = FakeModel(reviewer_script("CLEAN"))

    outcomes = chief.run_roadmap(Roadmap(tasks=[_spec("CF-1")]))
    assert outcomes[0].status == BLOCKED_HUMAN
    assert "merge conflict" in outcomes[0].detail
    assert "src/calc.py" in outcomes[0].detail
    assert not (root / ".forge" / "worktrees" / "CF-1").exists()
    assert _git(root, "branch", "--list", "forge/task-CF-1").stdout.strip() == ""
    assert (root / "src" / "calc.py").read_text(encoding="utf-8") == "main branch change\n"
    assert _git(root, "status", "--porcelain").stdout.strip() == ""
    handoffs = ledger.handoffs_for("CF-1")
    updates = [
        h for h in handoffs
        if h.kind == KIND_WORKTREE and h.detail.get("action") == "update"
    ]
    assert updates and updates[-1].detail["has_conflicts"] is True
    assert "src/calc.py" in updates[-1].detail["conflicting_files"]
    cleanup = [
        h for h in handoffs
        if h.kind == KIND_WORKTREE and h.detail.get("action") == "cleanup"
    ]
    assert cleanup and cleanup[-1].detail["delete_branch"] is True


# --- CLI pr-bundle ---------------------------------------------------------------


def test_cli_pr_bundle_outputs_all_sections(tmp_path):
    ctx = _make_env(tmp_path, worktree_isolation=True, gate_command=CHECK_CALC_GATE)
    chief, models = ctx["chief"], ctx["models"]
    models["backend"] = FakeModel(specialist_script())
    models["qa"] = FakeModel(reviewer_script("CLEAN"))
    outcomes = chief.run_roadmap(Roadmap(tasks=[_spec("PR-1")]))
    assert outcomes[0].status == APPROVED

    result = execute_result(
        ["pr-bundle", "PR-1"], ctx["config_path"], ctx["db_path"]
    )
    assert result.exit_code == 0
    out = result.output
    assert "# PR Bundle: PR-1" in out
    assert "implement PR-1" in out
    assert "**APPROVED**" in out
    assert "forge/task-PR-1" in out
    assert "`src/calc.py`" in out
    assert "1 file(s) changed, 2 insertions(+), 0 deletions(-)" in out
    assert "Merge conflicts: none" in out
    assert "```diff" in out and "+def add(a, b):" in out
    assert "## Trusted gates" in out
    assert "**check-calc**: PASS" in out
    assert "payload_sha256=`" in out
    assert "## Independent reviewer verdict" in out
    assert "**CLEAN**" in out
    assert "Verified: True" in out
    assert "## Forge Trace handoff chain" in out
    assert "**worktree**" in out
    assert "**verdict**" in out
    assert "## Token and cost summary" in out
    assert "Model calls:" in out and "Cost USD: $" in out


def test_cli_pr_bundle_works_from_metadata_after_cleanup(tmp_path):
    ctx = _make_env(tmp_path, worktree_isolation=True, gate_command=CHECK_CALC_GATE)
    chief, models, root = ctx["chief"], ctx["models"], ctx["root"]
    models["backend"] = FakeModel(specialist_script())
    models["qa"] = FakeModel(reviewer_script("CLEAN"))
    chief.run_roadmap(Roadmap(tasks=[_spec("PR-2")]))
    WorktreeManager(root).cleanup("PR-2", delete_branch=True)

    result = execute_result(
        ["pr-bundle", "PR-2"], ctx["config_path"], ctx["db_path"]
    )
    assert result.exit_code == 0
    out = result.output
    assert "`src/calc.py`" in out
    assert "1 file(s) changed, 2 insertions(+), 0 deletions(-)" in out
    assert "Unified diff unavailable" in out
    assert "**CLEAN**" in out


def test_cli_pr_bundle_non_isolated_uses_report_metadata(tmp_path):
    ctx = _make_env(tmp_path, worktree_isolation=False, gate_command=CHECK_CALC_GATE)
    chief, models = ctx["chief"], ctx["models"]
    models["backend"] = FakeModel(specialist_script())
    models["qa"] = FakeModel(reviewer_script("CLEAN"))
    chief.run_roadmap(Roadmap(tasks=[_spec("PR-3")]))

    result = execute_result(
        ["pr-bundle", "PR-3"], ctx["config_path"], ctx["db_path"]
    )
    assert result.exit_code == 0
    out = result.output
    assert "src/calc.py" in out
    assert "0 insertions(+), 0 deletions(-)" in out
    assert "**CLEAN**" in out


def test_cli_pr_bundle_unknown_task_and_minimal_task_placeholders(tmp_path):
    ctx = _make_env(tmp_path, worktree_isolation=False, git=False)
    unknown = execute_result(
        ["pr-bundle", "NOPE"], ctx["config_path"], ctx["db_path"]
    )
    assert unknown.exit_code == EXIT_ERROR
    assert "unknown task" in unknown.output

    ctx["ledger"].create("MIN-1", "minimal task", "backend")
    minimal = execute_result(
        ["pr-bundle", "MIN-1"], ctx["config_path"], ctx["db_path"]
    )
    assert minimal.exit_code == 0
    out = minimal.output
    assert "minimal task" in out
    assert "(none recorded)" in out
    assert "(no trusted gate results recorded)" in out
    assert "(no independent reviewer verdict recorded)" in out
    assert "(no handoffs recorded)" in out
    assert "Model calls: 0" in out
