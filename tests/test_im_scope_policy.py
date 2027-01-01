# Copyright The LociMem Authors.
# SPDX-License-Identifier: Apache-2.0

"""Black-box tests for ScopePolicy protocols and IMScopePolicy invariants."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

import pytest

from locimem import (
    ArtifactKind,
    DecayPolicy,
    IMAccessContext,
    IMScopePolicy,
    ProcessedState,
    SourceEvent,
    TrustTier,
    ValidationError,
)
from locimem.identifiers import encode_scope_segment, generate_uuidv7
from locimem.models import ArtifactMutationTarget, MutationAction
from locimem.policy import ScopePolicy

_NOW = datetime(2026, 12, 21, 7, 0, 0, tzinfo=UTC)


def _group_ctx(
    *,
    tier: TrustTier = TrustTier.member,
    tenant_id: str = "t1",
    platform: str = "matrix",
    persona_id: str = "p1",
    group_id: str = "!room:server",
    sender_id: str = "@alice:server",
) -> IMAccessContext:
    return IMAccessContext(
        tenant_id=tenant_id,
        channel_kind="group",
        platform=platform,
        persona_id=persona_id,
        group_id=group_id,
        sender_id=sender_id,
        sender_trust_tier=tier,
    )


def _dm_ctx(
    *,
    tier: TrustTier = TrustTier.member,
    tenant_id: str = "t1",
    platform: str = "matrix",
    persona_id: str = "p1",
    sender_id: str = "@alice:server",
) -> IMAccessContext:
    return IMAccessContext(
        tenant_id=tenant_id,
        channel_kind="dm",
        platform=platform,
        persona_id=persona_id,
        group_id=None,
        sender_id=sender_id,
        sender_trust_tier=tier,
    )


def _sys_ctx(*, tenant_id: str = "t1", sender_id: str = "ops") -> IMAccessContext:
    return IMAccessContext(
        tenant_id=tenant_id,
        channel_kind="system",
        platform=None,
        persona_id="default",
        group_id=None,
        sender_id=sender_id,
        sender_trust_tier=TrustTier.system,
    )


def _source(
    *,
    scope_id: str,
    sender_id: str = "@alice:server",
    tier: TrustTier = TrustTier.member,
    role: str = "user",
) -> SourceEvent:
    return SourceEvent(
        source_id=generate_uuidv7(),
        tenant_id="t1",
        scope_id=scope_id,
        sender_id=sender_id,
        sender_trust_tier=tier,  # type: ignore[arg-type]
        role=role,  # type: ignore[arg-type]
        content="hello world",
        processed_state=ProcessedState.pending,
        created_at=_NOW,
    )


@pytest.mark.parametrize(
    ("channel_kind", "platform", "group_id", "tier"),
    [
        ("system", None, None, TrustTier.member),
        ("system", None, "g1", TrustTier.system),
        ("group", "im", "g1", TrustTier.system),
        ("group", None, "g1", TrustTier.member),
        ("group", "im", None, TrustTier.member),
        ("dm", "im", None, TrustTier.scope_admin),
        ("dm", "im", "g1", TrustTier.member),
        ("dm", None, None, TrustTier.member),
    ],
)
def test_invalid_im_access_context_channel_pairings_rejected(
    channel_kind: Literal["group", "dm", "system"],
    platform: str | None,
    group_id: str | None,
    tier: TrustTier,
) -> None:
    with pytest.raises(ValidationError):
        IMAccessContext(
            sender_id="u1",
            channel_kind=channel_kind,
            platform=platform,
            group_id=group_id,
            sender_trust_tier=tier,
        )


def test_read_filter_zero_dm_leakage_and_matrix_encoding() -> None:
    policy = IMScopePolicy()
    assert isinstance(policy, ScopePolicy)

    g_scope = f"group:matrix:{encode_scope_segment('!room:server')}"
    g_filter = policy.read_filter(_group_ctx())
    assert g_filter.tenant_id == "t1"
    assert g_filter.exact_scopes == ("persona:p1", g_scope)
    assert g_filter.scope_prefixes == (f"{g_scope}:user:",)

    u_enc = encode_scope_segment("@alice:server")
    d_filter = policy.read_filter(_dm_ctx())
    assert d_filter.exact_scopes == ("persona:p1", f"dm:matrix:{u_enc}")
    assert d_filter.scope_prefixes == ()

    assert policy.persona_scope("p1") == "persona:p1"
    assert policy.persona_scope("bot:v1") == f"persona:{encode_scope_segment('bot:v1')}"
    with pytest.raises(ValidationError):
        policy.persona_scope("   ")

    with pytest.raises(ValidationError):
        policy.read_filter(_sys_ctx())
    with pytest.raises(ValidationError):
        policy.channel_scope(_sys_ctx())


def test_full_write_authority_matrix_and_error_layering() -> None:
    policy = IMScopePolicy()
    g1 = f"group:matrix:{encode_scope_segment('!room:server')}"
    g2 = "group:matrix:other_room"
    u_self = f"{g1}:user:{encode_scope_segment('@alice:server')}"
    u_other = f"{g1}:user:{encode_scope_segment('@bob:server')}"
    dm_self = f"dm:matrix:{encode_scope_segment('@alice:server')}"
    dm_other = f"dm:matrix:{encode_scope_segment('@bob:server')}"
    persona = "persona:p1"

    m, a, s = TrustTier.member, TrustTier.scope_admin, TrustTier.system
    f, c = ArtifactKind.fact, ArtifactKind.constraint
    ep, dn = DecayPolicy.episodic, DecayPolicy.none

    rows = [
        _group_ctx(tier=TrustTier.untrusted),
        _group_ctx(tier=m),
        _group_ctx(tier=a),
        _dm_ctx(tier=TrustTier.untrusted),
        _dm_ctx(tier=m),
        _sys_ctx(),
    ]
    targets = [
        (persona, f),
        (persona, c),
        (g1, c),
        (g1, f),
        (u_self, f),
        (u_self, c),
        (u_other, f),
        (u_other, c),
        (g2, f),
        (dm_self, f),
        (dm_self, c),
        (dm_other, f),
    ]

    expected: dict[
        tuple[str, TrustTier, str, ArtifactKind], tuple[bool, TrustTier | None, DecayPolicy | None]
    ] = {
        ("group", m, g1, f): (True, m, ep),
        ("group", m, u_self, f): (True, m, ep),
        ("group", a, g1, c): (True, a, dn),
        ("group", a, g1, f): (True, a, ep),
        ("group", a, u_self, f): (True, m, ep),  # :user:{self} normalized to member
        ("dm", m, dm_self, f): (True, m, ep),
        ("dm", m, dm_self, c): (True, m, dn),
        ("system", s, persona, f): (True, s, dn),
        ("system", s, persona, c): (True, s, dn),
        ("system", s, g1, c): (True, s, dn),
        ("system", s, g1, f): (True, s, ep),
        ("system", s, u_self, f): (True, m, ep),
        ("system", s, u_other, f): (True, m, ep),
        ("system", s, g2, f): (True, s, ep),
        ("system", s, dm_self, f): (True, m, ep),
        ("system", s, dm_self, c): (True, m, dn),
        ("system", s, dm_other, f): (True, m, ep),
    }

    for ctx in rows:
        for scope_id, kind in targets:
            decision = policy.authorize_write(ctx, scope_id, kind)
            exp = expected.get(
                (ctx.channel_kind, ctx.sender_trust_tier, scope_id, kind),
                (False, None, None),
            )
            assert (
                decision.allowed,
                decision.effective_trust_tier,
                decision.effective_decay_policy,
            ) == exp, (ctx, scope_id, kind, decision)

    # Error layering: non-four-quadrant/surrogate scope denies; invalid kind raises ValidationError
    assert not policy.authorize_write(_sys_ctx(), "custom:scope", f).allowed
    surrogate_dec = policy.authorize_write(_sys_ctx(), "persona:\ud800", f)
    assert not surrogate_dec.allowed and surrogate_dec.reason == "invalid_scope"
    with pytest.raises(ValidationError):
        policy.authorize_write(_sys_ctx(), g1, "bogus_kind")  # type: ignore[arg-type]


def test_authorize_mutation_supersede_vs_retire_and_anti_lockout() -> None:
    policy = IMScopePolicy()
    g1 = f"group:matrix:{encode_scope_segment('!room:server')}"
    u_alice = f"{g1}:user:{encode_scope_segment('@alice:server')}"
    u_bob = f"{g1}:user:{encode_scope_segment('@bob:server')}"
    dm_alice = f"dm:matrix:{encode_scope_segment('@alice:server')}"

    def _target(
        scope_id: str,
        *,
        kind: ArtifactKind = ArtifactKind.fact,
        tier: TrustTier = TrustTier.member,
        origins: tuple[str, ...] = ("@alice:server",),
        tenant_id: str = "t1",
    ) -> ArtifactMutationTarget:
        return ArtifactMutationTarget(
            tenant_id=tenant_id,
            scope_id=scope_id,
            kind=kind,
            trust_tier=tier,  # type: ignore[arg-type]
            origin_sender_ids=origins,
        )

    def _sig(
        ctx: IMAccessContext,
        target: ArtifactMutationTarget,
        action: MutationAction,
        new_kind: ArtifactKind | None = None,
    ) -> tuple[bool, TrustTier | None, DecayPolicy | None]:
        d = policy.authorize_mutation(ctx, target, action, new_kind=new_kind)
        return (d.allowed, d.effective_trust_tier, d.effective_decay_policy)

    alice_member = _group_ctx(tier=TrustTier.member, sender_id="@alice:server")
    alice_admin = _group_ctx(tier=TrustTier.scope_admin, sender_id="@alice:server")
    sys_ctx = _sys_ctx()

    # Cross-tenant denied
    assert not policy.authorize_mutation(
        alice_member, _target(g1, tenant_id="other_tenant"), MutationAction.retire
    ).allowed

    # Shared group member sole-author vs co-author
    sole_fact = _target(g1)
    shared_fact = _target(g1, origins=("@alice:server", "@bob:server"))
    assert _sig(alice_member, sole_fact, MutationAction.supersede)[0]
    assert _sig(alice_member, sole_fact, MutationAction.retire) == (True, None, None)
    assert not _sig(alice_member, shared_fact, MutationAction.supersede)[0]
    assert not _sig(alice_member, shared_fact, MutationAction.retire)[0]

    # Same-group admin on :user:{other}: supersede DENIED, retire ALLOWED; regular member denied
    bob_member_item = _target(u_bob, origins=("@bob:server",))
    assert not _sig(alice_admin, bob_member_item, MutationAction.supersede)[0]
    assert _sig(alice_admin, bob_member_item, MutationAction.retire) == (True, None, None)
    assert not _sig(alice_member, bob_member_item, MutationAction.retire)[0]

    # Admin cannot supersede or retire system-tier artifact
    sys_group_fact = _target(g1, tier=TrustTier.system, origins=("ops",))
    assert not _sig(alice_admin, sys_group_fact, MutationAction.supersede)[0]
    assert not _sig(alice_admin, sys_group_fact, MutationAction.retire)[0]

    # System edit anti-lockout rules
    assert _sig(sys_ctx, sole_fact, MutationAction.supersede) == (
        True,
        TrustTier.scope_admin,
        DecayPolicy.episodic,
    )
    assert _sig(sys_ctx, sys_group_fact, MutationAction.supersede) == (
        True,
        TrustTier.system,
        DecayPolicy.episodic,
    )
    alice_dm_item = _target(dm_alice, kind=ArtifactKind.constraint)
    assert _sig(sys_ctx, alice_dm_item, MutationAction.supersede) == (
        True,
        TrustTier.member,
        DecayPolicy.none,
    )
    assert _sig(sys_ctx, _target(u_alice), MutationAction.supersede) == (
        True,
        TrustTier.member,
        DecayPolicy.episodic,
    )

    # Kind upgrade/downgrade via supersede (new_kind) and retire rejection
    for actor in (alice_admin, sys_ctx):
        assert _sig(actor, sole_fact, MutationAction.supersede, ArtifactKind.constraint) == (
            True,
            TrustTier.scope_admin,
            DecayPolicy.none,
        )
    upgrade_member = policy.authorize_mutation(
        alice_member, sole_fact, MutationAction.supersede, new_kind=ArtifactKind.constraint
    )
    assert not upgrade_member.allowed and upgrade_member.reason == "constraint_requires_scope_admin"

    with pytest.raises(ValidationError):
        policy.authorize_mutation(
            alice_admin, sole_fact, MutationAction.retire, new_kind=ArtifactKind.constraint
        )

    # Member retiring or downgrading own group constraint fails with constraint_requires_scope_admin
    sole_constraint = _target(g1, kind=ArtifactKind.constraint)
    ret_con = policy.authorize_mutation(alice_member, sole_constraint, MutationAction.retire)
    assert not ret_con.allowed and ret_con.reason == "constraint_requires_scope_admin"
    downgrade_con = policy.authorize_mutation(
        alice_member, sole_constraint, MutationAction.supersede, new_kind=ArtifactKind.fact
    )
    assert not downgrade_con.allowed and downgrade_con.reason == "constraint_requires_scope_admin"

    # DM retire, cross-group, untrusted, system retire, admin on admin-:user, invalid scope
    assert _sig(_dm_ctx(), alice_dm_item, MutationAction.retire)[0]
    assert not _sig(_dm_ctx(), sole_fact, MutationAction.retire)[0]
    assert not _sig(_group_ctx(group_id="other_room"), sole_fact, MutationAction.retire)[0]
    assert not _sig(_group_ctx(tier=TrustTier.untrusted), sole_fact, MutationAction.retire)[0]
    assert _sig(sys_ctx, bob_member_item, MutationAction.retire)[0]
    bob_admin_user = _target(u_bob, tier=TrustTier.scope_admin, origins=("@bob:server",))
    assert not _sig(alice_admin, bob_admin_user, MutationAction.retire)[0]
    non_im_dec = policy.authorize_mutation(sys_ctx, _target("custom:scope"), MutationAction.retire)
    assert not non_im_dec.allowed and non_im_dec.reason == "invalid_scope"


def test_purge_write_scope_and_extraction_isolation() -> None:
    policy = IMScopePolicy()
    g1 = f"group:matrix:{encode_scope_segment('!room:server')}"
    u_alice = f"{g1}:user:{encode_scope_segment('@alice:server')}"
    dm_alice = f"dm:matrix:{encode_scope_segment('@alice:server')}"

    purge_g = policy.purge_filter("t1", g1)
    assert purge_g.exact_scopes == (g1,)
    assert purge_g.scope_prefixes == (f"{g1}:user:",)
    assert policy.purge_filter("t1", dm_alice).scope_prefixes == ()
    with pytest.raises(ValidationError):
        policy.purge_filter("t1", u_alice)

    assert policy.write_scope(_group_ctx(), "self") == u_alice
    assert policy.write_scope(_group_ctx(), "shared") == g1
    assert policy.write_scope(_dm_ctx(), "self") == dm_alice
    with pytest.raises(ValidationError):
        policy.write_scope(_dm_ctx(), "shared")
    with pytest.raises(ValidationError):
        policy.write_scope(_group_ctx(), "unknown")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        policy.write_scope(_sys_ctx(), "self")

    # Single-channel extraction context (persona_id=None) & read isolation
    g_ext_ctx = policy.context_from_source(_source(scope_id=g1))
    assert g_ext_ctx.channel_kind == "group"
    assert g_ext_ctx.group_id == "!room:server"
    assert g_ext_ctx.persona_id is None
    with pytest.raises(ValidationError):
        policy.read_filter(g_ext_ctx)
    g_ext_filter = policy.extraction_filter(g_ext_ctx)
    assert g_ext_filter.exact_scopes == (g1,)
    assert g_ext_filter.scope_prefixes == (f"{g1}:user:",)

    dm_ext_ctx = policy.context_from_source(_source(scope_id=dm_alice))
    assert dm_ext_ctx.persona_id is None
    dm_ext_filter = policy.extraction_filter(dm_ext_ctx)
    assert dm_ext_filter.exact_scopes == (dm_alice,)
    assert dm_ext_filter.scope_prefixes == ()

    with pytest.raises(ValidationError):
        policy.extraction_filter(_sys_ctx())
    with pytest.raises(ValidationError):
        policy.extraction_filter(_group_ctx(tier=TrustTier.untrusted))

    for bad in [
        _source(scope_id="persona:p1"),
        _source(scope_id=u_alice),
        _source(scope_id=dm_alice, sender_id="@bob:server"),
        _source(scope_id=dm_alice, tier=TrustTier.scope_admin),
        _source(scope_id=g1, role="assistant"),
        _source(scope_id=g1, tier=TrustTier.untrusted),
    ]:
        with pytest.raises(ValidationError):
            policy.context_from_source(bad)


def test_public_policy_methods_reject_invalid_object_types() -> None:
    policy = IMScopePolicy()
    valid_ctx = _group_ctx()
    valid_target = ArtifactMutationTarget(
        tenant_id="t1",
        scope_id="group:matrix:100",
        kind=ArtifactKind.fact,
        trust_tier=TrustTier.member,
        origin_sender_ids=("@alice:server",),
    )

    invalid_calls = [
        lambda: policy.read_filter("not-a-ctx"),  # type: ignore[arg-type]
        lambda: policy.extraction_filter(None),  # type: ignore[arg-type]
        lambda: policy.channel_scope({}),  # type: ignore[arg-type]
        lambda: policy.write_scope("not-a-ctx", "self"),  # type: ignore[arg-type]
        lambda: policy.context_from_source("not-a-source"),  # type: ignore[arg-type]
        lambda: policy.authorize_write("not-a-ctx", "group:im:100", ArtifactKind.fact),  # type: ignore[arg-type]
        lambda: policy.authorize_mutation("not-a-ctx", valid_target, MutationAction.retire),  # type: ignore[arg-type]
        lambda: policy.authorize_mutation(valid_ctx, "not-a-target", MutationAction.retire),  # type: ignore[arg-type]
    ]
    for call in invalid_calls:
        with pytest.raises(ValidationError):
            call()
