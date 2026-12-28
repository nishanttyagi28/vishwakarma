"""Isolated git worktrees per worker task (V2-001).

Each task gets a dedicated worktree under ``<repo>/.forge/worktrees/<task_id>``
and a task branch ``forge/task-<task_id>`` created from a base ref. All git
operations run through ``subprocess.run(..., shell=False)`` with strict argv
validation, so task ids and refs can never inject arguments or shell syntax.

Diff and conflict helpers never touch the main working tree: uncommitted and
untracked files are surfaced through intent-to-add entries inside the task
worktree only, and conflict checks snapshot the worktree into a temporary
index and dangling commit before running ``git merge-tree`` (falling back to
the plumbing merge-tree when ``--write-tree`` is unavailable).
"""

import os
import re
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path

TASK_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
REF_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_FORBIDDEN_CHARS = set(" \t\r\n&|;$`<>(){}[]!?*'\"\\/:~^@")


class WorktreeError(Exception):
    """A worktree operation failed or was refused (unsafe input, git error)."""


@dataclass(frozen=True)
class WorktreeHandle:
    task_id: str
    path: Path
    branch: str
    base_ref: str = "HEAD"
    repo_root: Path = field(default_factory=lambda: Path("."))


@dataclass(frozen=True)
class DiffSummary:
    files_changed: list[str]
    insertions: int
    deletions: int
    unified_diff: str
    base_commit: str = ""


@dataclass(frozen=True)
class ConflictResult:
    has_conflicts: bool
    conflicting_files: list[str]
    detail: str = ""


def _validate_identifier(value: str, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise WorktreeError(f"{label} must be a non-empty string")
    if ".." in value:
        raise WorktreeError(f"{label} {value!r} must not contain '..'")
    if value.startswith("-"):
        raise WorktreeError(f"{label} {value!r} must not start with '-'")
    if "/" in value or "\\" in value:
        raise WorktreeError(f"{label} {value!r} must not contain path separators")
    if any(ch in _FORBIDDEN_CHARS or ch.isspace() for ch in value):
        raise WorktreeError(f"{label} {value!r} contains forbidden characters")
    if not (TASK_ID_PATTERN if label == "task id" else REF_PATTERN).match(value):
        raise WorktreeError(f"{label} {value!r} is not a safe identifier")
    return value


def validate_task_id(task_id: str) -> str:
    return _validate_identifier(task_id, "task id")


def validate_ref(ref: str) -> str:
    return _validate_identifier(ref, "git ref")


def _parse_legacy_merge_tree(output: str) -> list[str]:
    """Extract conflicting files from legacy ``git merge-tree`` output."""
    files: list[str] = []
    current: set[str] = set()
    for line in output.splitlines():
        if line.startswith(("changed in both", "added in both", "removed in")):
            current = set()
            continue
        match = re.match(r"^\s+(?:our|their|base)\s+\d+\s+[0-9a-fA-F]+\s+(.+?)\s*$", line)
        if match:
            current.add(match.group(1))
            continue
        if "<<<<<<<" in line and current:
            for name in sorted(current):
                if name not in files:
                    files.append(name)
    return files


class WorktreeManager:
    """Creates, inspects, conflict-checks and cleans up task worktrees."""

    def __init__(self, repo_root: Path, worktrees_dir: Path | None = None) -> None:
        self.repo_root = Path(repo_root).resolve()
        default_dir = self.repo_root / ".forge" / "worktrees"
        self.worktrees_dir = Path(worktrees_dir or default_dir).resolve()
        self._lock = threading.RLock()

    # --- validation and git plumbing -----------------------------------------

    def branch_name(self, task_id: str) -> str:
        validate_task_id(task_id)
        return f"forge/task-{task_id}"

    def worktree_path(self, task_id: str) -> Path:
        validate_task_id(task_id)
        return self.worktrees_dir / task_id

    def _run_git(
        self,
        args: list[str],
        *,
        cwd: Path | None = None,
        check: bool = True,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        argv = ["git", "-C", str(cwd or self.repo_root), *args]
        run_env = None
        if env is not None:
            run_env = dict(os.environ)
            run_env.update(env)
        try:
            proc = subprocess.run(
                argv,
                shell=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=run_env,
            )
        except FileNotFoundError as exc:
            raise WorktreeError("git executable not found") from exc
        except OSError as exc:
            raise WorktreeError(f"failed to run git: {exc}") from exc
        if check and proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise WorktreeError(
                f"git {' '.join(args)} failed (exit {proc.returncode}): {detail}"
            )
        return proc

    def _ensure_git_repo(self) -> None:
        if not self.repo_root.is_dir():
            raise WorktreeError(f"not a git repository: {self.repo_root}")
        proc = self._run_git(["rev-parse", "--is-inside-work-tree"], check=False)
        if proc.returncode != 0 or proc.stdout.strip().lower() != "true":
            raise WorktreeError(f"not a git repository: {self.repo_root}")

    def _branch_exists(self, branch: str) -> bool:
        proc = self._run_git(
            ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], check=False
        )
        return proc.returncode == 0

    def _resolve_commit(self, ref: str) -> str:
        proc = self._run_git(
            ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], check=False
        )
        sha = proc.stdout.strip()
        if proc.returncode != 0 or not sha:
            detail = (proc.stderr or "").strip()
            suffix = f": {detail}" if detail else ""
            raise WorktreeError(f"unknown git ref {ref!r}{suffix}")
        return sha

    def _worktree_is_registered(self, path: Path) -> bool:
        proc = self._run_git(["worktree", "list", "--porcelain"], check=False)
        if proc.returncode != 0:
            return False
        target = os.path.normcase(str(path.resolve()))
        for line in proc.stdout.splitlines():
            if line.startswith("worktree "):
                raw = line[len("worktree "):].strip()
                if os.path.normcase(str(Path(raw).resolve())) == target:
                    return True
        return False

    # --- public API -----------------------------------------------------------

    def create(self, task_id: str, base_ref: str = "HEAD") -> WorktreeHandle:
        validate_task_id(task_id)
        validate_ref(base_ref)
        with self._lock:
            self._ensure_git_repo()
            path = self.worktrees_dir / task_id
            branch = f"forge/task-{task_id}"
            if path.exists() or self._worktree_is_registered(path):
                raise WorktreeError(f"worktree already exists for task {task_id!r}: {path}")
            if self._branch_exists(branch):
                raise WorktreeError(
                    f"branch {branch!r} already exists for task {task_id!r}"
                )
            self._resolve_commit(base_ref)
            self.worktrees_dir.mkdir(parents=True, exist_ok=True)
            proc = self._run_git(
                ["worktree", "add", "-b", branch, str(path), base_ref], check=False
            )
            if proc.returncode != 0:
                self._run_git(["worktree", "prune"], check=False)
                detail = (proc.stderr or proc.stdout or "").strip()
                raise WorktreeError(
                    f"failed to create worktree for task {task_id!r}: {detail}"
                )
            return WorktreeHandle(
                task_id=task_id,
                path=path.resolve(),
                branch=branch,
                base_ref=base_ref,
                repo_root=self.repo_root,
            )

    def diff_summary(self, task_id: str, base_ref: str = "HEAD") -> DiffSummary:
        validate_task_id(task_id)
        validate_ref(base_ref)
        with self._lock:
            self._ensure_git_repo()
            path = self.worktrees_dir / task_id
            if not path.is_dir():
                raise WorktreeError(
                    f"worktree for task {task_id!r} does not exist: {path}"
                )
            base_sha = self._resolve_commit(base_ref)
            merge_base = self._run_git(
                ["merge-base", base_sha, "HEAD"], cwd=path, check=False
            )
            base_commit = merge_base.stdout.strip() or base_sha

            # Surface untracked files via intent-to-add inside the task worktree.
            # The main tree and its index are never touched.
            untracked = self._run_git(
                ["ls-files", "--others", "--exclude-standard", "-z"],
                cwd=path,
                check=False,
            )
            if untracked.returncode == 0 and untracked.stdout:
                new_files = [name for name in untracked.stdout.split("\0") if name]
                if new_files:
                    self._run_git(
                        ["add", "-N", "--", *new_files], cwd=path, check=True
                    )

            numstat = self._run_git(
                ["diff", "--numstat", "--no-renames", base_commit],
                cwd=path,
                check=True,
            )
            files: list[str] = []
            insertions = 0
            deletions = 0
            for line in numstat.stdout.splitlines():
                parts = line.split("\t", 2)
                if len(parts) != 3:
                    continue
                added, removed, name = parts
                files.append(name)
                insertions += int(added) if added.isdigit() else 0
                deletions += int(removed) if removed.isdigit() else 0
            unified = self._run_git(
                ["diff", "--no-renames", base_commit], cwd=path, check=True
            )
            return DiffSummary(
                files_changed=files,
                insertions=insertions,
                deletions=deletions,
                unified_diff=unified.stdout,
                base_commit=base_commit,
            )

    def _worktree_snapshot_commit(self, path: Path) -> str:
        """Create a dangling commit capturing the worktree's actual content.

        A temporary index is populated from the worktree's index, so
        uncommitted modifications and untracked files are included without
        touching the worktree index, branch tip or main tree.
        """
        git_dir = Path(
            self._run_git(
                ["rev-parse", "--absolute-git-dir"], cwd=path, check=True
            ).stdout.strip()
        )
        source_index = git_dir / "index"
        fd, temp_name = tempfile.mkstemp(
            prefix="forge-worktree-index-", suffix=".index"
        )
        os.close(fd)
        temp_index = Path(temp_name)
        try:
            if source_index.is_file():
                shutil.copyfile(source_index, temp_index)
            else:
                temp_index.unlink()
            env = {"GIT_INDEX_FILE": str(temp_index)}
            self._run_git(["add", "-A"], cwd=path, env=env, check=True)
            tree = self._run_git(
                ["write-tree"], cwd=path, env=env, check=True
            ).stdout.strip()
            if not tree:
                raise WorktreeError(
                    "git write-tree returned no tree for worktree snapshot"
                )
            commit = self._run_git(
                [
                    "-c",
                    "user.name=Forge",
                    "-c",
                    "user.email=forge@localhost",
                    "commit-tree",
                    tree,
                    "-p",
                    "HEAD",
                ],
                cwd=path,
                check=True,
            ).stdout.strip()
            if not commit:
                raise WorktreeError(
                    "git commit-tree returned no commit for worktree snapshot"
                )
            return commit
        finally:
            try:
                temp_index.unlink(missing_ok=True)
            except OSError:
                pass

    def check_conflicts(self, task_id: str, target_ref: str = "HEAD") -> ConflictResult:
        validate_task_id(task_id)
        validate_ref(target_ref)
        with self._lock:
            self._ensure_git_repo()
            branch = f"forge/task-{task_id}"
            if not self._branch_exists(branch):
                raise WorktreeError(f"task branch {branch!r} does not exist")
            target_sha = self._resolve_commit(target_ref)
            path = self.worktrees_dir / task_id
            candidate = (
                self._worktree_snapshot_commit(path) if path.is_dir() else branch
            )
            proc = self._run_git(
                [
                    "merge-tree",
                    "--write-tree",
                    "--name-only",
                    target_sha,
                    candidate,
                ],
                check=False,
            )
            combined = (proc.stdout or "") + (proc.stderr or "")
            if proc.returncode in (0, 1) and not (
                proc.returncode == 0
                and (
                    "usage:" in combined.lower()
                    or "unknown option" in combined.lower()
                )
            ):
                if proc.returncode == 0:
                    return ConflictResult(False, [], combined.strip())
                files = self._parse_modern_merge_tree(proc.stdout)
                return ConflictResult(True, files, combined.strip())
            return self._legacy_conflicts(target_sha, candidate)

    @staticmethod
    def _parse_modern_merge_tree(stdout: str) -> list[str]:
        lines = stdout.splitlines()
        files: list[str] = []
        # First line is the tree OID; conflicted names follow until a blank line.
        for line in lines[1:]:
            if not line.strip():
                break
            if line.startswith(("CONFLICT", "Auto-merging", "ERROR")):
                break
            name = line.strip()
            if name and name not in files:
                files.append(name)
        if not files:
            for line in lines:
                match = re.search(
                    r"CONFLICT \([^)]*\): (?:Merge conflict in )?(.+)$", line
                )
                if match:
                    name = match.group(1).strip()
                    if name and name not in files:
                        files.append(name)
        return files

    def _legacy_conflicts(self, target_sha: str, branch: str) -> ConflictResult:
        base_proc = self._run_git(["merge-base", target_sha, branch], check=False)
        base = base_proc.stdout.strip()
        if base_proc.returncode != 0 or not base:
            return ConflictResult(
                True, [], "no common ancestor; refusing to merge unrelated histories"
            )
        proc = self._run_git(
            ["merge-tree", base, target_sha, branch], check=False
        )
        if proc.returncode != 0 and not proc.stdout:
            detail = (proc.stderr or "").strip()
            raise WorktreeError(f"git merge-tree failed: {detail}")
        files = _parse_legacy_merge_tree(proc.stdout or "")
        return ConflictResult(bool(files), files, (proc.stdout or "") + (proc.stderr or ""))

    def cleanup(self, task_id: str, delete_branch: bool = False) -> None:
        validate_task_id(task_id)
        with self._lock:
            self._ensure_git_repo()
            path = self.worktrees_dir / task_id
            registered = self._worktree_is_registered(path)
            if path.exists() or registered:
                proc = self._run_git(
                    ["worktree", "remove", "--force", str(path)], check=False
                )
                if proc.returncode != 0 and path.exists():
                    safe_root = self.worktrees_dir.resolve()
                    if path.resolve().is_relative_to(safe_root):
                        shutil.rmtree(path)
                    else:
                        detail = (proc.stderr or proc.stdout or "").strip()
                        raise WorktreeError(
                            f"failed to remove worktree for task {task_id!r}: {detail}"
                        )
            self._run_git(["worktree", "prune"], check=False)
            if delete_branch:
                branch = f"forge/task-{task_id}"
                if self._branch_exists(branch):
                    proc = self._run_git(["branch", "-D", branch], check=False)
                    if proc.returncode != 0:
                        detail = (proc.stderr or proc.stdout or "").strip()
                        raise WorktreeError(
                            f"failed to delete branch {branch!r}: {detail}"
                        )
