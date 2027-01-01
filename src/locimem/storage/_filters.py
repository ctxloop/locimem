# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""ScopeFilter normalization and literal byte-prefix SQL range builders."""

from __future__ import annotations

from dataclasses import dataclass

from locimem.errors import ValidationError
from locimem.models import ScopeFilter


@dataclass(frozen=True, slots=True)
class NormalizedScopeFilter:
    """Deduplicated, minimal, pairwise-disjoint representation of a ScopeFilter."""

    tenant_id: str
    exact_scopes: tuple[str, ...]
    scope_prefixes: tuple[str, ...]

    def matches_scope(self, scope_id: str) -> bool:
        """Return True iff ``scope_id`` matches an exact scope or literal prefix."""
        return scope_id in self.exact_scopes or scope_id.startswith(self.scope_prefixes)

    def scope_arms(self, column: str = "scope_id") -> list[tuple[str, list[str]]]:
        """Return pairwise-disjoint SQL predicates and params for UNION ALL arms.

        Each returned ``(predicate_sql, params)`` matches a disjoint slice of
        ``scope_id`` values and preserves index range scans on
        ``(tenant_id, scope_id)`` under SQLite BINARY collation.
        """
        arms: list[tuple[str, list[str]]] = []
        if self.exact_scopes:
            if len(self.exact_scopes) == 1:
                arms.append((f"{column} = ?", [self.exact_scopes[0]]))
            else:
                placeholders = ", ".join("?" for _ in self.exact_scopes)
                arms.append((f"{column} IN ({placeholders})", list(self.exact_scopes)))
        for prefix in self.scope_prefixes:
            # Valid prefix ends with ':' (0x3A); ';' (0x3B) is the exact BINARY upper bound.
            arms.append((f"({column} >= ? AND {column} < ?)", [prefix, f"{prefix[:-1]};"]))
        return arms

    def combined_predicate(self, column: str = "scope_id") -> tuple[str, list[str]]:
        """Build a single boolean SQL predicate matching this filter (for secondary filters)."""
        parts: list[str] = []
        params: list[str] = []
        for pred, arm_params in self.scope_arms(column):
            parts.append(pred)
            params.extend(arm_params)
        if len(parts) == 1:
            return (parts[0], params)
        return (f"({' OR '.join(parts)})", params)


def normalize_scope_filter(scope_filter: ScopeFilter) -> NormalizedScopeFilter:
    """Validate and normalize a ScopeFilter into pairwise-disjoint arms."""
    if not isinstance(scope_filter, ScopeFilter):
        raise ValidationError(
            f"scope_filter must be a ScopeFilter, got {type(scope_filter).__name__}"
        )

    # In lexicographical order, any subsumed prefix is subsumed by the last kept prefix.
    kept_prefixes: list[str] = []
    for prefix in sorted(set(scope_filter.scope_prefixes)):
        if not kept_prefixes or not prefix.startswith(kept_prefixes[-1]):
            kept_prefixes.append(prefix)
    prefixes = tuple(kept_prefixes)

    kept_exacts = sorted(
        scope for scope in set(scope_filter.exact_scopes) if not scope.startswith(prefixes)
    )

    return NormalizedScopeFilter(
        tenant_id=scope_filter.tenant_id,
        exact_scopes=tuple(kept_exacts),
        scope_prefixes=prefixes,
    )
