import dataclasses

import pytest

from tracecode.domain import (
    DEFAULT_PRIVACY_RULES,
    MemoryInvariantError,
    MemoryItem,
    MemoryKind,
    MemoryScope,
    MemoryStatus,
    PrivacyAction,
    PrivacyRule,
    RankingConfig,
    Screened,
    decay,
    effective_rules,
    lineage,
    linear_fuse,
    merge,
    query_terms,
    rerank,
    restore,
    retract,
    rrf_fuse,
    screen,
    similar_groups,
    supersede,
    term_overlap,
    touch,
)

DAY = 86_400.0
T0 = 1_790_000_000.0


def mem(id: str = "m1", content: str = "uses Python 3.11", **kw) -> MemoryItem:
    kw.setdefault("created_at", T0)
    return MemoryItem(id=id, user_id="u1", kind=kw.pop("kind", MemoryKind.FACT), content=content, **kw)


class TestMemoryItem:
    def test_defaults_tie_valid_time_and_updated_at_to_transaction_time(self):
        m = mem()
        assert m.valid_from == T0
        assert m.updated_at == T0
        assert m.valid_to is None
        assert m.status is MemoryStatus.ACTIVE

    def test_valid_time_can_predate_transaction_time(self):
        # Said on Nov 30: "I switched to 3.12 last month" -> holds since October.
        oct_1 = T0 - 60 * DAY
        m = mem(content="uses Python 3.12", valid_from=oct_1)
        assert m.created_at == T0
        assert m.held_at(oct_1 + DAY)
        assert not m.held_at(oct_1 - DAY)

    @pytest.mark.parametrize(
        "kw",
        [
            {"content": "  "},
            {"importance": 1.5},
            {"importance": -0.1},
            {"scope": MemoryScope.WORKSPACE},  # missing workspace_id
            {"workspace_id": "ws"},  # user scope with a workspace
            {"status": MemoryStatus.SUPERSEDED},  # missing superseded_by
            {"superseded_by": "m2"},  # active with a successor
            {"valid_from": T0, "valid_to": T0 - 1},
        ],
    )
    def test_invariants(self, kw):
        with pytest.raises(MemoryInvariantError):
            mem(**kw)

    def test_is_live_respects_status_and_ttl(self):
        m = mem(expires_at=T0 + DAY)
        assert m.is_live(T0)
        assert not m.is_live(T0 + DAY)
        assert not retract(m, T0).is_live(T0)

    def test_visible_to_checks_owner_and_workspace(self):
        user_level = mem()
        ws_level = mem(scope=MemoryScope.WORKSPACE, workspace_id="ws-a", kind=MemoryKind.PROCEDURE)
        assert user_level.visible_to("u1", None)
        assert user_level.visible_to("u1", "ws-b")
        assert not user_level.visible_to("u2", None)
        assert ws_level.visible_to("u1", "ws-a")
        assert not ws_level.visible_to("u1", "ws-b")
        assert not ws_level.visible_to("u1", None)


class TestTransitions:
    def test_supersede_closes_old_where_new_starts(self):
        old = mem("m1", "uses Python 3.11")
        new = mem("m2", "uses Python 3.12", created_at=T0 + 10 * DAY, valid_from=T0 + 5 * DAY)
        closed, kept = supersede(old, new, now=T0 + 10 * DAY)
        assert kept is new
        assert closed.status is MemoryStatus.SUPERSEDED
        assert closed.superseded_by == "m2"
        assert closed.valid_to == T0 + 5 * DAY
        assert closed.updated_at == T0 + 10 * DAY
        assert closed.content == old.content  # history is not rewritten
        # point-in-time view
        assert closed.held_at(T0 + DAY) and not kept.held_at(T0 + DAY)
        assert kept.held_at(T0 + 6 * DAY) and not closed.held_at(T0 + 6 * DAY)

    def test_supersede_with_earlier_correction_keeps_valid_interval_well_formed(self):
        old = mem("m1", valid_from=T0)
        new = mem("m2", created_at=T0 + DAY, valid_from=T0 - DAY)
        closed, _ = supersede(old, new, now=T0 + DAY)
        assert closed.valid_to == closed.valid_from == T0

    @pytest.mark.parametrize(
        "old, new",
        [
            (mem("m1", status=MemoryStatus.RETRACTED), mem("m2")),
            (mem("m1"), mem("m1")),
            (mem("m1"), dataclasses.replace(mem("m2"), user_id="u2")),
            (mem("m1"), mem("m2", scope=MemoryScope.WORKSPACE, workspace_id="ws")),
        ],
    )
    def test_supersede_rejects_invalid_pairs(self, old, new):
        with pytest.raises(MemoryInvariantError):
            supersede(old, new, now=T0)

    def test_retract_and_restore_round_trip(self):
        m = mem()
        gone = retract(m, T0 + 1)
        assert gone.status is MemoryStatus.RETRACTED
        assert not gone.held_at(T0 + 2)
        back = restore(gone, T0 + 2)
        assert back.status is MemoryStatus.ACTIVE and back.updated_at == T0 + 2
        with pytest.raises(MemoryInvariantError):
            restore(m, T0)
        with pytest.raises(MemoryInvariantError):
            retract(gone, T0)

    def test_superseded_history_cannot_be_retracted(self):
        closed, _ = supersede(mem("m1"), mem("m2"), now=T0)
        with pytest.raises(MemoryInvariantError):
            retract(closed, T0)

    def test_touch_records_use(self):
        assert touch(mem(), T0 + 5).last_used_at == T0 + 5


class TestLineage:
    def test_linear_chain_from_any_member(self):
        a, b = supersede(mem("a", created_at=T0), mem("b", created_at=T0 + 1), T0 + 1)
        b, c = supersede(b, mem("c", created_at=T0 + 2), T0 + 2)
        other = mem("z")
        items = [c, other, a, b]
        for member in ("a", "b", "c"):
            assert [m.id for m in lineage(items, member)] == ["a", "b", "c"]
        assert [m.id for m in lineage(items, "z")] == ["z"]

    def test_consolidation_merges_are_one_component(self):
        a, merged = supersede(mem("a", created_at=T0), mem("m", created_at=T0 + 5), T0 + 5)
        b, _ = supersede(mem("b", created_at=T0 + 1), merged, T0 + 5)
        assert [m.id for m in lineage([merged, a, b], "a")] == ["a", "b", "m"]

    def test_unknown_member(self):
        with pytest.raises(KeyError):
            lineage([mem()], "nope")


class TestRanking:
    def test_rrf_uses_ranks_and_rewards_agreement(self):
        fused = rrf_fuse({"bm25": ["a", "b", "c"], "vector": ["b", "d"]}, k=60)
        ids = [d for d, _ in fused]
        assert ids[0] == "b"  # in both lists
        assert dict(fused)["b"] == pytest.approx(1 / 62 + 1 / 61)
        assert dict(fused)["a"] == pytest.approx(1 / 61)
        assert set(ids) == {"a", "b", "c", "d"}

    def test_rrf_ties_are_deterministic_and_duplicates_count_once(self):
        assert rrf_fuse({"x": ["b", "b"], "y": ["a"]}) == [("a", 1 / 61), ("b", 1 / 61)]

    def test_rrf_channel_weights_enable_ablation(self):
        ranked = {"bm25": ["a"], "vector": ["b"]}
        assert [d for d, _ in rrf_fuse(ranked, weights={"bm25": 1.0})] == ["a"]
        assert [d for d, _ in rrf_fuse(ranked, weights={"bm25": 1.0, "vector": 2.0})] == ["b", "a"]

    def test_decay_halves_per_half_life_and_counts_from_last_use(self):
        m = mem()
        assert decay(m, T0, 30) == 1.0
        assert decay(m, T0 + 30 * DAY, 30) == pytest.approx(0.5)
        assert decay(touch(m, T0 + 30 * DAY), T0 + 30 * DAY, 30) == 1.0

    def test_rerank_is_floored_so_old_relevant_memories_survive(self):
        cfg = RankingConfig(half_life_days=30, decay_floor=0.5, importance_floor=0.5)
        fresh = mem(importance=1.0)
        assert rerank(fresh, 1.0, T0, cfg) == pytest.approx(1.0)
        ancient_trivial = mem(importance=0.0)
        assert rerank(ancient_trivial, 1.0, T0 + 3650 * DAY, cfg) == pytest.approx(0.25)


class TestPhase3b:
    def test_touch_counts_uses_and_frequency_boosts_rank(self):
        m = touch(touch(mem(), T0), T0)
        assert m.use_count == 2
        cfg = RankingConfig(frequency_weight=0.1)
        assert rerank(m, 1.0, T0, cfg) > rerank(mem(), 1.0, T0, cfg)
        assert rerank(m, 1.0, T0, RankingConfig(frequency_weight=0.0)) == rerank(mem(), 1.0, T0, cfg)
        with pytest.raises(MemoryInvariantError):
            mem(use_count=-1)

    def test_merge_closes_every_old_without_overlapping_validity(self):
        a, b = mem("a", valid_from=T0), mem("b", created_at=T0 + DAY)
        new = mem("n", created_at=T0 + 2 * DAY, valid_from=T0)  # caller passes the earliest start
        closed = merge([a, b], new, T0 + 2 * DAY)
        assert [c.superseded_by for c in closed] == ["n", "n"]
        assert all(not c.held_at(T0 + DAY + 1) for c in closed) and new.held_at(T0 + DAY + 1)
        with pytest.raises(MemoryInvariantError):
            merge([a], new, T0)
        with pytest.raises(MemoryInvariantError):
            merge([a, a], new, T0)

    def test_similar_groups_need_same_bucket_and_overlap(self):
        items = [
            mem("a", "user prefers pytest for unit tests", kind=MemoryKind.PREFERENCE),
            mem("b", "user prefers pytest for tests", kind=MemoryKind.PREFERENCE, created_at=T0 + 1),
            mem("c", "user prefers pytest for tests", kind=MemoryKind.FACT),  # other kind
            mem("d", "deploys with docker compose", kind=MemoryKind.PREFERENCE),
            mem("e", "user prefers pytest for tests", kind=MemoryKind.PREFERENCE, status=MemoryStatus.RETRACTED),
        ]
        assert [[m.id for m in g] for g in similar_groups(items, 0.5)] == [["a", "b"]]
        assert term_overlap("用户偏好 pytest", "用户偏好 pytest") == 1.0
        assert term_overlap("", "x") == 0.0


class TestPrivacy:
    @pytest.mark.parametrize(
        "text, rule",
        [
            ("my key is sk-proj-abcdefghijklmnop1234", "api_key"),
            ("AKIAABCDEFGHIJKLMNOP", "aws_key"),
            ("token ghp_abcdefghijklmnopqrstuvwxyz0123456789", "github_token"),
            ("数据库密码是 hunter2", "password"),
            ("password: hunter2", "password"),
            ("-----BEGIN RSA PRIVATE KEY-----", "private_key"),
        ],
    )
    def test_secrets_are_rejected(self, text, rule):
        result = screen(text, DEFAULT_PRIVACY_RULES)
        assert result.rejected and rule in result.rejected_by and result.text == ""

    def test_personal_identifiers_are_redacted(self):
        result = screen("手机 13812345678，身份证 11010519491231002X，邮箱 a.b@example.com", DEFAULT_PRIVACY_RULES)
        assert not result.rejected
        assert result.text == "手机 [cn_phone]，身份证 [cn_id_card]，邮箱 [email]"
        assert result.redacted_by == ("cn_id_card", "cn_phone", "email")

    def test_ordinary_text_passes(self):
        text = "The user uses Python 3.12 and the token limit is 4096; build 20261130 failed with E1234."
        assert screen(text, DEFAULT_PRIVACY_RULES) == Screened(text)

    def test_overrides_replace_or_disable_defaults(self):
        rules = effective_rules(DEFAULT_PRIVACY_RULES, [
            PrivacyRule("email", "", PrivacyAction.OFF),
            PrivacyRule("project", r"project-x", PrivacyAction.REJECT),
        ])
        assert "email" not in {r.name for r in rules}
        assert screen("a@b.com", rules).text == "a@b.com"
        assert screen("about project-X", rules).rejected_by == ("project",)
        with pytest.raises(ValueError, match="invalid pattern"):
            PrivacyRule("bad", "(", PrivacyAction.REJECT)


def test_linear_fuse_normalizes_each_channel():
    fused = linear_fuse({"bm25": {"a": 1.0, "b": 0.5, "c": 0.0}, "vector": {"b": 0.9, "c": 0.8}})
    assert dict(fused) == pytest.approx({"a": 1.0, "b": 1.5, "c": 0.0})
    assert [d for d, _ in fused] == ["b", "a", "c"]
    assert linear_fuse({"bm25": {"x": 0.3, "y": 0.3}}) == [("x", 1.0), ("y", 1.0)]  # flat channel
    assert linear_fuse({"bm25": {"a": 1.0}, "vector": {"b": 1.0}}, weights={"vector": 1.0}) == [("b", 1.0)]



def test_query_terms_without_cjk_keeps_exact_tokens_only():
    text = "用户的 numpy 版本 1.26.4 报 E1234"
    assert query_terms(text) == ("numpy", "1.26.4", "e1234", "用户", "户的", "版本", "报")
    assert query_terms(text, cjk=False) == ("numpy", "1.26.4", "e1234")
