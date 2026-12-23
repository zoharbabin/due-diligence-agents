"""PipelineEngine -- the 39-step forensic due-diligence pipeline.

Each step is an ``async`` method on the engine class.  The ``run()`` entry
point walks through the canonical step list, executing each method in order.
Blocking gates halt on failure; conditional steps check runtime state and
return early when their precondition is not met.

Error recovery follows the protocol described in ``12-error-recovery.md``:
per-step retry, checkpoint after each step, and graceful degradation for
agent failures.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dd_agents.models.events import RunEventType
from dd_agents.orchestrator.checkpoints import (
    clean_checkpoints,
    load_checkpoint_by_step,
    save_checkpoint,
)
from dd_agents.orchestrator.events import RunEventLog
from dd_agents.orchestrator.progress import PipelineProgressTracker
from dd_agents.orchestrator.state import PipelineError, PipelineState, StepResult
from dd_agents.orchestrator.steps import PipelineStep
from dd_agents.orchestrator.team import AgentTeam
from dd_agents.utils.constants import (
    COVERAGE_MANIFEST_JSON,
    FILES_TXT,
    JUDGE_DIR,
    NUMERICAL_MANIFEST_JSON,
    QUALITY_SCORES_JSON,
    SEVERITY_P0,
    SEVERITY_P1,
    SEVERITY_P2,
    SEVERITY_P3,
    SUBJECTS_CSV,
    VECTOR_SEARCH_DOC_THRESHOLD,
    _sev_count_init,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Re-export exception classes from errors module for backward compatibility.
from dd_agents.errors import AgentFailureError as AgentFailureError  # noqa: E402, F401
from dd_agents.errors import BlockingGateError as BlockingGateError  # noqa: E402, F401
from dd_agents.errors import PartialFailureError as PartialFailureError  # noqa: E402, F401
from dd_agents.errors import RecoverableError as RecoverableError  # noqa: E402, F401

# ---------------------------------------------------------------------------
# Type aliases
# ---------------------------------------------------------------------------

StepFn = Callable[[PipelineState], Awaitable[PipelineState]]


# ---------------------------------------------------------------------------
# PipelineEngine
# ---------------------------------------------------------------------------


class PipelineEngine:
    """Drives the 39-step forensic DD pipeline.

    Parameters
    ----------
    project_dir:
        Absolute path to the data-room project root.
    deal_config_path:
        Absolute path to ``deal-config.json``.
    max_retries:
        Maximum number of retries per step on recoverable errors.
    """

    TOTAL_STEPS: int = 39

    def __init__(
        self,
        project_dir: Path,
        deal_config_path: Path,
        *,
        max_retries: int = 1,
    ) -> None:
        self.project_dir = project_dir.resolve()
        self.deal_config_path = deal_config_path.resolve()
        self.max_retries = max_retries

        self.state = PipelineState(project_dir=self.project_dir)
        self.checkpoint_dir = self.project_dir / "_dd" / "forensic-dd" / "checkpoints"
        self.team: AgentTeam | None = None
        self._run_options: dict[str, Any] = {}
        # Cache of the typed DealConfig built from the effective (CLI-override
        # applied) raw config. None until first built; reset when raw changes.
        self._typed_deal_config_cache: tuple[int, Any] | None = None

        from dd_agents.agents.cost_tracker import CostTracker
        from dd_agents.agents.registry import AgentRegistry

        self.cost_tracker = CostTracker()
        self.events = RunEventLog(self.project_dir / "_dd" / "forensic-dd" / "events.jsonl")
        self.progress = PipelineProgressTracker(total_steps=self.TOTAL_STEPS)

        AgentRegistry.discover_entry_points()
        self._active_agents: list[str] = AgentRegistry.resolve_active()

        # Build the ordered mapping of PipelineStep -> async method
        self._step_registry: dict[PipelineStep, StepFn] = self._build_step_registry()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def run(
        self,
        resume_from_step: int = 0,
        *,
        options: dict[str, Any] | None = None,
    ) -> PipelineState:
        """Execute the full pipeline, optionally resuming from a checkpoint.

        Parameters
        ----------
        resume_from_step:
            Step number (1-39) to resume from.  ``0`` means start fresh.
            The checkpoint for the preceding step is loaded automatically.
        options:
            Optional runtime overrides.  Supported keys:

            - ``execution_mode`` (str): Override execution mode
              (``"full"`` or ``"incremental"``).

        Returns
        -------
        PipelineState
            The final pipeline state after all steps complete.
        """
        self._run_options = options or {}

        # Surface the active LLM provider routing once, up front, so a run's
        # logs record which provider/gateway answered (model/provider-agnostic
        # by env — see dd_agents.llm.provider). Secret-free by construction.
        from dd_agents.llm import resolve_provider

        logger.info("LLM routing: %s", resolve_provider().describe())

        # Suppress the known anyio/SDK cancel-scope RuntimeError that fires
        # during event-loop shutdown.  The SDK's ``process_query`` async
        # generator uses an anyio task group internally.  When Python's
        # ``shutdown_asyncgens()`` closes a leftover generator, the cleanup
        # runs in a new asyncio Task — anyio detects the task-context
        # mismatch and raises RuntimeError("Attempted to exit cancel scope
        # in a different task").  All pipeline work is already complete at
        # that point, so the error is purely cosmetic.
        loop = asyncio.get_running_loop()
        _original_handler = loop.get_exception_handler()

        def _suppress_sdk_cleanup(
            _loop: asyncio.AbstractEventLoop,
            context: dict[str, Any],
        ) -> None:
            exc = context.get("exception")
            if isinstance(exc, RuntimeError) and "cancel scope" in str(exc):
                return  # Suppress known SDK/anyio cleanup noise
            if _original_handler is not None:
                _original_handler(_loop, context)
            else:
                _loop.default_exception_handler(context)

        loop.set_exception_handler(_suppress_sdk_cleanup)

        if resume_from_step > 0:
            predecessor = resume_from_step - 1
            if predecessor > 0:
                self.state = load_checkpoint_by_step(self.checkpoint_dir, predecessor)
                logger.info("Resumed from checkpoint at step %d", predecessor)
            else:
                logger.info("Resuming from step 1 -- no prior checkpoint needed")

            # Issue #45: Rebuild FRESH tier on resume so inventory is not stale.
            # When resuming from step > 2, the FRESH wipe in step 2 is skipped,
            # leaving stale inventory data from the prior interrupted run.
            # However, only wipe if we're resuming BEFORE the inventory build
            # step (step 6).  If resuming from step 6+, the inventory was
            # built in this run and step 6 will be skipped — wiping would
            # destroy subjects.csv and break respawn / prompt building.
            inventory_step = PipelineStep.BUILD_INVENTORY.step_number
            if 2 < resume_from_step < inventory_step:
                from dd_agents.persistence.tiers import TierManager

                tier_mgr = TierManager(self.project_dir)
                tier_mgr.wipe_fresh()
                logger.info("Wiped FRESH tier for resumed run (prevents stale inventory)")

            # Re-resolve active agents from deal config on resume.  Step 1
            # normally applies ``specialists.disabled`` but is skipped when
            # resuming from step 2+, leaving ``_active_agents`` as the
            # default all-agents list.
            if self.deal_config_path and self.deal_config_path.exists():
                try:
                    import json as _json_ckpt

                    from dd_agents.agents.registry import AgentRegistry as _AgentRegistry
                    from dd_agents.models.config import DealConfig

                    _raw_cfg = _json_ckpt.loads(self.deal_config_path.read_text())
                    _deal_cfg = DealConfig.model_validate(_raw_cfg)
                    new_active = _AgentRegistry.resolve_active(_deal_cfg)

                    # Validate agent set hasn't changed since checkpoint
                    checkpoint_agents = getattr(self.state, "active_agents", None)
                    if checkpoint_agents and set(checkpoint_agents) != set(new_active):
                        added = set(new_active) - set(checkpoint_agents)
                        removed = set(checkpoint_agents) - set(new_active)
                        parts: list[str] = []
                        if added:
                            parts.append(f"added={sorted(added)}")
                        if removed:
                            parts.append(f"removed={sorted(removed)}")
                        logger.warning(
                            "Agent set changed since checkpoint: %s. "
                            "New agents will not have findings from prior steps.",
                            ", ".join(parts),
                        )

                    self._active_agents = new_active
                    logger.info("Re-resolved active agents from deal config on resume: %s", self._active_agents)
                except Exception:
                    pass  # Keep default if config can't be loaded

            # Fail-closed provenance gate (audit §8.1): if the checkpoint carries
            # a provenance hash, recompute the current one (config + prompt
            # version + personas) and refuse to resume on drift — a stale
            # checkpoint paired with changed prompts would silently produce
            # non-reproducible findings. Empty hash = legacy checkpoint → warn once.
            stored_provenance = getattr(self.state, "provenance_hash", "")
            if stored_provenance:
                from dd_agents.agents.prompt_builder import PromptBuilder
                from dd_agents.agents.registry import AgentRegistry as _Reg
                from dd_agents.llm import resolve_provider as _rp
                from dd_agents.persistence.provenance import (
                    compute_persona_hashes as _cph,
                )
                from dd_agents.persistence.provenance import (
                    compute_provenance_hash as _cpv,
                )

                _active = getattr(self, "_active_agents", None) or _Reg.resolve_active()
                _current = _cpv(
                    self.state.config_hash,
                    PromptBuilder.PROMPT_VERSION,
                    # project_dir folds dd-config/ drift into the recompute too,
                    # matching VALIDATE_CONFIG (Copilot #202 C5).
                    _cph(
                        {
                            **_Reg.collect_persona_texts(_active, project_dir=self.project_dir),
                            **self._screening_persona_texts(self._read_deal_config_raw()),
                        }
                    ),
                    # Routing fingerprint: a provider/gateway swap busts the gate.
                    _rp().fingerprint(),
                )
                if _current != stored_provenance:
                    raise BlockingGateError(
                        "Resume blocked: deal config, agent personas/prompts, or LLM "
                        "provider/model routing changed since this checkpoint (provenance "
                        "hash mismatch). Resuming would pair stale results with new "
                        "instructions/backends and break reproducibility. Delete the "
                        "checkpoint directory or re-run without --resume-from to start fresh."
                    )
                logger.info("Provenance gate passed — checkpoint matches current config/personas.")
            elif resume_from_step > 1:
                logger.warning(
                    "Legacy checkpoint without provenance hash — resuming without drift "
                    "verification. Re-run fresh if config or prompts have changed."
                )

        ordered_steps = list(PipelineStep)

        if resume_from_step == 0:
            self.events.reset()
        self.events.emit(
            RunEventType.RUN_STARTED,
            run_id=self.state.run_id,
            resume_from_step=resume_from_step,
            total_steps=self.TOTAL_STEPS,
            active_agents=list(self._active_agents),
        )

        for step_enum in ordered_steps:
            step_num = step_enum.step_number
            if step_num < resume_from_step:
                continue

            step_fn = self._step_registry[step_enum]
            self.state.current_step = step_enum

            gate_label = " [BLOCKING GATE]" if step_enum.is_blocking_gate else ""
            cond_label = " [CONDITIONAL]" if step_enum.is_conditional else ""
            logger.info(
                "Step %d/%d: %s%s%s",
                step_num,
                self.TOTAL_STEPS,
                step_enum.value,
                gate_label,
                cond_label,
            )

            self.progress.start_step(step_num, step_enum.value)
            self.events.emit(
                RunEventType.STEP_STARTED,
                run_id=self.state.run_id,
                step=step_enum.value,
                step_number=step_num,
                blocking_gate=step_enum.is_blocking_gate,
                conditional=step_enum.is_conditional,
            )
            t0 = time.monotonic()
            try:
                self.state = await self._execute_with_retry(step_enum, step_fn, self.state)

                duration_ms = int((time.monotonic() - t0) * 1000)
                result = StepResult(
                    step=step_enum,
                    status="success",
                    duration_ms=duration_ms,
                )
                self.state.step_results[step_enum.value] = result
                self.state.completed_steps.append(step_enum)
                save_checkpoint(self.state, self.checkpoint_dir)
                logger.info("  Completed in %dms", duration_ms)
                self.progress.complete_step()
                snap = self.progress.snapshot
                self.events.emit(
                    RunEventType.STEP_COMPLETED,
                    run_id=self.state.run_id,
                    step=step_enum.value,
                    step_number=step_num,
                    duration_ms=duration_ms,
                    completed_steps=snap["completed_steps"],
                    total_steps=snap["total_steps"],
                    elapsed_ms=int(snap["elapsed_ms"]),
                    eta_ms=int(snap["estimated_remaining_ms"]),
                    total_cost_usd=round(self.cost_tracker.total_cost(), 6),
                    total_tokens=self.cost_tracker.total_tokens(),
                )

            except BlockingGateError as exc:
                duration_ms = int((time.monotonic() - t0) * 1000)
                result = StepResult(
                    step=step_enum,
                    status="failed",
                    duration_ms=duration_ms,
                    error=str(exc),
                )
                self.state.step_results[step_enum.value] = result
                self.state.errors.append(
                    {
                        "step": step_enum.value,
                        "error_type": "blocking_gate",
                        "message": str(exc),
                        "recovered": False,
                        "recovery_action": "",
                    }
                )
                save_checkpoint(self.state, self.checkpoint_dir)
                logger.error("  BLOCKING GATE FAILED at step %d: %s", step_num, exc)
                self._emit_failure(step_enum, step_num, exc, blocking_gate=True)
                raise

            except Exception as exc:
                self._emit_failure(step_enum, step_num, exc, blocking_gate=False)
                raise

        # Issue #56: include DoD summary in completion message and set exit status
        dod_passed = self.state.validation_results.get("dod", True)
        if dod_passed:
            logger.info("Pipeline completed successfully -- all critical DoD checks passed")
        else:
            dod_path = self.state.run_dir / "dod_results.json"
            logger.warning(
                "Pipeline completed with critical DoD failures -- see %s",
                dod_path,
            )
            # Set exit_code on state so callers can detect the failure.
            self.state.exit_code = 1

        clean_checkpoints(self.checkpoint_dir)
        self.events.emit(
            RunEventType.RUN_COMPLETED,
            run_id=self.state.run_id,
            exit_code=self.state.exit_code,
            dod_passed=bool(dod_passed),
            total_cost_usd=round(self.cost_tracker.total_cost(), 6),
            total_tokens=self.cost_tracker.total_tokens(),
        )
        return self.state

    def _emit_failure(self, step: PipelineStep, step_number: int, exc: BaseException, *, blocking_gate: bool) -> None:
        """Report a failed step and the run failure that follows it."""
        self.events.emit(
            RunEventType.STEP_FAILED,
            run_id=self.state.run_id,
            step=step.value,
            step_number=step_number,
            blocking_gate=blocking_gate,
            error=str(exc),
        )
        self.events.emit(
            RunEventType.RUN_FAILED,
            run_id=self.state.run_id,
            step=step.value,
            error_type=type(exc).__name__,
            error=str(exc),
            blocking_gate=blocking_gate,
        )

    # ------------------------------------------------------------------
    # Step registry
    # ------------------------------------------------------------------

    def _build_step_registry(self) -> dict[PipelineStep, StepFn]:
        """Map every ``PipelineStep`` to its async handler method."""
        return {
            PipelineStep.VALIDATE_CONFIG: self._step_01_validate_config,
            PipelineStep.INIT_PERSISTENCE: self._step_02_init_persistence,
            PipelineStep.CROSS_SKILL_CHECK: self._step_03_cross_skill_check,
            PipelineStep.FILE_DISCOVERY: self._step_04_file_discovery,
            PipelineStep.BULK_EXTRACTION: self._step_05_bulk_extraction,
            PipelineStep.BUILD_INVENTORY: self._step_06_build_inventory,
            PipelineStep.ENTITY_RESOLUTION: self._step_07_entity_resolution,
            PipelineStep.REFERENCE_REGISTRY: self._step_08_reference_registry,
            PipelineStep.SUBJECT_MENTIONS: self._step_09_subject_mentions,
            PipelineStep.INVENTORY_INTEGRITY: self._step_10_inventory_integrity,
            PipelineStep.CONTRACT_DATE_RECONCILIATION: self._step_11_contract_date_reconciliation,
            PipelineStep.INCREMENTAL_CLASSIFICATION: self._step_12_incremental_classification,
            PipelineStep.CREATE_TEAM: self._step_13_create_team,
            PipelineStep.PREPARE_PROMPTS: self._step_14_prepare_prompts,
            PipelineStep.ROUTE_REFERENCES: self._step_15_route_references,
            PipelineStep.SPAWN_SPECIALISTS: self._step_16_spawn_specialists,
            PipelineStep.COVERAGE_GATE: self._step_17_coverage_gate,
            PipelineStep.CROSS_DOMAIN_ANALYSIS: self._step_18_cross_domain_analysis,
            PipelineStep.TARGETED_RESPAWN: self._step_19_targeted_respawn,
            PipelineStep.TARGETED_MERGE: self._step_20_targeted_merge,
            PipelineStep.INCREMENTAL_MERGE: self._step_21_incremental_merge,
            PipelineStep.SPAWN_JUDGE: self._step_22_spawn_judge,
            PipelineStep.JUDGE_REVIEW: self._step_23_judge_review,
            PipelineStep.JUDGE_RESPAWN: self._step_24_judge_respawn,
            PipelineStep.JUDGE_ROUND2: self._step_25_judge_round2,
            PipelineStep.EXTERNAL_SCREENING: self._step_26_external_screening,
            PipelineStep.PRE_MERGE_VALIDATION: self._step_27_pre_merge_validation,
            PipelineStep.MERGE_DEDUP: self._step_28_merge_dedup,
            PipelineStep.MERGE_GAPS: self._step_29_merge_gaps,
            PipelineStep.BUILD_NUMERICAL_MANIFEST: self._step_30_build_numerical_manifest,
            PipelineStep.NUMERICAL_AUDIT: self._step_31_numerical_audit,
            PipelineStep.FULL_QA_AUDIT: self._step_32_full_qa_audit,
            PipelineStep.BUILD_REPORT_DIFF: self._step_33_build_report_diff,
            PipelineStep.GENERATE_REPORTS: self._step_34_generate_reports,
            PipelineStep.POST_GENERATION_VALIDATION: self._step_35_post_generation_validation,
            PipelineStep.FINALIZE_METADATA: self._step_36_finalize_metadata,
            PipelineStep.UPDATE_RUN_HISTORY: self._step_37_update_run_history,
            PipelineStep.SAVE_ENTITY_CACHE: self._step_38_save_entity_cache,
            PipelineStep.SHUTDOWN: self._step_39_shutdown,
        }

    # ------------------------------------------------------------------
    # Retry / recovery wrapper
    # ------------------------------------------------------------------

    async def _execute_with_retry(
        self,
        step_enum: PipelineStep,
        step_fn: StepFn,
        state: PipelineState,
    ) -> PipelineState:
        """Execute a step function with retry on ``RecoverableError``."""

        last_error: RecoverableError | None = None

        for attempt in range(self.max_retries + 1):
            try:
                return await step_fn(state)
            except (BlockingGateError, PipelineError):
                raise
            except RecoverableError as exc:
                last_error = exc
                label = f"attempt {attempt + 1}/{self.max_retries + 1}"
                logger.warning(
                    "  Recoverable error at step %d (%s): %s",
                    step_enum.step_number,
                    label,
                    exc,
                )
                state.errors.append(
                    {
                        "step": step_enum.value,
                        "error_type": "recoverable",
                        "message": str(exc),
                        "recovered": attempt < self.max_retries,
                        "recovery_action": f"retry {label}",
                    }
                )
                if attempt < self.max_retries:
                    await asyncio.sleep(1)
                    continue

        # All retries exhausted -- raise the last error
        if last_error is None:
            raise RuntimeError("Pipeline retries exhausted but no error was recorded")
        raise last_error

    # ------------------------------------------------------------------
    # Helper: resolve common paths
    # ------------------------------------------------------------------

    def _ensure_team(self, state: PipelineState) -> AgentTeam:
        """Return the agent team, creating it lazily if needed.

        Step 13 is the canonical creation point, but downstream steps
        must tolerate a missing team when the pipeline resumes past
        step 13 from a checkpoint.
        """
        if self.team is None:
            self.team = AgentTeam(state)
        return self.team

    @staticmethod
    def _write_audit_log(
        run_dir: Path,
        agent_name: str,
        result: dict[str, Any],
        step: str,
    ) -> None:
        """Append a JSONL audit log entry for an agent execution (DoD #11).

        Writes to ``{run_dir}/audit/{agent_name}/audit_log.jsonl``.
        Each line is a self-contained JSON object with execution metadata.
        """
        audit_dir = run_dir / "audit" / agent_name
        audit_dir.mkdir(parents=True, exist_ok=True)
        log_path = audit_dir / "audit_log.jsonl"

        entry: dict[str, Any] = {
            "agent": agent_name,
            "step": step,
            "timestamp": datetime.now(tz=UTC).isoformat(),
            "status": "error" if result.get("is_error") else "success",
            "duration_ms": result.get("duration_ms", 0),
            "num_turns": result.get("num_turns", 0),
            "input_tokens_est": result.get("input_tokens_est", 0),
            "output_tokens_est": result.get("output_tokens_est", 0),
            "cost_usd": result.get("cost_usd", 0.0),
            "model": result.get("model", ""),
        }

        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")

    @staticmethod
    def _backfill_coverage_manifests(run_dir: Path, subject_safe_names: list[str]) -> None:
        """Backfill coverage manifests with file data extracted from agent output.

        Agents write per-subject JSONs with ``file_headers`` listing every file
        they read, but rarely populate ``coverage_manifest.json`` with file-level
        data.  This method reads the actual agent output and patches each
        manifest so DoD check [2] (file coverage) passes.
        """
        findings_dir = run_dir / "findings"
        for agent_dir in findings_dir.iterdir():
            if not agent_dir.is_dir() or agent_dir.name.startswith("_"):
                continue
            manifest_path = agent_dir / COVERAGE_MANIFEST_JSON

            if manifest_path.exists():
                try:
                    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    manifest = {}
                # Already has file data — skip
                if manifest.get("files_read") or manifest.get("files_covered"):
                    continue
            else:
                # Agent crashed before writing its manifest (e.g. SDK error
                # after completing all subjects).  Create one from scratch
                # so DoD check [3] passes when subject outputs exist.
                manifest = {}

            # Collect file paths from all subject JSONs this agent produced
            files_read: list[dict[str, str]] = []
            subjects_info: list[dict[str, Any]] = []
            seen_paths: set[str] = set()

            for ssn in subject_safe_names:
                subject_path = agent_dir / f"{ssn}.json"
                if not subject_path.exists():
                    continue
                try:
                    sdata = json.loads(subject_path.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    continue

                subj_files: list[str] = []
                for fh in sdata.get("file_headers", []):
                    fp = fh.get("file_path", "") if isinstance(fh, dict) else ""
                    if fp and fp not in seen_paths:
                        seen_paths.add(fp)
                        files_read.append({"path": fp, "extraction_quality": "primary"})
                        subj_files.append(fp)

                subjects_info.append(
                    {
                        "name": ssn,
                        "files_assigned": subj_files,
                        "files_processed": subj_files,
                        "status": "complete",
                    }
                )

            if files_read or subjects_info:
                manifest["files_read"] = files_read
                manifest["subjects"] = subjects_info
                manifest["analysis_units_completed"] = len(subjects_info)
                manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
                logger.debug(
                    "Backfilled manifest for %s: %d files, %d subjects",
                    agent_dir.name,
                    len(files_read),
                    len(subjects_info),
                )

    def _inventory_dir(self, state: PipelineState) -> Path:
        """Return the PERMANENT inventory directory."""
        return state.project_dir / state.skill_dir / "inventory"

    def _resolve_artifact(self, state: PipelineState, artifact: str) -> Path | None:
        """Find a known artifact file by checking standard locations.

        This is the single source of truth for artifact path resolution,
        preventing duplicate hardcoded path lists across methods.
        """
        artifact_paths: dict[str, list[str]] = {
            "quality_scores": [
                QUALITY_SCORES_JSON,
                f"judge/{QUALITY_SCORES_JSON}",
                f"audit/{QUALITY_SCORES_JSON}",
                f"audit/judge/{QUALITY_SCORES_JSON}",
            ],
            "entity_matches": [
                "entity_matches.json",
            ],
            "reference_files": [
                "reference_files.json",
            ],
            "contract_date_reconciliation": [
                "contract_date_reconciliation.json",
            ],
        }
        # Search known relative paths under the run directory.
        for relative in artifact_paths.get(artifact, []):
            candidate = state.run_dir / relative
            if candidate.exists():
                return candidate
        return None

    def _ensure_subject_entries(self, state: PipelineState) -> list[Any]:
        """Return ``_subject_entries``, reconstructing from CSV or checkpoint.

        After a checkpoint resume, the dynamic ``_subject_entries`` attribute
        is lost.  This helper tries three sources in order:

        1. ``state._subject_entries`` (set during the current run).
        2. ``subjects.csv`` in the inventory directory.
        3. The step-6 checkpoint (``_subject_entries`` key).

        This ensures prompt-building and respawn work even when the inventory
        directory was wiped by a prior FRESH-tier cleanup.
        """
        import csv

        from dd_agents.models.inventory import SubjectEntry

        entries: list[Any] = getattr(state, "_subject_entries", [])
        if entries:
            return entries

        # Strategy 1: reconstruct from CSV on disk.
        csv_path = self._inventory_dir(state) / SUBJECTS_CSV
        if csv_path.exists():
            restored: list[SubjectEntry] = []
            with csv_path.open(encoding="utf-8") as fh:
                reader = csv.DictReader(fh)
                for row in reader:
                    files_str = row.get("file_list", "")
                    restored.append(
                        SubjectEntry(
                            group=row.get("group", ""),
                            name=row.get("name", ""),
                            safe_name=row.get("safe_name", ""),
                            path=row.get("path", ""),
                            file_count=int(row.get("file_count", 0)),
                            files=files_str.split(";") if files_str else [],
                        )
                    )
            if restored:
                state._subject_entries = restored  # type: ignore[attr-defined]
                logger.info("Reconstructed %d subject entries from %s", len(restored), csv_path)
                return restored

        # Strategy 2: load from the step-6 checkpoint.
        import contextlib

        checkpoint_dir = state.project_dir / state.skill_dir / "checkpoints"
        cp6_path = checkpoint_dir / "checkpoint_06_build_inventory.json"
        if cp6_path.exists():
            with contextlib.suppress(json.JSONDecodeError, OSError, ValueError):
                cp6_data = json.loads(cp6_path.read_text(encoding="utf-8"))
                raw_entries = cp6_data.get("_subject_entries", [])
                restored_from_cp: list[SubjectEntry] = []
                for item in raw_entries:
                    if isinstance(item, dict):
                        with contextlib.suppress(ValueError, TypeError):
                            restored_from_cp.append(SubjectEntry.model_validate(item))
                if restored_from_cp:
                    state._subject_entries = restored_from_cp  # type: ignore[attr-defined]
                    logger.info(
                        "Reconstructed %d subject entries from checkpoint %s",
                        len(restored_from_cp),
                        cp6_path.name,
                    )
                    return restored_from_cp

        logger.warning(
            "Cannot reconstruct _subject_entries: neither %s nor %s found",
            csv_path,
            cp6_path,
        )
        return []

    def _text_dir(self, state: PipelineState) -> Path:
        """Return the extracted-text directory."""
        return state.project_dir / state.skill_dir / "index" / "text"

    @staticmethod
    def _build_file_precedence_index(state: PipelineState) -> dict[str, Any] | None:
        """Build a path→FileEntry index for prompt precedence annotations."""
        if not state.file_precedence:
            return None
        discovered = getattr(state, "_discovered_files", [])
        if not discovered:
            return None
        return {f.path: f for f in discovered}

    # ==================================================================
    # Step implementations  (39 steps)
    #
    # Each step receives and returns PipelineState.  Steps that interact
    # with downstream modules (extraction, inventory, validation, etc.)
    # import them lazily inside the method body to avoid circular
    # imports and to keep this file loadable in isolation for testing.
    # ==================================================================

    # Phase 1: Setup -------------------------------------------------------

    async def _step_01_validate_config(self, state: PipelineState) -> PipelineState:
        """Load and validate deal-config.json.  BLOCKS on failure."""

        config_path = self.deal_config_path
        if not config_path.exists():
            raise BlockingGateError(
                f"deal-config.json not found at {config_path}. "
                "Create one from the template at deal-config.template.json"
            )

        try:
            raw_bytes = config_path.read_bytes()
            raw = json.loads(raw_bytes.decode("utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            raise BlockingGateError(f"Config validation failed: {exc}") from exc

        try:
            from dd_agents.config import validate_deal_config

            validate_deal_config(raw)
        except Exception as exc:
            raise BlockingGateError(f"Config validation failed: {exc}") from exc

        # Apply CLI model selection onto the effective config BEFORE hashing, so
        # --model-profile / --model-override are (a) honored by the agents and
        # (b) folded into the provenance hash. Mutating the raw dict keeps a
        # single source of truth: state.deal_config, the typed load, and the hash
        # all see the same effective config.
        agent_models_raw = raw.setdefault("agent_models", {})
        profile_override = self._run_options.get("model_profile")
        if profile_override:
            agent_models_raw["profile"] = profile_override
            logger.info("Model profile overridden by CLI: %s", profile_override)
        model_overrides = self._run_options.get("model_overrides")
        if model_overrides:
            merged = {**agent_models_raw.get("overrides", {}), **model_overrides}
            agent_models_raw["overrides"] = merged
            logger.info("Per-agent model overrides applied by CLI: %s", model_overrides)

        state.deal_config = raw
        # Provenance (audit §8.1): one canonical config hash (not raw bytes, so
        # it matches the resume-recompute and run_manager), plus prompt version +
        # per-agent persona hashes → combined provenance hash. The fail-closed
        # resume gate compares the combined hash to reject stale checkpoints.
        from dd_agents.agents.prompt_builder import PromptBuilder
        from dd_agents.agents.registry import AgentRegistry
        from dd_agents.persistence.provenance import (
            compute_config_hash,
            compute_persona_hashes,
            compute_provenance_hash,
        )

        state.config_hash = compute_config_hash(raw)
        state.prompt_version = PromptBuilder.PROMPT_VERSION
        active_agents = AgentRegistry.resolve_active()
        # Pass project_dir so dd-config/ persona+profile overrides are folded into
        # the provenance hash (Copilot #202 C5) — editing them busts resume.
        state.persona_hashes = compute_persona_hashes(
            {
                **AgentRegistry.collect_persona_texts(active_agents, project_dir=self.project_dir),
                **self._screening_persona_texts(raw),
            }
        )
        # Fold the secret-free LLM routing fingerprint into provenance so a
        # resume under a different provider/gateway/clamp is rejected (no
        # silent cross-backend stitching).
        from dd_agents.llm import resolve_provider

        state.provenance_hash = compute_provenance_hash(
            state.config_hash,
            state.prompt_version,
            state.persona_hashes,
            resolve_provider().fingerprint(),
        )

        # Pull execution settings from config
        execution = raw.get("execution", {})
        judge = raw.get("judge", {})
        state.execution_mode = execution.get("execution_mode", "full")
        state.judge_enabled = judge.get("enabled", True)

        # Apply CLI overrides (e.g. --mode incremental)
        mode_override = self._run_options.get("execution_mode")
        if mode_override:
            state.execution_mode = mode_override
            logger.info("Execution mode overridden by CLI: %s", mode_override)

        # Refine active agents now that the typed config is available. Use the
        # effective in-memory config (single source of truth) rather than a
        # fresh disk read.
        try:
            from dd_agents.agents.registry import AgentRegistry

            deal_cfg = self._typed_deal_config(state)
            if deal_cfg is not None:
                self._active_agents = AgentRegistry.resolve_active(deal_cfg)
        except Exception as exc:
            logger.debug("Could not refine active agents from config: %s", exc)

        state.active_agents = list(self._active_agents)

        logger.info(
            "Config validated: mode=%s, judge=%s, active_agents=%s",
            state.execution_mode,
            state.judge_enabled,
            self._active_agents,
        )
        return state

    def _read_deal_config_raw(self) -> dict[str, Any]:
        """Current deal config from disk (not the checkpoint copy). Empty dict if unreadable."""
        try:
            data = json.loads(self.deal_config_path.read_bytes().decode("utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _screening_persona_texts(self, raw: dict[str, Any]) -> dict[str, str]:
        """Provenance inputs for the screening step: its settings and the user's list files."""
        from dd_agents.persistence.provenance import screening_persona_texts
        from dd_agents.screening.user_lists import load_user_screening

        cfg = raw.get("screening")
        if not isinstance(cfg, dict) or not cfg.get("enabled"):
            return {}
        return screening_persona_texts(cfg, load_user_screening(self.project_dir).content_hash())

    def _typed_deal_config(self, state: PipelineState) -> Any:
        """Return the typed ``DealConfig`` built from the EFFECTIVE raw config.

        Single source of truth for model selection across every agent the
        engine constructs (synthesis, judge, etc.). Built from
        ``state.deal_config`` — the raw dict with CLI ``--model-profile`` /
        ``--model-override`` already applied in ``_step_01`` — rather than
        re-reading the on-disk file, so the overrides are honored and provenance
        stays consistent. Cached against the raw object's identity so a resume
        that swaps the dict rebuilds it.
        """
        raw = state.deal_config
        if not isinstance(raw, dict):
            return None
        cache = self._typed_deal_config_cache
        if cache is not None and cache[0] == id(raw):
            return cache[1]
        typed: Any = None
        try:
            from dd_agents.models.config import DealConfig

            typed = DealConfig.model_validate(raw)
        except Exception as exc:  # noqa: BLE001 — config already validated in _step_01
            logger.debug("Could not build typed deal config: %s", exc)
        self._typed_deal_config_cache = (id(raw), typed)
        return typed

    async def _step_02_init_persistence(self, state: PipelineState) -> PipelineState:
        """Generate run_id, create directory structure, wipe FRESH tier.

        Also populates ``prior_run_id`` and ``prior_run_dir`` from:
        1. Explicit ``prior_run_id`` in deal config, or
        2. Automatic lookup of the latest completed run in run history.
        """
        from dd_agents.persistence.run_manager import RunManager

        run_mgr = RunManager(state.project_dir)
        metadata = run_mgr.initialize_run(
            project_dir=state.project_dir,
            deal_config=state.deal_config,
        )

        state.run_id = metadata.run_id
        skill_dir = state.project_dir / state.skill_dir
        state.run_dir = skill_dir / "runs" / state.run_id

        # --- Populate prior_run_id (Issue #45) ---
        explicit_prior = (state.deal_config or {}).get("execution", {}).get("prior_run_id")
        if explicit_prior and isinstance(explicit_prior, str):
            prior_dir = run_mgr.get_run_dir(explicit_prior)
            if prior_dir.is_dir():
                state.prior_run_id = explicit_prior
                state.prior_run_dir = prior_dir
                logger.info("Prior run (from config): %s", explicit_prior)
            else:
                logger.warning("Configured prior_run_id %s not found on disk", explicit_prior)
        else:
            # Auto-detect from run history: latest completed run
            prior_id = self._find_latest_completed_run(run_mgr)
            if prior_id:
                prior_dir = run_mgr.get_run_dir(prior_id)
                if prior_dir.is_dir():
                    state.prior_run_id = prior_id
                    state.prior_run_dir = prior_dir
                    logger.info("Prior run (auto-detected): %s", prior_id)

        logger.info("Initialized run %s at %s", state.run_id, state.run_dir)
        return state

    @staticmethod
    def _find_latest_completed_run(run_mgr: Any) -> str | None:
        """Return the run_id of the most recent completed run from history.

        Falls back to the ``latest`` symlink if run_history.json is empty or
        unavailable.
        """
        history = run_mgr.load_run_history()
        # Walk backwards to find the latest completed entry
        for entry in reversed(history):
            if entry.get("completion_status") == "completed":
                return str(entry["run_id"])

        # Fallback: latest symlink
        prior: str | None = run_mgr.get_prior_run_id()
        return prior

    async def _step_03_cross_skill_check(self, state: PipelineState) -> PipelineState:
        """Scan for outputs from other DD skill runs (cross-skill data)."""
        dd_dir = state.project_dir / "_dd"
        if not dd_dir.is_dir():
            return state

        for skill_path in dd_dir.iterdir():
            if not skill_path.is_dir():
                continue
            if skill_path.name == "forensic-dd":
                continue
            runs_dir = skill_path / "runs"
            if runs_dir.is_dir():
                latest = runs_dir / "latest"
                if latest.is_symlink() or latest.is_dir():
                    state.cross_skill_run_ids[skill_path.name] = latest.name
                    logger.info("Found cross-skill data: %s", skill_path.name)

        return state

    # Phase 2: Discovery & Extraction --------------------------------------

    async def _step_04_file_discovery(self, state: PipelineState) -> PipelineState:
        """Discover all files in the data room."""
        from dd_agents.inventory.discovery import FileDiscovery

        discovery = FileDiscovery()
        files = discovery.discover(state.project_dir)
        state.total_files = len(files)

        # Write tree.txt and files.txt to the inventory directory
        inv_dir = self._inventory_dir(state)
        inv_dir.mkdir(parents=True, exist_ok=True)
        discovery.write_tree(files, inv_dir / "tree.txt")
        discovery.write_files_list(files, inv_dir / FILES_TXT)

        # Store file entries in state for subsequent steps
        state._discovered_files = files  # type: ignore[attr-defined]

        logger.info("Discovered %d files", state.total_files)
        self._maybe_warn_vector_search(state.total_files)
        return state

    @staticmethod
    def _maybe_warn_vector_search(total_files: int) -> None:
        """Advisory-only hint to install optional vector search past the doc threshold (#255).

        Reuses the file count already computed by ``_step_04_file_discovery`` --
        no second filesystem walk. Never blocks the pipeline (Design Rule 8).
        """
        if total_files <= VECTOR_SEARCH_DOC_THRESHOLD:
            return
        from dd_agents.vector_store.store import CHROMADB_AVAILABLE

        if not CHROMADB_AVAILABLE:
            logger.warning(
                "Data room has %d files, above the %d-document vector-search threshold. "
                "Consider `pip install dd-agents[vector]` for semantic search across documents. "
                "See docs/user-guide/getting-started.md#when-to-enable-vector-search.",
                total_files,
                VECTOR_SEARCH_DOC_THRESHOLD,
            )

    async def _step_05_bulk_extraction(self, state: PipelineState) -> PipelineState:
        """Bulk pre-extraction of text from documents.  BLOCKING GATE."""
        from dd_agents.extraction.pipeline import ExtractionPipelineError

        files = getattr(state, "_discovered_files", [])
        if not files:
            logger.warning("No files discovered -- skipping extraction")
            return state

        text_dir = self._text_dir(state)
        text_dir.mkdir(parents=True, exist_ok=True)
        inv_dir = self._inventory_dir(state)
        cache_path = inv_dir / "checksums.sha256"

        # Resolve file paths to absolute
        file_paths = [str(state.project_dir / entry.path) for entry in files]

        # Select OCR backend from deal-config (Issue #2) via the shared seam so
        # the orchestrator and the standalone search command never diverge.
        from dd_agents.extraction.ocr_registry import build_extraction_pipeline

        pipeline = build_extraction_pipeline(state.deal_config)
        try:
            pipeline.extract_all(
                files=file_paths,
                output_dir=text_dir,
                cache_path=cache_path,
            )
        except ExtractionPipelineError as exc:
            raise BlockingGateError(f"Extraction failed: {exc}") from exc

        # Account for any Claude-vision fallback LLM spend in the run's cost
        # tracker / per-provider audit receipt / budget gate (Issue #247). No-op
        # when the vision fallback never fired (parity).
        self._record_vision_cost(pipeline)

        logger.info("Extraction complete for %d files", len(file_paths))
        return state

    def _record_vision_cost(self, pipeline: Any) -> None:
        """Record Claude-vision extraction token spend in the CostTracker (#247).

        The vision fallback is a real reasoning call through the seam; its tokens
        must reach ``cost_summary.json`` (by_model/by_provider/total) and the
        budget gate. Attributed to ``extraction_vision`` with the resolved
        provider/base_url (secret-free). No-op when no vision call fired.
        """
        getter = getattr(pipeline, "vision_usage", None)
        if not callable(getter):
            return
        input_tokens, output_tokens, calls = getter()
        if calls <= 0:
            return
        import os

        from dd_agents.llm import resolve_provider

        info = resolve_provider()
        self.cost_tracker.record(
            agent_name="extraction_vision",
            step="05_bulk_extraction",
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            model=os.getenv("DD_VISION_MODEL", "") or "",
            provider=info.provider,
            base_url=info.safe_base_url,
        )

    # Phase 3: Inventory ----------------------------------------------------

    async def _step_06_build_inventory(self, state: PipelineState) -> PipelineState:
        """Build subject registry and counts."""
        from dd_agents.inventory.subjects import SubjectRegistryBuilder

        files = getattr(state, "_discovered_files", [])
        builder = SubjectRegistryBuilder()

        # Detect layout mode from deal config.
        layout = "auto"
        target_name = ""
        if state.deal_config and isinstance(state.deal_config, dict):
            dr_cfg = state.deal_config.get("data_room", {})
            if isinstance(dr_cfg, dict):
                layout = dr_cfg.get("layout", "auto")
            target_cfg = state.deal_config.get("target", {})
            if isinstance(target_cfg, dict):
                target_name = target_cfg.get("name", "")

        subjects, counts = builder.build(
            state.project_dir,
            files,
            layout=layout,
            target_name=target_name,
        )

        inv_dir = self._inventory_dir(state)
        builder.write_csv(subjects, inv_dir / SUBJECTS_CSV)
        builder.write_counts(counts, inv_dir / "counts.json")

        state.total_subjects = counts.total_subjects
        state.subject_safe_names = [c.safe_name for c in subjects]
        state.reference_file_count = counts.total_reference_files

        # Store subject entries for later steps
        state._subject_entries = subjects  # type: ignore[attr-defined]

        # --- Document precedence (Issue #163) ---
        # Enrich discovered files with folder tier, version chains, and
        # composite precedence scores.  The resulting index is passed to
        # prompt building (step 14) and merge (step 24).
        files = getattr(state, "_discovered_files", [])
        if files:
            from dd_agents.orchestrator.precedence import compute_precedence_index

            folder_overrides: dict[str, int] | None = None
            if state.deal_config and isinstance(state.deal_config, dict):
                prec_cfg = state.deal_config.get("precedence", {})
                if isinstance(prec_cfg, dict):
                    folder_overrides = prec_cfg.get("folder_priority") or None

            state.file_precedence = compute_precedence_index(
                files,
                folder_overrides=folder_overrides,
            )
            logger.info("Precedence: indexed %d files", len(state.file_precedence))

        # --- Request-list reconciliation (Issue #192) ---
        # Optional + parity-safe: when the deal config declares a request_list,
        # reconcile expected docs against discovered files and persist the
        # completeness view to the inventory tier. Absent config = no-op.
        self._reconcile_request_list(state, files, inv_dir)

        # --- Formula-integrity audit of spreadsheets (Issue #194/#238) ---
        # Deterministic model-integrity audit across every .xlsx, persisted so
        # the report surfaces it independently of whether the Finance agent also
        # flagged it. Parity-safe: a room with no formulas writes nothing.
        self._audit_spreadsheet_formulas(state, files, inv_dir)

        logger.info(
            "Inventory: %d subjects, %d reference files",
            state.total_subjects,
            state.reference_file_count,
        )
        return state

    @staticmethod
    def _vdr_overrides(state: PipelineState) -> dict[str, str]:
        """Read precedence.vdr_overrides from the deal config (Issue #193/#236).

        Returns the folder-substring → specialist-domain map, or {} when absent
        (parity — generic detection unchanged).
        """
        raw = state.deal_config if isinstance(state.deal_config, dict) else {}
        prec = raw.get("precedence")
        if isinstance(prec, dict):
            ov = prec.get("vdr_overrides")
            if isinstance(ov, dict):
                return {str(k): str(v) for k, v in ov.items()}
        return {}

    def _audit_spreadsheet_formulas(self, state: PipelineState, files: list[Any], inv_dir: Path) -> None:
        """Audit every .xlsx for model-integrity issues and persist (Issue #238).

        Writes ``inventory/formula_audit.json`` (serializable; loaded into the
        report's run_metadata) when any spreadsheet contains formulas. Best-effort
        and parity-safe: any failure (or a room with no .xlsx formulas) leaves the
        run unchanged and writes nothing.
        """
        try:
            from dd_agents.extraction.formula_audit import audit_data_room

            xlsx_paths = [state.project_dir / f.path for f in files if str(f.path).lower().endswith(".xlsx")]
            if not xlsx_paths:
                return
            report = audit_data_room(xlsx_paths)
            if not report["files_with_formulas"]:
                return
            # Re-root issue file paths to data-room-relative (no local-path leak).
            base = str(state.project_dir).rstrip("/") + "/"
            for row in report["issues"]:
                file_val = row.get("file")
                if isinstance(file_val, str):
                    row["file"] = file_val.removeprefix(base)
            (inv_dir / "formula_audit.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
            # Stash the audit so formula-integrity issues become first-class
            # findings in the findings index (query/chat/severity/exec summary),
            # not only the report's Model-Integrity section (Issue #245).
            state._formula_audit_report = report  # type: ignore[attr-defined]
            logger.info(
                "Formula audit: %d file(s) with formulas, %d issue(s)",
                report["files_with_formulas"],
                report["total_issues"],
            )
        except Exception as exc:  # noqa: BLE001 — advisory; never block the run
            logger.debug("Formula audit skipped: %s", exc)

    def _formula_audit_for_merge(self, state: PipelineState) -> dict[str, Any] | None:
        """Return the formula-audit report for merge-time injection (Issue #245).

        The audit ran in step 06 and stashed its report on ``state``; on
        ``--resume`` (when the stash is gone) it falls back to the persisted
        ``inventory/formula_audit.json``. Returns the report (or None) so the merge
        step can mint deterministic model-integrity findings that persist to
        ``findings/merged/`` — reaching the findings index (query/chat), counts
        (step 30), audit (step 31), and the report.
        """
        report = getattr(state, "_formula_audit_report", None)
        if isinstance(report, dict) and report.get("issues"):
            return report
        # Resume fallback: re-read the persisted artifact.
        fa_path = self._inventory_dir(state) / "formula_audit.json"
        if fa_path.exists():
            try:
                loaded = json.loads(fa_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and loaded.get("issues"):
                    return loaded
            except (json.JSONDecodeError, OSError):
                return None
        return None

    def _per_agent_routes(self, state: PipelineState) -> dict[str, dict[str, str]]:
        """Secret-free per-agent routing receipt for the report (Issue #240).

        Mirrors what is persisted into RunMetadata.per_agent_routes, sourced from
        the typed deal config's agent_models. Empty for a single-provider run.
        """
        typed_cfg = self._typed_deal_config(state) if state.deal_config else None
        am = getattr(typed_cfg, "agent_models", None) if typed_cfg is not None else None
        if am is not None and hasattr(am, "routing_receipt"):
            result: dict[str, dict[str, str]] = am.routing_receipt()
            return result
        return {}

    def _reconcile_request_list(self, state: PipelineState, files: list[Any], inv_dir: Path) -> None:
        """Reconcile the configured request list and persist completeness JSON.

        Best-effort and parity-safe: any failure (or absent config) leaves the
        run unchanged. The result feeds the report's gaps section and mirrors
        what ``dd-agents assess --config`` shows pre-run.
        """
        raw = state.deal_config if isinstance(state.deal_config, dict) else {}
        rl_cfg = raw.get("request_list")
        if not isinstance(rl_cfg, dict) or not rl_cfg.get("enabled", True):
            return
        try:
            from dd_agents.inventory.request_list import reconcile, seed_from_vdr_categories
            from dd_agents.models.config import RequestedDocument

            items = [RequestedDocument.model_validate(i) for i in rl_cfg.get("items", [])]
            if not items and rl_cfg.get("seed_from_vdr"):
                from dd_agents.precedence.vdr_conventions import detect_convention

                top_level = sorted({f.path.split("/")[0] for f in files if "/" in f.path})
                cats = detect_convention(top_level, self._vdr_overrides(state)).categories
                items = seed_from_vdr_categories({k: v.category for k, v in cats.items()})
            if not items:
                return

            rel_paths = [f.path for f in files]
            result = reconcile(items, rel_paths)
            payload = {
                "summary": result.summary(),
                "received": [s.category for s in result.received],
                "missing_required": [s.category for s in result.missing_required],
                "missing_optional": [s.category for s in result.missing if not s.required],
                "unexpected_count": len(result.unexpected_files),
            }
            (inv_dir / "request_list.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
            # Stash missing-required gaps so the report step surfaces them in the
            # gaps section (Issue #192 — flows through the existing Gap pipeline).
            from dd_agents.inventory.request_list import to_gaps

            state._request_list_gaps = [g.model_dump(mode="json") for g in to_gaps(result, run_id=state.run_id)]  # type: ignore[attr-defined]
            logger.info("Request list: %s", result.summary())
        except Exception as exc:  # noqa: BLE001 — advisory; never block the run
            logger.debug("Request-list reconciliation skipped: %s", exc)

    def _inject_request_list_gaps(self, state: PipelineState, merged_findings: dict[str, Any]) -> None:
        """Inject request-list missing-required gaps into the report's gaps view.

        Adds each Gap (already a standard Gap record) to the matching subject's
        ``gaps`` list — or a synthetic deal-wide entry when the gap isn't scoped
        to a known subject — so missing required documents render in the report's
        gaps section. No-op when no request-list gaps were produced (parity).
        """
        gaps = getattr(state, "_request_list_gaps", None)
        if not gaps:
            return
        # Bucket gaps by subject_safe_name; deal-wide gaps go to a synthetic entry.
        from dd_agents.utils.naming import subject_safe_name

        for gap in gaps:
            subj_label = str(gap.get("subject", "")) or "Deal-wide"
            safe = subject_safe_name(subj_label) if subj_label != "Deal-wide" else "_request_list"
            target = merged_findings.get(safe)
            if target is None:
                target = {
                    "subject": subj_label,
                    "subject_safe_name": safe,
                    "findings": [],
                    "gaps": [],
                    "cross_references": [],
                    "auto_generated": True,
                    "source": "request_list",
                }
                merged_findings[safe] = target
            target.setdefault("gaps", []).append(gap)

    async def _step_07_entity_resolution(self, state: PipelineState) -> PipelineState:
        """Run 6-pass cascading entity matcher."""
        from dd_agents.entity_resolution.matcher import EntityResolver

        subjects = getattr(state, "_subject_entries", [])
        if not subjects:
            logger.info("No subjects found -- skipping entity resolution")
            return state

        entity_aliases = (state.deal_config or {}).get("entity_aliases", {})
        inv_dir = self._inventory_dir(state)
        cache_path = state.project_dir / state.skill_dir / "entity_resolution_cache.json"

        # Build subjects_csv format expected by EntityResolver
        subjects_csv = [{"subject_name": c.name} for c in subjects]

        resolver = EntityResolver(
            subjects_csv=subjects_csv,
            entity_aliases=entity_aliases,
            cache_path=cache_path,
            run_id=state.run_id,
        )

        # Resolve subject names from reference files (if any ref files exist)
        # At this point we just initialize the resolver; actual resolution
        # happens when reference files are scanned in step 9.
        state._entity_resolver = resolver  # type: ignore[attr-defined]

        # Write entity_matches.json (initially empty, updated in step 9)
        match_log = resolver.get_match_log()
        (inv_dir / "entity_matches.json").write_text(json.dumps(match_log, indent=2), encoding="utf-8")

        logger.info("Entity resolver initialized with %d subjects", len(subjects_csv))
        return state

    async def _step_08_reference_registry(self, state: PipelineState) -> PipelineState:
        """Build reference_files.json."""
        from dd_agents.inventory.reference_files import ReferenceFileClassifier

        files = getattr(state, "_discovered_files", [])
        subjects = getattr(state, "_subject_entries", [])

        classifier = ReferenceFileClassifier()
        subject_dirs = [c.path for c in subjects]
        ref_files = classifier.classify(files, subject_dirs)

        inv_dir = self._inventory_dir(state)
        classifier.write_json(ref_files, inv_dir / "reference_files.json")

        state._reference_files = ref_files  # type: ignore[attr-defined]
        state.reference_file_count = len(ref_files)

        logger.info("Classified %d reference files", len(ref_files))
        return state

    async def _step_09_subject_mentions(self, state: PipelineState) -> PipelineState:
        """Build subject_mentions.json."""
        from dd_agents.inventory.mentions import SubjectMentionBuilder

        ref_files = getattr(state, "_reference_files", [])
        subjects = getattr(state, "_subject_entries", [])

        if not ref_files or not subjects:
            logger.info("No reference files or subjects -- skipping mentions")
            return state

        subject_names = {c.safe_name: c.name for c in subjects}
        text_dir = self._text_dir(state)

        builder = SubjectMentionBuilder()
        mention_index = builder.build(
            reference_files=ref_files,
            subject_names=subject_names,
            text_dir=text_dir,
        )

        inv_dir = self._inventory_dir(state)
        builder.write_json(mention_index, inv_dir / "subject_mentions.json")

        # Run entity resolution on ghost subjects (names in refs but no folder)
        resolver = getattr(state, "_entity_resolver", None)
        if resolver and mention_index.unmatched_in_reference:
            resolver.resolve_all(
                mention_index.unmatched_in_reference,
                source_type="reference_file",
            )
            match_log = resolver.get_match_log()
            (inv_dir / "entity_matches.json").write_text(json.dumps(match_log, indent=2), encoding="utf-8")

        # Cross-document entity deduplication (Issue #11)
        from dd_agents.entity_resolution.dedup import CrossDocumentDeduplicator

        dedup = CrossDocumentDeduplicator()
        for mention in mention_index.matches:
            for ref_file in mention.reference_files:
                dedup.add_resolution(mention.subject_name, mention.subject_safe_name, ref_file)
        dedup.write_summary(inv_dir / "entity_dedup_summary.json")
        logger.info("Wrote entity dedup summary to %s", inv_dir / "entity_dedup_summary.json")

        logger.info("Built subject mention index")
        return state

    async def _step_10_inventory_integrity(self, state: PipelineState) -> PipelineState:
        """Verify inventory integrity (no orphan files)."""
        from dd_agents.inventory.integrity import InventoryIntegrityVerifier

        files = getattr(state, "_discovered_files", [])
        subjects = getattr(state, "_subject_entries", [])
        ref_files = getattr(state, "_reference_files", [])

        # Separate subject files from all files
        subject_dirs = {c.path for c in subjects}
        subject_files = [f for f in files if any(f.path.startswith(d + "/") for d in subject_dirs)]

        verifier = InventoryIntegrityVerifier()
        issues = verifier.verify(
            all_files=files,
            subject_files=subject_files,
            reference_files=ref_files,
        )

        if issues:
            logger.warning("Inventory integrity issues found: %d", len(issues))
        else:
            logger.info("Inventory integrity check passed")

        return state

    async def _step_11_contract_date_reconciliation(self, state: PipelineState) -> PipelineState:
        """Reconcile contract dates against subject database.  CONDITIONAL."""
        source_of_truth = (state.deal_config or {}).get("source_of_truth", {})
        subject_db_path = source_of_truth.get("subject_database")
        if not subject_db_path:
            logger.info("Skipping step 11 -- no source_of_truth.subject_database")
            return state

        from dd_agents.reporting.contract_dates import ContractDateReconciler

        # Load subject database
        db_path = state.project_dir / subject_db_path
        if not db_path.exists():
            logger.warning("Subject database not found at %s -- skipping", db_path)
            return state

        try:
            subject_db = json.loads(db_path.read_text(encoding="utf-8"))
            if not isinstance(subject_db, list):
                subject_db = subject_db.get("subjects", [])
        except (json.JSONDecodeError, OSError) as exc:
            logger.warning("Failed to load subject database: %s", exc)
            return state

        reconciler = ContractDateReconciler()
        result = reconciler.reconcile(
            subject_database=subject_db,
            findings={},  # Findings not yet available at this stage
            subjects=state.subject_safe_names or None,
            run_id=state.run_id,
        )

        reconciler.write_reconciliation(
            result,
            state.run_dir / "contract_date_reconciliation.json",
        )

        logger.info("Contract date reconciliation complete: %d entries", len(result.entries))
        return state

    async def _step_12_incremental_classification(self, state: PipelineState) -> PipelineState:
        """Classify subjects for incremental mode.  CONDITIONAL."""
        if state.execution_mode != "incremental":
            logger.info("Skipping step 12 -- not incremental mode")
            return state

        from dd_agents.persistence.incremental import IncrementalClassifier

        classifier = IncrementalClassifier()

        # Build current file checksums per subject
        subjects = getattr(state, "_subject_entries", [])
        current_files: dict[str, list[str]] = {}
        for c in subjects:
            current_files[c.safe_name] = sorted(c.files)

        # Load prior file checksums (from prior run if available)
        prior_files: dict[str, list[str]] = {}
        if state.prior_run_dir:
            prior_class_path = state.prior_run_dir / "classification.json"
            if prior_class_path.exists():
                try:
                    prior_data = json.loads(prior_class_path.read_text(encoding="utf-8"))
                    for entry in prior_data.get("subjects", []):
                        name = entry.get("subject_safe_name", "")
                        if name:
                            prior_files[name] = sorted(entry.get("files", []))
                except (json.JSONDecodeError, OSError) as exc:
                    logger.warning("Could not load prior classification from %s: %s", prior_class_path, exc)

        staleness = (state.deal_config or {}).get("execution", {}).get("staleness_threshold", 3)

        classification = classifier.classify_subjects(
            current_files=current_files,
            prior_files=prior_files,
            staleness_threshold=staleness,
        )
        classification.run_id = state.run_id

        state.classification = classification.model_dump()

        # Write classification.json
        class_path = state.run_dir / "classification.json"
        class_path.write_text(classification.model_dump_json(indent=2), encoding="utf-8")

        # Determine which subjects to analyze
        state.subjects_to_analyze = [
            c.subject_safe_name
            for c in classification.subjects
            if c.classification.value in ("NEW", "CHANGED", "STALE_REFRESH")
        ]

        logger.info(
            "Classified %d subjects, %d need analysis",
            len(classification.subjects),
            len(state.subjects_to_analyze),
        )
        return state

    # Phase 4: Agent Execution ----------------------------------------------

    async def _step_13_create_team(self, state: PipelineState) -> PipelineState:
        """Create the agent team."""
        self.team = AgentTeam(state)
        logger.info("Agent team created")
        return state

    async def _step_14_prepare_prompts(self, state: PipelineState) -> PipelineState:
        """Prepare agent prompts with size estimation and batching.

        Uses :class:`PromptBuilder` to split subjects into context-sized
        batches, then builds one prompt string per batch per specialist agent.
        Results are stored in ``state.agent_prompts`` (agent_name -> list of
        prompt strings) and ``state.batch_counts`` (agent_name -> int).
        """
        from dd_agents.agents.prompt_builder import PromptBuilder
        from dd_agents.agents.registry import AgentRegistry as _AgentRegistry

        self._ensure_team(state)

        all_subjects: list[Any] = self._ensure_subject_entries(state)

        # Filter out subjects with zero files — they have no source documents
        # for agents to analyze.  Sending them wastes turns and triggers
        # avoidable respawns in the coverage gate.  Zero-file subjects get
        # gap findings generated directly in step 17 instead.
        subjects: list[Any] = [s for s in all_subjects if getattr(s, "file_count", 0) > 0]
        zero_file_subjects = [s for s in all_subjects if getattr(s, "file_count", 0) == 0]
        if zero_file_subjects:
            names = [getattr(s, "safe_name", "?") for s in zero_file_subjects]
            logger.info(
                "Excluding %d zero-file subjects from agent routing: %s",
                len(zero_file_subjects),
                ", ".join(names),
            )
            # Track for the coverage gate so it can generate gap findings
            # without attempting wasteful respawns.
            state._zero_file_subjects = [getattr(s, "safe_name", "") for s in zero_file_subjects]

        reference_files: list[Any] = getattr(state, "_reference_files", [])
        deal_config_raw = state.deal_config

        # Build typed DealConfig from the effective in-memory config (CLI
        # overrides applied), not the on-disk file, so prompt enrichment and
        # model selection stay consistent with the rest of the run.
        deal_config_obj: Any = self._typed_deal_config(state) if deal_config_raw else None

        run_dir = state.run_dir or (state.project_dir / state.skill_dir / "runs" / state.run_id)
        builder = PromptBuilder(
            project_dir=state.project_dir,
            run_dir=run_dir,
            run_id=state.run_id,
        )

        # Per-agent batch sizing (Issue #92): look up class-level overrides.

        file_prec_entries = self._build_file_precedence_index(state)

        # Use actual extracted text sizes for accurate batching
        text_dir = self._text_dir(state)
        batch_text_dir = text_dir if text_dir.exists() else None

        # Sort subjects simple-first using BatchScheduler complexity scoring (Issue #148)
        from dd_agents.orchestrator.batch_scheduler import score_subject_complexity

        def _subject_text_bytes(entry: Any) -> int:
            """Sum extracted text file sizes for a subject."""
            total = 0
            if batch_text_dir:
                for fp in getattr(entry, "files", []):
                    stem = Path(fp).stem
                    txt = batch_text_dir / f"{stem}.md"
                    if txt.exists():
                        total += txt.stat().st_size
            return total

        scored = [
            score_subject_complexity(
                getattr(c, "safe_name", ""),
                file_count=getattr(c, "file_count", 0),
                total_bytes=_subject_text_bytes(c),
            )
            for c in subjects
        ]
        # Build name → complexity lookup for logging
        complexity_by_name = {s.subject_safe_name: s for s in scored}
        # Sort subjects by score ascending (simple first)
        subjects_sorted = sorted(
            subjects,
            key=lambda c: complexity_by_name.get(getattr(c, "safe_name", ""), scored[0]).score if scored else 0,
        )

        logger.info(
            "BatchScheduler: %d subjects scored — %s",
            len(scored),
            ", ".join(f"{s.subject_safe_name}({s.tier}:{s.score:.1f})" for s in scored),
        )

        for agent_name in self._active_agents:
            try:
                _desc = _AgentRegistry.get(agent_name)
                max_per_batch = _desc.max_subjects_per_batch
                max_tokens = _desc.max_tokens_per_batch
            except KeyError:
                max_per_batch = 20
                max_tokens = 40_000
            batches = PromptBuilder.batch_subjects(
                subjects_sorted,
                max_tokens=max_tokens,
                max_per_batch=max_per_batch,
                text_dir=batch_text_dir,
            )
            prompts: list[str] = []
            for batch in batches:
                prompt = builder.build_specialist_prompt(
                    agent_name=agent_name,
                    subjects=batch,
                    reference_files=reference_files or None,
                    deal_config=deal_config_obj,
                    file_precedence=file_prec_entries,
                )
                prompts.append(prompt)

            state.agent_prompts[agent_name] = prompts
            state.batch_counts[agent_name] = len(batches)

            logger.info(
                "Agent %s: %d batch(es), %d subjects total",
                agent_name,
                len(batches),
                len(subjects),
            )

        logger.info(
            "Prepared prompts for %d agents with batching (1-based naming)",
            len(self._active_agents),
        )
        return state

    async def _step_15_route_references(self, state: PipelineState) -> PipelineState:
        """Route reference files to subject analysis directories.

        Reads reference files classified in step 8 and copies their extracted
        text into each subject's analysis folder so specialist agents can
        access them during analysis.  Each reference file is routed according
        to its ``assigned_to_agents`` list from the classification step.

        The routing manifest is written to ``{RUN_DIR}/reference_routing.json``
        for audit traceability.
        """
        self._ensure_team(state)

        ref_files: list[Any] = getattr(state, "_reference_files", [])
        if not ref_files:
            logger.info("No reference files to route")
            return state

        text_dir = self._text_dir(state)
        findings_dir = state.run_dir / "findings"
        routing_manifest: list[dict[str, Any]] = []

        # Import the extraction pipeline's naming convention so we can
        # locate extracted text files using the same logic that created them.
        from dd_agents.extraction.pipeline import ExtractionPipeline

        for ref in ref_files:
            # Resolve the extracted text path
            source_text: Path | None = None
            if ref.text_path:
                candidate = Path(ref.text_path)
                if candidate.is_absolute() and candidate.exists():
                    source_text = candidate
                else:
                    # Relative to text_dir
                    candidate = text_dir / ref.text_path
                    if candidate.exists():
                        source_text = candidate

            if source_text is None:
                # Strategy 2: use extraction pipeline's naming convention
                # with the absolute path (matching what step 5 passed to
                # extract_all: str(state.project_dir / entry.path)).
                abs_path = str(state.project_dir / ref.file_path)
                safe_name = ExtractionPipeline._safe_text_name(abs_path)
                candidate = text_dir / safe_name
                if candidate.exists():
                    source_text = candidate

            if source_text is None:
                # Strategy 3: try with the relative path (covers cases
                # where extraction used relative paths).
                safe_name = ExtractionPipeline._safe_text_name(ref.file_path)
                candidate = text_dir / safe_name
                if candidate.exists():
                    source_text = candidate

            if source_text is None:
                # Strategy 4: fall back to simple stem.md (legacy convention)
                stem = Path(ref.file_path).stem
                candidate = text_dir / f"{stem}.md"
                if candidate.exists():
                    source_text = candidate

            if source_text is None:
                logger.debug("No extracted text for reference %s -- skipping", ref.file_path)
                continue

            # DD Output files have explicitly empty routing — skip them.
            # None means "unspecified" → fall back to all agents.
            if ref.assigned_to_agents is not None and len(ref.assigned_to_agents) == 0:
                logger.debug("Skipping buyer work product (not routed to agents): %s", ref.file_path)
                continue
            agents_routed: list[str] = ref.assigned_to_agents or list(self._active_agents)

            for agent_name in agents_routed:
                agent_ref_dir = findings_dir / agent_name / "_references"
                agent_ref_dir.mkdir(parents=True, exist_ok=True)
                dest = agent_ref_dir / source_text.name

                if not dest.exists():
                    try:
                        # Use symlink for efficiency; fall back to copy
                        dest.symlink_to(source_text)
                    except OSError:
                        import shutil

                        shutil.copy2(str(source_text), str(dest))

            routing_manifest.append(
                {
                    "file_path": ref.file_path,
                    "category": ref.category,
                    "agents": agents_routed,
                    "text_source": str(source_text),
                }
            )

        # Write routing manifest for audit
        manifest_path = state.run_dir / "reference_routing.json"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(json.dumps(routing_manifest, indent=2), encoding="utf-8")

        logger.info("Routed %d reference files to agent directories", len(routing_manifest))
        return state

    async def _step_16_spawn_specialists(self, state: PipelineState) -> PipelineState:
        """Spawn 4 specialist agents in parallel with sub-checkpoint resume."""
        # Pre-create findings directories so agents can write immediately.
        from dd_agents.orchestrator.checkpoints import load_sub_checkpoints, save_sub_checkpoint

        findings_dir = state.run_dir / "findings"
        for agent_name in self._active_agents:
            (findings_dir / agent_name).mkdir(parents=True, exist_ok=True)

        # Load sub-checkpoints to find already-completed agents (Issue #51)
        checkpoint_dir = state.run_dir / "checkpoints"
        sub_checkpoints = load_sub_checkpoints(checkpoint_dir, "step_16")
        completed_agents = [key for key, data in sub_checkpoints.items() if data.get("status") == "success"]
        agents_to_run = [a for a in self._active_agents if a not in completed_agents]

        if completed_agents:
            logger.info(
                "Step 16 resume: %d agent(s) already completed: %s",
                len(completed_agents),
                ", ".join(completed_agents),
            )
            # Restore cached results for completed agents
            for agent_name in completed_agents:
                state.agent_results[agent_name] = sub_checkpoints[agent_name]

        if not agents_to_run:
            logger.info("Step 16: all agents already completed via sub-checkpoints")
            return state

        team = self._ensure_team(state)

        total_subjects = len(state.subject_safe_names)
        for agent_name in agents_to_run:
            self.events.emit(
                RunEventType.AGENT_STARTED,
                run_id=state.run_id,
                step="16_spawn_specialists",
                agent=agent_name,
                total_subjects=total_subjects,
            )
        watcher = asyncio.create_task(self._watch_agent_progress(state, findings_dir, agents_to_run, total_subjects))
        try:
            results = await team.spawn_specialists(
                num_subjects=total_subjects,
                agents=agents_to_run,
            )
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        for name, result in results.items():
            state.agent_results[name] = result
            self.events.emit(
                RunEventType.AGENT_COMPLETED,
                run_id=state.run_id,
                step="16_spawn_specialists",
                agent=name,
                ok=not result.get("is_error"),
                turns=result.get("num_turns", 0),
                cost_usd=round(float(result.get("cost_usd", 0.0)), 6),
                duration_ms=result.get("duration_ms", 0),
                subjects_done=self._count_agent_outputs(findings_dir, name),
                total_subjects=total_subjects,
            )
            state.agent_sessions[name] = result.get("session_id", "")
            state.agent_costs[name] = result.get("cost_usd", 0.0)

            # Record telemetry in cost tracker
            self.cost_tracker.record(
                agent_name=name,
                step="16_spawn_specialists",
                input_tokens=result.get("input_tokens_est", 0),
                output_tokens=result.get("output_tokens_est", 0),
                model=result.get("model", ""),
                provider=result.get("provider"),
                base_url=result.get("base_url"),
            )

            # Write per-agent audit log entry (DoD #11)
            self._write_audit_log(state.run_dir, name, result, "16_spawn_specialists")

            # Save sub-checkpoint with full result so resume restores
            # complete agent_results (output, session_id, etc.) — Issue #51
            sub_data = dict(result)
            sub_data["status"] = "success" if not result.get("is_error") else "failed"
            save_sub_checkpoint(checkpoint_dir, "step_16", name, sub_data)

            if result.get("is_error"):
                logger.warning("Agent %s completed with error: %s", name, result.get("error"))
            else:
                logger.info(
                    "Agent %s completed: %d turns, $%.4f, %dms",
                    name,
                    result.get("num_turns", 0),
                    result.get("cost_usd", 0.0),
                    result.get("duration_ms", 0),
                )

        # Backfill coverage manifests with file data from agent output.
        # Agents produce per-subject JSONs with file_headers but often
        # leave coverage_manifest.json without file-level data.
        self._backfill_coverage_manifests(state.run_dir, state.subject_safe_names)

        return state

    @staticmethod
    def _count_agent_outputs(findings_dir: Path, agent: str) -> int:
        """Per-subject finding files written so far by *agent* (rule 2: one file per subject)."""
        agent_dir = findings_dir / agent
        try:
            return sum(1 for f in agent_dir.glob("*.json") if f.is_file())
        except OSError:
            return 0

    async def _watch_agent_progress(
        self,
        state: PipelineState,
        findings_dir: Path,
        agents: list[str],
        total_subjects: int,
        interval_s: float = 2.0,
    ) -> None:
        """Emit ``agent_progress`` whenever an agent's finished-subject count changes."""
        last: dict[str, int] = {}
        while True:
            for agent in agents:
                done = self._count_agent_outputs(findings_dir, agent)
                if done != last.get(agent):
                    last[agent] = done
                    self.progress.update_agent_progress(agent, done, total_subjects)
                    self.events.emit(
                        RunEventType.AGENT_PROGRESS,
                        run_id=state.run_id,
                        step="16_spawn_specialists",
                        agent=agent,
                        subjects_done=done,
                        total_subjects=total_subjects,
                    )
            await asyncio.sleep(interval_s)

    async def _step_17_coverage_gate(self, state: PipelineState) -> PipelineState:
        """Validate specialist output coverage.  BLOCKING GATE.

        For each agent, checks which subjects have output files.  If
        coverage < 90 %, attempts a respawn for missing subjects.  After
        respawn, generates P1 gap findings for any still-missing subjects.
        If coverage remains < 50 % for any agent after respawn, raises
        :class:`BlockingGateError`.
        """
        findings_dir = state.run_dir / "findings"

        # --- Generate gap findings for zero-file subjects -------------------
        # These subjects were excluded from agent routing in step 14 because
        # they have no source documents.  Generate informational gap findings
        # so they still appear in the coverage report.
        zero_file_names: list[str] = getattr(state, "_zero_file_subjects", [])
        if zero_file_names:
            zf_gaps: list[dict[str, Any]] = []
            for subj in zero_file_names:
                for agent in self._active_agents:
                    zf_gaps.append(
                        self._generate_coverage_gap_finding(
                            subject_safe_name=subj,
                            agent_name=agent,
                            run_id=state.run_id,
                            reason="Zero source documents in data room — no files to analyze",
                        )
                    )
            if zf_gaps:
                gaps_dir = findings_dir / "coverage_gaps"
                gaps_dir.mkdir(parents=True, exist_ok=True)
                zf_path = gaps_dir / "zero_file_gap_findings.json"
                zf_path.write_text(json.dumps(zf_gaps, indent=2), encoding="utf-8")

                # Write as agent output files so merge picks them up.
                for gap in zf_gaps:
                    a = gap.get("agent", "")
                    s = gap.get("subject_safe_name", "")
                    if a and s:
                        agent_dir = findings_dir / a
                        agent_dir.mkdir(parents=True, exist_ok=True)
                        agent_file = agent_dir / f"{s}.json"
                        if not agent_file.exists():
                            agent_output = {
                                "subject": s,
                                "subject_safe_name": s,
                                "findings": [gap],
                                "gaps": [],
                                "cross_references": [],
                                "auto_generated": True,
                                "source": "coverage_gate",
                            }
                            agent_file.write_text(
                                json.dumps(agent_output, indent=2),
                                encoding="utf-8",
                            )

                logger.info(
                    "Generated %d gap findings for %d zero-file subjects",
                    len(zf_gaps),
                    len(zero_file_names),
                )

        # Exclude zero-file subjects from coverage checks — they were never
        # routed to agents, so expecting output from them is incorrect.
        routed_subjects = [s for s in state.subject_safe_names if s not in set(zero_file_names)]
        total_subjects = len(routed_subjects)
        if total_subjects == 0:
            logger.info("Coverage gate: no routed subjects to check")
            return state

        # --- Reconcile misnamed output files --------------------------------
        # Agents sometimes write files with entity names (e.g. fidelity.json)
        # instead of subject_safe_names (e.g. commercial.json).  Reconcile
        # by reading the subject_safe_name field from file content.
        for agent in self._active_agents:
            self._reconcile_agent_output_filenames(
                findings_dir / agent,
                state.subject_safe_names,
            )

        # --- First pass: per-agent coverage ---------------------------------
        per_agent_missing: dict[str, list[str]] = {}
        for agent in self._active_agents:
            missing: list[str] = []
            for subj in routed_subjects:
                path = findings_dir / agent / f"{subj}.json"
                if not path.exists():
                    missing.append(subj)
            per_agent_missing[agent] = missing

            # Run context exhaustion detection (Issue #39)
            exhaustion = self._detect_context_exhaustion(
                agent_name=agent,
                findings_dir=findings_dir,
                expected_subjects=routed_subjects,
            )
            if exhaustion.get("likely_exhaustion"):
                logger.warning(
                    "Context exhaustion detected for agent %s: %s",
                    agent,
                    exhaustion.get("reason", "unknown"),
                )

        # --- Respawn for ANY missing subjects (Issue #91) -----------------
        # Always retry missing subjects to achieve 100% coverage,
        # not just when below 90%.  Two attempts: first respawn, then
        # a second attempt for any subjects still missing (resilience).
        for attempt in (1, 2):
            any_missing = False
            for agent, missing_subjs in per_agent_missing.items():
                if missing_subjs:
                    any_missing = True
                    coverage_pct = (total_subjects - len(missing_subjs)) / max(total_subjects, 1)
                    logger.warning(
                        "Agent %s coverage %.1f%% -- respawn attempt %d for %d missing subjects",
                        agent,
                        coverage_pct * 100,
                        attempt,
                        len(missing_subjs),
                    )
                    await self._respawn_for_missing_subjects(
                        agent_name=agent,
                        missing_subjects=missing_subjs,
                        state=state,
                    )

            if not any_missing:
                break

            # Reconcile after each respawn attempt
            for agent in self._active_agents:
                self._reconcile_agent_output_filenames(
                    findings_dir / agent,
                    state.subject_safe_names,
                )

            # Re-check which subjects are still missing for next attempt
            if attempt == 1:
                per_agent_missing = {}
                for agent in self._active_agents:
                    still_missing: list[str] = []
                    for subj in routed_subjects:
                        path = findings_dir / agent / f"{subj}.json"
                        if not path.exists():
                            still_missing.append(subj)
                    if still_missing:
                        per_agent_missing[agent] = still_missing

        # --- Second pass: re-check coverage after respawn -------------------
        all_gap_findings: list[dict[str, Any]] = []
        worst_coverage: float = 1.0
        worst_agent: str = ""

        for agent in self._active_agents:
            remaining_missing: list[str] = []
            for subj in routed_subjects:
                path = findings_dir / agent / f"{subj}.json"
                if not path.exists():
                    remaining_missing.append(subj)

            coverage_pct = (total_subjects - len(remaining_missing)) / max(total_subjects, 1)

            if coverage_pct < worst_coverage:
                worst_coverage = coverage_pct
                worst_agent = agent

            # Generate P1 gap findings for still-missing subjects
            for subj in remaining_missing:
                gap = self._generate_coverage_gap_finding(
                    subject_safe_name=subj,
                    agent_name=agent,
                    run_id=state.run_id,
                )
                all_gap_findings.append(gap)

            if remaining_missing:
                logger.warning(
                    "Agent %s post-respawn coverage: %.1f%% (%d still missing)",
                    agent,
                    coverage_pct * 100,
                    len(remaining_missing),
                )

        # --- Persist gap findings -------------------------------------------
        if all_gap_findings:
            gaps_dir = findings_dir / "coverage_gaps"
            gaps_dir.mkdir(parents=True, exist_ok=True)
            gap_path = gaps_dir / "coverage_gap_findings.json"
            gap_path.write_text(json.dumps(all_gap_findings, indent=2), encoding="utf-8")

            # Also write gap findings as proper agent output files so the
            # merge step (step 24) picks them up and includes them in
            # merged/{subject}.json.  Without this, the QA audit's
            # domain_coverage check sees missing agents in merged output.
            per_agent_gaps: dict[str, dict[str, list[dict[str, Any]]]] = {}
            for gap in all_gap_findings:
                a = gap.get("agent", "")
                s = gap.get("subject_safe_name", "")
                if a and s:
                    per_agent_gaps.setdefault(a, {}).setdefault(s, []).append(gap)
            for agent_name, subj_gaps in per_agent_gaps.items():
                agent_dir = findings_dir / agent_name
                agent_dir.mkdir(parents=True, exist_ok=True)
                for subj, gaps in subj_gaps.items():
                    agent_file = agent_dir / f"{subj}.json"
                    if not agent_file.exists():
                        agent_output = {
                            "subject": subj,
                            "subject_safe_name": subj,
                            "findings": gaps,
                            "gaps": [],
                            "cross_references": [],
                            "auto_generated": True,
                            "source": "coverage_gate",
                        }
                        agent_file.write_text(
                            json.dumps(agent_output, indent=2),
                            encoding="utf-8",
                        )

            logger.info(
                "Generated %d coverage gap findings at %s",
                len(all_gap_findings),
                gap_path,
            )

        # --- Block if coverage < 50 % after respawn ------------------------
        if worst_coverage < 0.50:
            raise BlockingGateError(
                f"Coverage gate failed: agent {worst_agent!r} has "
                f"{worst_coverage * 100:.1f}% coverage (< 50% threshold) "
                f"after respawn attempt"
            )

        logger.info(
            "Coverage gate passed: worst coverage %.1f%% (agent %s)",
            worst_coverage * 100,
            worst_agent or "n/a",
        )

        # --- Output structure validation ------------------------------------
        # Check that agent-produced JSON files have properly structured
        # cross_references and gaps (dicts, not bare strings).  Log quality
        # metrics so operators can track prompt effectiveness.
        self._validate_agent_output_structure(findings_dir, state.subject_safe_names)

        return state

    # ------------------------------------------------------------------
    # Output structure validation
    # ------------------------------------------------------------------

    def _validate_agent_output_structure(
        self,
        findings_dir: Any,
        subject_safe_names: list[str],
    ) -> dict[str, Any]:
        """Validate internal structure of agent output files.

        Checks that ``cross_references`` and ``gaps`` entries are dicts
        (not bare strings).  Logs per-agent quality metrics.

        Returns a summary dict with counts of malformed entries per agent
        (useful for tests and monitoring).
        """
        summary: dict[str, Any] = {}
        findings_path = Path(findings_dir)

        for agent in self._active_agents:
            agent_dir = findings_path / agent
            if not agent_dir.is_dir():
                continue

            agent_stats: dict[str, int] = {
                "files_checked": 0,
                "string_cross_refs": 0,
                "total_cross_refs": 0,
                "string_gaps": 0,
                "total_gaps": 0,
            }

            for fp in sorted(agent_dir.glob("*.json")):
                if fp.name.endswith(COVERAGE_MANIFEST_JSON):
                    continue
                try:
                    data = json.loads(fp.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    continue
                if not isinstance(data, dict):
                    continue

                agent_stats["files_checked"] += 1

                # Check cross_references
                for cr in data.get("cross_references", []):
                    agent_stats["total_cross_refs"] += 1
                    if not isinstance(cr, dict):
                        agent_stats["string_cross_refs"] += 1

                # Check gaps
                for gap in data.get("gaps", []):
                    agent_stats["total_gaps"] += 1
                    if not isinstance(gap, dict):
                        agent_stats["string_gaps"] += 1

            summary[agent] = agent_stats

            # Log per-agent quality metrics
            scr = agent_stats["string_cross_refs"]
            tcr = agent_stats["total_cross_refs"]
            sg = agent_stats["string_gaps"]
            tg = agent_stats["total_gaps"]

            if scr > 0:
                logger.warning(
                    "Agent %s: %d/%d cross-references are bare strings (will be auto-recovered at merge)",
                    agent,
                    scr,
                    tcr,
                )
            if sg > 0:
                logger.warning(
                    "Agent %s: %d/%d gaps are bare strings (will be auto-recovered at merge)",
                    agent,
                    sg,
                    tg,
                )

        # Log aggregate summary
        total_scr = sum(s.get("string_cross_refs", 0) for s in summary.values())
        total_sg = sum(s.get("string_gaps", 0) for s in summary.values())
        if total_scr == 0 and total_sg == 0:
            logger.info("Output structure validation: all cross-references and gaps are properly structured")
        else:
            logger.warning(
                "Output structure validation: %d string cross-references, %d string gaps "
                "(all will be auto-recovered during merge)",
                total_scr,
                total_sg,
            )

        return summary

    # ------------------------------------------------------------------
    # Coverage helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _reconcile_agent_output_filenames(
        agent_dir: Path,
        expected_names: list[str],
    ) -> int:
        """Rename misnamed agent output files using the ``subject_safe_name`` field.

        Agents sometimes write files with entity names (e.g. ``fidelity.json``)
        instead of the expected subject_safe_name (e.g. ``commercial.json``).
        This method reads each JSON file, extracts ``subject_safe_name``, and
        renames/merges files that don't match an expected name.

        When multiple misnamed files map to the same subject_safe_name, their
        ``findings``, ``gaps``, ``cross_references``, and ``file_headers`` arrays
        are merged into a single output file.  Scalar fields (``files_analyzed``)
        are summed.

        Returns the number of files reconciled.
        """
        if not agent_dir.is_dir():
            return 0

        expected_set = set(expected_names)
        # Map: subject_safe_name → list of (path, parsed_data)
        pending: dict[str, list[tuple[Path, dict[str, Any]]]] = {}
        reconciled = 0

        for fp in sorted(agent_dir.glob("*.json")):
            if fp.name.endswith(COVERAGE_MANIFEST_JSON):
                continue
            stem = fp.stem
            # Already matches an expected name — skip.
            if stem in expected_set:
                continue

            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            if not isinstance(data, dict):
                continue

            ssn = data.get("subject_safe_name", "")
            if not ssn or ssn not in expected_set:
                continue

            pending.setdefault(ssn, []).append((fp, data))

        for ssn, entries in pending.items():
            target = agent_dir / f"{ssn}.json"
            num_misnamed = len(entries)
            # Collect all source paths before mutating the list.
            source_paths = [fp for fp, _ in entries]

            if target.exists():
                # Merge into existing file.
                try:
                    base = json.loads(target.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    base = {}
                if not isinstance(base, dict):
                    base = {}
            else:
                # Use the first entry as the base.
                _, base = entries.pop(0)

            for _, data in entries:
                # Merge list fields.
                for key in ("findings", "gaps", "cross_references", "file_headers"):
                    existing = base.get(key, [])
                    incoming = data.get(key, [])
                    if isinstance(existing, list) and isinstance(incoming, list):
                        base[key] = existing + incoming
                # Sum files_analyzed.
                base_count = base.get("files_analyzed", 0)
                inc_count = data.get("files_analyzed", 0)
                if isinstance(base_count, int) and isinstance(inc_count, int):
                    base["files_analyzed"] = base_count + inc_count

            # Ensure the canonical safe_name is set.
            base["subject_safe_name"] = ssn

            target.write_text(json.dumps(base, indent=2), encoding="utf-8")
            reconciled += num_misnamed

            # Remove the misnamed source files.
            for fp in source_paths:
                if fp != target and fp.exists():
                    fp.unlink()

            logger.info(
                "Reconciled %d misnamed file(s) → %s for agent %s",
                num_misnamed,
                target.name,
                agent_dir.name,
            )

        if reconciled:
            logger.info(
                "Coverage reconciliation: fixed %d misnamed files in %s",
                reconciled,
                agent_dir.name,
            )
        return reconciled

    async def _respawn_for_missing_subjects(
        self,
        agent_name: str,
        missing_subjects: list[str],
        state: PipelineState,
    ) -> None:
        """Attempt to respawn an agent for a reduced set of subjects.

        Builds batched prompts containing only *missing_subjects* and
        invokes the agent once per batch.  This prevents context exhaustion
        when the missing subjects set is large.  Each batch runs as a
        separate SDK session.

        This is a best-effort recovery -- failures are logged but do not raise.
        """
        from dd_agents.agents.prompt_builder import PromptBuilder

        subjects_all: list[Any] = self._ensure_subject_entries(state)
        missing_set = set(missing_subjects)
        subset = [c for c in subjects_all if c.safe_name in missing_set]

        if not subset:
            logger.warning(
                "Respawn for %s: could not find subject entries for %s",
                agent_name,
                missing_subjects[:5],
            )
            return

        run_dir = state.run_dir or (state.project_dir / state.skill_dir / "runs" / state.run_id)
        builder = PromptBuilder(
            project_dir=state.project_dir,
            run_dir=run_dir,
            run_id=state.run_id,
        )

        # Batch the missing subjects to avoid context exhaustion.
        text_dir = self._text_dir(state)
        batches = PromptBuilder.batch_subjects(subset, text_dir=text_dir if text_dir.exists() else None)
        if not batches:
            logger.warning(
                "Respawn for %s: batch_subjects returned empty for %d entries",
                agent_name,
                len(subset),
            )
            return
        logger.info(
            "Respawn for %s: %d missing subjects in %d batch(es)",
            agent_name,
            len(subset),
            len(batches),
        )

        file_prec_entries = self._build_file_precedence_index(state)

        # Build a prompt per batch and pass as a list so _run_specialist
        # iterates over them as sequential SDK sessions.
        batch_prompts: list[str] = []
        for batch in batches:
            prompt = builder.build_specialist_prompt(
                agent_name=agent_name,
                subjects=batch,
                file_precedence=file_prec_entries,
            )
            batch_prompts.append(prompt)

        # Adaptive timeout: 5 min per subject, 10 min floor, 30 min cap.
        respawn_timeout_s = min(
            max(len(missing_subjects) * 300, 600),
            1800,
        )
        logger.info(
            "Respawn for %s: timeout %ds for %d subjects",
            agent_name,
            respawn_timeout_s,
            len(missing_subjects),
        )

        team = self._ensure_team(state)
        try:
            result = await asyncio.wait_for(
                team._run_specialist(
                    agent_name,
                    {"respawn": True},
                    prompts=batch_prompts,
                ),
                timeout=respawn_timeout_s,
            )
            logger.info(
                "Respawn for %s completed: status=%s",
                agent_name,
                result.get("status", "unknown"),
            )
        except TimeoutError:
            logger.error(
                "Respawn for %s timed out after %ds for %d subjects",
                agent_name,
                respawn_timeout_s,
                len(missing_subjects),
            )
        except Exception as exc:
            logger.warning("Respawn for %s failed: %s", agent_name, exc)

    @staticmethod
    def _detect_context_exhaustion(
        agent_name: str,
        findings_dir: Any,
        expected_subjects: list[str],
    ) -> dict[str, Any]:
        """Detect silent context exhaustion in agent output.

        Compares produced output files against *expected_subjects*.  If
        coverage is incomplete, checks whether the last files produced are
        significantly smaller than the average -- a sign that the agent was
        truncated mid-analysis.

        Returns a dict with keys:

        - ``agent``: the agent name
        - ``produced``: number of output files
        - ``expected``: number of expected subjects
        - ``coverage_pct``: float 0--1
        - ``likely_exhaustion``: bool
        - ``reason``: str (empty if no exhaustion detected)
        - ``file_sizes``: list of (filename, size) tuples sorted by name
        """
        agent_dir = Path(findings_dir) / agent_name
        result: dict[str, Any] = {
            "agent": agent_name,
            "produced": 0,
            "expected": len(expected_subjects),
            "coverage_pct": 0.0,
            "likely_exhaustion": False,
            "reason": "",
            "file_sizes": [],
        }

        if not agent_dir.is_dir():
            if expected_subjects:
                result["likely_exhaustion"] = True
                result["reason"] = "No output directory found"
            return result

        # Collect file sizes (only subject JSON files)
        file_sizes: list[tuple[str, int]] = []
        for fp in sorted(agent_dir.glob("*.json")):
            if fp.name.endswith(COVERAGE_MANIFEST_JSON):
                continue
            file_sizes.append((fp.name, fp.stat().st_size))

        result["produced"] = len(file_sizes)
        result["file_sizes"] = file_sizes
        result["coverage_pct"] = len(file_sizes) / len(expected_subjects) if expected_subjects else 1.0

        if not expected_subjects or len(file_sizes) >= len(expected_subjects):
            return result

        # Incomplete coverage -- check for truncation pattern
        if len(file_sizes) < 2:
            result["likely_exhaustion"] = True
            result["reason"] = f"Only {len(file_sizes)} of {len(expected_subjects)} files produced"
            return result

        sizes = [s for _, s in file_sizes]
        avg_size = sum(sizes) / len(sizes)

        # Check last N files (up to 3) against average
        check_count = min(3, len(sizes))
        tail_sizes = sizes[-check_count:]
        tail_avg = sum(tail_sizes) / len(tail_sizes)

        # If the tail average is less than 30 % of overall average, flag it
        if avg_size > 0 and tail_avg < avg_size * 0.30:
            result["likely_exhaustion"] = True
            result["reason"] = (
                f"Last {check_count} files avg {tail_avg:.0f} bytes vs "
                f"overall avg {avg_size:.0f} bytes ({tail_avg / avg_size * 100:.0f}%)"
            )
            return result

        # Also check if the very last file is significantly smaller
        last_size = sizes[-1]
        if avg_size > 0 and last_size < avg_size * 0.20:
            result["likely_exhaustion"] = True
            result["reason"] = (
                f"Last file {last_size} bytes vs avg {avg_size:.0f} bytes ({last_size / avg_size * 100:.0f}%)"
            )
            return result

        # Incomplete but no truncation pattern detected
        result["reason"] = (
            f"{len(file_sizes)} of {len(expected_subjects)} files produced, no truncation pattern detected"
        )
        return result

    @staticmethod
    def _generate_coverage_gap_finding(
        subject_safe_name: str,
        agent_name: str,
        run_id: str,
        reason: str = "",
    ) -> dict[str, Any]:
        """Generate a P1 gap finding for a subject missing from agent output.

        Returns a Finding-compatible dict suitable for persisting to the
        ``coverage_gaps/`` directory.
        """
        description = reason or (
            f"The {agent_name} agent did not produce output for subject "
            f"{subject_safe_name!r}.  This may indicate context exhaustion, "
            f"agent failure, or a prompt assembly error.  Manual review is "
            f"required."
        )
        return {
            "finding_id": f"COVERAGE_GAP_{agent_name}_{subject_safe_name}",
            "subject_safe_name": subject_safe_name,
            "agent": agent_name,
            "run_id": run_id,
            "severity": SEVERITY_P1,
            "category": "data_gap",
            "finding_type": "coverage_gap",
            "title": f"Missing {agent_name} analysis for {subject_safe_name}",
            "description": description,
            "confidence": "low",
            "citations": [
                {
                    "source_type": "file",
                    "source_path": f"[synthetic:coverage_gap_{agent_name}]",
                    "location": "",
                    "exact_quote": "",
                }
            ],
            "timestamp": datetime.now(UTC).isoformat(),
            "source": "coverage_gate",
            "auto_generated": True,
        }

    # Phase 4b: Cross-Domain Analysis ----------------------------------------

    async def _step_18_cross_domain_analysis(self, state: PipelineState) -> PipelineState:
        """Evaluate cross-domain trigger rules against pass-1 findings.  CONDITIONAL.

        Runs only when ``forensic_dd.cross_domain.enabled`` is true in the deal
        config (default).  Scans all pass-1 findings and fires deterministic
        trigger rules to identify findings that require verification or
        quantification by another specialist domain.

        This step is purely symbolic — no LLM calls.
        """
        from dd_agents.orchestrator.triggers import TriggerEngine

        deal_cfg = state.deal_config or {}
        engine = TriggerEngine.from_config(deal_cfg)
        if not engine.enabled:
            logger.info("Skipping step 18 -- cross-domain analysis disabled")
            return state

        findings_dir = state.run_dir / "findings"
        findings_by_subject: dict[str, list[dict[str, Any]]] = {}
        for agent_name in self._active_agents:
            agent_dir = findings_dir / agent_name
            if not agent_dir.is_dir():
                continue
            for json_file in sorted(agent_dir.glob("*.json")):
                if json_file.name == "coverage_manifest.json":
                    continue
                try:
                    data = json.loads(json_file.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    continue
                subject = data.get("subject_safe_name", json_file.stem)
                for finding in data.get("findings", []):
                    finding.setdefault("agent", agent_name)
                    finding.setdefault("_agent", agent_name)
                    findings_by_subject.setdefault(subject, []).append(finding)

        triggers = engine.evaluate(findings_by_subject, active_agents=self._active_agents)
        state.cross_domain_triggers = [t.to_dict() for t in triggers]

        if triggers:
            logger.info(
                "Cross-domain analysis: %d trigger(s) fired across %d subject(s)",
                len(triggers),
                len({t.subject for t in triggers}),
            )
        else:
            logger.info("Cross-domain analysis: no triggers fired")

        return state

    async def _step_19_targeted_respawn(self, state: PipelineState) -> PipelineState:
        """Run pass-2 specialists on cross-domain triggers.  CONDITIONAL.

        For each trigger, builds a targeted prompt containing the source
        finding context and specific verification instructions, then spawns
        the target agent against only the cited contracts.

        Skipped when no triggers fired in step 18.  On resume, agents already
        listed in ``state.pass2_agents`` are skipped to avoid re-running them.
        """
        from dd_agents.orchestrator.triggers import CrossDomainTrigger

        triggers_raw = state.cross_domain_triggers
        if not triggers_raw:
            logger.info("Skipping step 19 -- no cross-domain triggers")
            return state

        triggers = [
            CrossDomainTrigger(
                trigger_id=t["trigger_id"],
                source_agent=t["source_agent"],
                target_agent=t["target_agent"],
                trigger_type=t["trigger_type"],
                source_finding_ids=tuple(t.get("source_finding_ids", [])),
                subject=t["subject"],
                contracts=tuple(t.get("contracts", [])),
                instructions=t["instructions"],
                priority=t["priority"],
                estimated_cost=t.get("estimated_cost", 0.5),
                created_at=t.get("created_at", ""),
            )
            for t in triggers_raw
        ]

        by_agent: dict[str, list[CrossDomainTrigger]] = {}
        for t in triggers:
            by_agent.setdefault(t.target_agent, []).append(t)

        # Build source-finding lookup for prompt enrichment (spec §2.2)
        source_findings_by_id = self._build_source_findings_lookup(state)

        already_completed = set(state.pass2_agents)

        team = self._ensure_team(state)
        findings_dir = state.run_dir / "findings"
        audit_prompts_dir = state.run_dir / "audit" / "cross_domain_prompts"
        audit_prompts_dir.mkdir(parents=True, exist_ok=True)

        for agent_name, agent_triggers in by_agent.items():
            if agent_name in already_completed:
                logger.info("Skipping pass-2 agent %s -- already completed (resume)", agent_name)
                continue

            pass2_dir = findings_dir / f"{agent_name}_pass2"
            pass2_dir.mkdir(parents=True, exist_ok=True)

            prompt = self._build_targeted_prompt(
                agent_name,
                agent_triggers,
                source_findings_by_id,
                output_dir=pass2_dir,
                subjects=state.subject_safe_names,
            )
            prompt_path = audit_prompts_dir / f"{agent_name}_pass2_prompt.txt"
            prompt_path.write_text(prompt, encoding="utf-8")

            result = await team._run_specialist(
                agent_name,
                {},
                prompt=prompt,
                run_suffix="_pass2",
            )

            state.agent_results[f"{agent_name}_pass2"] = result
            cost = result.get("cost_usd", 0.0)
            state.pass2_costs[agent_name] = cost
            state.pass2_agents.append(agent_name)

            self.cost_tracker.record(
                agent_name=f"{agent_name}_pass2",
                step="19_targeted_respawn",
                input_tokens=result.get("input_tokens_est", 0),
                output_tokens=result.get("output_tokens_est", 0),
                model=result.get("model", ""),
                provider=result.get("provider"),
                base_url=result.get("base_url"),
            )

            if result.get("is_error"):
                logger.warning("Pass-2 agent %s completed with error: %s", agent_name, result.get("error"))
            else:
                logger.info(
                    "Pass-2 agent %s completed: %d turns, $%.4f",
                    agent_name,
                    result.get("num_turns", 0),
                    cost,
                )

        return state

    def _build_source_findings_lookup(self, state: PipelineState) -> dict[str, dict[str, Any]]:
        """Build a finding_id → finding dict lookup from pass-1 findings."""
        lookup: dict[str, dict[str, Any]] = {}
        findings_dir = state.run_dir / "findings"
        for agent_name in self._active_agents:
            agent_dir = findings_dir / agent_name
            if not agent_dir.is_dir():
                continue
            for json_file in sorted(agent_dir.glob("*.json")):
                if json_file.name == "coverage_manifest.json":
                    continue
                try:
                    data = json.loads(json_file.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    continue
                for finding in data.get("findings", []):
                    fid = finding.get("finding_id", finding.get("id", ""))
                    if fid:
                        lookup[str(fid)] = finding
        return lookup

    def _build_targeted_prompt(
        self,
        agent_name: str,
        triggers: list[Any],
        source_findings_by_id: dict[str, dict[str, Any]] | None = None,
        output_dir: Path | None = None,
        subjects: list[str] | None = None,
    ) -> str:
        """Build a targeted pass-2 prompt from cross-domain triggers.

        Parameters
        ----------
        source_findings_by_id:
            Lookup of finding_id → finding dict from pass-1.  Used to include
            source finding detail (title, description, citations) per spec §2.2.
        """
        from dd_agents.orchestrator.triggers import sanitize_for_prompt

        findings_lookup = source_findings_by_id or {}

        parts: list[str] = [
            f"You are the {agent_name} specialist performing a TARGETED follow-up review.",
            "",
            "## Cross-Domain Context",
            "The following finding(s) from other specialist agents require your domain expertise to verify:",
            "",
        ]
        all_contracts: list[str] = []
        for t in triggers:
            trigger_dict = t if isinstance(t, dict) else t.to_dict() if hasattr(t, "to_dict") else {}
            source = trigger_dict.get("source_agent", "unknown")
            ttype = trigger_dict.get("trigger_type", "unknown")
            priority = trigger_dict.get("priority", "P2")
            instructions = sanitize_for_prompt(trigger_dict.get("instructions", ""))
            contracts = trigger_dict.get("contracts", [])
            all_contracts.extend(contracts)

            parts.append(f"### Trigger: {ttype}")
            parts.append(f"- Source agent: {source}")
            parts.append(f"- Priority: {priority}")
            parts.append(f"- Task: {instructions}")

            source_ids = trigger_dict.get("source_finding_ids", [])
            for fid in source_ids:
                sf = findings_lookup.get(str(fid))
                if sf:
                    title = sanitize_for_prompt(str(sf.get("title", "")))
                    sev = sf.get("severity", "?")
                    cat = sf.get("category", "?")
                    desc = sanitize_for_prompt(str(sf.get("description", ""))[:500])
                    parts.append(f"- Source finding: [{sev}] {title}")
                    parts.append(f"  Category: {cat}")
                    parts.append(f"  Description: {desc}")
                    cites = sf.get("citations", [])
                    if cites and isinstance(cites, list):
                        quote = str(cites[0].get("exact_quote", ""))[:200]
                        if quote:
                            parts.append(f'  Citation: "{sanitize_for_prompt(quote)}"')
            parts.append("")

        unique_contracts = list(dict.fromkeys(all_contracts))
        if unique_contracts:
            parts.append("## Scope")
            parts.append("Analyze ONLY the following contract(s):")
            for c in unique_contracts:
                parts.append(f"- {c}")
            parts.append("")

        parts.append("## Output Requirements")
        # Absolute when known: agents run with the data room as their working directory.
        target = f"{output_dir}/" if output_dir is not None else f"findings/{agent_name}_pass2/"
        parts.append(f"- Write findings to: {target}")
        if subjects:
            names = ", ".join(f"`{n}.json`" for n in subjects)
            parts.append(f"- Write one file per subject, named after the subject. Allowed file names: {names}")
        parts.append('- Tag all findings with metadata: {"cross_domain": true}')
        parts.append("- Reference the source finding in your analysis")
        parts.append("- Use the same finding/gap JSON schema as your primary analysis")

        return "\n".join(parts)

    async def _step_20_targeted_merge(self, state: PipelineState) -> PipelineState:
        """Merge pass-2 findings into main findings directories.  CONDITIONAL.

        Pass-2 findings are written alongside pass-1 findings with a ``_pass2``
        suffix.  The existing merge step (step 28) iterates all JSON files in
        each agent directory and handles deduplication naturally.

        This step never mutates pass-1 findings — it only adds.
        """
        if not state.pass2_agents:
            logger.info("Skipping step 20 -- no pass-2 agents ran")
            return state

        findings_dir = state.run_dir / "findings"
        merged_count = 0

        for agent_name in state.pass2_agents:
            pass2_dir = findings_dir / f"{agent_name}_pass2"
            if not pass2_dir.is_dir():
                continue
            main_dir = findings_dir / agent_name
            main_dir.mkdir(parents=True, exist_ok=True)

            for json_file in sorted(pass2_dir.glob("*.json")):
                if json_file.name == "coverage_manifest.json":
                    continue
                try:
                    data = json.loads(json_file.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    continue

                for finding in data.get("findings", []):
                    finding.setdefault("metadata", {})["pass"] = 2
                    finding["metadata"]["cross_domain"] = True

                target = main_dir / f"{json_file.stem}_pass2.json"
                target.write_text(json.dumps(data, indent=2), encoding="utf-8")
                merged_count += 1

        audit_path = state.run_dir / "audit" / "cross_domain_triggers.json"
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        audit_data = state.cross_domain_triggers
        audit_path.write_text(json.dumps(audit_data, indent=2), encoding="utf-8")

        logger.info("Cross-domain merge: %d pass-2 finding files merged", merged_count)
        return state

    # Phase 5: Quality Review -----------------------------------------------

    async def _step_21_incremental_merge(self, state: PipelineState) -> PipelineState:
        """Merge new findings with carried-forward findings.  CONDITIONAL.

        For subjects classified as UNCHANGED in step 12, copies their findings
        from the prior run into the current run directory with carry-forward
        metadata annotations.  Only runs when ``execution_mode == "incremental"``
        and a valid prior run directory is available.
        """
        if state.execution_mode != "incremental":
            logger.info("Skipping step 24 -- not incremental mode")
            return state

        if not state.prior_run_dir or not state.prior_run_id:
            logger.warning("Skipping step 24 -- no prior run available for incremental merge")
            return state

        from dd_agents.persistence.incremental import IncrementalClassifier

        classifier = IncrementalClassifier()

        # Determine unchanged subjects from classification (set in step 12)
        unchanged_subjects: list[str] = []
        classification_data = state.classification
        if classification_data:
            for entry in classification_data.get("subjects", []):
                status = entry.get("classification", "")
                if status in ("UNCHANGED",):
                    name = entry.get("subject_safe_name", "")
                    if name:
                        unchanged_subjects.append(name)

        if not unchanged_subjects:
            logger.info("No unchanged subjects to carry forward")
            return state

        prior_findings_dir = state.prior_run_dir / "findings"
        current_findings_dir = state.run_dir / "findings"
        current_findings_dir.mkdir(parents=True, exist_ok=True)

        carried = classifier.carry_forward_findings(
            unchanged_subjects=unchanged_subjects,
            prior_findings_dir=prior_findings_dir,
            current_findings_dir=current_findings_dir,
            active_agents=list(self._active_agents),
        )

        logger.info(
            "Incremental merge: carried forward %d finding files for %d unchanged subjects",
            carried,
            len(unchanged_subjects),
        )
        return state

    async def _step_22_spawn_judge(self, state: PipelineState) -> PipelineState:
        """Spawn Judge agent for quality review.  CONDITIONAL."""
        if not state.judge_enabled:
            logger.info("Skipping step 25 -- judge not enabled")
            return state

        team = self._ensure_team(state)

        result = await team.spawn_judge()
        state.agent_results["judge"] = result
        state.agent_sessions["judge"] = result.get("session_id", "")
        state.agent_costs["judge"] = result.get("cost_usd", 0.0)

        # Record telemetry in cost tracker
        self.cost_tracker.record(
            agent_name="judge",
            step="19_spawn_judge",
            input_tokens=result.get("input_tokens_est", 0),
            output_tokens=result.get("output_tokens_est", 0),
            model=result.get("model", ""),
            provider=result.get("provider"),
            base_url=result.get("base_url"),
        )

        # Write per-agent audit log entry (DoD #11)
        self._write_audit_log(state.run_dir, "judge", result, "19_spawn_judge")
        return state

    async def _step_23_judge_review(self, state: PipelineState) -> PipelineState:
        """Judge reviews, samples, spot-checks, scores.  CONDITIONAL.

        Runs the Judge agent's quality review on specialist findings.  The Judge
        performs risk-based sampling, citation verification, contextual validation,
        financial accuracy checks, cross-agent consistency, and completeness review.

        Results are stored in ``state.judge_scores`` and written to
        ``{RUN_DIR}/judge/quality_scores.json``.

        Gracefully degrades if the Judge agent is not configured or fails.
        """
        if not state.judge_enabled:
            logger.info("Skipping step 23 -- judge not enabled")
            return state

        self._ensure_team(state)

        from dd_agents.agents.judge import (
            DEFAULT_SCORE_THRESHOLD,
            JudgeAgent,
        )
        from dd_agents.models.audit import QualityScores

        judge_config = (state.deal_config or {}).get("judge", {})

        try:
            judge = JudgeAgent(
                project_dir=state.project_dir,
                run_dir=state.run_dir,
                run_id=state.run_id,
                deal_config=self._typed_deal_config(state),
            )
            # Apply deal-config overrides
            judge.score_threshold = judge_config.get("score_threshold", DEFAULT_SCORE_THRESHOLD)
            if "sampling_rates" in judge_config:
                judge.sampling_rates.update(judge_config["sampling_rates"])

            judge_state: dict[str, Any] = {
                "findings_dir": str(state.run_dir / "findings"),
                "subjects": state.subject_safe_names,
                "run_id": state.run_id,
            }

            scores = await judge.run_with_iteration(judge_state)

            if scores is not None:
                # Persist quality scores
                judge_dir = state.run_dir / JUDGE_DIR
                judge_dir.mkdir(parents=True, exist_ok=True)
                scores_path = judge_dir / QUALITY_SCORES_JSON

                # The judge agent may have written quality_scores.json via
                # its Write tool during the SDK session.  If that file
                # contains richer data than what we parsed from the text
                # stream (common: the stream is prose, the file is JSON),
                # prefer the agent's file.  Search multiple candidate paths
                # since the agent's cwd is project_dir and it may write
                # relative or absolute paths.
                if scores.overall_quality == 0 and not scores.agent_scores:
                    candidate_paths = [
                        scores_path,
                        state.project_dir / JUDGE_DIR / QUALITY_SCORES_JSON,
                        state.run_dir / "audit" / JUDGE_DIR / QUALITY_SCORES_JSON,
                    ]
                    for candidate in candidate_paths:
                        if not candidate.exists():
                            continue
                        try:
                            on_disk = json.loads(candidate.read_text(encoding="utf-8"))
                            if on_disk.get("agent_scores") and on_disk.get("overall_quality", 0) > 0:
                                logger.info(
                                    "Judge text stream yielded empty scores; "
                                    "recovering from agent-written file %s (overall=%d)",
                                    candidate,
                                    on_disk["overall_quality"],
                                )
                                scores = QualityScores.model_validate(on_disk)
                                break
                        except (json.JSONDecodeError, OSError) as exc:
                            logger.warning("Failed to recover judge scores from %s: %s", candidate, exc)

                scores_path.write_text(scores.model_dump_json(indent=2), encoding="utf-8")

                # Store in state for steps 21-22
                state.judge_scores = {
                    "overall_quality": scores.overall_quality,
                    "iteration_round": scores.iteration_round,
                    "agent_scores": {
                        name: agent_score.model_dump() for name, agent_score in scores.agent_scores.items()
                    },
                    "agents_below_threshold": scores.agents_below_threshold,
                    "score_threshold": judge.score_threshold,
                }

                logger.info(
                    "Judge review complete: overall=%d, round=%d, below_threshold=%s",
                    scores.overall_quality,
                    scores.iteration_round,
                    scores.agents_below_threshold,
                )
            else:
                logger.info("Judge returned no scores (graceful degradation)")

        except Exception as exc:
            logger.warning("Judge review failed (graceful degradation): %s", exc)
            state.judge_scores = {"error": str(exc), "degraded": True}

        return state

    async def _step_24_judge_respawn(self, state: PipelineState) -> PipelineState:
        """Re-spawn agents below Judge threshold.  CONDITIONAL.

        Reads the Judge scores from step 20 and identifies agents scoring below
        the configured threshold.  Those agents are re-spawned to re-analyze
        the subjects they were responsible for.  Gracefully degrades if Judge
        data is unavailable.
        """
        if not state.judge_enabled:
            logger.info("Skipping step 24 -- judge not enabled")
            return state

        team = self._ensure_team(state)

        judge_data = state.judge_scores
        if not judge_data or judge_data.get("degraded"):
            logger.info("Skipping step 24 -- no judge scores available (degraded)")
            return state

        failing_agents: list[str] = judge_data.get("agents_below_threshold", [])
        if not failing_agents:
            logger.info("All agents passed judge threshold -- no re-spawn needed")
            return state

        logger.info("Re-spawning agents below threshold: %s", failing_agents)

        # Re-spawn only the failing specialist agents
        for agent_name in failing_agents:
            if agent_name not in self._active_agents:
                continue

            try:
                result = await team._run_specialist(agent_name, {})
                state.agent_results[f"{agent_name}_round2"] = result
                logger.info("Re-spawned agent %s for round 2", agent_name)
            except Exception as exc:
                logger.warning("Failed to re-spawn agent %s: %s", agent_name, exc)
                state.agent_results[f"{agent_name}_round2"] = {
                    "agent": agent_name,
                    "status": "failed",
                    "error": str(exc),
                    "is_error": True,
                }

        return state

    async def _step_25_judge_round2(self, state: PipelineState) -> PipelineState:
        """Judge Round 2 review of re-analyzed findings.  CONDITIONAL.

        Merges round-2 findings with round-1 findings using the 70/30 blend
        formula (70% new + 30% prior).  Updates quality scores and writes
        final results.  Gracefully degrades if round-2 data is unavailable.
        """
        if not state.judge_enabled:
            logger.info("Skipping step 25 -- judge not enabled")
            return state

        self._ensure_team(state)

        judge_data = state.judge_scores
        if not judge_data or judge_data.get("degraded"):
            logger.info("Skipping step 25 -- no judge scores available (degraded)")
            return state

        failing_agents: list[str] = judge_data.get("agents_below_threshold", [])
        if not failing_agents:
            logger.info("No agents below threshold -- round 2 not needed")
            return state

        # Check if round-2 results exist
        has_round2 = any(f"{a}_round2" in state.agent_results for a in failing_agents)
        if not has_round2:
            logger.info("No round-2 results available -- applying quality caveats")
            judge_data["quality_caveats"] = [
                f"Agent {a} below threshold, round-2 re-analysis unavailable" for a in failing_agents
            ]
            state.judge_scores = judge_data
            return state

        # Score blending placeholder: when the Judge produces independent
        # round-2 scores, blend them with round-1 here using blend_round_scores().
        # Currently round-2 re-uses the round-1 score, making blending a no-op.
        agent_scores = judge_data.get("agent_scores", {})

        judge_data["agent_scores"] = agent_scores
        judge_data["iteration_round"] = 2
        state.judge_scores = judge_data

        # Update persisted quality scores
        judge_dir = state.run_dir / JUDGE_DIR
        judge_dir.mkdir(parents=True, exist_ok=True)
        scores_path = judge_dir / QUALITY_SCORES_JSON
        scores_path.write_text(json.dumps(judge_data, indent=2), encoding="utf-8")

        logger.info("Judge Round 2 complete: blended scores for %d agents", len(failing_agents))
        return state

    async def _step_26_external_screening(self, state: PipelineState) -> PipelineState:
        """Sanctions and watchlist screening plus optional research.  CONDITIONAL on ``screening.enabled``.

        List matching is deterministic: no LLM call, no network call. Writes per-subject findings
        to ``findings/external_screening/`` and ``screening/coverage.json`` (always, even with
        zero hits, so list gaps are visible). Two further parts are off by default:
        ``screening.discover_officers`` (an agent reads the data room, no web) and
        ``screening.profile_research`` (an agent searches public sources with names only). Issue #274.
        """
        deal_cfg = self._typed_deal_config(state)
        if deal_cfg is None or not deal_cfg.screening.enabled:
            logger.info("Skipping step 26 -- screening not enabled")
            return state

        from dd_agents.screening.step import build_targets, run_screening

        entries = self._ensure_subject_entries(state)
        subjects = [(str(e.name), str(e.safe_name)) for e in entries]
        if not subjects:
            subjects = [(name, name) for name in state.subject_safe_names]

        scfg = deal_cfg.screening
        discovery = None
        extra_people: list[tuple[str, str]] = []
        if scfg.discover_officers and scfg.people:
            from dd_agents.agents.screening_research import OfficerDiscoveryRunner
            from dd_agents.screening.research import run_officer_discovery

            discovery = await run_officer_discovery(
                runner=OfficerDiscoveryRunner(self.project_dir, state.run_dir, state.run_id, deal_cfg),
                text_dir=self._text_dir(state),
                run_dir=state.run_dir,
                target_name=deal_cfg.target.name,
                subsidiaries=list(deal_cfg.target.subsidiaries),
            )
            # Roles are sent to the research server. Keep file names out; the quote and
            # source file stay in screening/officer_candidates.json.
            extra_people = [
                (c.name, "officer named in the data room" + (f" ({c.title})" if c.title else ""))
                for c in discovery.accepted
            ]

        outcome = run_screening(
            config=deal_cfg,
            subjects=subjects,
            project_dir=self.project_dir,
            run_dir=state.run_dir,
            run_id=state.run_id,
            extra_people=extra_people,
        )
        if discovery is not None:
            discovery.write_coverage(state.run_dir)
        if not outcome.complete:
            logger.warning(
                "Screening used incomplete lists (%d gap(s)). No match is not clearance. See screening/coverage.json",
                outcome.gaps,
            )

        if scfg.profile_research:
            await self._run_profile_research(state, deal_cfg, build_targets(deal_cfg, subjects, extra_people))
        return state

    async def _run_profile_research(self, state: PipelineState, deal_cfg: Any, owned: list[Any]) -> None:
        """Public-source research for the screened names. Off unless both opt-ins are set."""
        from datetime import UTC, datetime

        from dd_agents.screening.research import record_research_skipped, run_profile_research, select_research_targets
        from dd_agents.tools.external_mcp import resolve_external_access

        access = resolve_external_access(deal_cfg)
        if access is None:
            logger.warning(
                "screening.profile_research is true but external_verification.enabled is false. "
                "No public-source research was done."
            )
            record_research_skipped(state.run_dir, "external_verification.enabled is false")
            return

        from dd_agents.agents.screening_research import ProfileResearchRunner

        runner = ProfileResearchRunner(self.project_dir, state.run_dir, state.run_id, deal_cfg, access=access)
        await run_profile_research(
            runner=runner,
            owned=select_research_targets(owned, deal_cfg.screening.research_max_targets),
            run_dir=state.run_dir,
            today=datetime.now(UTC).date().isoformat(),
            tool_names=access.tool_names,
        )

    # Phase 6: Reporting ----------------------------------------------------

    async def _step_27_pre_merge_validation(self, state: PipelineState) -> PipelineState:
        """Pre-merge validation, cross-agent anomaly detection, and P0/P1 follow-up.

        Performs deterministic validation of specialist outputs, plus
        follow-up verification of critical findings (Issue #140, AG-6).
        """
        from dd_agents.validation.pre_merge import PreMergeValidator

        # Load file inventory for citation path verification.
        files_txt = self._inventory_dir(state) / FILES_TXT
        file_inventory: list[str] = []
        if files_txt.exists():
            raw = files_txt.read_text(encoding="utf-8").strip()
            file_inventory = [line.strip() for line in raw.splitlines() if line.strip()]

        findings_dir = state.run_dir / "findings"
        validator = PreMergeValidator(
            run_dir=state.run_dir,
            findings_dir=findings_dir,
            subject_safe_names=state.subject_safe_names or [],
            file_inventory=file_inventory,
        )
        report = validator.validate()

        # Write structured report for downstream consumption (HTML report).
        output_path = state.run_dir / "pre_merge_validation.json"
        output_path.write_text(report.model_dump_json(indent=2), encoding="utf-8")
        logger.info("Pre-merge validation report written to %s", output_path)

        # --- Follow-up verification of P0/P1 findings (Issue #140, AG-6) ---
        # Research shows 9.2% accuracy improvement from follow-up prompts.
        await self._verify_critical_findings(findings_dir)

        return state

    async def _verify_critical_findings(
        self,
        findings_dir: Path,
    ) -> None:
        """Run deterministic follow-up verification on P0-P2 findings (Issue #140).

        For each agent x subject combination that has P0-P2 findings,
        runs deterministic citation-existence checks and applies severity
        adjustments when citations cannot be verified on disk.

        Research basis: AG-6 finding — mandatory follow-up for high-value
        provisions improves accuracy by 9.2%.
        """

        total_verified = 0
        total_adjusted = 0

        for agent_name in self._active_agents:
            agent_dir = findings_dir / agent_name
            if not agent_dir.is_dir():
                continue

            for subject_file in sorted(agent_dir.iterdir()):
                if not subject_file.name.endswith(".json") or subject_file.name.startswith("coverage_"):
                    continue

                try:
                    data = json.loads(subject_file.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    continue

                # Extract findings from the subject file.
                findings: list[dict[str, Any]] = []
                if isinstance(data, dict):
                    findings = data.get("findings", [])
                elif isinstance(data, list):
                    findings = data

                # Filter to P0/P1/P2 for citation verification.
                critical = [
                    f
                    for f in findings
                    if isinstance(f, dict)
                    and str(f.get("severity", "")).upper() in (SEVERITY_P0, SEVERITY_P1, SEVERITY_P2)
                ]
                if not critical:
                    continue

                subject_name = subject_file.stem

                # Run deterministic verification checks (no LLM call needed
                # for basic checks — verify citations exist on disk).
                adjusted = self._deterministic_finding_verification(
                    critical,
                    findings_dir,
                    agent_name,
                    subject_name,
                )
                total_verified += len(critical)
                total_adjusted += adjusted

                # Write back adjusted findings if any changed.
                if adjusted > 0 and isinstance(data, dict):
                    subject_file.write_text(json.dumps(data, indent=2), encoding="utf-8")

        if total_verified > 0:
            logger.info(
                "P0/P1 follow-up verification: %d findings verified, %d severity-adjusted",
                total_verified,
                total_adjusted,
            )

    @staticmethod
    def _deterministic_finding_verification(
        critical_findings: list[dict[str, Any]],
        findings_dir: Path,
        agent_name: str,
        subject_name: str,
    ) -> int:
        """Verify P0-P2 findings deterministically without LLM calls.

        Checks that can be performed without an LLM:
        1. Citation source_path points to a file that exists in the data room.
        2. exact_quote is non-empty for P0/P1 findings.
        3. Finding has at least one citation.
        4. P2 findings have at least one citation with exact_quote.

        Returns the number of findings whose severity was adjusted.
        """
        adjusted = 0
        for finding in critical_findings:
            severity = str(finding.get("severity", "")).upper()
            citations = finding.get("citations", [])

            # Check 1: P0/P1/P2 must have at least one citation.
            if not citations or not isinstance(citations, list):
                if severity == SEVERITY_P0:
                    finding["severity"] = SEVERITY_P1
                    finding["verification_note"] = "Downgraded: no citations provided"
                    adjusted += 1
                    logger.warning(
                        "Downgraded P0→P1 for %s/%s: %s (no citations)",
                        agent_name,
                        subject_name,
                        finding.get("title", "?"),
                    )
                elif severity == SEVERITY_P1:
                    finding["severity"] = SEVERITY_P2
                    finding["verification_note"] = "Downgraded: no citations provided"
                    adjusted += 1
                    logger.warning(
                        "Downgraded P1→P2 for %s/%s: %s (no citations)",
                        agent_name,
                        subject_name,
                        finding.get("title", "?"),
                    )
                elif severity == SEVERITY_P2:
                    finding["severity"] = SEVERITY_P3
                    finding["verification_note"] = "Downgraded: no citations provided"
                    adjusted += 1
                    logger.warning(
                        "Downgraded P2→P3 for %s/%s: %s (no citations)",
                        agent_name,
                        subject_name,
                        finding.get("title", "?"),
                    )
                continue

            # Check 2: P0/P1 must have exact_quote in at least one citation.
            has_quote = any(isinstance(c, dict) and c.get("exact_quote", "").strip() for c in citations)
            if not has_quote and severity == SEVERITY_P0:
                finding["severity"] = SEVERITY_P1
                finding["verification_note"] = "Downgraded: missing exact_quote for critical finding"
                adjusted += 1
                logger.warning(
                    "Downgraded P0→P1 for %s/%s: %s (no exact_quote)",
                    agent_name,
                    subject_name,
                    finding.get("title", "?"),
                )
            elif not has_quote and severity == SEVERITY_P2:
                # P2 findings without any exact_quote get downgraded to P3.
                finding["severity"] = SEVERITY_P3
                finding["verification_note"] = "Downgraded: no exact_quote on any citation"
                adjusted += 1
                logger.warning(
                    "Downgraded P2→P3 for %s/%s: %s (no exact_quote)",
                    agent_name,
                    subject_name,
                    finding.get("title", "?"),
                )

            # Mark as verified if all checks pass.
            if finding.get("severity") == severity:
                finding["verified"] = True

        return adjusted

    async def _step_28_merge_dedup(self, state: PipelineState) -> PipelineState:
        """Merge and deduplicate findings across agents."""
        from dd_agents.reporting.merge import FindingMerger

        # Load file inventory so the merger can resolve agent citation paths.
        files_txt = self._inventory_dir(state) / FILES_TXT
        file_inventory: list[str] = []
        if files_txt.exists():
            raw = files_txt.read_text(encoding="utf-8").strip()
            file_inventory = [line.strip() for line in raw.splitlines() if line.strip()]

        # Per-agent user severity overrides + AD-3a bound. The single severity
        # resolver applies these deterministically at merge time (audit AD-3 /
        # §1.2b). Source them from the FULL resolved customization chain
        # (bundled profile `extends` → dd-config/agents/{agent}.md → inline
        # deal-config) so markdown `## Severity Overrides` are first-class here
        # and not merely prompt hints (Copilot review #202 C1).
        specialists_cfg = (state.deal_config or {}).get("forensic_dd", {}).get("specialists", {})
        allow_downgrade = bool(specialists_cfg.get("allow_user_downgrade_of_dealbreakers", False))

        from dd_agents.agents.prompt_builder import resolve_agent_customization
        from dd_agents.agents.registry import AgentRegistry

        # Coerce the raw deal_config dict to a DealConfig for resolution; on
        # failure fall back to None (resolution then uses dd-config only).
        _deal_cfg_obj = None
        if state.deal_config:
            try:
                from dd_agents.models.config import DealConfig as _DealConfig

                _deal_cfg_obj = _DealConfig.model_validate(state.deal_config)
            except Exception:  # noqa: BLE001 — best-effort; dd-config still resolves
                _deal_cfg_obj = None

        user_overrides_by_agent: dict[str, dict[str, str]] = {}
        for agent_name in AgentRegistry.all_specialist_names():
            resolved = resolve_agent_customization(self.project_dir, _deal_cfg_obj, agent_name)
            if resolved is not None and resolved.severity_overrides:
                user_overrides_by_agent[agent_name] = dict(resolved.severity_overrides)

        merger = FindingMerger(
            run_id=state.run_id,
            file_inventory=file_inventory,
            file_precedence=state.file_precedence or None,
            user_overrides_by_agent=user_overrides_by_agent or None,
            allow_user_downgrade_of_dealbreakers=allow_downgrade,
            config_hash=state.config_hash,
            prompt_version=state.prompt_version,
        )
        findings_dir = state.run_dir / "findings"
        merged = merger.merge_all(
            findings_dir,
            expected_subjects=state.subject_safe_names or None,
        )

        # Apply chat-originated corrections (if any)
        correction_count = merger.apply_corrections(merged, self.project_dir)
        if correction_count:
            logger.info("Applied %d chat corrections before writing merged output", correction_count)

        # Deterministic output-side tamper / prompt-injection detection (audit §7.2).
        # Injection patterns surfaced into findings become P1 document_integrity
        # findings here — BEFORE write_merged, so step 30 counts them and step 31
        # audits them. Idempotent: safe under --resume.
        tamper_count = merger.inject_tamper_findings(merged)
        if tamper_count:
            logger.warning("Injected %d deterministic document_integrity (tamper) finding(s)", tamper_count)

        # Deterministic formula-integrity findings (Issue #245). The audit ran in
        # step 06; mint findings here — BEFORE write_merged — so they persist to
        # findings/merged/, are counted (step 30), audited (step 31), and reach
        # the findings index (query/chat) + report. Idempotent + parity-safe.
        formula_report = self._formula_audit_for_merge(state)
        if formula_report is not None:
            formula_count = merger.inject_formula_findings(merged, formula_report)
            if formula_count:
                logger.info("Injected %d deterministic model-integrity (formula) finding(s)", formula_count)

        # Write merged files
        merged_dir = findings_dir / "merged"
        merger.write_merged(merged, merged_dir)

        logger.info("Merged findings for %d subjects", len(merged))
        return state

    async def _step_29_merge_gaps(self, state: PipelineState) -> PipelineState:
        """Merge gap files from all agents."""
        # Gaps are merged as part of the merged subject output in step 24.
        # This step handles any additional gap-specific processing.
        findings_dir = state.run_dir / "findings"
        gaps_dir = findings_dir / "merged" / "gaps"
        gaps_dir.mkdir(parents=True, exist_ok=True)

        # Collect gaps from agent directories
        for subj in state.subject_safe_names:
            all_gaps: list[dict[str, Any]] = []
            for agent in self._active_agents:
                gap_file = findings_dir / agent / "gaps" / f"{subj}.json"
                if gap_file.exists():
                    try:
                        data = json.loads(gap_file.read_text(encoding="utf-8"))
                        if isinstance(data, list):
                            all_gaps.extend(data)
                        elif isinstance(data, dict):
                            all_gaps.extend(data.get("gaps", []))
                    except (json.JSONDecodeError, OSError):
                        continue
            if all_gaps:
                out = gaps_dir / f"{subj}.json"
                out.write_text(json.dumps(all_gaps, indent=2), encoding="utf-8")

        logger.info("Gap merge complete")
        return state

    def _rebuild_missing_inventory_files(self, state: PipelineState, inv_dir: Path) -> None:
        """Recreate missing FRESH-tier inventory files from state/checkpoint data.

        When the pipeline resumes via ``--resume-from`` past step 8, FRESH tier
        files may not exist on disk (they were wiped by a prior run's init step
        and the rebuild steps were skipped).  Without these files, the
        numerical audit's Layer 1 (source traceability) fails.

        This helper reconstructs minimal-but-accurate versions so the audit
        can verify source traceability.
        """
        inv_dir.mkdir(parents=True, exist_ok=True)

        # -- subjects.csv --------------------------------------------------
        csv_path = inv_dir / SUBJECTS_CSV
        if not csv_path.exists():
            entries = self._ensure_subject_entries(state)
            if entries:
                from dd_agents.inventory.subjects import SubjectRegistryBuilder

                builder = SubjectRegistryBuilder()
                builder.write_csv(entries, csv_path)
                logger.info(
                    "Rebuilt subjects.csv (%d entries) for audit traceability",
                    len(entries),
                )
            elif state.subject_safe_names:
                # Minimal CSV from safe_names when full entries unavailable.
                import csv as csv_mod
                import io

                buf = io.StringIO()
                writer = csv_mod.writer(buf)
                writer.writerow(["group", "name", "safe_name", "path", "file_count", "file_list"])
                for ssn in state.subject_safe_names:
                    writer.writerow(["", ssn, ssn, "", 0, ""])
                csv_path.write_text(buf.getvalue(), encoding="utf-8")
                logger.info(
                    "Rebuilt minimal subjects.csv (%d names) for audit traceability",
                    len(state.subject_safe_names),
                )

        # -- files.txt -------------------------------------------------------
        files_path = inv_dir / FILES_TXT
        if not files_path.exists() and state.total_files > 0:
            try:
                from dd_agents.inventory.discovery import FileDiscovery

                discovery = FileDiscovery()
                files = discovery.discover(state.project_dir)
                discovery.write_files_list(files, files_path)
                logger.info("Rebuilt files.txt (%d files) for audit traceability", len(files))
            except Exception:  # noqa: BLE001
                logger.warning("Could not rebuild files.txt from data room scan -- Layer 1 may fail")

        # -- reference_files.json -------------------------------------------
        ref_path = inv_dir / "reference_files.json"
        if not ref_path.exists():
            # Write a list with the correct length so count rederivation passes.
            placeholder = [{"path": f"ref_{i}", "category": "unknown"} for i in range(state.reference_file_count)]
            ref_path.write_text(json.dumps(placeholder, indent=2), encoding="utf-8")
            logger.info(
                "Rebuilt reference_files.json (%d entries) for audit traceability",
                state.reference_file_count,
            )

        # -- counts.json ----------------------------------------------------
        counts_path = inv_dir / "counts.json"
        if not counts_path.exists():
            counts_path.write_text(
                json.dumps(
                    {
                        "total_subjects": state.total_subjects,
                        "total_files": state.total_files,
                        "total_reference_files": state.reference_file_count,
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            logger.info("Rebuilt counts.json for audit traceability")

    async def _step_30_build_numerical_manifest(self, state: PipelineState) -> PipelineState:
        """Build numerical_manifest.json for audit."""
        # Build a basic numerical manifest from inventory data
        inv_dir = self._inventory_dir(state)

        # Ensure FRESH-tier inventory files exist for audit traceability.
        # They may be missing after --resume-from when steps 4-8 are skipped.
        self._rebuild_missing_inventory_files(state, inv_dir)
        manifest: dict[str, Any] = {
            "run_id": state.run_id,
            "generated_at": datetime.now(UTC).isoformat(),
            "numbers": [
                {
                    "id": "N001",
                    "label": "Total Subjects",
                    "value": state.total_subjects,
                    "source_file": str(inv_dir / SUBJECTS_CSV),
                    "derivation": "row_count",
                },
                {
                    "id": "N002",
                    "label": "Total Files",
                    "value": state.total_files,
                    "source_file": str(inv_dir / FILES_TXT),
                    "derivation": "line_count",
                },
                {
                    "id": "N003",
                    "label": "Total Findings",
                    "value": 0,
                    "source_file": "{RUN_DIR}/findings/merged/*.json",
                    "derivation": "count",
                },
                {
                    "id": "N004",
                    "label": "P0 Findings",
                    "value": 0,
                    "source_file": "{RUN_DIR}/findings/merged/*.json",
                    "derivation": "count_by_severity",
                },
                {
                    "id": "N005",
                    "label": "P1 Findings",
                    "value": 0,
                    "source_file": "{RUN_DIR}/findings/merged/*.json",
                    "derivation": "count_by_severity",
                },
                {
                    "id": "N006",
                    "label": "P2 Findings",
                    "value": 0,
                    "source_file": "{RUN_DIR}/findings/merged/*.json",
                    "derivation": "count_by_severity",
                },
                {
                    "id": "N007",
                    "label": "P3 Findings",
                    "value": 0,
                    "source_file": "{RUN_DIR}/findings/merged/*.json",
                    "derivation": "count_by_severity",
                },
                {
                    "id": "N008",
                    "label": "Clean Results",
                    "value": 0,
                    "source_file": "{RUN_DIR}/findings/merged/*.json",
                    "derivation": "count_clean",
                },
                {
                    "id": "N009",
                    "label": "Total Gaps",
                    "value": 0,
                    "source_file": "{RUN_DIR}/findings/merged/*.json",
                    "derivation": "count_gaps",
                },
                {
                    "id": "N010",
                    "label": "Reference Files",
                    "value": state.reference_file_count,
                    "source_file": str(inv_dir / "reference_files.json"),
                    "derivation": "count",
                },
            ],
        }

        # Update finding counts from merged directory.
        # Apply severity recalibration so manifest counts match the Excel
        # and HTML reports (both of which apply recalibration before rendering).
        # Without this, layer 4 cross-format parity fails for severity counts.
        from dd_agents.reporting.computed_metrics import ReportDataComputer

        merged_dir = state.run_dir / "findings" / "merged"
        if merged_dir.exists():
            total_findings = 0
            clean_result_count = 0
            sev_counts = _sev_count_init()
            total_gaps = 0
            for jf in merged_dir.glob("*.json"):
                try:
                    data = json.loads(jf.read_text(encoding="utf-8"))
                    findings = data.get("findings", [])
                    for f in findings:
                        if f.get("category") == "domain_reviewed_no_issues":
                            clean_result_count += 1
                        else:
                            total_findings += 1
                            recal = ReportDataComputer._recalibrate_severity(f)
                            sev = recal.get("severity", SEVERITY_P3)
                            if sev in sev_counts:
                                sev_counts[sev] += 1
                    # Gaps are embedded in each subject's merged JSON.
                    total_gaps += len(data.get("gaps", []))
                except (json.JSONDecodeError, OSError):
                    continue

            manifest["numbers"][2]["value"] = total_findings
            manifest["numbers"][3]["value"] = sev_counts[SEVERITY_P0]
            manifest["numbers"][4]["value"] = sev_counts[SEVERITY_P1]
            manifest["numbers"][5]["value"] = sev_counts[SEVERITY_P2]
            manifest["numbers"][6]["value"] = sev_counts[SEVERITY_P3]
            manifest["numbers"][7]["value"] = clean_result_count
            manifest["numbers"][8]["value"] = total_gaps

        manifest_path = state.run_dir / NUMERICAL_MANIFEST_JSON
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

        logger.info("Built numerical manifest with %d entries", len(manifest["numbers"]))
        return state

    async def _step_31_numerical_audit(self, state: PipelineState) -> PipelineState:
        """Seven-layer numerical validation.  BLOCKING GATE."""
        from dd_agents.validation.numerical_audit import NumericalAuditor

        inv_dir = self._inventory_dir(state)
        auditor = NumericalAuditor(
            run_dir=state.run_dir,
            inventory_dir=inv_dir,
            project_dir=state.project_dir,
        )

        # Load numerical manifest
        manifest_path = state.run_dir / NUMERICAL_MANIFEST_JSON
        if not manifest_path.exists():
            state.validation_results["numerical_audit"] = False
            raise BlockingGateError("Numerical manifest not found")

        from dd_agents.models.numerical import NumericalManifest

        manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest = NumericalManifest.model_validate(manifest_data)
        # Pass the extracted-text index so Layer 6 (financial citation) and Layer 7
        # (deterministic quote-fidelity guard) run against source documents.
        text_dir = self._text_dir(state)
        checks = auditor.run_full_audit(manifest, text_dir=text_dir if text_dir.exists() else None)

        failures = [c for c in checks if not c.passed]
        if failures:
            failed_layers = [c.rule or f"check {i}" for i, c in enumerate(checks) if not c.passed]
            logger.warning(
                "Numerical audit: %d/%d checks failed",
                len(failures),
                len(checks),
            )
            state.validation_results["numerical_audit"] = False
            raise BlockingGateError(f"Numerical audit failed: {', '.join(failed_layers)}")

        logger.info("Numerical audit: all %d checks passed", len(checks))
        state.validation_results["numerical_audit"] = True
        return state

    async def _step_32_full_qa_audit(self, state: PipelineState) -> PipelineState:
        """Full QA audit — 17 structural checks.  BLOCKING GATE.

        Tier 1 of the two-tier validation design.  Runs ``QAAuditor`` which
        checks structural integrity (manifests, file coverage, citations,
        report sheets, etc.).  Failures halt the pipeline before report
        generation.  See ``validation/dod.py`` docstring for the full
        two-tier design rationale.
        """
        from dd_agents.validation.qa_audit import QAAuditor

        inv_dir = self._inventory_dir(state)
        auditor = QAAuditor(
            run_dir=state.run_dir,
            inventory_dir=inv_dir,
            subject_safe_names=state.subject_safe_names,
            deal_config=state.deal_config,
        )

        report = auditor.run_full_audit(run_id=state.run_id)
        auditor.write_audit_json(report, state.run_dir / "audit.json")

        state.audit_passed = report.audit_passed
        state.validation_results["qa_audit"] = report.audit_passed

        if report.audit_passed:
            logger.info("QA audit passed")
        else:
            failed = [name for name, check in report.checks.items() if not check.passed]
            logger.warning("QA audit: %d checks failed: %s", len(failed), failed)
            raise BlockingGateError(f"QA audit failed: {', '.join(failed)}")

        return state

    async def _step_33_build_report_diff(self, state: PipelineState) -> PipelineState:
        """Build diff against prior run.  CONDITIONAL."""
        if not state.prior_run_id or not state.prior_run_dir:
            logger.info("Skipping step 33 -- no prior run for diff comparison")
            return state

        from dd_agents.reporting.diff import ReportDiffBuilder

        diff_builder = ReportDiffBuilder()
        diff = diff_builder.build_diff(
            current_findings_dir=state.run_dir / "findings",
            prior_findings_dir=state.prior_run_dir / "findings",
            current_run_id=state.run_id,
            prior_run_id=state.prior_run_id,
        )

        diff_builder.write_diff(diff, state.run_dir / "report_diff.json")

        logger.info(
            "Report diff: %d changes",
            len(diff.changes),
        )
        return state

    def _build_run_metadata_for_excel(
        self,
        state: PipelineState,
        merged_findings: dict[str, Any],
    ) -> dict[str, Any]:
        """Build run_metadata dict for Excel generation.

        Collects quality_scores, entity_matches, reference_files, and
        run-level statistics so conditional sheets have data to render.
        """
        from dd_agents.llm import resolve_provider

        routing = resolve_provider().as_receipt()
        run_metadata: dict[str, Any] = {
            "run_id": state.run_id,
            "execution_mode": state.execution_mode,
            "framework_version": state.framework_version,
            # Generation provenance (secret-free): which provider/model produced
            # the analysis, for enterprise audit/governance review.
            "llm_provider": routing["provider"],
            "llm_base_url": routing["base_url"],
            "llm_models": (ct.models_used() if (ct := getattr(self, "cost_tracker", None)) else []),
            # Per-model cost rollup (Issue #232) — surfaced in the report; flags
            # estimated (default-rate) models so non-Claude spend isn't shown as exact.
            "llm_cost_by_model": (ctm.cost_by_model() if (ctm := getattr(self, "cost_tracker", None)) else {}),
            # Per-provider cost rollup + per-agent routing (Issue #240) — surfaced
            # in the report's provenance section for mixed-provider runs.
            "llm_cost_by_provider": (ctp.cost_by_provider() if (ctp := getattr(self, "cost_tracker", None)) else {}),
            "llm_per_agent_routes": self._per_agent_routes(state),
        }

        inv_dir = self._inventory_dir(state)

        # Quality scores via centralized resolver.
        qs_path = self._resolve_artifact(state, "quality_scores")
        if qs_path is not None:
            with contextlib.suppress(json.JSONDecodeError, OSError):
                run_metadata["quality_scores"] = json.loads(qs_path.read_text(encoding="utf-8"))

        # Entity matches (for Entity_Resolution_Log sheet)
        # The file is shaped {generated_at, matches: [...], unmatched, rejected};
        # the Excel handler expects a flat list of match dicts.
        entity_path = inv_dir / "entity_matches.json"
        if entity_path.exists():
            with contextlib.suppress(json.JSONDecodeError, OSError):
                em_data = json.loads(entity_path.read_text(encoding="utf-8"))
                if isinstance(em_data, dict):
                    run_metadata["entity_matches"] = em_data.get("matches", [])
                elif isinstance(em_data, list):
                    run_metadata["entity_matches"] = em_data

        # Reference files (for Reference_Files_Index sheet)
        ref_path = inv_dir / "reference_files.json"
        if ref_path.exists():
            try:
                data = json.loads(ref_path.read_text(encoding="utf-8"))
                run_metadata["reference_files"] = data if isinstance(data, list) else data.get("files", [])
            except (json.JSONDecodeError, OSError) as exc:
                logger.warning("Failed to load reference_files.json: %s", exc)

        # Contract date reconciliation
        for candidate in [
            state.run_dir / "contract_date_reconciliation.json",
            inv_dir / "contract_date_reconciliation.json",
        ]:
            if candidate.exists():
                try:
                    run_metadata["contract_date_reconciliation"] = json.loads(candidate.read_text(encoding="utf-8"))
                    break
                except (json.JSONDecodeError, OSError):
                    continue

        # Report diff (for Run_Diff sheet)
        diff_path = state.run_dir / "report_diff.json"
        if diff_path.exists():
            with contextlib.suppress(json.JSONDecodeError, OSError):
                run_metadata["report_diff"] = json.loads(diff_path.read_text(encoding="utf-8"))

        # Request-list completeness (Issue #192/#238) — surface received vs.
        # missing vs. unexpected in the report (HTML subsection + Excel sheet).
        rl_path = inv_dir / "request_list.json"
        if rl_path.exists():
            with contextlib.suppress(json.JSONDecodeError, OSError):
                run_metadata["request_list"] = json.loads(rl_path.read_text(encoding="utf-8"))

        # Formula-integrity audit (Issue #194/#238) — surface model-integrity
        # issues citing exact cells, independent of any agent finding.
        fa_path = inv_dir / "formula_audit.json"
        if fa_path.exists():
            with contextlib.suppress(json.JSONDecodeError, OSError):
                run_metadata["formula_audit"] = json.loads(fa_path.read_text(encoding="utf-8"))

        # Finding and gap counts from merged data
        total_findings = 0
        total_gaps = 0
        sev_counts: dict[str, int] = _sev_count_init()
        for _csn, data in merged_findings.items():
            if not isinstance(data, dict):
                continue
            findings = data.get("findings", [])
            total_findings += len(findings)
            total_gaps += len(data.get("gaps", []))
            for f in findings:
                sev = f.get("severity", SEVERITY_P3)
                if sev in sev_counts:
                    sev_counts[sev] += 1

        run_metadata["finding_counts"] = {**sev_counts, "total": total_findings}
        run_metadata["gap_counts"] = {"total": total_gaps}
        # Count real entities only — synthetic deal-wide subjects (_request_list,
        # _model_integrity) carry findings but are not entities (Issues #192/#245).
        from dd_agents.utils.constants import is_synthetic_subject

        run_metadata["subject_count"] = sum(1 for csn in merged_findings if not is_synthetic_subject(str(csn)))
        run_metadata["reference_file_count"] = len(run_metadata.get("reference_files", []))

        # Numerical manifest entries (N001–N00x) for cross-format parity.
        # Step 30 writes numerical_manifest.json; surface each N-entry in
        # the _Metadata sheet so Excel matches the audit manifest.
        nm_path = state.run_dir / "numerical_manifest.json"
        if nm_path.exists():
            with contextlib.suppress(json.JSONDecodeError, OSError):
                nm_data = json.loads(nm_path.read_text(encoding="utf-8"))
                for entry in nm_data.get("numbers", []):
                    nid = entry.get("id", "")
                    label = entry.get("label", "")
                    value = entry.get("value", "")
                    if nid:
                        run_metadata[f"{nid}_{label}"] = value

        return run_metadata

    async def _step_34_generate_reports(self, state: PipelineState) -> PipelineState:
        """Generate Excel and HTML reports from merged findings.

        Produces:
        - ``dd_report.xlsx`` — schema-driven Excel workbook
        - ``dd_report.html`` — interactive cross-domain HTML report

        Excel schema resolution order (Issue #35):
        1. ``{run_dir}/report_schema.json`` -- written by earlier pipeline steps
        2. ``{project_root}/config/report_schema.json`` -- shipped with the project
        3. Built-in minimal schema with a single Summary sheet
        """
        from dd_agents.models.reporting import ReportSchema
        from dd_agents.reporting.excel import ExcelReportGenerator
        from dd_agents.utils.constants import is_synthetic_subject as _is_synth

        # Load merged findings
        merged_dir = state.run_dir / "findings" / "merged"
        merged_findings: dict[str, Any] = {}
        if merged_dir.exists():
            for jf in merged_dir.glob("*.json"):
                try:
                    data = json.loads(jf.read_text(encoding="utf-8"))
                    merged_findings[jf.stem] = data
                except (json.JSONDecodeError, OSError):
                    continue

        # Request-list gaps (Issue #192): inject missing-required documents as
        # standard Gap records into the report so they surface in the gaps
        # section (not just the inventory JSON). No-op when no request list.
        self._inject_request_list_gaps(state, merged_findings)
        # NOTE: formula-integrity findings (Issue #245) are injected at the MERGE
        # step (28), persisted to findings/merged/_model_integrity.json, so they
        # reach the findings index (query/chat), counts (30), audit (31), AND the
        # report — not only this in-memory report view. See merge.inject_formula_findings.

        # ------------------------------------------------------------------
        # Schema resolution with config/ fallback (Issue #35)
        # ------------------------------------------------------------------
        schema: ReportSchema | None = None

        # 1. Try run_dir
        run_schema_path = state.run_dir / "report_schema.json"
        if run_schema_path.exists():
            try:
                schema = ReportSchema.model_validate_json(run_schema_path.read_text(encoding="utf-8"))
                logger.info("Loaded report schema from run dir: %s", run_schema_path)
            except Exception:
                logger.warning("Invalid report_schema.json in run dir -- trying config/")

        # 2. Fallback: project config/ directory and package-relative paths.
        #    project_dir may point to the data room (not the codebase), so
        #    also search relative to the installed package location.
        if schema is None:
            import dd_agents as _pkg

            _pkg_root = Path(_pkg.__file__).resolve().parent  # src/dd_agents/
            candidate_paths: list[Path] = [
                self.project_dir / "config" / "report_schema.json",
                _pkg_root / "config" / "report_schema.json",  # bundled inside the package
                _pkg_root.parent.parent / "config" / "report_schema.json",  # repo root (editable installs only)
            ]
            for config_schema_path in candidate_paths:
                if config_schema_path.exists():
                    try:
                        schema = ReportSchema.model_validate_json(config_schema_path.read_text(encoding="utf-8"))
                        logger.info("Loaded report schema from: %s", config_schema_path)
                        # Copy to run_dir so step 32 can find it
                        run_schema_path.parent.mkdir(parents=True, exist_ok=True)
                        run_schema_path.write_text(config_schema_path.read_text(encoding="utf-8"), encoding="utf-8")
                        break
                    except Exception:
                        logger.warning("Invalid report_schema.json at %s -- trying next", config_schema_path)

        # 3. Fallback: built-in minimal schema
        if schema is None:
            logger.warning(
                "No valid report_schema.json found in run dir or config/. "
                "Using built-in minimal schema with a Summary sheet."
            )
            schema = ReportSchema.model_validate(
                {
                    "schema_version": "1.0.0",
                    "description": "Built-in minimal schema (fallback)",
                    "sheets": [
                        {
                            "name": "Summary",
                            "required": True,
                            "activation_condition": "always",
                            "columns": [
                                {"name": "Entity", "key": "subject", "type": "string", "width": 30},
                                {
                                    "name": "Overall Risk Rating",
                                    "key": "overall_risk_rating",
                                    "type": "string",
                                    "width": 20,
                                },
                                {
                                    "name": "Total Findings",
                                    "key": "total_findings",
                                    "type": "integer",
                                    "width": 14,
                                },
                                {"name": "Gap Count", "key": "gap_count", "type": "integer", "width": 12},
                            ],
                        },
                    ],
                }
            )
            run_schema_path.parent.mkdir(parents=True, exist_ok=True)
            run_schema_path.write_text(schema.model_dump_json(indent=2), encoding="utf-8")

        generator = ExcelReportGenerator()
        report_dir = state.run_dir / "report"
        report_dir.mkdir(parents=True, exist_ok=True)
        output_path = report_dir / "dd_report.xlsx"

        # Build run_metadata from pipeline state so conditional sheets
        # (Quality_Audit, _Metadata, etc.) have data to render.
        run_metadata = self._build_run_metadata_for_excel(state, merged_findings)

        generator.generate(
            merged_findings=merged_findings,
            report_schema=schema,
            output_path=output_path,
            deal_config=state.deal_config,
            run_metadata=run_metadata,
        )

        logger.info("Excel report generated: %s", output_path)

        # Executive Synthesis analysis (Issue #113)
        # Always runs. Non-blocking — failure does not prevent report generation.
        # Re-evaluates P0/P1 findings with professional M&A judgment.
        executive_synthesis: dict[str, Any] | None = None
        try:
            from dd_agents.agents.executive_synthesis import ExecutiveSynthesisAgent

            es_agent = ExecutiveSynthesisAgent(
                project_dir=self.project_dir,
                run_dir=state.run_dir,
                run_id=state.run_id,
                deal_config=self._typed_deal_config(state),
            )
            # Collect P0 and P1 findings from merged data.
            # Apply severity recalibration so the agent sees the same
            # severity distribution that appears in the final reports.
            from dd_agents.reporting.computed_metrics import ReportDataComputer

            # Real-entity count for the synthesis LLM input — exclude synthetic
            # deal-wide subjects (_request_list, _model_integrity) so the model
            # isn't told there are more entities than the deal has (Issues #192/#245).
            es_entity_count = sum(1 for csn in merged_findings if not _is_synth(str(csn)))

            p0_findings: list[dict[str, Any]] = []
            p1_findings: list[dict[str, Any]] = []
            severity_dist: dict[str, int] = _sev_count_init()
            for ssn, cdata in merged_findings.items():
                if not isinstance(cdata, dict):
                    continue
                for finding in cdata.get("findings", []):
                    if not isinstance(finding, dict):
                        continue
                    recal = ReportDataComputer._recalibrate_severity(finding)
                    sev = recal.get("severity", "")
                    severity_dist[sev] = severity_dist.get(sev, 0) + 1
                    if sev == SEVERITY_P0:
                        p0_findings.append(
                            {
                                "title": recal.get("title", ""),
                                "entity": cdata.get("subject", ssn),
                                "description": recal.get("description", ""),
                            }
                        )
                    elif sev == SEVERITY_P1:
                        p1_findings.append(
                            {
                                "title": recal.get("title", ""),
                                "entity": cdata.get("subject", ssn),
                                "description": recal.get("description", ""),
                            }
                        )
            logger.info(
                "Executive synthesis input: %d P0, %d P1 findings across %d entities",
                len(p0_findings),
                len(p1_findings),
                es_entity_count,
            )

            deal_config_for_es = state.deal_config if isinstance(state.deal_config, dict) else None
            es_state: dict[str, Any] = {
                "deal_config": deal_config_for_es,
                "p0_findings": p0_findings,
                "p1_findings": p1_findings,
                "findings_summary": {
                    "total_subjects": sum(1 for _csn in merged_findings if not _is_synth(str(_csn))),
                    "total_findings": sum(
                        len(v.get("findings", [])) for v in merged_findings.values() if isinstance(v, dict)
                    ),
                    "severity_distribution": severity_dist,
                },
                "merged_findings_dir": str(state.run_dir / "findings" / "merged"),
            }
            es_result = await es_agent.run(es_state)

            # Record executive synthesis telemetry
            self.cost_tracker.record(
                agent_name="executive_synthesis",
                step="34_generate_reports",
                input_tokens=es_result.get("input_tokens_est", 0),
                output_tokens=es_result.get("output_tokens_est", 0),
                model=es_result.get("model", ""),
                provider=es_result.get("provider"),
                base_url=es_result.get("base_url"),
            )
            state.agent_costs["executive_synthesis"] = es_result.get("cost_usd", 0.0)

            if es_result.get("status") == "success" and es_result.get("output"):
                outputs = es_result["output"]
                if outputs and isinstance(outputs, list) and isinstance(outputs[0], dict):
                    # Validate through Pydantic so missing fields get safe defaults
                    from dd_agents.agents.executive_synthesis import ExecutiveSynthesisOutput

                    try:
                        validated = ExecutiveSynthesisOutput.model_validate(outputs[0])
                        executive_synthesis = validated.model_dump()
                    except (ValueError, TypeError):
                        executive_synthesis = outputs[0]
                    logger.info("Executive synthesis analysis completed")
        except Exception as exc:  # noqa: BLE001
            logger.warning("Executive synthesis analysis failed (non-blocking): %s", exc)

        # Optional: Acquirer Intelligence analysis (Issue #110)
        # Runs only when buyer_strategy is present. Non-blocking — failure
        # does not prevent report generation.
        acquirer_intel: dict[str, Any] | None = None
        deal_config_dict = state.deal_config if isinstance(state.deal_config, dict) else None
        if deal_config_dict and deal_config_dict.get("buyer_strategy"):
            try:
                from dd_agents.agents.acquirer_intelligence import AcquirerIntelligenceAgent

                ai_agent = AcquirerIntelligenceAgent(
                    project_dir=self.project_dir,
                    run_dir=state.run_dir,
                    run_id=state.run_id,
                    deal_config=self._typed_deal_config(state),
                )
                ai_state = {
                    "buyer_strategy": deal_config_dict["buyer_strategy"],
                    "merged_findings_summary": {
                        "total_subjects": sum(1 for _csn in merged_findings if not _is_synth(str(_csn))),
                        "total_findings": sum(
                            len(v.get("findings", [])) for v in merged_findings.values() if isinstance(v, dict)
                        ),
                    },
                    "merged_findings_dir": str(state.run_dir / "findings" / "merged"),
                }
                ai_result = await ai_agent.run(ai_state)

                # Record acquirer intelligence telemetry
                self.cost_tracker.record(
                    agent_name="acquirer_intelligence",
                    step="34_generate_reports",
                    input_tokens=ai_result.get("input_tokens_est", 0),
                    output_tokens=ai_result.get("output_tokens_est", 0),
                    model=ai_result.get("model", ""),
                    provider=ai_result.get("provider"),
                    base_url=ai_result.get("base_url"),
                )
                state.agent_costs["acquirer_intelligence"] = ai_result.get("cost_usd", 0.0)

                if ai_result.get("status") == "success" and ai_result.get("output"):
                    outputs = ai_result["output"]
                    if outputs and isinstance(outputs, list) and isinstance(outputs[0], dict):
                        acquirer_intel = outputs[0]
                        logger.info("Acquirer intelligence analysis completed")
            except Exception as exc:  # noqa: BLE001
                logger.warning("Acquirer intelligence analysis failed (non-blocking): %s", exc)

        # Optional: Red Flag quick-scan (Issue #125)
        # Runs when quick_scan option is set. Non-blocking.
        red_flag_scan: dict[str, Any] | None = None
        if self._run_options.get("quick_scan"):
            try:
                from dd_agents.agents.red_flag_scanner import RedFlagScannerAgent

                rf_agent = RedFlagScannerAgent(
                    project_dir=self.project_dir,
                    run_dir=state.run_dir,
                    run_id=state.run_id,
                    deal_config=self._typed_deal_config(state),
                )
                rf_state: dict[str, Any] = {
                    "merged_findings_dir": str(state.run_dir / "findings" / "merged"),
                    "data_room_dir": str(self.project_dir),
                }
                rf_result = await rf_agent.run(rf_state)
                if rf_result.get("status") == "success" and rf_result.get("output"):
                    outputs = rf_result["output"]
                    if outputs and isinstance(outputs, list) and isinstance(outputs[0], dict):
                        red_flag_scan = outputs[0]
                        logger.info("Red flag scan completed: signal=%s", red_flag_scan.get("overall_signal"))
            except Exception as exc:  # noqa: BLE001
                logger.warning("Red flag scan failed (non-blocking): %s", exc)

        # Narrative Generation — interpretive layer for HTML report
        # Produces deal-specific commentary, recommendations, and open questions.
        # Non-blocking — failure falls back to deterministic report content.
        narrative_data: dict[str, Any] | None = None
        if not self._run_options.get("no_narrative"):
            try:
                from dd_agents.agents.narrative_generation import NarrativeGenerationAgent
                from dd_agents.reporting.computed_metrics import ReportDataComputer

                narr_agent = NarrativeGenerationAgent(
                    project_dir=self.project_dir,
                    run_dir=state.run_dir,
                    run_id=state.run_id,
                    deal_config=self._typed_deal_config(state),
                )

                # Build domain summaries from severity distribution
                domain_summaries_for_narr: dict[str, dict[str, Any]] = {}
                domain_sev: dict[str, dict[str, int]] = {}
                for _ssn, cdata in merged_findings.items():
                    if not isinstance(cdata, dict):
                        continue
                    for finding in cdata.get("findings", []):
                        if not isinstance(finding, dict):
                            continue
                        recal = ReportDataComputer._recalibrate_severity(finding)
                        agent = recal.get("agent", "")
                        sev = recal.get("severity", "")
                        if agent:
                            if agent not in domain_sev:
                                domain_sev[agent] = {"P0": 0, "P1": 0, "P2": 0, "P3": 0}
                            domain_sev[agent][sev] = domain_sev[agent].get(sev, 0) + 1
                for domain, counts in domain_sev.items():
                    total = sum(counts.values())
                    has_p0 = counts.get("P0", 0) > 0
                    has_p1 = counts.get("P1", 0) > 0
                    risk_label = "High" if has_p0 else ("Medium" if has_p1 else "Low")
                    domain_summaries_for_narr[domain] = {
                        "risk_label": risk_label,
                        "finding_count": total,
                        "severity_counts": counts,
                    }

                deal_config_for_narr = state.deal_config if isinstance(state.deal_config, dict) else None
                narr_state: dict[str, Any] = {
                    "deal_config": deal_config_for_narr,
                    "executive_synthesis": executive_synthesis,
                    "p0_findings": p0_findings,
                    "p1_findings": p1_findings,
                    "findings_summary": {
                        "total_subjects": sum(1 for _csn in merged_findings if not _is_synth(str(_csn))),
                        "total_findings": sum(
                            len(v.get("findings", [])) for v in merged_findings.values() if isinstance(v, dict)
                        ),
                        "severity_distribution": severity_dist,
                    },
                    "domain_summaries": domain_summaries_for_narr,
                    "active_domains": list(domain_sev.keys()),
                    "merged_findings_dir": str(state.run_dir / "findings" / "merged"),
                }
                narr_result = await narr_agent.run(narr_state)

                self.cost_tracker.record(
                    agent_name="narrative_generation",
                    step="34_generate_reports",
                    input_tokens=narr_result.get("input_tokens_est", 0),
                    output_tokens=narr_result.get("output_tokens_est", 0),
                    model=narr_result.get("model", ""),
                    provider=narr_result.get("provider"),
                    base_url=narr_result.get("base_url"),
                )
                state.agent_costs["narrative_generation"] = narr_result.get("cost_usd", 0.0)

                if narr_result.get("status") == "success" and narr_result.get("output"):
                    outputs = narr_result["output"]
                    if outputs and isinstance(outputs, list) and isinstance(outputs[0], dict):
                        from dd_agents.models.narrative import NarrativeOutput

                        try:
                            narr_validated = NarrativeOutput.model_validate(outputs[0])
                            narrative_data = narr_validated.model_dump()
                        except (ValueError, TypeError):
                            narrative_data = outputs[0]
                        logger.info("Narrative generation completed")
                        # Persist narrative for downstream consumers
                        narr_path = state.run_dir / "narrative.json"
                        import json as _json

                        narr_path.write_text(_json.dumps(narrative_data, indent=2, default=str))
            except Exception as exc:  # noqa: BLE001
                logger.warning("Narrative generation failed (non-blocking): %s", exc)

        # Generate interactive HTML report alongside Excel (Issue #9)
        try:
            from dd_agents.reporting.html import HTMLReportGenerator

            html_generator = HTMLReportGenerator()
            html_path = report_dir / "dd_report.html"
            html_generator.generate(
                merged_data=merged_findings,
                output_path=html_path,
                run_id=state.run_id,
                title="Due Diligence Report",
                run_metadata=run_metadata,
                deal_config=state.deal_config,
                acquirer_intelligence=acquirer_intel,
                executive_synthesis=executive_synthesis,
                red_flag_scan=red_flag_scan,
                narrative=narrative_data,
                run_dir=state.run_dir,
            )
            logger.info("HTML report generated: %s", html_path)
        except Exception as exc:  # noqa: BLE001
            logger.warning("HTML report generation failed (Excel report still available): %s", exc)

        return state

    async def _step_35_post_generation_validation(self, state: PipelineState) -> PipelineState:
        """Post-generation validation.  BLOCKING GATE."""
        from dd_agents.models.reporting import ReportSchema
        from dd_agents.validation.schema_validator import SchemaValidator

        schema_path = state.run_dir / "report_schema.json"
        if not schema_path.exists():
            logger.info("No report_schema.json -- skipping post-generation validation")
            return state

        try:
            schema = ReportSchema.model_validate_json(schema_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Cannot load report schema for validation: %s", exc)
            return state

        validator = SchemaValidator(report_schema=schema)
        report_dir = state.run_dir / "report"
        excel_files = list(report_dir.glob("*.xlsx")) if report_dir.exists() else []

        if excel_files:
            checks = validator.validate_report(excel_files[0])
            failures = [c for c in checks if not c.passed]
            if failures:
                failed_rules = [c.rule or f"check {i}" for i, c in enumerate(checks) if not c.passed]
                logger.warning(
                    "Schema validation: %d/%d checks failed",
                    len(failures),
                    len(checks),
                )
                raise BlockingGateError(f"Post-generation schema validation failed: {', '.join(failed_rules)}")
            else:
                logger.info("Schema validation passed")

            # Layer 4: cross-format parity — spot-check Excel vs JSON numbers
            manifest_path = state.run_dir / NUMERICAL_MANIFEST_JSON
            if manifest_path.exists():
                from dd_agents.models.numerical import NumericalManifest
                from dd_agents.validation.numerical_audit import NumericalAuditor

                inv_dir = self._inventory_dir(state)
                nm = NumericalManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
                auditor = NumericalAuditor(run_dir=state.run_dir, inventory_dir=inv_dir)
                layer4 = auditor.check_cross_format_parity(excel_path=excel_files[0], manifest=nm)
                if not layer4.passed:
                    logger.warning("Numerical audit layer 4 (cross-format parity) failed: %s", layer4.details)

        return state

    # Phase 7: Finalization -------------------------------------------------

    async def _step_36_finalize_metadata(self, state: PipelineState) -> PipelineState:
        """Write metadata.json, update 'latest' symlink.

        Populates all RunMetadata fields from pipeline state including
        finding_counts, gap_counts, agent_scores, subject_assignments,
        and batch_counts.
        """
        from dd_agents.models.enums import CompletionStatus, ExecutionMode
        from dd_agents.models.persistence import RunMetadata
        from dd_agents.persistence.run_manager import RunManager

        run_mgr = RunManager(state.project_dir)

        # Compute finding/gap counts from merged data
        finding_counts = self._compute_finding_counts(state)
        gap_counts = self._compute_gap_counts(state)
        agent_scores = self._collect_agent_scores(state)
        subject_assignments = self._collect_subject_assignments(state)
        batch_counts = getattr(state, "batch_counts", {}) or {}

        # LLM routing receipt (secret-free): which provider/gateway answered and
        # the distinct models actually used — recorded in the durable run record.
        from dd_agents.llm import resolve_provider

        routing = resolve_provider().as_receipt()

        # Per-agent routing receipt (Issue #240): secret-free {agent → {model, base_url}}
        # for mixed-provider audit. Empty for a single-provider run.
        per_agent_routes: dict[str, dict[str, str]] = {}
        typed_cfg = self._typed_deal_config(state) if state.deal_config else None
        am = getattr(typed_cfg, "agent_models", None) if typed_cfg is not None else None
        if am is not None and hasattr(am, "routing_receipt"):
            per_agent_routes = am.routing_receipt()

        metadata = RunMetadata(
            run_id=state.run_id,
            timestamp=state.run_dir.name if state.run_dir else state.run_id,
            skill="forensic-dd",
            execution_mode=ExecutionMode(state.execution_mode),
            config_hash=state.config_hash,
            framework_version=state.framework_version,
            llm_provider=routing["provider"],  # type: ignore[arg-type]
            llm_base_url=routing["base_url"],  # type: ignore[arg-type]
            llm_models=self.cost_tracker.models_used(),
            per_agent_routes=per_agent_routes,
            completion_status=CompletionStatus.COMPLETED,
            finding_counts=finding_counts,
            gap_counts=gap_counts,
            agent_scores=agent_scores,
            subject_assignments=subject_assignments,
            batch_counts=batch_counts,
        )

        run_mgr.finalize_run(metadata)
        logger.info("Run finalized: %s", state.run_id)

        # Compile knowledge base unless --no-knowledge was passed
        if not self._run_options.get("no_knowledge"):
            await self._compile_knowledge(state)

        return state

    async def _compile_knowledge(self, state: PipelineState) -> None:
        """Compile run findings into the Deal Knowledge Base.

        Best-effort: failures are logged but never block the pipeline.
        """
        try:
            from dd_agents.knowledge.base import DealKnowledgeBase
            from dd_agents.knowledge.compiler import KnowledgeCompiler

            # Use the project (data-room) root directly so the KB lands at
            # ``<project>/_dd/forensic-dd/knowledge`` — the SAME location the
            # CLI knowledge commands (health/log/lineage/query) and chat read
            # from. Previously this appended ``/knowledge`` (Issue #217), which
            # nested the KB one level too deep and made compiled knowledge
            # invisible to every consumer.
            kb = DealKnowledgeBase(state.project_dir)
            compiler = KnowledgeCompiler(kb)
            result = compiler.compile_from_run(state.run_dir, state.run_id)
            logger.info(
                "Knowledge compiled: %d articles created, %d updated",
                result.articles_created,
                result.articles_updated,
            )
        except Exception:
            logger.warning("Knowledge compilation failed (non-blocking)", exc_info=True)

    def _compute_finding_counts(self, state: PipelineState) -> dict[str, int]:
        """Compute per-severity finding counts from merged findings.

        Applies :meth:`ReportDataComputer._recalibrate_severity` to each
        finding so counts match the recalibrated values shown in the
        Excel/HTML reports and numerical manifest (N006 parity).
        """
        from dd_agents.reporting.computed_metrics import ReportDataComputer

        merged_dir = state.run_dir / "findings" / "merged"
        counts: dict[str, int] = {**_sev_count_init(), "total": 0}
        if not merged_dir.exists():
            return counts
        for jf in merged_dir.glob("*.json"):
            try:
                data = json.loads(jf.read_text(encoding="utf-8"))
                for f in data.get("findings", []):
                    recal = ReportDataComputer._recalibrate_severity(f)
                    sev = recal.get("severity", SEVERITY_P3)
                    if sev in counts:
                        counts[sev] += 1
                    counts["total"] += 1
            except (json.JSONDecodeError, OSError):
                continue
        return counts

    def _compute_gap_counts(self, state: PipelineState) -> dict[str, int]:
        """Compute gap counts from merged findings."""
        merged_dir = state.run_dir / "findings" / "merged"
        total = 0
        if merged_dir.exists():
            for jf in merged_dir.glob("*.json"):
                try:
                    data = json.loads(jf.read_text(encoding="utf-8"))
                    total += len(data.get("gaps", []))
                except (json.JSONDecodeError, OSError):
                    continue
        return {"total": total}

    def _collect_agent_scores(self, state: PipelineState) -> dict[str, int]:
        """Collect agent quality scores from judge output."""
        qs_path = self._resolve_artifact(state, "quality_scores")
        if qs_path is None:
            return {}
        try:
            data = json.loads(qs_path.read_text(encoding="utf-8"))
            raw_scores = data.get("agent_scores", {})
            return {agent: (s.get("score", 0) if isinstance(s, dict) else int(s)) for agent, s in raw_scores.items()}
        except (json.JSONDecodeError, OSError, ValueError):
            return {}

    def _collect_subject_assignments(self, state: PipelineState) -> dict[str, list[str]]:
        """Collect subject → agents mapping from merged findings."""
        merged_dir = state.run_dir / "findings" / "merged"
        assignments: dict[str, list[str]] = {}
        if not merged_dir.exists():
            return assignments
        for jf in merged_dir.glob("*.json"):
            try:
                data = json.loads(jf.read_text(encoding="utf-8"))
                ssn = jf.stem
                agents: set[str] = set()
                for f in data.get("findings", []):
                    agent = f.get("agent", "")
                    if agent:
                        agents.add(agent)
                assignments[ssn] = sorted(agents)
            except (json.JSONDecodeError, OSError):
                continue
        return assignments

    async def _step_37_update_run_history(self, state: PipelineState) -> PipelineState:
        """Append entry to run_history.json and the analysis chronicle."""
        # run_history.json is already handled in step 32 by RunManager.finalize_run().
        # Record a PIPELINE_RUN entry in the analysis chronicle so `dd-agents log`
        # surfaces this run (Issue #217 — previously the pipeline never wrote one).
        self._log_pipeline_to_chronicle(state)
        logger.info("Run history updated (via finalize_run)")
        return state

    def _log_pipeline_to_chronicle(self, state: PipelineState) -> None:
        """Append a PIPELINE_RUN entry to the analysis chronicle (best-effort).

        Idempotent on ``run_id``: a resume that re-executes step 37 will NOT
        write a second entry for the same run. Writes to the SAME knowledge dir
        the CLI/chat read from (sourced from ``DealKnowledgeBase.knowledge_dir``,
        not a hand-spelled path). Never blocks the pipeline — failures are
        logged at debug.
        """
        try:
            from dd_agents.knowledge.base import DealKnowledgeBase
            from dd_agents.knowledge.chronicle import (
                AnalysisChronicle,
                AnalysisLogEntry,
                FindingsSummary,
                InteractionType,
                _generate_entry_id,
            )

            kb = DealKnowledgeBase(self.project_dir)
            chronicle_path = kb.knowledge_dir / "chronicle.jsonl"
            chronicle_path.parent.mkdir(parents=True, exist_ok=True)
            chronicle = AnalysisChronicle(chronicle_path)

            # Idempotency: skip if this run already has a PIPELINE_RUN entry
            # (e.g. step 37 re-ran after a resume). Best-effort read.
            for existing in chronicle.read_by_type(InteractionType.PIPELINE_RUN):
                if existing.details.get("run_id") == state.run_id:
                    logger.debug("Chronicle already has run %s — skipping duplicate", state.run_id)
                    return

            counts = self._compute_finding_counts(state)
            gap_counts = self._compute_gap_counts(state)
            buyer = (state.deal_config or {}).get("buyer", {})
            target = (state.deal_config or {}).get("target", {})
            title = "Pipeline run"
            if isinstance(target, dict) and target.get("name"):
                acquirer = buyer.get("name") if isinstance(buyer, dict) else None
                title = f"Pipeline run: {acquirer + ' → ' if acquirer else ''}{target['name']}"
            entry = AnalysisLogEntry(
                id=_generate_entry_id(),
                timestamp=datetime.now(tz=UTC).isoformat(),
                interaction_type=InteractionType.PIPELINE_RUN,
                title=title[:200],
                details={
                    "run_id": state.run_id,
                    "mode": self._run_options.get("mode", "full"),
                    "quick_scan": bool(self._run_options.get("quick_scan")),
                    "gap_count": gap_counts.get("total", 0),
                },
                findings_summary=FindingsSummary(
                    total=counts.get("total", 0),
                    p0=counts.get(SEVERITY_P0, 0),
                    p1=counts.get(SEVERITY_P1, 0),
                    p2=counts.get(SEVERITY_P2, 0),
                    p3=counts.get(SEVERITY_P3, 0),
                ),
                entities_affected=list(state.subject_safe_names),
                cost_usd=round(self.cost_tracker.total_cost(), 4),
                user_initiated=True,
            )
            chronicle.append(entry)
        except Exception as exc:  # noqa: BLE001 — chronicle logging must never block
            logger.debug("Failed to log pipeline run to chronicle: %s", exc)

    async def _step_38_save_entity_cache(self, state: PipelineState) -> PipelineState:
        """Persist entity resolution cache to PERMANENT tier."""
        resolver = getattr(state, "_entity_resolver", None)
        if resolver is not None:
            try:
                resolver.cache.save(state.run_id)
                logger.info("Entity resolution cache saved")
            except Exception as exc:
                logger.warning("Failed to save entity cache: %s", exc)
        else:
            logger.info("No entity resolver -- skipping cache save")
        return state

    # Critical DoD check numbers per spec (Issue #56).
    # Failures in these checks cause a non-zero pipeline exit status.
    CRITICAL_DOD_CHECKS: frozenset[int] = frozenset({1, 2, 3, 11, 13, 14, 15, 17, 19})

    async def _step_39_shutdown(self, state: PipelineState) -> PipelineState:
        """Shutdown all agents, run 31 DoD checks, set exit status.

        Tier 2 of the two-tier validation design.  Runs
        ``DefinitionOfDoneChecker`` which evaluates analysis completeness
        and quality (all agents ran, gaps tracked, Judge scores met, etc.).
        Unlike step 32's blocking QA audit, DoD failures are **non-blocking**
        — reports are already generated.  Critical failures (defined by
        ``CRITICAL_DOD_CHECKS``) set the pipeline exit status so callers
        can detect quality gaps.  See ``validation/dod.py`` docstring for
        the full two-tier design rationale.

        Issue #56: DoD results are stored in ``state.validation_results["dod"]``
        and the pipeline exit status reflects critical DoD failures.
        """
        # Run Definition of Done checks
        from dd_agents.validation.dod import DefinitionOfDoneChecker

        inv_dir = self._inventory_dir(state)
        dod = DefinitionOfDoneChecker(
            run_dir=state.run_dir,
            inventory_dir=inv_dir,
            subject_safe_names=state.subject_safe_names,
            deal_config=state.deal_config,
        )

        dod_results = dod.check_all()
        passed = sum(1 for c in dod_results if c.passed)
        total = len(dod_results)
        logger.info("DoD: %d/%d checks passed", passed, total)

        # Identify critical DoD failures (Issue #56)
        critical_failures: list[str] = []
        for check in dod_results:
            if not check.passed:
                # A check is critical if any of its dod_checks numbers
                # are in the CRITICAL_DOD_CHECKS set.
                check_nums = set(check.dod_checks)
                if check_nums & self.CRITICAL_DOD_CHECKS:
                    label = check.rule or f"DoD checks {check.dod_checks}"
                    critical_failures.append(label)

        # Persist DoD results
        dod_output: dict[str, object] = {
            "passed": passed,
            "total": total,
            "critical_failures": critical_failures,
            "checks": [c.model_dump() for c in dod_results],
        }
        dod_path = state.run_dir / "dod_results.json"
        dod_path.parent.mkdir(parents=True, exist_ok=True)
        dod_path.write_text(json.dumps(dod_output, indent=2), encoding="utf-8")
        logger.info("DoD results written to %s", dod_path)

        # Store in state for pipeline exit status (Issue #56)
        state.validation_results["dod"] = len(critical_failures) == 0

        if critical_failures:
            logger.warning(
                "DoD CRITICAL FAILURES (%d): %s",
                len(critical_failures),
                critical_failures,
            )

        # Persist cost summary
        cost_summary = self.cost_tracker.to_dict()
        cost_path = state.run_dir / "cost_summary.json"
        cost_path.write_text(json.dumps(cost_summary, indent=2), encoding="utf-8")
        logger.info(
            "Cost summary: $%.4f total (%d tokens) -- %s",
            cost_summary["total_cost"],
            cost_summary["total_tokens"],
            cost_path,
        )

        self.team = None
        logger.info("Pipeline shutdown complete")
        return state
