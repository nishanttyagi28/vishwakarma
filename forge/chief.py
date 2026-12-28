"""VISHWAKARMA Chief Engineer runtime.

The CE loop is deterministic mechanism (ADR-0003): task selection from the
roadmap, dependency-aware promotion, PA package preparation, specialist
dispatch, trusted gates, independent reviewer dispatch, approval rules and
bounded revision loops are all code. LLM agents are invoked only where
judgement is needed — PA curation, specialist implementation, reviewer
findings — and every agent run is bounded and transcripted.

Approval rule: APPROVED requires green trusted gates AND a CLEAN independent
review. Anything else becomes a bounded revision; exhausting the ledger's
revision budget escalates to BLOCKED_HUMAN automatically. Human-gated tasks
stop in TESTING awaiting the founder.

The CE never writes product source: specialists do, through permission-checked
tools; reviewers are a different role than the implementer.
"""

import json
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, Field

from forge.config import ForgeConfig
from forge.gates import GatesReport, run_gates_for_task
from forge.journal import DecisionJournal
from forge.ledger import (
    APPROVED,
    BACKLOG,
    BLOCKED_HUMAN,
    IN_PROGRESS,
    KIND_BLOCK,
    KIND_DISPATCH,
    KIND_FAILURE,
    KIND_GATES,
    KIND_REPORT,
    KIND_RETRY,
    KIND_VERDICT,
    KIND_WORKTREE,
    READY,
    LedgerError,
    TaskLedger,
    TaskRecord,
)
from forge.model.base import Message, ModelBackend, ModelUsage
from forge.permissions import PermissionChecker
from forge.plugins import PluginRegistry
from forge.prompting import (
    APPROVED_FIRST_PASS,
    REVISED_ONCE,
    REVISED_TWICE,
    Curation,
    PackageValidationError,
    PromptRegistry,
    assemble,
    gather_candidates,
    render,
)
from forge.prompting import (
    BLOCKED_HUMAN as OUTCOME_BLOCKED,
)
from forge.prompting.package import TaskPackage, package_hash
from forge.runtime.agent import COMPLETED, AgentRuntime, RunResult
from forge.runtime.tools import ToolExecutor
from forge.worktree import (
    ConflictResult,
    WorktreeError,
    WorktreeHandle,
    WorktreeManager,
)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _tag() -> str:
    """Filesystem-safe timestamp for run IDs (Windows forbids ':' in names)."""
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


class TaskSpec(BaseModel):
    id: str
    title: str
    role: str
    depends: list[str] = Field(default_factory=list)
    human_gate: bool = False
    scope: str = ""
    exclusions: str = ""
    acceptance: str = ""


class Roadmap(BaseModel):
    tasks: list[TaskSpec] = Field(default_factory=list)


class TaskOutcome(BaseModel):
    task_id: str
    status: str
    outcome_class: str = ""
    detail: str = ""


@dataclass
class _Attempt:
    """Result of one specialist + gates + review attempt."""

    outcome: TaskOutcome | None = None
    feedback: str = ""
    parent_id: str = ""


def load_roadmap(path: Path) -> Roadmap:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return Roadmap.model_validate({"tasks": data.get("tasks", [])})


class ChiefEngineer:
    def __init__(
        self,
        config: ForgeConfig,
        ledger: TaskLedger,
        registry: PromptRegistry,
        journal: DecisionJournal,
        checker: PermissionChecker,
        models: dict[str, ModelBackend],
        transcript_dir: Path,
        reviewer_role: str = "qa",
        token_cap: int = 12000,
        max_steps_per_run: int = 30,
        mission_id: str = "",
        plugins: PluginRegistry | None = None,
        worktree_isolation: bool = False,
        worktree_manager: WorktreeManager | None = None,
    ) -> None:
        self.config = config
        self.ledger = ledger
        self.registry = registry
        self.journal = journal
        self.checker = checker
        self.models = models
        self.transcript_dir = transcript_dir
        self.reviewer_role = reviewer_role
        self.token_cap = token_cap
        self.max_steps = max_steps_per_run
        self.mission_id = mission_id
        self.plugins = plugins or PluginRegistry()
        self.worktree_isolation = worktree_isolation
        self.worktree_manager = worktree_manager

    # --- PA pipeline ----------------------------------------------------------
    # ADR-0004: PA curation is single-shot structured judgement, not a ReAct
    # loop. The 6.7B local model adheres to one-shot JSON schemas far more
    # reliably than to multi-turn tool protocols, and curation needs no tools:
    # candidates are gathered deterministically. Specialists and reviewers keep
    # the bounded loop because they act with tools.

    def _single_shot_json(self, model: ModelBackend, prompt: str,
                          attempts: int = 3) -> tuple[dict[str, object], ModelUsage]:
        """One-shot structured judgement: ask, validate, retry with the error."""
        messages: list[Message] = [
            {"role": "system",
             "content": "You reply with exactly one JSON object and no other text."},
            {"role": "user", "content": prompt},
        ]
        last_error = ""
        usage = ModelUsage()
        for _ in range(attempts):
            raw = model.chat(messages, json_mode=True)
            usage = usage + getattr(model, "last_usage", ModelUsage())
            try:
                data = json.loads(raw)
                if not isinstance(data, dict):
                    raise ValueError("reply is not a JSON object")
                return data, usage
            except ValueError as exc:
                last_error = str(exc)
                messages.append({"role": "assistant", "content": raw})
                messages.append({
                    "role": "user",
                    "content": f"Invalid reply ({last_error}). Reply again with "
                               "exactly the required JSON object and no other text.",
                })
        raise RuntimeError(f"structured reply failed after {attempts} attempts: {last_error}")

    def prepare_package(self, task: TaskRecord) -> tuple[TaskPackage, RunResult]:
        candidates = gather_candidates(task, self.config)
        directive = (
            f"Task {task.id} for the {task.assignee_role} agent.\n"
            f"Objective: {task.title}\n"
            f"Scope: {task.scope or '-'}\nExclusions: {task.exclusions or '-'}\n"
            "Candidate files (deterministic retrieval):\n"
            + "\n".join(f"- {c}" for c in candidates or ["(none)"])
            + "\n\nUse ONLY exact paths from the candidate list above; never invent "
            "paths. Select the minimum sufficient context. Reply with ONE JSON object:\n"
            '{"context_selected": ["workspace:path", ...], "instructions": "...", '
            '"uncertainties": ["..."], "conflicts": ["..."]}'
        )
        # prompt identity includes the task attempt: retries are governed by
        # the ledger's retry budget, while the registry's revision budget
        # guards within-attempt prompt optimisation only.
        attempt_no = task.retries_used
        prompt_id = f"p-{task.id}" if attempt_no == 0 else f"p-{task.id}-r{attempt_no}"
        feedback = ""
        pa_usage = ModelUsage()
        for correction in range(2):
            data, call_usage = self._single_shot_json(
                self.models["prompt_architect"], directive + feedback
            )
            pa_usage = pa_usage + call_usage
            raw_ctx = data.get("context_selected", [])
            unc = data.get("uncertainties", [])
            conf = data.get("conflicts", [])
            curation = Curation(
                context_selected=[str(p) for p in raw_ctx]
                if isinstance(raw_ctx, list) else [],
                instructions=str(data.get("instructions", "")),
                uncertainties=[str(u) for u in unc]
                if isinstance(unc, list) else [],
                conflicts=[str(c) for c in conf]
                if isinstance(conf, list) else [],
            )
            try:
                gate_workspaces = (
                    sorted({p.split(":", 1)[0] for p in curation.context_selected
                            if ":" in p})
                    or None
                )
                package = assemble(
                    task, curation, self.checker, self.config, f"pkg-{task.id}",
                    prompt_id=prompt_id, prompt_version=0, token_cap=self.token_cap,
                    gate_workspaces=gate_workspaces,
                )
            except PackageValidationError as exc:
                feedback = (
                    "\n\nYour previous reply FAILED deterministic validation:\n"
                    + "\n".join(f"- {e}" for e in exc.errors)
                    + "\nFix context_selected using EXACT candidate paths from the "
                    "list above. Reply with the corrected ONE JSON object."
                )
                continue
            version = self._register_prompt(prompt_id, package, task)
            package = package.model_copy(update={"prompt_version": version})
            return package, RunResult(
                run_id=f"pa-{task.id}-{_tag()}", role="prompt_architect",
                status=COMPLETED, report=None, steps_used=correction + 1,
                transcript_path="",
                prompt_tokens=pa_usage.prompt_tokens,
                completion_tokens=pa_usage.completion_tokens,
                cost_usd=pa_usage.cost_usd,
            )
        raise RuntimeError("package validation failed after PA correction attempt")

    def _register_prompt(self, prompt_id: str, package: TaskPackage,
                         task: TaskRecord) -> int:
        version = self.registry.register(
            prompt_id, task.assignee_role, "implementation", package_hash(package)
        )
        if version > 1:
            self.registry.supersede(prompt_id, version - 1, version)
        return version

    # --- specialist and reviewer runs -----------------------------------------

    def _default_workspace(self, package: TaskPackage) -> str | None:
        prefixes = [cf.path.split(":", 1)[0] for cf in package.context_files
                    if ":" in cf.path]
        if not prefixes:
            return None
        return max(set(prefixes), key=prefixes.count)

    # --- isolated worktrees (V2-001) ------------------------------------------

    def _worktree_repo_root(self) -> Path:
        candidates = [Path(p).resolve() for p in self.config.workspaces.values()]
        for candidate in candidates:
            if (candidate / ".git").exists():
                return candidate
        if candidates:
            return candidates[0]
        return Path.cwd()

    def _worktree_manager(self) -> WorktreeManager:
        if self.worktree_manager is None:
            self.worktree_manager = WorktreeManager(self._worktree_repo_root())
        return self.worktree_manager

    def _workspace_context(
        self, worktree: WorktreeHandle | None
    ) -> tuple[PermissionChecker, dict[str, str]]:
        if worktree is None:
            return self.checker, dict(self.config.workspaces)
        manager = self._worktree_manager()
        repo_root = manager.repo_root.resolve()
        workspaces: dict[str, str] = {
            name: str(path) for name, path in self.checker.workspaces.items()
        }
        for name, path in self.config.workspaces.items():
            workspaces.setdefault(name, path)
        worktree_root = worktree.path.resolve()
        for name, path in list(workspaces.items()):
            resolved = Path(path).resolve()
            if resolved.is_relative_to(repo_root):
                relative = resolved.relative_to(repo_root)
                if relative == Path("."):
                    workspaces[name] = str(worktree_root)
                else:
                    workspaces[name] = str(worktree_root / relative)
        checker = PermissionChecker(self.checker.grants, workspaces)
        return checker, workspaces

    def _worktree_metadata(
        self, worktree: WorktreeHandle, diff_files: list[str], insertions: int,
        deletions: int, conflict: ConflictResult,
    ) -> dict[str, object]:
        return {
            "action": "update",
            "task_id": worktree.task_id,
            "branch": worktree.branch,
            "worktree_path": str(worktree.path),
            "repo_root": str(self._worktree_manager().repo_root),
            "base_ref": worktree.base_ref,
            "files_changed": diff_files,
            "insertions": insertions,
            "deletions": deletions,
            "has_conflicts": conflict.has_conflicts,
            "conflicting_files": conflict.conflicting_files,
        }

    def _worktree_failure(
        self, task: TaskRecord, parent_id: str, stage: str, detail: str,
    ) -> TaskOutcome:
        fail_id = self._trace(
            task.id, sender="chief", receiver="worktree_manager",
            kind=KIND_FAILURE, parent=parent_id, objective=task.title,
            status="failed", detail={"error": detail, "stage": stage},
        )
        out = self.ledger.escalate(task.id, "chief", f"{stage}: {detail}")
        self._trace(task.id, sender="chief", receiver="founder",
                    kind=KIND_BLOCK, parent=fail_id, objective=task.title,
                    status="blocked", detail={"reason": detail})
        self.journal.record("escalate", f"{stage} failed for {task.id}: {detail}",
                            task_id=task.id)
        return TaskOutcome(task_id=task.id, status=out.status,
                           outcome_class=OUTCOME_BLOCKED, detail=detail)

    def _cleanup_worktree(self, task: TaskRecord, worktree: WorktreeHandle,
                          reason: str, delete_branch: bool) -> None:
        error = ""
        try:
            self._worktree_manager().cleanup(task.id, delete_branch=delete_branch)
        except WorktreeError as exc:
            error = str(exc)
        last = self.ledger.handoffs_for(task.id)
        parent = last[-1].id if last else None
        detail: dict[str, object] = {
            "action": "cleanup",
            "task_id": task.id,
            "branch": worktree.branch,
            "worktree_path": str(worktree.path),
            "delete_branch": delete_branch,
            "reason": reason,
        }
        if error:
            detail["error"] = error
        self._trace(
            task.id, sender="chief", receiver="worktree_manager",
            kind=KIND_WORKTREE, parent=parent, objective=task.title,
            status="failed" if error else "completed", detail=detail,
        )

    def _run_specialist(self, task: TaskRecord, package: TaskPackage, run_id: str,
                        feedback: str = "",
                        checker: PermissionChecker | None = None) -> RunResult:
        role = task.assignee_role
        active_checker = checker or self.checker
        tools = ToolExecutor(active_checker, role,
                             default_workspace=self._default_workspace(package),
                             ledger=self.ledger)
        agent = AgentRuntime(
            model=self.models[role],
            tools=tools,
            role=role,
            mission=active_checker.grants[role].mission,
            max_steps=self.max_steps,
            transcript_dir=self.transcript_dir,
        )
        feedback_block = ""
        if feedback:
            feedback_block = "\n\nREVIEW FEEDBACK (address exactly these):\n" + feedback

        context = render(package, active_checker) + feedback_block
        return agent.run(run_id, context)

    def _run_reviewer(self, task: TaskRecord, specialist: RunResult,
                      gates: GatesReport, run_id: str,
                      checker: PermissionChecker | None = None) -> RunResult:
        role = self.reviewer_role
        active_checker = checker or self.checker
        tools = ToolExecutor(active_checker, role, ledger=self.ledger)
        files = specialist.report.files_changed if specialist.report else []
        agent = AgentRuntime(
            model=self.models[role],
            tools=tools,
            role=role,
            mission=active_checker.grants[role].mission,
            max_steps=min(self.max_steps, 8),
            transcript_dir=self.transcript_dir,
        )
        context = (
            f"INDEPENDENT REVIEW of task {task.id}\n"
            f"Objective: {task.title}\n"
            f"Gate summary:\n{gates.summary()}\n"
            "The specialist reported changing exactly these files:\n"
            + ("\n".join(f"- {f}" for f in files) or "- (none declared)")
            + "\n\nRead EXACTLY these files with fs.read (using their full "
            "'workspace:path' form) and verify the work. Do not read anything "
            "else. If a declared file cannot be read, that is itself a finding.\n"
            "Reply per protocol; in your final report set artifacts: "
            "{verdict: CLEAN|ISSUES, findings: [...]}."
        )
        return agent.run(run_id, context)

    # --- cost/token budgets (A-007) ---------------------------------------------

    def _record_usage(self, task_id: str, run: RunResult, role: str) -> None:
        if (run.prompt_tokens == 0 and run.completion_tokens == 0
                and run.cost_usd == 0.0):
            return
        self.ledger.record_usage(
            task_id, role=role, model=self._model_name(role),
            prompt_tokens=run.prompt_tokens,
            completion_tokens=run.completion_tokens,
            cost_usd=run.cost_usd, mission_id=self.mission_id,
        )

    def _budget_reason(self, task_id: str) -> str | None:
        """Return a human-readable budget breach, or None when within limits."""
        limits = self.config.limits
        task_usage = self.ledger.summarize_usage(self.ledger.usage_for_task(task_id))
        mission_usage = self.ledger.summarize_usage(
            self.ledger.usage_for_mission(self.mission_id)
        )
        checks = (
            ("task tokens", task_usage.total_tokens, limits.max_tokens_per_task),
            ("mission tokens", mission_usage.total_tokens,
             limits.max_tokens_per_mission),
            ("task cost USD", task_usage.cost_usd, limits.max_cost_usd_per_task),
            ("mission cost USD", mission_usage.cost_usd,
             limits.max_cost_usd_per_mission),
        )
        for label, used, limit in checks:
            if limit is not None and used > limit:
                return f"{label} budget exceeded: used {used:g}, limit {limit:g}"
        return None

    def _budget_block(self, task: TaskRecord, reason: str,
                      parent: str | None) -> TaskOutcome:
        self._trace(task.id, sender="chief", receiver="founder",
                    kind=KIND_BLOCK, parent=parent, objective=task.title,
                    status="blocked", detail={"reason": reason})
        out = self.ledger.escalate(task.id, "chief", reason)
        self.journal.record("escalate", f"budget exceeded on {task.id}: {reason}",
                            task_id=task.id)
        return TaskOutcome(task_id=task.id, status=out.status,
                           outcome_class=OUTCOME_BLOCKED, detail=reason)

    # --- core loop --------------------------------------------------------------

    # --- Forge Trace (P-001) ---------------------------------------------------

    def _model_name(self, role: str) -> str:
        m = self.models[role]
        return str(getattr(m, "model_name", None) or getattr(m, "model", None)
                   or type(m).__name__)

    def _tool_summary(self, transcript_path: str) -> dict[str, int]:
        """Aggregate tool usage from a run transcript (best effort)."""
        if not transcript_path:
            return {}
        counts: dict[str, int] = {}
        try:
            with open(transcript_path, encoding="utf-8") as fh:
                for line in fh:
                    rec = json.loads(line)
                    if rec.get("type") == "tool":
                        name = str(rec.get("tool", "?"))
                        counts[name] = counts.get(name, 0) + 1
        except (OSError, ValueError):
            return {}
        return counts

    def _trace(self, task_id: str, *, sender: str, receiver: str, kind: str,
               parent: str | None, objective: str = "", prompt_id: str = "",
               prompt_version: int = 0, context_refs: list[str] | None = None,
               model: str = "", status: str = "completed",
               verified: bool = False,
               detail: dict[str, object] | None = None) -> str:
        return self.ledger.record_handoff(
            task_id, sender=sender, receiver=receiver, kind=kind,
            parent_id=parent, objective=objective, prompt_id=prompt_id,
            prompt_version=prompt_version, context_refs=context_refs or [],
            model=model, status=status, verified=verified, detail=detail,
        )

    def _ensure_running(self, task_id: str) -> tuple[TaskRecord | None, TaskOutcome | None]:
        """Promote/claim as needed; return (task, early outcome)."""
        task = self.ledger.get(task_id)
        if task.status == BACKLOG:
            try:
                self.ledger.promote(task_id)
            except LedgerError as exc:
                return None, TaskOutcome(
                    task_id=task_id, status=self.ledger.status_of(task_id),
                    detail=f"cannot promote: {exc}",
                )
        status = self.ledger.status_of(task_id)
        if status in (BLOCKED_HUMAN, APPROVED):
            return None, TaskOutcome(task_id=task_id, status=status,
                                     detail="terminal state, skipped")
        if status != IN_PROGRESS:
            self.ledger.claim(task_id, f"chief-{_tag()}")
        return self.ledger.get(task_id), None

    def _prepare_task(
        self, task: TaskRecord
    ) -> tuple[TaskPackage | None, str | None, TaskOutcome | None]:
        """Run PA curation and record its dispatch; return (package, id, failure)."""
        self.journal.record(
            "dispatch",
            f"delegated {task.id} to {task.assignee_role} via PA-prepared package",
            task_id=task.id,
        )
        try:
            package, pa_result = self.prepare_package(task)
        except (RuntimeError, PackageValidationError) as exc:
            fail_id = self._trace(
                task.id, sender="chief", receiver="prompt_architect",
                kind=KIND_FAILURE, parent=None, objective=task.title,
                model=self._model_name("prompt_architect"), status="failed",
                detail={"error": str(exc), "stage": "package_preparation"},
            )
            out = self.ledger.escalate(task.id, "chief",
                                       f"package preparation failed: {exc}")
            self._trace(task.id, sender="chief", receiver="founder",
                        kind=KIND_BLOCK, parent=fail_id, objective=task.title,
                        status="blocked", detail={"reason": str(exc)})
            self.journal.record("escalate", f"PA pipeline failed for {task.id}: {exc}",
                                task_id=task.id)
            return None, None, TaskOutcome(
                task_id=task.id, status=out.status,
                outcome_class=OUTCOME_BLOCKED, detail=str(exc),
            )

        # On retries (or any re-entry), the new handoff chain links onto the
        # previous one so the full task timeline stays one connected graph.
        previous = self.ledger.handoffs_for(task.id)
        pa_parent = previous[-1].id if previous else None
        pa_id = self._trace(
            task.id, sender="chief", receiver="prompt_architect",
            kind=KIND_DISPATCH, parent=pa_parent, objective=task.title,
            prompt_id=package.prompt_id, prompt_version=package.prompt_version,
            context_refs=[cf.path for cf in package.context_files],
            model=self._model_name("prompt_architect"), status="completed",
            detail={"uncertainties": package.uncertainties,
                    "conflicts": package.conflicts},
        )
        self._record_usage(task.id, pa_result, "prompt_architect")
        reason = self._budget_reason(task.id)
        if reason:
            return None, None, self._budget_block(task, reason, pa_id)
        return package, pa_id, None

    def _specialist_failure(self, task: TaskRecord, dispatch_id: str,
                            sp_result: RunResult) -> TaskOutcome:
        self._trace(
            task.id, sender=task.assignee_role, receiver="chief",
            kind=KIND_FAILURE, parent=dispatch_id, objective=task.title,
            status="failed",
            detail={"error": sp_result.failure_reason,
                    "steps_used": sp_result.steps_used,
                    "tools": self._tool_summary(sp_result.transcript_path)},
        )
        out = self.ledger.escalate(
            task.id, "chief",
            f"specialist run failed: {sp_result.status} {sp_result.failure_reason}",
        )
        self._trace(task.id, sender="chief", receiver="founder",
                    kind=KIND_BLOCK, parent=None, objective=task.title,
                    status="blocked", detail={"reason": sp_result.failure_reason})
        self.journal.record("escalate", f"specialist failed on {task.id}",
                            task_id=task.id)
        return TaskOutcome(task_id=task.id, status=out.status,
                           outcome_class=OUTCOME_BLOCKED,
                           detail=sp_result.failure_reason)

    def _review_verdict(self, task: TaskRecord, review: RunResult,
                        gates: GatesReport, dispatch_id: str) -> tuple[str, list[str], str]:
        verdict = "ISSUES"
        findings: list[str] = []
        if review.status == COMPLETED and review.report is not None:
            verdict = str(review.report.artifacts.get("verdict", "ISSUES"))
            raw_findings = review.report.artifacts.get("findings", [])
            findings = ([str(f) for f in raw_findings]
                        if isinstance(raw_findings, list) else [])
        actually_verified = gates.passed and verdict == "CLEAN"
        verdict_id = self._trace(
            task.id, sender=self.reviewer_role, receiver="chief",
            kind=KIND_VERDICT, parent=dispatch_id, objective=task.title,
            model=self._model_name(self.reviewer_role),
            status="completed" if review.status == COMPLETED else "failed",
            verified=actually_verified,
            detail={"verdict": verdict, "findings": findings,
                    "gates_passed": gates.passed,
                    "tools": self._tool_summary(review.transcript_path)},
        )
        return verdict, findings, verdict_id

    def _attempt(self, task: TaskRecord, package: TaskPackage, last_id: str,
                 revision: int, worktree: WorktreeHandle | None = None) -> _Attempt:
        """One dispatch -> implementation -> gates -> independent review cycle."""
        checker, workspaces = self._workspace_context(worktree)
        dispatch_id = self._trace(
            task.id, sender="chief", receiver=task.assignee_role,
            kind=KIND_DISPATCH, parent=last_id, objective=task.title,
            prompt_id=package.prompt_id, prompt_version=package.prompt_version,
            context_refs=[cf.path for cf in package.context_files],
            model=self._model_name(task.assignee_role), status="pending",
            detail={"revision": revision},
        )
        sp_result = self._run_specialist(
            task, package, f"sp-{task.id}-{revision}-{_tag()}", checker=checker
        )
        self._record_usage(task.id, sp_result, task.assignee_role)
        reason = self._budget_reason(task.id)
        if reason:
            return _Attempt(outcome=self._budget_block(task, reason, dispatch_id))
        if sp_result.status != COMPLETED:
            return _Attempt(outcome=self._specialist_failure(task, dispatch_id, sp_result))
        if sp_result.report is None:
            raise RuntimeError("specialist completed without a report")
        # text output alone is never 'verified': the report handoff stays
        # verified=False until gates and the independent review pass.
        report_id = self._trace(
            task.id, sender=task.assignee_role, receiver="chief",
            kind=KIND_REPORT, parent=dispatch_id, objective=task.title,
            status="completed", verified=False,
            detail={
                "summary": sp_result.report.summary,
                "files_changed": sp_result.report.files_changed,
                "tests_run": sp_result.report.tests_run,
                "steps_used": sp_result.steps_used,
                "tools": self._tool_summary(sp_result.transcript_path),
            },
        )
        gates_parent = report_id
        if worktree is not None:
            try:
                manager = self._worktree_manager()
                diff = manager.diff_summary(task.id)
                conflict = manager.check_conflicts(task.id)
            except WorktreeError as exc:
                return _Attempt(outcome=self._worktree_failure(
                    task, dispatch_id, "worktree inspection", str(exc)
                ))
            metadata = self._worktree_metadata(
                worktree, diff.files_changed, diff.insertions, diff.deletions,
                conflict,
            )
            update_id = self._trace(
                task.id, sender="chief", receiver="worktree_manager",
                kind=KIND_WORKTREE, parent=report_id, objective=task.title,
                status="completed" if not conflict.has_conflicts else "failed",
                detail=metadata,
            )
            gates_parent = update_id
            if conflict.has_conflicts:
                files = ", ".join(conflict.conflicting_files) or "(unknown files)"
                reason = (
                    f"merge conflict on task branch {worktree.branch} "
                    f"with target HEAD: {files}"
                )
                return _Attempt(outcome=self._worktree_failure(
                    task, update_id, "merge conflict", reason
                ))
        self.ledger.submit_for_review(
            task.id, task.assignee_role, sp_result.report.summary
        )
        gate_ws = sorted({
            cf.path.split(":", 1)[0] for cf in package.context_files if ":" in cf.path
        }) or list(self.config.gates)
        specs = [g for name, ws_gates in self.config.gates.items()
                 if name in gate_ws for g in ws_gates]
        gates = run_gates_for_task(
            self.ledger, task.id, specs, workspaces,
            gate_runners=self.plugins.gate_runners,
        )
        gates_id = self._trace(
            task.id, sender="chief", receiver="gate_runner",
            kind=KIND_GATES, parent=gates_parent, objective=task.title,
            verified=gates.passed,
            detail={"summary": gates.summary()},
        )
        review = self._run_reviewer(
            task, sp_result, gates, f"rv-{task.id}-{revision}-{_tag()}",
            checker=checker,
        )
        rv_dispatch_id = self._trace(
            task.id, sender="chief", receiver=self.reviewer_role,
            kind=KIND_DISPATCH, parent=gates_id, objective=task.title,
            context_refs=list(sp_result.report.files_changed),
            model=self._model_name(self.reviewer_role), status="pending",
            detail={"stage": "independent_review"},
        )
        self._record_usage(task.id, review, self.reviewer_role)
        reason = self._budget_reason(task.id)
        if reason:
            return _Attempt(outcome=self._budget_block(task, reason, rv_dispatch_id))
        verdict, findings, verdict_id = self._review_verdict(
            task, review, gates, rv_dispatch_id
        )
        if gates.passed and verdict == "CLEAN":
            return _Attempt(outcome=self._approve_attempt(task, package, revision))
        self.ledger.back_to_review(task.id, "chief", "gates or review not clean")
        combined = "; ".join(findings) or gates.summary()
        return _Attempt(feedback=combined, parent_id=verdict_id)

    def _approve_attempt(self, task: TaskRecord, package: TaskPackage,
                         revision: int) -> TaskOutcome:
        if task.human_gate:
            self.journal.record(
                "human_gate", f"{task.id} passed gates+review; awaiting founder",
                task_id=task.id,
            )
            self.registry.record_outcome(
                package.prompt_id, package.prompt_version,
                f"chief-{task.id}", OUTCOME_BLOCKED,
            )
            return TaskOutcome(
                task_id=task.id, status=self.ledger.status_of(task.id),
                outcome_class=OUTCOME_BLOCKED,
                detail="human-gated: awaiting founder approval",
            )
        self.ledger.approve(task.id, "chief", "gates green, review clean")
        outcome_class = (
            APPROVED_FIRST_PASS if revision == 0
            else (REVISED_ONCE if revision == 1 else REVISED_TWICE)
        )
        self.registry.record_outcome(
            package.prompt_id, package.prompt_version,
            f"chief-{task.id}", outcome_class,
        )
        self.journal.record(
            "approve", f"{task.id} APPROVED after {revision} revisions "
            f"(gates green, review clean)", task_id=task.id,
        )
        return TaskOutcome(task_id=task.id, status=APPROVED,
                           outcome_class=outcome_class)

    def _apply_revision(self, task: TaskRecord, package: TaskPackage,
                        attempt: _Attempt) -> TaskOutcome | None:
        changed = self.ledger.request_changes(task.id, "chief", attempt.feedback)
        retry_id = self._trace(
            task.id, sender="chief", receiver=task.assignee_role,
            kind=KIND_RETRY, parent=attempt.parent_id,
            objective=task.title, status="completed",
            detail={"feedback": attempt.feedback,
                    "revision": changed.revisions_used},
        )
        if changed.status == BLOCKED_HUMAN:
            self._trace(task.id, sender="chief", receiver="founder",
                        kind=KIND_BLOCK, parent=retry_id,
                        objective=task.title, status="blocked",
                        detail={"reason": "revision budget exhausted"})
            self.registry.record_outcome(
                package.prompt_id, package.prompt_version,
                f"chief-{task.id}", OUTCOME_BLOCKED,
            )
            return TaskOutcome(task_id=task.id, status=BLOCKED_HUMAN,
                               outcome_class=OUTCOME_BLOCKED,
                               detail="revision budget exhausted")
        self.ledger.start_revision(task.id, task.assignee_role, attempt.feedback)
        self.journal.record(
            "revision", f"{task.id} revision {changed.revisions_used}: "
            f"{attempt.feedback}", task_id=task.id,
        )
        attempt.parent_id = retry_id
        return None

    def execute_task(self, task_id: str) -> TaskOutcome:
        if not self.mission_id:
            self.mission_id = f"mission-{_tag()}"
        task, skipped = self._ensure_running(task_id)
        if skipped is not None:
            return skipped
        assert task is not None
        package, pa_id, failure = self._prepare_task(task)
        if failure is not None:
            return failure
        assert package is not None and pa_id is not None
        last_id = pa_id
        worktree: WorktreeHandle | None = None
        if self.worktree_isolation:
            try:
                manager = self._worktree_manager()
                worktree = manager.create(task.id)
            except WorktreeError as exc:
                return self._worktree_failure(
                    task, pa_id, "worktree creation", str(exc)
                )
            create_id = self._trace(
                task.id, sender="chief", receiver="worktree_manager",
                kind=KIND_WORKTREE, parent=pa_id, objective=task.title,
                status="completed",
                detail={
                    "action": "create",
                    "task_id": task.id,
                    "branch": worktree.branch,
                    "worktree_path": str(worktree.path),
                    "repo_root": str(self._worktree_manager().repo_root),
                    "base_ref": worktree.base_ref,
                },
            )
            last_id = create_id
        revision = 0
        while True:
            attempt = self._attempt(
                task, package, last_id, revision, worktree=worktree
            )
            if attempt.outcome is not None:
                outcome = attempt.outcome
                keep_worktree = outcome.status == APPROVED or (
                    outcome.detail.startswith("human-gated")
                )
                if worktree is not None and not keep_worktree:
                    self._cleanup_worktree(
                        task, worktree, outcome.detail or outcome.status, True
                    )
                return outcome
            blocked = self._apply_revision(task, package, attempt)
            if blocked is not None:
                if worktree is not None:
                    self._cleanup_worktree(
                        task, worktree, blocked.detail or blocked.status, True
                    )
                return blocked
            revision += 1
            last_id = attempt.parent_id

    # --- parallel roadmap scheduling (A-008) -------------------------------------

    def _worker_chief(self, models: dict[str, ModelBackend]) -> "ChiefEngineer":
        """A cloned engine with its own SQLite connections for one worker thread."""
        ledger = TaskLedger(self.ledger.db_path,
                            max_revisions=self.ledger.max_revisions)
        registry = PromptRegistry(self.registry.db_path,
                                  max_revisions=self.registry.max_revisions)
        journal = DecisionJournal(self.journal.db_path)
        return ChiefEngineer(
            self.config, ledger, registry, journal, self.checker, models,
            transcript_dir=self.transcript_dir,
            reviewer_role=self.reviewer_role, token_cap=self.token_cap,
            max_steps_per_run=self.max_steps, mission_id=self.mission_id,
            plugins=self.plugins, worktree_isolation=self.worktree_isolation,
            worktree_manager=self.worktree_manager,
        )

    def _execute_isolated(self, task_id: str,
                          models: dict[str, ModelBackend]) -> TaskOutcome:
        worker = self._worker_chief(models)
        try:
            return worker.execute_task(task_id)
        finally:
            worker.ledger.close()
            worker.registry.close()
            worker.journal.close()

    def _ready_specs(self, roadmap: Roadmap,
                     attempted: set[str]) -> list[TaskSpec]:
        ready: list[TaskSpec] = []
        for spec in roadmap.tasks:
            if spec.id in attempted:
                continue
            status = self.ledger.status_of(spec.id)
            if status not in (BACKLOG, READY):
                continue
            if all(self.ledger.status_of(dep) == APPROVED for dep in spec.depends):
                ready.append(spec)
        return ready

    def _run_batch(self, specs: list[TaskSpec], workers: int,
                   models_for_task: Callable[[str], dict[str, ModelBackend]] | None,
                   ) -> list[TaskOutcome]:
        if models_for_task is None:
            # One shared backend is sequential-use only; run in roadmap order.
            return [self.execute_task(spec.id) for spec in specs]
        if workers <= 1 or len(specs) <= 1:
            # Still use the per-task factory, just without a thread pool.
            return [self._execute_isolated(spec.id, models_for_task(spec.id))
                    for spec in specs]
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(self._execute_isolated, spec.id,
                            models_for_task(spec.id))
                for spec in specs
            ]
            # Collect in submission order: parallel execution, deterministic
            # reported outcome order.
            return [future.result() for future in futures]

    def _iter_ready_batches(self, roadmap: Roadmap, max_tasks: int,
                            workers: int,
                            ) -> Iterable[list[TaskSpec]]:
        attempted: set[str] = set()
        executed = 0
        while executed < max_tasks:
            ready = self._ready_specs(roadmap, attempted)
            if not ready:
                break
            batch = ready[: max_tasks - executed]
            attempted.update(spec.id for spec in batch)
            executed += len(batch)
            yield batch

    # --- roadmap session ----------------------------------------------------------

    def sync_roadmap(self, roadmap: Roadmap) -> list[str]:
        created: list[str] = []
        for spec in roadmap.tasks:
            try:
                self.ledger.get(spec.id)
            except LedgerError:
                self.ledger.create(
                    spec.id, spec.title, spec.role, spec.depends,
                    spec.human_gate, spec.scope, spec.exclusions, spec.acceptance,
                )
                created.append(spec.id)
        return created

    def run_roadmap(self, roadmap: Roadmap, max_tasks: int = 10,
                    recover: bool = True,
                    models_for_task: Callable[[str], dict[str, ModelBackend]] | None = None,
                    ) -> list[TaskOutcome]:
        """Execute the dependency DAG, optionally with independent workers.

        Ready tasks are batched in roadmap order. A batch runs sequentially
        when the worker count is 1, when only one task is ready, or when no
        per-task model factory is supplied (a shared backend is
        sequential-use only). Dependents become ready in the next batch once
        their dependencies are APPROVED.
        """
        if not self.mission_id:
            self.mission_id = f"mission-{_tag()}"
        if self.worktree_isolation and self.worktree_manager is None:
            self.worktree_manager = WorktreeManager(self._worktree_repo_root())
        if recover:
            from forge.recovery import plan_recovery

            plan = plan_recovery(
                self.ledger, self.config, self.config.limits.max_retries_per_run
            )
            if plan.interrupted:
                self.journal.record(
                    "recovery",
                    "recovered after interruption: "
                    + ", ".join(f"{i.task_id}({i.action})" for i in plan.interrupted),
                )
            for ws_name, files in plan.uncommitted.items():
                self.journal.record(
                    "uncommitted_changes",
                    f"workspace {ws_name} has uncommitted changes; "
                    "reported, not reverted: " + ", ".join(files[:5]),
                    reversible=False,
                )
        self.sync_roadmap(roadmap)
        workers = min(self.config.limits.max_parallel_workers, max_tasks)
        outcomes: list[TaskOutcome] = []
        for batch in self._iter_ready_batches(roadmap, max_tasks, workers):
            outcomes.extend(self._run_batch(batch, workers, models_for_task))
        return outcomes

    # --- reporting -------------------------------------------------------------------

    def daily_report(self) -> str:
        counts: dict[str, int] = {}
        for t in self.ledger.list_tasks():
            counts[t.status] = counts.get(t.status, 0) + 1
        approved = [t.id for t in self.ledger.list_tasks(APPROVED)]
        blocked = [t.id for t in self.ledger.list_tasks(BLOCKED_HUMAN)]
        lines = [
            f"VISHWAKARMA daily report — {_now()[:10]}",
            f"Approved ({len(approved)}): {', '.join(approved) or '-'}",
            f"Blocked-human ({len(blocked)}): {', '.join(blocked) or '-'}",
            f"Status counts: {json.dumps(counts, sort_keys=True)}",
            "Recent decisions:",
        ]
        for d in self.journal.recent(10):
            lines.append(f"- [{d['kind']}] {d['task_id'] or '-'}: {d['summary']}")
        return "\n".join(lines)
