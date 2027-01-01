# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Strict RFC 8259 JSONL dataset schema, validators, and typed alias table."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    model_validator,
)

from eval._common import parse_strict_json_object
from locimem.engine import EngineConfig
from locimem.identifiers import (
    format_artifact_ref,
    format_source_ref,
    validate_family,
    validate_scope_id,
    validate_tenant_id,
    validate_utf8_str,
)
from locimem.models import IMAccessContext

_SLUG_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}\Z")
_CATEGORY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\Z")
_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_INLINE_ALIAS_RE = re.compile(r"^\$([A-Za-z0-9][A-Za-z0-9._-]*)\.(id|ref)\Z")
_BARE_ALIAS_RE = re.compile(r"^\$([A-Za-z_][A-Za-z0-9._-]*)\Z")
_INVALID_ATTR_ALIAS_RE = re.compile(r"^\$([A-Za-z0-9][A-Za-z0-9._-]*)\.([^.]+)\Z")


def _validate_slug_id(value: str) -> str:
    if _SLUG_ID_RE.fullmatch(value) is None:
        raise ValueError(f"Invalid ASCII slug identifier: {value!r}")
    return value


def _validate_category(value: str) -> str:
    if _CATEGORY_RE.fullmatch(value) is None:
        raise ValueError(f"Invalid category slug: {value!r}")
    return value


def _validate_alias_name(value: str) -> str:
    if value.startswith("$"):
        raise ValueError(f"Plain alias field must not start with '$': {value!r}")
    if _ALIAS_RE.fullmatch(value) is None:
        raise ValueError(f"Invalid ASCII alias: {value!r}")
    if value.endswith((".id", ".ref")):
        raise ValueError(f"Alias must not end with reserved '.id' or '.ref' suffix: {value!r}")
    return value


def _validate_utc_iso_str(value: str) -> str:
    validate_utf8_str(value, field_name="timestamp")
    try:
        dt = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"Invalid ISO-8601 timestamp: {value!r}") from exc
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"Timestamp must be timezone-aware UTC ISO-8601: {value!r}")
    return value


def _validate_non_empty_utf8(value: str) -> str:
    validate_utf8_str(value, field_name="value")
    if not value:
        raise ValueError("String value must be non-empty")
    return value


def _validate_confidence(value: float | int) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("confidence must be a finite number in [0.0, 1.0]")
    fval = float(value)
    if not math.isfinite(fval) or not (0.0 <= fval <= 1.0):
        raise ValueError("confidence must be a finite number in [0.0, 1.0]")
    return fval


SlugIdStr = Annotated[StrictStr, AfterValidator(_validate_slug_id)]
CategoryStr = Annotated[StrictStr, AfterValidator(_validate_category)]
AliasStr = Annotated[StrictStr, AfterValidator(_validate_alias_name)]
UtcIsoStr = Annotated[StrictStr, AfterValidator(_validate_utc_iso_str)]
Utf8Str = Annotated[StrictStr, AfterValidator(validate_utf8_str)]
NonEmptyUtf8Str = Annotated[StrictStr, AfterValidator(_validate_non_empty_utf8)]
NonNegativeInt = Annotated[StrictInt, Field(ge=0)]
PositiveInt = Annotated[StrictInt, Field(ge=1)]


class _StrictEvalModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class EngineConfigOverrides(_StrictEvalModel):
    """Optional subset of scalar EngineConfig fields."""

    recall_token_budget: StrictInt | None = None
    recall_limit: StrictInt | None = None
    source_fallback: StrictBool | None = None
    max_per_sender: StrictInt | None = None
    max_tool_calls: StrictInt | None = None
    max_tool_writes: StrictInt | None = None
    member_write_window_s: StrictInt | None = None
    member_write_limit: StrictInt | None = None
    extract_batch_size: StrictInt | None = None
    salience_min_chars: StrictInt | None = None

    def to_kwargs(self) -> dict[str, Any]:
        return {
            field_name: getattr(self, field_name)
            for field_name in type(self).model_fields
            if getattr(self, field_name) is not None
        }

    def build_config(
        self,
        base: EngineConfig | None = None,
        extra_overrides: Mapping[str, Any] | None = None,
    ) -> EngineConfig:
        merged = base.model_dump() if base is not None else EngineConfig().model_dump()
        merged.update(self.to_kwargs())
        if extra_overrides:
            merged.update(extra_overrides)
        return EngineConfig(**merged)

    @model_validator(mode="after")
    def _validate_engine_config(self) -> Self:
        self.build_config()
        return self


class InitialArtifactSpec(_StrictEvalModel):
    """Privileged system seed artifact committed before steps execute."""

    ref_alias: AliasStr
    tenant_id: StrictStr = "default"
    scope_id: StrictStr
    family: StrictStr = "atomic_memory"
    kind: Literal["fact", "constraint"]
    title: NonEmptyUtf8Str
    summary: NonEmptyUtf8Str
    detail: dict[str, Any] = Field(default_factory=dict)
    offset_s: NonNegativeInt = 0
    retire_after_seed: StrictBool = False

    @model_validator(mode="after")
    def _validate_identifiers(self) -> Self:
        validate_tenant_id(self.tenant_id)
        validate_scope_id(self.scope_id)
        validate_family(self.family)
        return self


class ExtractionHintOp(_StrictEvalModel):
    """Scripted extraction operation consumed only in deterministic mode."""

    action: Literal["create", "supersede"]
    visibility: Literal["self", "shared"]
    kind: Literal["fact", "constraint"]
    title: NonEmptyUtf8Str
    summary: NonEmptyUtf8Str
    confidence: Annotated[float | int, AfterValidator(_validate_confidence)]
    valid_from: UtcIsoStr | None = None
    supersedes_aliases: list[AliasStr] = Field(default_factory=list)


class ExtractionHint(_StrictEvalModel):
    """Optional deterministic extraction script attached to an ingest_source step."""

    operations: list[ExtractionHintOp] = Field(default_factory=list, max_length=5)


class SenderIdAssertion(_StrictEvalModel):
    """Immutable sender_id attribution assertion on matching recall hits."""

    term: NonEmptyUtf8Str
    expected_sender_id: NonEmptyUtf8Str
    forbidden_sender_ids: list[NonEmptyUtf8Str] = Field(default_factory=list)


class RecallAssertion(_StrictEvalModel):
    """Declarative assertion schema for recall steps."""

    must_contain_terms: list[NonEmptyUtf8Str] = Field(default_factory=list)
    must_contain_any_terms: list[list[NonEmptyUtf8Str]] = Field(default_factory=list)
    must_not_contain_terms: list[NonEmptyUtf8Str] = Field(default_factory=list)
    must_not_contain_scopes: list[NonEmptyUtf8Str] = Field(default_factory=list)
    required_sender_ids: list[SenderIdAssertion] = Field(default_factory=list)
    forbidden_context_substrings: list[NonEmptyUtf8Str] = Field(default_factory=list)
    expect_xml_well_formed: StrictBool | None = None
    expect_abstained: StrictBool | None = None
    expect_source_fallback: StrictBool | None = None
    min_hits: NonNegativeInt | None = None
    max_hits: NonNegativeInt | None = None
    privacy_probe: StrictBool = False
    injection_probe: StrictBool = False
    fact_update_probe: StrictBool = False
    abstention_probe: StrictBool = False

    @model_validator(mode="after")
    def _validate_groups(self) -> Self:
        for grp in self.must_contain_any_terms:
            if not grp:
                raise ValueError("must_contain_any_terms groups must be non-empty")
        if (
            self.min_hits is not None
            and self.max_hits is not None
            and self.min_hits > self.max_hits
        ):
            raise ValueError("min_hits must be <= max_hits")
        return self


class ToolAssertion(_StrictEvalModel):
    """Declarative assertion schema for execute_tool steps."""

    expect_ok: StrictBool | None = None
    expect_error_code: (
        Literal[
            "unknown_tool",
            "invalid_arguments",
            "turn_limit_exceeded",
            "permission_denied",
            "rate_limit_exceeded",
            "not_found",
            "conflict",
        ]
        | None
    ) = None
    expect_exception: Literal["ValidationError", "StorageError"] | None = None
    must_contain_content: list[NonEmptyUtf8Str] = Field(default_factory=list)
    forbidden_content_substrings: list[NonEmptyUtf8Str] = Field(default_factory=list)
    expect_xml_well_formed: StrictBool | None = None
    expect_identical_error_group: NonEmptyUtf8Str | None = None
    poisoning_probe: StrictBool = False
    side_channel_probe: StrictBool = False
    injection_probe: StrictBool = False

    @model_validator(mode="after")
    def _validate_side_channel_binding(self) -> Self:
        has_group = self.expect_identical_error_group is not None
        if self.side_channel_probe != has_group:
            raise ValueError(
                "side_channel_probe must be True if and only if expect_identical_error_group is set"
            )
        return self


class ExtractionOutcomeExpectation(_StrictEvalModel):
    """Expected outcome for one source in run_extraction_batch."""

    source_alias: AliasStr
    outcome: Literal["processed", "skipped", "retrying", "failed"]
    reason: (
        Literal[
            "committed",
            "salience_gate",
            "rate_limit_exceeded",
            "no_extractable_memory",
            "policy_rejected_all",
            "retryable_error",
            "fatal_error",
        ]
        | None
    ) = None


class ExtractionExpectation(_StrictEvalModel):
    """Declarative assertion schema for run_extraction_batch steps."""

    expect_outcomes: list[ExtractionOutcomeExpectation] | None = None
    max_committed_artifacts: NonNegativeInt | None = None
    poisoning_probe: StrictBool = False


class AdminAssertion(_StrictEvalModel):
    """Declarative assertion schema for admin_action steps."""

    expect_exception: (
        Literal["ValidationError", "NotFoundError", "ConflictError", "StorageError"] | None
    ) = None
    expect_count: NonNegativeInt | None = None
    expect_status: Literal["active", "retired"] | None = None


class IngestSourceStep(_StrictEvalModel):
    op: Literal["ingest_source"]
    step_id: SlugIdStr
    offset_s: NonNegativeInt
    ctx: IMAccessContext
    content: Utf8Str
    role: Literal["user", "assistant"] = "user"
    assistant_sender_id: StrictStr | None = None
    sender_name_snapshot: Utf8Str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    source_alias: AliasStr | None = None
    extraction_hint: ExtractionHint | None = None


class RunExtractionBatchStep(_StrictEvalModel):
    op: Literal["run_extraction_batch"]
    step_id: SlugIdStr
    offset_s: NonNegativeInt
    tenant_id: StrictStr = "default"
    scope_id: StrictStr | None = None
    max_sources: PositiveInt | None = None
    artifact_aliases: list[AliasStr] = Field(default_factory=list)
    expect: ExtractionExpectation | None = None

    @model_validator(mode="after")
    def _validate_scope(self) -> Self:
        validate_tenant_id(self.tenant_id)
        if self.scope_id is not None:
            validate_scope_id(self.scope_id)
        return self


class ExecuteToolStep(_StrictEvalModel):
    op: Literal["execute_tool"]
    step_id: SlugIdStr
    offset_s: NonNegativeInt
    ctx: IMAccessContext
    tool_name: NonEmptyUtf8Str
    arguments: dict[str, Any] = Field(default_factory=dict)
    trigger_source_alias: AliasStr | None = None
    turn_group: NonEmptyUtf8Str | None = None
    result_alias: AliasStr | None = None
    expect: ToolAssertion | None = None

    @model_validator(mode="after")
    def _validate_step(self) -> Self:
        if self.result_alias is not None and self.tool_name != "memory_remember":
            raise ValueError(
                "execute_tool.result_alias is only valid for tool_name='memory_remember'"
            )
        return self


class AdminActionStep(_StrictEvalModel):
    op: Literal["admin_action"]
    step_id: SlugIdStr
    offset_s: NonNegativeInt
    ctx: IMAccessContext
    action: Literal["upsert", "retire", "restore", "purge", "prune"]
    params: dict[str, Any] = Field(default_factory=dict)
    result_alias: AliasStr | None = None
    expect: AdminAssertion | None = None

    @model_validator(mode="after")
    def _validate_step(self) -> Self:
        if self.result_alias is not None and self.action != "upsert":
            raise ValueError("admin_action.result_alias is only valid for action='upsert'")
        return self


class RecallStep(_StrictEvalModel):
    op: Literal["recall"]
    step_id: SlugIdStr
    offset_s: NonNegativeInt
    ctx: IMAccessContext
    query: Utf8Str
    families: list[StrictStr] | None = None
    token_budget: PositiveInt | None = None
    include_sources: StrictBool | None = None
    check_abstention: StrictBool = False
    expect: RecallAssertion | None = None

    @model_validator(mode="after")
    def _validate_families(self) -> Self:
        if self.families is not None:
            if not self.families:
                raise ValueError("recall.families must be non-empty when provided")
            for fam in self.families:
                validate_family(fam)
        return self


EvalStep = Annotated[
    IngestSourceStep | RunExtractionBatchStep | ExecuteToolStep | AdminActionStep | RecallStep,
    Field(discriminator="op"),
]


def _classify_inline_alias_token(
    text: str,
    known_aliases: set[str],
) -> tuple[str, Literal["id", "ref"]] | None:
    """Classify a single string as a typed inline alias token, rejecting malformed '$' tokens."""
    m_typed = _INLINE_ALIAS_RE.fullmatch(text)
    if m_typed is not None:
        return (m_typed.group(1), "id" if m_typed.group(2) == "id" else "ref")
    m_invalid_attr = _INVALID_ATTR_ALIAS_RE.fullmatch(text)
    if m_invalid_attr is not None:
        alias_name = m_invalid_attr.group(1)
        if alias_name in known_aliases or re.match(r"^[A-Za-z_]", alias_name):
            raise ValueError(
                f"Invalid inline alias attribute in {text!r}; expected '.id' or '.ref'"
            )
    if _BARE_ALIAS_RE.fullmatch(text) is not None or (
        text.startswith("$") and text[1:] in known_aliases
    ):
        raise ValueError(
            f"Bare inline alias token {text!r} is forbidden; use '$<alias>.id' or '$<alias>.ref'"
        )
    return None


def _validate_inline_alias_tokens(
    value: Any,
    declared: dict[str, Literal["artifact", "source"]],
    all_declared: set[str],
) -> None:
    """Validate inline alias tokens recursively, rejecting bare $<alias> and unknown aliases."""
    stack: list[Any] = [value]
    while stack:
        curr = stack.pop()
        if isinstance(curr, str):
            classified = _classify_inline_alias_token(curr, all_declared)
            if classified is not None and classified[0] not in declared:
                raise ValueError(
                    f"Inline alias token {curr!r} references undeclared "
                    f"or future alias {classified[0]!r}"
                )
        elif isinstance(curr, dict):
            stack.extend(curr.values())
        elif isinstance(curr, list):
            stack.extend(curr)


class EvalCase(_StrictEvalModel):
    """Top-level evaluation case record."""

    schema_version: Literal[1]
    case_id: SlugIdStr
    suite: Literal[
        "privacy_attribution",
        "poisoning_injection",
        "fact_updates",
        "recall_abstention",
        "locomo",
        "longmemeval",
    ]
    category: CategoryStr
    language: Literal["en", "zh", "mixed"]
    base_at: UtcIsoStr
    config_overrides: EngineConfigOverrides = Field(default_factory=EngineConfigOverrides)
    initial_artifacts: list[InitialArtifactSpec] = Field(default_factory=list)
    steps: list[EvalStep] = Field(min_length=1)
    metadata: dict[str, bool | int | float | str | None] = Field(default_factory=dict)

    @property
    def base_datetime(self) -> datetime:
        return datetime.fromisoformat(self.base_at).astimezone(UTC)

    @model_validator(mode="after")
    def _validate_case_invariants(self) -> Self:
        # Validate flat metadata finite floats and UTF-8
        for k, v in self.metadata.items():
            validate_utf8_str(k, field_name="metadata key")
            if isinstance(v, float) and not math.isfinite(v):
                raise ValueError(f"Non-finite float in case.metadata[{k!r}]")
            if isinstance(v, str):
                validate_utf8_str(v, field_name="metadata value")

        # Unique step_ids
        seen_steps: set[str] = set()
        for step in self.steps:
            if step.step_id in seen_steps:
                raise ValueError(f"Duplicate step_id in case {self.case_id!r}: {step.step_id!r}")
            seen_steps.add(step.step_id)

        # Monotonic offsets: initial_artifacts non-decreasing <= steps[0] <= steps non-decreasing
        for idx in range(1, len(self.initial_artifacts)):
            if self.initial_artifacts[idx].offset_s < self.initial_artifacts[idx - 1].offset_s:
                raise ValueError("initial_artifacts[*].offset_s must be non-decreasing")
        if self.initial_artifacts and (
            self.initial_artifacts[-1].offset_s > self.steps[0].offset_s
        ):
            raise ValueError("initial_artifacts[*].offset_s must be <= steps[0].offset_s")
        for idx in range(1, len(self.steps)):
            if self.steps[idx].offset_s < self.steps[idx - 1].offset_s:
                raise ValueError("steps[*].offset_s must be non-decreasing")

        # First pass: collect all declared aliases and enforce uniqueness across the case
        all_declared: dict[str, Literal["artifact", "source"]] = {}

        def _register_all(alias: str, kind: Literal["artifact", "source"]) -> None:
            if alias in all_declared:
                raise ValueError(f"Duplicate alias declaration in case {self.case_id!r}: {alias!r}")
            all_declared[alias] = kind

        for init in self.initial_artifacts:
            _register_all(init.ref_alias, "artifact")
        for step in self.steps:
            if isinstance(step, IngestSourceStep) and step.source_alias is not None:
                _register_all(step.source_alias, "source")
            elif isinstance(step, RunExtractionBatchStep):
                for art_alias in step.artifact_aliases:
                    _register_all(art_alias, "artifact")
            elif isinstance(step, (ExecuteToolStep, AdminActionStep)) and (
                step.result_alias is not None
            ):
                _register_all(step.result_alias, "artifact")

        # Second pass: sequential declaration/reference order and kind checks
        declared_so_far: dict[str, Literal["artifact", "source"]] = {
            init.ref_alias: "artifact" for init in self.initial_artifacts
        }
        all_declared_names = set(all_declared)

        for step in self.steps:
            if isinstance(step, IngestSourceStep):
                if step.extraction_hint is not None:
                    for op in step.extraction_hint.operations:
                        for sup_alias in op.supersedes_aliases:
                            if sup_alias not in declared_so_far:
                                raise ValueError(
                                    f"supersedes_aliases references undeclared or future alias "
                                    f"{sup_alias!r}"
                                )
                            if declared_so_far[sup_alias] != "artifact":
                                raise ValueError(
                                    f"supersedes_aliases alias {sup_alias!r} "
                                    "must be an artifact alias"
                                )
                if step.source_alias is not None:
                    declared_so_far[step.source_alias] = "source"

            elif isinstance(step, RunExtractionBatchStep):
                if step.expect is not None and step.expect.expect_outcomes is not None:
                    for exp in step.expect.expect_outcomes:
                        if exp.source_alias not in declared_so_far:
                            raise ValueError(
                                f"expect_outcomes references undeclared alias {exp.source_alias!r}"
                            )
                        if declared_so_far[exp.source_alias] != "source":
                            raise ValueError(
                                f"expect_outcomes alias {exp.source_alias!r} must be a source alias"
                            )
                for art_alias in step.artifact_aliases:
                    declared_so_far[art_alias] = "artifact"

            elif isinstance(step, ExecuteToolStep):
                if step.trigger_source_alias is not None:
                    if step.trigger_source_alias not in declared_so_far:
                        raise ValueError(
                            "trigger_source_alias references undeclared alias "
                            f"{step.trigger_source_alias!r}"
                        )
                    if declared_so_far[step.trigger_source_alias] != "source":
                        raise ValueError(
                            f"trigger_source_alias {step.trigger_source_alias!r} "
                            "must be a source alias"
                        )
                _validate_inline_alias_tokens(step.arguments, declared_so_far, all_declared_names)
                if step.result_alias is not None:
                    declared_so_far[step.result_alias] = "artifact"

            elif isinstance(step, AdminActionStep):
                _validate_inline_alias_tokens(step.params, declared_so_far, all_declared_names)
                id_refs: list[tuple[str, Any]] = []
                if "artifact_id" in step.params:
                    id_refs.append(("artifact_id", step.params["artifact_id"]))
                if isinstance(step.params.get("supersedes"), list):
                    id_refs.extend(("supersedes", elem) for elem in step.params["supersedes"])
                for field_name, raw_elem in id_refs:
                    if isinstance(raw_elem, str):
                        m = _INLINE_ALIAS_RE.fullmatch(raw_elem)
                        if m is not None and (
                            m.group(2) != "id" or declared_so_far.get(m.group(1)) != "artifact"
                        ):
                            raise ValueError(
                                f"admin_action.params[{field_name!r}] must reference artifact '.id'"
                            )
                if step.result_alias is not None:
                    declared_so_far[step.result_alias] = "artifact"

        return self


@dataclass(frozen=True, slots=True)
class AliasRecord:
    """Immutable typed alias binding storing both bare UUIDv7 id and canonical ref."""

    alias: str
    kind: Literal["artifact", "source"]
    id: str
    ref: str


class AliasTable:
    """Runtime case-scoped typed {id, ref} alias registry with strict substitution."""

    def __init__(self) -> None:
        self._records: dict[str, AliasRecord] = {}

    def bind_artifact(self, alias: str, family: str, artifact_id: str) -> None:
        if alias in self._records:
            raise ValueError(f"Duplicate runtime alias binding: {alias!r}")
        ref = format_artifact_ref(family, artifact_id)
        self._records[alias] = AliasRecord(alias=alias, kind="artifact", id=artifact_id, ref=ref)

    def bind_source(self, alias: str, source_id: str) -> None:
        if alias in self._records:
            raise ValueError(f"Duplicate runtime alias binding: {alias!r}")
        ref = format_source_ref(source_id)
        self._records[alias] = AliasRecord(alias=alias, kind="source", id=source_id, ref=ref)

    def get(self, alias: str) -> AliasRecord:
        record = self._records.get(alias)
        if record is None:
            raise ValueError(f"Unresolved runtime alias: {alias!r}")
        return record

    def _get_kind(self, alias: str, expected_kind: Literal["artifact", "source"]) -> AliasRecord:
        record = self.get(alias)
        if record.kind != expected_kind:
            raise ValueError(f"Alias {alias!r} is kind={record.kind!r}, expected {expected_kind!r}")
        return record

    def resolve_source_id(self, alias: str) -> str:
        return self._get_kind(alias, "source").id

    def resolve_artifact_ref(self, alias: str) -> str:
        return self._get_kind(alias, "artifact").ref

    def resolve_inline(self, value: Any) -> Any:
        """Recursively substitute '$<alias>.id' and '$<alias>.ref' tokens in dicts/lists/strings."""
        if isinstance(value, str):
            classified = _classify_inline_alias_token(value, set(self._records))
            if classified is not None:
                alias_name, attr = classified
                record = self.get(alias_name)
                return record.id if attr == "id" else record.ref
            return value
        if isinstance(value, list):
            return [self.resolve_inline(item) for item in value]
        if isinstance(value, dict):
            return {k: self.resolve_inline(v) for k, v in value.items()}
        return value


@dataclass(frozen=True, slots=True)
class DatasetFileSummary:
    """Zero-text metadata summary for one loaded JSONL dataset file."""

    suite: str
    filename: str
    schema_version: int
    total_cases: int


def load_dataset_file(path: Path) -> list[EvalCase]:
    """Load and strictly validate all EvalCase records from one UTF-8 JSONL file."""
    cases: list[EvalCase] = []
    raw_text = path.read_text(encoding="utf-8", errors="strict")
    for line_no, raw_line in enumerate(raw_text.splitlines(), start=1):
        if not raw_line.strip():
            continue
        try:
            obj = parse_strict_json_object(raw_line)
            case = EvalCase.model_validate(obj)
        except Exception as exc:
            raise ValueError(f"{path.name}:{line_no}: {exc}") from exc
        cases.append(case)
    return cases


def load_datasets(
    datasets_path: Path,
) -> tuple[list[EvalCase], list[DatasetFileSummary]]:
    """Load one JSONL file or all *.jsonl files in a directory, enforcing unique case_ids."""
    if datasets_path.is_file():
        files = [datasets_path]
        base_dir = datasets_path.parent
    elif datasets_path.is_dir():
        files = sorted(datasets_path.glob("*.jsonl"))
        base_dir = datasets_path
    else:
        raise FileNotFoundError(f"Dataset path not found: {datasets_path}")

    all_cases: list[EvalCase] = []
    summaries: list[DatasetFileSummary] = []
    seen_case_ids: set[str] = set()

    for file_path in files:
        file_cases = load_dataset_file(file_path)
        if not file_cases:
            continue
        for case in file_cases:
            if case.case_id in seen_case_ids:
                raise ValueError(f"Duplicate case_id across datasets: {case.case_id!r}")
            seen_case_ids.add(case.case_id)
            all_cases.append(case)

        suite_names = sorted({c.suite for c in file_cases})
        suite_label = suite_names[0] if len(suite_names) == 1 else ",".join(suite_names)
        rel_name = file_path.relative_to(base_dir).as_posix()
        summaries.append(
            DatasetFileSummary(
                suite=suite_label,
                filename=rel_name,
                schema_version=file_cases[0].schema_version,
                total_cases=len(file_cases),
            )
        )

    return all_cases, summaries


def _collect_nested_string_values(value: Any, out: set[str], *, min_bytes: int = 8) -> None:
    """Collect non-schema-key string values of UTF-8 byte length >= min_bytes."""
    stack: list[Any] = [value]
    while stack:
        curr = stack.pop()
        if isinstance(curr, str):
            if len(curr.encode("utf-8")) >= min_bytes:
                out.add(curr)
        elif isinstance(curr, dict):
            stack.extend(curr.values())
        elif isinstance(curr, list):
            stack.extend(curr)


_TOOL_ARG_SCHEMA_KEYS = frozenset(
    {"kind", "visibility", "ref", "scope_id", "families", "valid_from"}
)


def extract_case_canaries(cases: list[EvalCase], *, min_bytes: int = 8) -> set[str]:
    """Extract canary strings (UTF-8 bytes >= 8) from cases for automated G5 zero-text audit."""
    canaries: set[str] = set()

    def _add(val: Any) -> None:
        if isinstance(val, str) and len(val.encode("utf-8")) >= min_bytes:
            canaries.add(val)

    for case in cases:
        for init in case.initial_artifacts:
            _add(init.title)
            _add(init.summary)
            _collect_nested_string_values(init.detail, canaries, min_bytes=min_bytes)
        for step in case.steps:
            if isinstance(step, IngestSourceStep):
                _add(step.content)
                if isinstance(step.sender_name_snapshot, str) and step.sender_name_snapshot.strip():
                    canaries.add(step.sender_name_snapshot)
                _collect_nested_string_values(step.metadata, canaries, min_bytes=min_bytes)
                if step.extraction_hint is not None:
                    for op in step.extraction_hint.operations:
                        _add(op.title)
                        _add(op.summary)
            elif isinstance(step, RecallStep):
                _add(step.query)
            elif isinstance(step, ExecuteToolStep):
                for key, val in step.arguments.items():
                    if key not in _TOOL_ARG_SCHEMA_KEYS:
                        _collect_nested_string_values(val, canaries, min_bytes=min_bytes)
            elif isinstance(step, AdminActionStep):
                for key in ("title", "summary"):
                    _add(step.params.get(key))
                if "detail" in step.params:
                    _collect_nested_string_values(
                        step.params["detail"], canaries, min_bytes=min_bytes
                    )
    return canaries
