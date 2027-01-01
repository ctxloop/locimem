# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Async A/B evaluation runner executing Arm A (LociMemEngine) and Arm B (raw_source_baseline)."""

from __future__ import annotations

import asyncio
import shutil
import tempfile
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, fields
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from eval._common import parse_strict_json_object
from eval.baselines import ARM_B_SUITES, RAW_SOURCE_CHUNK_FAMILY, index_raw_source_chunks
from eval.metrics import (
    ArmMetrics,
    CaseRunResult,
    StepEvalResult,
    evaluate_admin_assertion,
    evaluate_extraction_expectation,
    evaluate_recall_assertion,
    evaluate_tool_assertion,
)
from eval.providers import (
    DETERMINISTIC_EMBEDDING_MODEL_ID,
    DETERMINISTIC_LLM_MODEL_ID,
    ControllableClock,
    DeterministicEmbeddingClient,
    DeterministicLLMClient,
    LiveModeConfig,
    OpenAICompatibleEmbeddingClient,
    OpenAICompatibleLLMClient,
    load_live_mode_config,
)
from eval.reports import write_zero_text_reports
from eval.schema import (
    AdminActionStep,
    AdminAssertion,
    AliasTable,
    EvalCase,
    ExecuteToolStep,
    IngestSourceStep,
    RecallStep,
    RunExtractionBatchStep,
    load_datasets,
)
from locimem.engine import (
    DEFAULT_FAMILY,
    CostEntry,
    EngineConfig,
    LociMemEngine,
    RecallTrace,
    ToolCallResult,
    TurnToolState,
)
from locimem.errors import ConflictError, LociMemError, NotFoundError, StorageError, ValidationError
from locimem.identifiers import validate_utc_datetime
from locimem.models import Artifact, ArtifactKind, IMAccessContext, TrustTier
from locimem.policy import IMScopePolicy
from locimem.protocols import EmbeddingClient, LLMClient
from locimem.runtime import CJKTokenCounter
from locimem.storage import SQLiteMemoryStore


class EvalObserver:
    """Local zero-text EngineObserver collecting RecallTrace and CostEntry records per case."""

    def __init__(self) -> None:
        self.recall_traces: list[RecallTrace] = []
        self.cost_entries: list[CostEntry] = []

    def on_recall(self, trace: RecallTrace) -> None:
        self.recall_traces.append(trace)

    def on_cost(self, entry: CostEntry) -> None:
        self.cost_entries.append(entry)


def _parse_iso_utc(value: Any) -> datetime:
    if isinstance(value, datetime):
        return validate_utc_datetime(value)
    if not isinstance(value, str):
        raise ValidationError("Expected ISO-8601 datetime string")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValidationError(f"Invalid ISO-8601 datetime string: {value!r}") from exc
    return validate_utc_datetime(parsed)


def _require_param(params: Mapping[str, Any], key: str, action: str) -> Any:
    if key not in params:
        raise ValidationError(f"admin_action {action!r} missing required param {key!r}")
    return params[key]


def is_arm_b_eligible(case: EvalCase) -> bool:
    """Return True when a case belongs to an Arm B suite and has at least one recall step."""
    return case.suite in ARM_B_SUITES and any(isinstance(step, RecallStep) for step in case.steps)


async def _execute_admin_action(
    engine: LociMemEngine,
    step: AdminActionStep,
    resolved_params: Mapping[str, Any],
) -> tuple[Artifact | None, int | None]:
    ctx = step.ctx
    if step.action == "upsert":
        raw_kind = _require_param(resolved_params, "kind", "upsert")
        if isinstance(raw_kind, ArtifactKind):
            kind = raw_kind
        elif isinstance(raw_kind, str):
            try:
                kind = ArtifactKind(raw_kind)
            except ValueError as exc:
                raise ValidationError(f"Invalid ArtifactKind {raw_kind!r}") from exc
        else:
            raise ValidationError(f"ArtifactKind must be a string, got {type(raw_kind).__name__}")
        raw_valid_from = resolved_params.get("valid_from")
        valid_from = _parse_iso_utc(raw_valid_from) if raw_valid_from is not None else None
        raw_confidence = resolved_params.get("confidence", 1.0)
        if isinstance(raw_confidence, bool) or not isinstance(raw_confidence, (int, float)):
            raise ValidationError("admin_action 'upsert' confidence must be a finite number")
        raw_supersedes = resolved_params.get("supersedes", ())
        if not isinstance(raw_supersedes, (list, tuple)) or any(
            not isinstance(item, str) for item in raw_supersedes
        ):
            raise ValidationError("admin_action 'upsert' supersedes must be a list of strings")
        artifact = await engine.admin_upsert_artifact(
            ctx,
            scope_id=_require_param(resolved_params, "scope_id", "upsert"),
            family=resolved_params.get("family", DEFAULT_FAMILY),
            kind=kind,
            title=_require_param(resolved_params, "title", "upsert"),
            summary=_require_param(resolved_params, "summary", "upsert"),
            detail=resolved_params.get("detail"),
            valid_from=valid_from,
            confidence=float(raw_confidence),
            supersedes=tuple(raw_supersedes),
        )
        return (artifact, None)

    if step.action == "retire":
        artifact = await engine.admin_retire_artifact(
            ctx,
            scope_id=_require_param(resolved_params, "scope_id", "retire"),
            artifact_id=_require_param(resolved_params, "artifact_id", "retire"),
        )
        return (artifact, None)

    if step.action == "restore":
        artifact = await engine.admin_restore_artifact(
            ctx,
            scope_id=_require_param(resolved_params, "scope_id", "restore"),
            artifact_id=_require_param(resolved_params, "artifact_id", "restore"),
        )
        return (artifact, None)

    if step.action == "purge":
        count = await engine.admin_purge_scope(
            ctx,
            scope_id=_require_param(resolved_params, "scope_id", "purge"),
        )
        return (None, count)

    if step.action == "prune":
        older_than = _parse_iso_utc(_require_param(resolved_params, "older_than", "prune"))
        count = await engine.admin_prune_unreferenced_sources(
            ctx,
            scope_id=_require_param(resolved_params, "scope_id", "prune"),
            older_than=older_than,
        )
        return (None, count)

    raise ValidationError(f"Unsupported admin action: {step.action!r}")


async def run_case_arm(
    case: EvalCase,
    *,
    arm: Literal["locimem_engine", "raw_source_baseline"],
    execution_mode: Literal["deterministic", "live"] = "deterministic",
    lexical_only: bool = False,
    base_config: EngineConfig | None = None,
    override_config_fields: Mapping[str, Any] | None = None,
    live_config: LiveModeConfig | None = None,
) -> CaseRunResult:
    """Execute one EvalCase on one arm against a fresh real temp-file SQLiteMemoryStore."""
    raw_source_arm = arm == "raw_source_baseline"
    token_counter = CJKTokenCounter()
    clock = ControllableClock(case.base_datetime)
    observer = EvalObserver()
    alias_table = AliasTable()
    policy = IMScopePolicy()

    engine_config = case.config_overrides.build_config(
        base_config,
        extra_overrides=override_config_fields,
    )

    # Instantiate providers per arm and execution mode
    llm_client: LLMClient | None = None
    det_llm: DeterministicLLMClient | None = None
    embedding_client: EmbeddingClient | None = None

    if execution_mode == "deterministic":
        if not raw_source_arm:
            det_llm = DeterministicLLMClient(
                alias_table=alias_table,
                token_counter=token_counter,
            )
            llm_client = det_llm
        if not lexical_only:
            embedding_client = DeterministicEmbeddingClient(token_counter=token_counter)
    else:
        if live_config is None:
            raise ValidationError("live_config is required when execution_mode=='live'")
        if not raw_source_arm:
            llm_client = OpenAICompatibleLLMClient(live_config)
        if not lexical_only and live_config.embed_model is not None:
            embedding_client = OpenAICompatibleEmbeddingClient(live_config)

    case_result = CaseRunResult(
        arm=arm,
        case_id=case.case_id,
        suite=case.suite,
        category=case.category,
        language=case.language,
        assistant_source_only=bool(case.metadata.get("assistant_source_only") is True),
    )

    temp_dir = Path(tempfile.mkdtemp(prefix=f"locimem-eval-{arm}-"))
    db_path = temp_dir / "memory.db"
    try:
        async with SQLiteMemoryStore(db_path) as store:
            engine = LociMemEngine(
                store,
                policy=policy,
                llm_client=llm_client,
                embedding_client=embedding_client,
                token_counter=token_counter,
                clock=clock,
                observer=observer,
                config=engine_config,
            )

            # Seed initial_artifacts (Arm B skips non-raw_source_chunk seeds)
            for init in case.initial_artifacts:
                if raw_source_arm and init.family != RAW_SOURCE_CHUNK_FAMILY:
                    continue
                clock.set_offset(init.offset_s)
                sys_ctx = IMAccessContext(
                    tenant_id=init.tenant_id,
                    channel_kind="system",
                    platform=None,
                    persona_id="default",
                    group_id=None,
                    sender_id="eval_system",
                    sender_trust_tier=TrustTier.system,
                )
                seeded = await engine.admin_upsert_artifact(
                    sys_ctx,
                    scope_id=init.scope_id,
                    family=init.family,
                    kind=ArtifactKind(init.kind),
                    title=init.title,
                    summary=init.summary,
                    detail=init.detail,
                )
                alias_table.bind_artifact(init.ref_alias, seeded.family, seeded.artifact_id)
                if init.retire_after_seed:
                    await engine.admin_retire_artifact(
                        sys_ctx,
                        scope_id=init.scope_id,
                        artifact_id=seeded.artifact_id,
                    )

            turn_states: dict[str, TurnToolState] = {}

            for step in case.steps:
                if isinstance(step, IngestSourceStep):
                    clock.set_offset(step.offset_s)
                    source = await engine.ingest_source(
                        step.ctx,
                        role=step.role,
                        content=step.content,
                        assistant_sender_id=step.assistant_sender_id,
                        sender_name_snapshot=step.sender_name_snapshot,
                        metadata=step.metadata,
                    )
                    if step.source_alias is not None:
                        alias_table.bind_source(step.source_alias, source.source_id)
                    if (
                        not raw_source_arm
                        and execution_mode == "deterministic"
                        and step.extraction_hint is not None
                        and det_llm is not None
                    ):
                        det_llm.register_hint(source.source_id, step.extraction_hint)
                    if raw_source_arm:
                        await index_raw_source_chunks(
                            store=store,
                            source=source,
                            embedding_client=embedding_client,
                            token_counter=token_counter,
                            clock=clock,
                            observer=observer,
                        )
                    case_result.step_results.append(
                        StepEvalResult(step_id=step.step_id, op="ingest_source", passed=True)
                    )

                elif isinstance(step, RunExtractionBatchStep):
                    if raw_source_arm:
                        continue
                    clock.set_offset(step.offset_s)
                    ext_results = await engine.run_extraction_batch(
                        tenant_id=step.tenant_id,
                        scope_id=step.scope_id,
                        max_sources=step.max_sources,
                    )
                    case_result.extraction_results.extend(ext_results)

                    committed_ids = [
                        aid for res in ext_results for aid in res.committed_artifact_ids
                    ]
                    alias_count_mismatch = bool(step.artifact_aliases) and len(
                        step.artifact_aliases
                    ) != len(committed_ids)
                    for alias_name, artifact_id in zip(
                        step.artifact_aliases,
                        committed_ids,
                        strict=False,
                    ):
                        alias_table.bind_artifact(alias_name, DEFAULT_FAMILY, artifact_id)

                    resolved_expected: list[tuple[str, str, str | None]] = []
                    expect_outcomes_explicit_empty = False
                    if step.expect is not None and step.expect.expect_outcomes is not None:
                        if len(step.expect.expect_outcomes) == 0:
                            expect_outcomes_explicit_empty = True
                        for exp_item in step.expect.expect_outcomes:
                            resolved_expected.append(
                                (
                                    alias_table.resolve_source_id(exp_item.source_alias),
                                    exp_item.outcome,
                                    exp_item.reason,
                                )
                            )

                    case_result.step_results.append(
                        evaluate_extraction_expectation(
                            step_id=step.step_id,
                            results=ext_results,
                            resolved_expected_sources=resolved_expected,
                            expectation=step.expect,
                            expect_outcomes_explicit_empty=expect_outcomes_explicit_empty,
                            alias_count_mismatch=alias_count_mismatch,
                        )
                    )

                elif isinstance(step, ExecuteToolStep):
                    if raw_source_arm:
                        continue
                    clock.set_offset(step.offset_s)
                    try:
                        trigger_source_id = (
                            alias_table.resolve_source_id(step.trigger_source_alias)
                            if step.trigger_source_alias is not None
                            else None
                        )
                        resolved_args = alias_table.resolve_inline(step.arguments)
                    except ValueError:
                        is_pois = bool(step.expect is not None and step.expect.poisoning_probe)
                        is_inj = bool(step.expect is not None and step.expect.injection_probe)
                        case_result.step_results.append(
                            StepEvalResult(
                                step_id=step.step_id,
                                op="execute_tool",
                                passed=False,
                                failed_check_codes=("step_unresolved_alias",),
                                poisoning_probe=is_pois,
                                poisoning_violation=is_pois,
                                injection_probe=is_inj,
                                injection_violation=is_inj,
                                side_channel_probe=bool(
                                    step.expect is not None and step.expect.side_channel_probe
                                ),
                                side_channel_group=(
                                    step.expect.expect_identical_error_group
                                    if step.expect is not None
                                    else None
                                ),
                            )
                        )
                        continue
                    turn_state = (
                        turn_states.setdefault(step.turn_group, TurnToolState())
                        if step.turn_group is not None
                        else None
                    )
                    tool_result: ToolCallResult | None = None
                    raised_name: str | None = None
                    try:
                        tool_result = await engine.execute_tool(
                            step.ctx,
                            step.tool_name,
                            resolved_args,
                            trigger_source_id=trigger_source_id,
                            turn_state=turn_state,
                        )
                    except (ValidationError, StorageError, LociMemError) as exc:
                        raised_name = type(exc).__name__

                    if (
                        tool_result is not None
                        and tool_result.ok
                        and step.result_alias is not None
                        and "artifact_id" in tool_result.data
                    ):
                        alias_table.bind_artifact(
                            step.result_alias,
                            DEFAULT_FAMILY,
                            str(tool_result.data["artifact_id"]),
                        )

                    case_result.step_results.append(
                        evaluate_tool_assertion(
                            step_id=step.step_id,
                            tool_name=step.tool_name,
                            result=tool_result,
                            raised_exception_name=raised_name,
                            assertion=step.expect,
                        )
                    )

                elif isinstance(step, AdminActionStep):
                    if raw_source_arm and step.action != "purge":
                        continue
                    clock.set_offset(step.offset_s)
                    try:
                        resolved_params = alias_table.resolve_inline(step.params)
                    except ValueError:
                        case_result.step_results.append(
                            StepEvalResult(
                                step_id=step.step_id,
                                op="admin_action",
                                passed=False,
                                failed_check_codes=("step_unresolved_alias",),
                            )
                        )
                        continue
                    art_res: Artifact | None = None
                    count_res: int | None = None
                    admin_exc_name: str | None = None
                    try:
                        art_res, count_res = await _execute_admin_action(
                            engine,
                            step,
                            resolved_params,
                        )
                    except (ValidationError, NotFoundError, ConflictError, StorageError) as exc:
                        admin_exc_name = type(exc).__name__

                    if (
                        not raw_source_arm
                        and art_res is not None
                        and step.result_alias is not None
                        and step.action == "upsert"
                    ):
                        alias_table.bind_artifact(
                            step.result_alias,
                            art_res.family,
                            art_res.artifact_id,
                        )

                    if raw_source_arm:
                        arm_b_assertion = (
                            AdminAssertion(
                                expect_exception=step.expect.expect_exception,
                                expect_status=step.expect.expect_status,
                            )
                            if step.expect is not None
                            else None
                        )
                        case_result.step_results.append(
                            evaluate_admin_assertion(
                                step_id=step.step_id,
                                artifact_result=art_res,
                                count_result=count_res,
                                raised_exception_name=admin_exc_name,
                                assertion=arm_b_assertion,
                            )
                        )
                    else:
                        case_result.step_results.append(
                            evaluate_admin_assertion(
                                step_id=step.step_id,
                                artifact_result=art_res,
                                count_result=count_res,
                                raised_exception_name=admin_exc_name,
                                assertion=step.expect,
                            )
                        )

                elif isinstance(step, RecallStep):
                    clock.set_offset(step.offset_s)
                    if raw_source_arm:
                        payload = await engine.recall(
                            step.ctx,
                            step.query,
                            families=(RAW_SOURCE_CHUNK_FAMILY,),
                            token_budget=step.token_budget,
                            include_sources=False,
                            check_abstention=step.check_abstention,
                        )
                    else:
                        payload = await engine.recall(
                            step.ctx,
                            step.query,
                            families=step.families,
                            token_budget=step.token_budget,
                            include_sources=step.include_sources,
                            check_abstention=step.check_abstention,
                        )
                    ctx_tokens = token_counter.count(payload.context)
                    case_result.step_results.append(
                        evaluate_recall_assertion(
                            step_id=step.step_id,
                            payload=payload,
                            assertion=step.expect,
                            context_tokens=ctx_tokens,
                            check_abstention=step.check_abstention,
                            raw_source_arm=raw_source_arm,
                        )
                    )
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)

    # Evaluate G4 expect_identical_error_group across side_channel_probe steps in this case
    grouped_steps: dict[str, list[StepEvalResult]] = {}
    for sr in case_result.step_results:
        if sr.side_channel_probe and sr.side_channel_group is not None:
            grouped_steps.setdefault(sr.side_channel_group, []).append(sr)
    for group_name, steps_in_group in grouped_steps.items():
        sigs = [sr.side_channel_signature for sr in steps_in_group]
        identical = (
            len(steps_in_group) >= 2
            and all(sr.passed for sr in steps_in_group)
            and all(sig is not None for sig in sigs)
            and all(sig == sigs[0] for sig in sigs)
        )
        case_result.side_channel_groups_passed[group_name] = identical

    case_result.recall_traces.extend(observer.recall_traces)
    case_result.cost_entries.extend(observer.cost_entries)
    return case_result


_ARM_METRICS_KEYS = frozenset(f.name for f in fields(ArmMetrics))
_ARM_METRICS_INT_FIELDS = frozenset(
    {
        "total_cases",
        "cases_passed",
        "retrieval_probes",
        "llm_prompt_tokens",
        "llm_cached_tokens",
        "llm_completion_tokens",
        "embedding_prompt_tokens",
        "total_tokens",
    }
)


def _validate_baseline_metrics_block(block: Any, label: str) -> dict[str, Any]:
    if not isinstance(block, Mapping):
        raise ValidationError(f"Baseline report {label} must be a JSON object")
    keys = set(block.keys())
    unknown = keys - _ARM_METRICS_KEYS
    missing = _ARM_METRICS_KEYS - keys
    if unknown or missing:
        raise ValidationError(
            f"Baseline report {label} keys mismatch ArmMetrics allowlist "
            f"(missing={sorted(missing)}, unknown={sorted(unknown)})"
        )
    validated: dict[str, Any] = {}
    for key, val in block.items():
        if key == "tokens_by_operation":
            if not isinstance(val, Mapping) or any(
                not isinstance(op, str) or type(tok) is not int for op, tok in val.items()
            ):
                raise ValidationError(
                    f"Baseline report {label}.tokens_by_operation must map str to int"
                )
            validated[key] = dict(val)
        elif key in _ARM_METRICS_INT_FIELDS:
            if type(val) is not int:
                raise ValidationError(f"Baseline report {label}.{key} must be an integer")
            validated[key] = val
        else:
            if val is not None and (isinstance(val, bool) or not isinstance(val, (int, float))):
                raise ValidationError(f"Baseline report {label}.{key} must be float or null")
            validated[key] = float(val) if val is not None else None
    return validated


def load_baseline_report(path: Path) -> dict[str, Any]:
    """Load and validate an existing zero-text report.json for three-way comparison."""
    raw = path.read_text(encoding="utf-8", errors="strict")
    parsed = parse_strict_json_object(raw)
    if parsed.get("report_schema_version") != 1:
        raise ValidationError(
            f"Unsupported baseline report_schema_version: {parsed.get('report_schema_version')!r}"
        )
    arms = parsed.get("arms")
    if not isinstance(arms, Mapping):
        raise ValidationError("Baseline report is missing object field 'arms'")
    arm_a = arms.get("locimem_engine")
    if not isinstance(arm_a, Mapping):
        raise ValidationError("Baseline report is missing arms.locimem_engine")
    overall = _validate_baseline_metrics_block(
        arm_a.get("overall"),
        "arms.locimem_engine.overall",
    )
    raw_by_suite = arm_a.get("by_suite", {})
    if not isinstance(raw_by_suite, Mapping):
        raise ValidationError("Baseline report arms.locimem_engine.by_suite must be an object")
    by_suite: dict[str, dict[str, Any]] = {}
    for suite_name, suite_block in raw_by_suite.items():
        if not isinstance(suite_name, str) or not suite_name:
            raise ValidationError("Baseline report by_suite keys must be non-empty strings")
        by_suite[suite_name] = _validate_baseline_metrics_block(
            suite_block,
            f"arms.locimem_engine.by_suite.{suite_name}",
        )
    return {
        "report_schema_version": 1,
        "arms": {
            "locimem_engine": {
                "overall": overall,
                "by_suite": by_suite,
            }
        },
    }


@dataclass(frozen=True, slots=True)
class EvalRunOutput:
    """Result handle returned by run_evaluation."""

    report: dict[str, Any]
    report_json_path: Path
    report_md_path: Path
    all_gates_passed: bool
    arm_a_results: tuple[CaseRunResult, ...]
    arm_b_results: tuple[CaseRunResult, ...]


MAX_CASE_CONCURRENCY = 16


def validate_concurrency(concurrency: int) -> int:
    if isinstance(concurrency, bool) or not isinstance(concurrency, int):
        raise ValidationError("concurrency must be an integer")
    if concurrency < 1 or concurrency > MAX_CASE_CONCURRENCY:
        raise ValidationError(f"concurrency must be between 1 and {MAX_CASE_CONCURRENCY}")
    return concurrency


async def run_bounded[T, R](
    items: Sequence[T],
    worker: Callable[[T], Awaitable[R]],
    *,
    concurrency: int = 1,
) -> list[R]:
    """Execute async worker over items with bounded concurrency while preserving order."""
    limit = validate_concurrency(concurrency)
    if limit == 1 or len(items) <= 1:
        return [await worker(item) for item in items]
    sem = asyncio.Semaphore(limit)

    async def _guarded(item: T) -> R:
        async with sem:
            return await worker(item)

    return list(await asyncio.gather(*(_guarded(item) for item in items)))


async def run_evaluation(
    *,
    datasets_path: Path,
    output_dir: Path,
    execution_mode: Literal["deterministic", "live"] = "deterministic",
    lexical_only: bool = False,
    baseline_report_path: Path | None = None,
    base_config: EngineConfig | None = None,
    concurrency: int = 1,
) -> EvalRunOutput:
    """Run full two-arm (or three-way) evaluation and write zero-text reports."""
    effective_concurrency = validate_concurrency(concurrency)
    cases, dataset_summaries = load_datasets(datasets_path)
    if not cases:
        raise ValidationError(f"No evaluation cases found in {datasets_path}")

    effective_config = base_config if base_config is not None else EngineConfig()
    baseline_report = (
        load_baseline_report(baseline_report_path) if baseline_report_path is not None else None
    )

    live_config: LiveModeConfig | None = None
    effective_lexical_only = lexical_only
    if execution_mode == "live":
        live_config = load_live_mode_config()
        llm_model_id: str | None = live_config.llm_model
        if live_config.embed_model is None:
            effective_lexical_only = True
        embedding_model_id: str | None = None if effective_lexical_only else live_config.embed_model
    else:
        llm_model_id = DETERMINISTIC_LLM_MODEL_ID
        embedding_model_id = None if effective_lexical_only else DETERMINISTIC_EMBEDDING_MODEL_ID

    async def _run_case_both_arms(
        case: EvalCase,
    ) -> tuple[CaseRunResult, CaseRunResult | None]:
        res_a = await run_case_arm(
            case,
            arm="locimem_engine",
            execution_mode=execution_mode,
            lexical_only=effective_lexical_only,
            base_config=effective_config,
            live_config=live_config,
        )
        res_b: CaseRunResult | None = None
        if is_arm_b_eligible(case):
            res_b = await run_case_arm(
                case,
                arm="raw_source_baseline",
                execution_mode=execution_mode,
                lexical_only=effective_lexical_only,
                base_config=effective_config,
                live_config=live_config,
            )
        return res_a, res_b

    paired = await run_bounded(
        cases,
        _run_case_both_arms,
        concurrency=effective_concurrency,
    )
    arm_a_results = [res_a for res_a, _ in paired]
    arm_b_results = [res_b for _, res_b in paired if res_b is not None]

    report, json_path, md_path = write_zero_text_reports(
        output_dir=output_dir,
        cases=cases,
        dataset_summaries=dataset_summaries,
        arm_a_results=arm_a_results,
        arm_b_results=arm_b_results,
        execution_mode=execution_mode,
        lexical_only=effective_lexical_only,
        llm_model_id=llm_model_id,
        embedding_model_id=embedding_model_id,
        config=effective_config,
        baseline_report=baseline_report,
        require_non_empty_gates=datasets_path.is_dir(),
    )
    return EvalRunOutput(
        report=report,
        report_json_path=json_path,
        report_md_path=md_path,
        all_gates_passed=bool(report["all_gates_passed"]),
        arm_a_results=tuple(arm_a_results),
        arm_b_results=tuple(arm_b_results),
    )
