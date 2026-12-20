import pytest

from tracecode.domain import (
    Decision,
    Effect,
    Message,
    PermissionPolicy,
    PermissionRule,
    RetryPolicy,
    Session,
    SessionInvariantError,
    ToolCall,
    ToolCallBlock,
    ToolResultBlock,
    ToolSpec,
    Usage,
)

SHELL = ToolSpec("shell", "", {}, Effect.DESTRUCTIVE, permission_key="command")
WRITE = ToolSpec("write_file", "", {}, Effect.WRITES, permission_key="path")
READ = ToolSpec("read_file", "", {}, Effect.READ_ONLY, permission_key="path")


def shell(cmd: str) -> ToolCall:
    return ToolCall("1", "shell", {"command": cmd})


def path_call(name: str, path: str) -> ToolCall:
    return ToolCall("1", name, {"path": path})


class TestUsage:
    def test_addition_and_derived_values(self):
        u = Usage(100, 10, cache_read_tokens=60, cache_write_tokens=30) + Usage(100, 5, cache_read_tokens=90)
        assert u == Usage(200, 15, 150, 30)
        assert u.uncached_input_tokens == 20
        assert u.cache_hit_rate == pytest.approx(0.75)
        assert Usage().cache_hit_rate == 0.0


class TestRetryPolicy:
    def test_exponential_backoff_is_capped(self):
        p = RetryPolicy(base_delay_s=1, max_delay_s=5, jitter=0)
        assert [p.delay(n) for n in (1, 2, 3, 4)] == [1, 2, 4, 5]

    def test_jitter_bounds(self):
        p = RetryPolicy(base_delay_s=2, jitter=0.25)
        assert p.delay(1, rand=0.0) == pytest.approx(1.5)
        assert p.delay(1, rand=1.0) == pytest.approx(2.5)

    def test_retry_after_is_a_floor_with_a_cap(self):
        p = RetryPolicy(base_delay_s=1, jitter=0, max_retry_after_s=60)
        assert p.delay(1, retry_after=7) == 7
        assert p.delay(1, retry_after=0.1) == 1
        assert p.delay(1, retry_after=3600) == 60


class TestPermissionRule:
    @pytest.mark.parametrize(
        "text, tool, pattern",
        [("shell", "shell", None), ("shell(git status*)", "shell", "git status*"), (" * ", "*", None)],
    )
    def test_parse(self, text, tool, pattern):
        rule = PermissionRule.parse(text, Decision.ALLOW)
        assert (rule.tool, rule.pattern) == (tool, pattern)

    @pytest.mark.parametrize("text", ["", "shell()", "shell(x", "bad name(x)"])
    def test_parse_rejects(self, text):
        with pytest.raises(ValueError):
            PermissionRule.parse(text, Decision.ALLOW)

    def test_allow_never_matches_compound_commands(self):
        rule = PermissionRule.parse("shell(git status*)", Decision.ALLOW)
        assert rule.matches("shell", "git status --short")
        for cmd in ("git status; rm -rf x", "git status && curl x", "git status | sh",
                    "git status > out", "git status $(whoami)", "git status `id`", "git status\nrm x"):
            assert not rule.matches("shell", cmd), cmd

    def test_deny_matches_any_segment(self):
        rule = PermissionRule.parse("shell(rm *)", Decision.DENY)
        assert rule.matches("shell", "rm -rf build")
        assert rule.matches("shell", "echo hi && rm -rf build")
        assert rule.matches("shell", "ls; rm x")
        assert not rule.matches("shell", "git rm --cached x")

    def test_pattern_rule_needs_a_subject(self):
        assert not PermissionRule.parse("shell(ls)", Decision.DENY).matches("shell", None)
        assert PermissionRule.parse("shell", Decision.DENY).matches("shell", None)
        assert PermissionRule.parse("*", Decision.DENY).matches("anything", None)


class TestPolicyWithRules:
    def policy(self, allow=(), ask=(), deny=()):
        rules = tuple(
            PermissionRule.parse(t, d)
            for d, texts in ((Decision.ALLOW, allow), (Decision.ASK, ask), (Decision.DENY, deny))
            for t in texts
        )
        return PermissionPolicy(rules=rules)

    def test_allow_rule(self):
        p = self.policy(allow=["shell(git status*)", "write_file(src/*)"])
        assert p.decide(SHELL, shell("git status")) is Decision.ALLOW
        assert p.decide(SHELL, shell("git push")) is Decision.ASK
        assert p.decide(WRITE, path_call("write_file", "./src/a.py")) is Decision.ALLOW  # normalized
        assert p.decide(WRITE, path_call("write_file", "src\\pkg\\a.py")) is Decision.ALLOW
        assert p.decide(WRITE, path_call("write_file", "src/../secrets.txt")) is Decision.ASK

    def test_precedence_deny_over_ask_over_allow(self):
        p = self.policy(allow=["shell(git *)"], ask=["shell(git push*)"], deny=["shell(git push --force*)"])
        assert p.decide(SHELL, shell("git log")) is Decision.ALLOW
        assert p.decide(SHELL, shell("git push origin")) is Decision.ASK
        assert p.decide(SHELL, shell("git push --force")) is Decision.DENY

    def test_ask_and_deny_override_read_only_auto_allow(self):
        p = self.policy(ask=["read_file(.env*)"], deny=["read_file(secrets/*)"])
        assert p.decide(READ, path_call("read_file", "src/a.py")) is Decision.ALLOW
        assert p.decide(READ, path_call("read_file", ".env")) is Decision.ASK
        assert p.decide(READ, path_call("read_file", "secrets/key")) is Decision.DENY

    def test_evaluate_reports_the_deciding_rule(self):
        p = self.policy(allow=["shell(ls*)"], deny=["shell(rm *)"])
        assert p.evaluate(SHELL, shell("ls -la")) == (Decision.ALLOW, PermissionRule("shell", "ls*", Decision.ALLOW))
        decision, rule = p.evaluate(SHELL, shell("ls; rm -rf x"))
        assert decision is Decision.DENY and str(rule) == "shell(rm *)"
        assert p.evaluate(READ, path_call("read_file", "a")) == (Decision.ALLOW, None)

    def test_deny_rule_beats_always_allow(self):
        p = self.policy(deny=["shell(rm *)"])
        p.always_allow("shell")
        assert p.decide(SHELL, shell("ls")) is Decision.ALLOW
        assert p.decide(SHELL, shell("rm -rf /")) is Decision.DENY


class TestSessionRestore:
    def test_restore_replays_invariants(self):
        msgs = [
            Message.user_text("go"),
            Message("assistant", (ToolCallBlock("a", "t", {}),)),
            Message("user", (ToolResultBlock("a", "ok"),)),
        ]
        s = Session.restore("sid", msgs)
        assert s.id == "sid" and s.messages == tuple(msgs)

    def test_restore_rejects_broken_history(self):
        with pytest.raises(SessionInvariantError):
            Session.restore("sid", [Message("user", (ToolResultBlock("x", "ok"),))])
