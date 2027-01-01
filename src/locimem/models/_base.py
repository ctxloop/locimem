# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Shared domain enums, strict field aliases, base model, and validation helpers."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from itertools import pairwise
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Literal, Protocol, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    Strict,
    StrictBytes,
    StrictFloat,
    StrictInt,
    StrictStr,
)
from pydantic import ValidationError as PydanticValidationError

from locimem.errors import ValidationError
from locimem.identifiers import (
    parse_ref,
    validate_embedding_fingerprint,
    validate_embedding_vector,
    validate_family,
    validate_scope_id,
    validate_sender_id,
    validate_strict_json_object,
    validate_summary,
    validate_tenant_id,
    validate_title,
    validate_trimmed_str,
    validate_utc_datetime,
    validate_utf8_str,
    validate_uuidv7,
)

_TRUST_TIER_RANK: dict[str, int] = {
    "untrusted": 0,
    "member": 1,
    "scope_admin": 2,
    "system": 3,
}


class TrustTier(StrEnum):
    """Ordered authority tier: untrusted < member < scope_admin < system."""

    untrusted = "untrusted"
    member = "member"
    scope_admin = "scope_admin"
    system = "system"

    def _order_pair(self, other: object) -> tuple[int, int]:
        if isinstance(other, TrustTier):
            return _TRUST_TIER_RANK[self.value], _TRUST_TIER_RANK[other.value]
        raise TypeError(f"Cannot order TrustTier with {type(other).__name__}")

    def __lt__(self, other: object) -> bool:
        left, right = self._order_pair(other)
        return left < right

    def __le__(self, other: object) -> bool:
        left, right = self._order_pair(other)
        return left <= right

    def __gt__(self, other: object) -> bool:
        left, right = self._order_pair(other)
        return left > right

    def __ge__(self, other: object) -> bool:
        left, right = self._order_pair(other)
        return left >= right


class DecayPolicy(StrEnum):
    """Deterministic time-decay policy for artifacts."""

    none = "none"
    episodic = "episodic"


class ArtifactKind(StrEnum):
    """Closed global governance kind shared across all artifact families."""

    fact = "fact"
    constraint = "constraint"


class ArtifactStatus(StrEnum):
    """Lifecycle status of an Artifact."""

    active = "active"
    retired = "retired"


class ProcessedState(StrEnum):
    """Background extraction state of a SourceEvent."""

    pending = "pending"
    processed = "processed"
    skipped = "skipped"
    failed = "failed"


class MutationAction(StrEnum):
    """Authorized mutation action on an existing artifact."""

    supersede = "supersede"
    retire = "retire"


def _validate_origin_sender_ids(values: tuple[str, ...]) -> tuple[str, ...]:
    if not values:
        raise ValidationError("origin_sender_ids must be non-empty")
    # Python str codepoint order matches UTF-8 byte order (SQLite COLLATE BINARY)
    for prev, curr in pairwise(values):
        if curr == prev:
            raise ValidationError(f"origin_sender_ids contains duplicate entry: {curr!r}")
        if curr < prev:
            raise ValidationError("origin_sender_ids must be sorted in ascending UTF-8 byte order")
    return values


class _RecordIdentityItem(Protocol):
    @property
    def record_type(self) -> Literal["artifact", "source"]: ...
    @property
    def ref(self) -> str: ...
    @property
    def family(self) -> str | None: ...
    @property
    def artifact_kind(self) -> ArtifactKind | None: ...
    @property
    def valid_from(self) -> datetime | None: ...
    @property
    def origin_sender_ids(self) -> tuple[str, ...]: ...
    @property
    def trust_tier(self) -> TrustTier: ...


def _validate_record_identity(item: _RecordIdentityItem) -> str:
    """Validate record_type/ref/field alignment and return the parsed UUIDv7 ID."""
    parsed_kind, parsed_family, parsed_id = parse_ref(item.ref)
    if item.record_type == "artifact":
        if item.family is None or item.artifact_kind is None or item.valid_from is None:
            raise ValidationError(
                "Artifact record requires non-null family, artifact_kind, and valid_from"
            )
        if parsed_kind != "artifact" or parsed_family != item.family:
            raise ValidationError(
                f"Artifact record ref {item.ref!r} does not match family {item.family!r}"
            )
    else:
        if item.family is not None or item.artifact_kind is not None or item.valid_from is not None:
            raise ValidationError(
                "Source record requires family, artifact_kind, and valid_from to be None"
            )
        if parsed_kind != "source":
            raise ValidationError(f"Source record ref {item.ref!r} must use 'source/' prefix")
        if len(item.origin_sender_ids) != 1:
            raise ValidationError("Source record must have exactly one origin_sender_id")
        if item.trust_tier == TrustTier.system:
            raise ValidationError("Source record forbids trust_tier==system")
    return parsed_id


NonNegativeInt = Annotated[StrictInt, Field(ge=0)]
PositiveInt = Annotated[StrictInt, Field(ge=1)]
FiniteFloat = Annotated[StrictFloat, Field(allow_inf_nan=False)]
NonNegativeFloat = Annotated[FiniteFloat, Field(ge=0.0)]
PositiveFloat = Annotated[FiniteFloat, Field(gt=0.0)]
UtcDateTime = Annotated[datetime, Strict(), AfterValidator(validate_utc_datetime)]
UuidV7Str = Annotated[StrictStr, AfterValidator(validate_uuidv7)]
ScopeIdStr = Annotated[StrictStr, AfterValidator(validate_scope_id)]
TenantIdStr = Annotated[StrictStr, AfterValidator(validate_tenant_id)]
SenderIdStr = Annotated[StrictStr, AfterValidator(validate_sender_id)]
FamilyStr = Annotated[StrictStr, AfterValidator(validate_family)]
TitleStr = Annotated[StrictStr, AfterValidator(validate_title)]
SummaryStr = Annotated[StrictStr, AfterValidator(validate_summary)]
Utf8Str = Annotated[StrictStr, AfterValidator(validate_utf8_str)]
TrimmedStr = Annotated[StrictStr, AfterValidator(validate_trimmed_str)]
StrictJsonObject = Annotated[
    dict[str, JsonValue], Strict(), AfterValidator(validate_strict_json_object)
]
EmbeddingVectorBytes = Annotated[StrictBytes, AfterValidator(validate_embedding_vector)]
EmbeddingFingerprintStr = Annotated[StrictStr, AfterValidator(validate_embedding_fingerprint)]
_TrustedTier = Literal[TrustTier.member, TrustTier.scope_admin, TrustTier.system]
OriginSenderIds = Annotated[tuple[SenderIdStr, ...], AfterValidator(_validate_origin_sender_ids)]


if TYPE_CHECKING:

    class _LociMemModel(BaseModel):
        model_config: ClassVar[ConfigDict] = ConfigDict(
            frozen=True,
            extra="forbid",
            ser_json_bytes="base64",
            val_json_bytes="base64",
        )
else:

    class _LociMemModelMeta(type(BaseModel)):
        def __call__(cls, *args: Any, **kwargs: Any) -> Any:
            try:
                return super().__call__(*args, **kwargs)
            except PydanticValidationError as exc:
                raise ValidationError(str(exc)) from exc

    class _LociMemModel(BaseModel, metaclass=_LociMemModelMeta):
        """Base frozen boundary model normalizing Pydantic errors to domain ValidationError."""

        model_config = ConfigDict(
            frozen=True,
            extra="forbid",
            ser_json_bytes="base64",
            val_json_bytes="base64",
        )

        @classmethod
        def model_validate(cls, obj: Any, *args: Any, **kwargs: Any) -> Self:
            try:
                return super().model_validate(obj, *args, **kwargs)
            except PydanticValidationError as exc:
                raise ValidationError(str(exc)) from exc

        @classmethod
        def model_validate_json(
            cls,
            json_data: str | bytes | bytearray,
            *args: Any,
            **kwargs: Any,
        ) -> Self:
            try:
                return super().model_validate_json(json_data, *args, **kwargs)
            except PydanticValidationError as exc:
                raise ValidationError(str(exc)) from exc
