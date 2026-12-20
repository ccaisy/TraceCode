import itertools

import pytest

from tracecode.domain import (
    DEFAULT_ROLES,
    SPAWN_TOOL,
    TODO_TOOL,
    AgentRole,
    Budget,
    Decision,
    DelegationError,
    DelegationLimits,
    Effect,
    PermissionPolicy,
    PermissionRule,
    SubagentEvent,
    TextDelta,
    ToolCall,
    ToolSpec,
    Usage,
    at_least_as_strict,
    child_budget,
    child_tools,
    describe_roles,
)

AVAILABLE = {
    "read_file": Effect.READ_ONLY, "grep": Effect.READ_ONLY, "write_file": Effect.WRITES,
    "shell": Effect.DESTRUCTIVE, TODO_TOOL: Effect.READ_ONLY, "remember": Effect.WRITES, "recall": Effect.READ_ONLY,
    SPAWN_TOOL: Effect.READ_ONLY,
}


def test_roles_filter_the_parent_tools_and_never_delegate_conversation_tools():
    assert child_tools(DEFAULT_ROLES["explorer"], AVAILABLE) == {"read_file", "grep"}
    assert child_tools(DEFAULT_ROLES["reviewer"], AVAILABLE) == {"read_file", "grep"}
    assert child_tools(DEFAULT_ROLES["worker"], AVAILABLE) == {"read_file", "grep", "write_file", "shell"}
    named = AgentRole("t", "d", "p", tools=frozenset({"shell", "grep", "not_here"}))
    assert child_tools(named, AVAILABLE) == {"shell", "grep"}  # only tools the parent has


def test_requested_tools_narrow_but_never_widen():
    assert child_tools(DEFAULT_ROLES["worker"], AVAILABLE, ["grep"]) == {"grep"}
    with pytest.raises(DelegationError, match="write_file"):
        child_tools(DEFAULT_ROLES["explorer"], AVAILABLE, ["grep", "write_file"])
    with pytest.raises(DelegationError, match=TODO_TOOL):
        child_tools(DEFAULT_ROLES["worker"], AVAILABLE, [TODO_TOOL])
    with pytest.raises(DelegationError, match="no tools"):
        child_tools(DEFAULT_ROLES["explorer"], {"write_file": Effect.WRITES})


def test_child_budget_steps_and_token_shares():
    role, limits = DEFAULT_ROLES["explorer"], DelegationLimits(max_steps=25)
    assert child_budget(Budget(), Usage(), role, limits) == Budget(max_steps=20)
    assert child_budget(Budget(), Usage(), role, limits, requested_steps=5).max_steps == 5
    assert child_budget(Budget(), Usage(), role, limits, requested_steps=99).max_steps == 25
    with pytest.raises(DelegationError):
        child_budget(Budget(), Usage(), role, limits, requested_steps=0)
    parent = Budget(max_output_tokens=1000)
    assert child_budget(parent, Usage(0, 100), role, limits).max_output_tokens == 900
    shares = [child_budget(parent, Usage(0, 100), role, limits, parallel=3).max_output_tokens for _ in range(3)]
    assert shares == [300, 300, 300] and sum(shares) <= 900  # siblings never overspend the parent
    with pytest.raises(DelegationError, match="budget"):
        child_budget(parent, Usage(0, 1000), role, limits)


def test_limits_are_validated():
    with pytest.raises(ValueError):
        DelegationLimits(max_concurrent=0)
    with pytest.raises(ValueError):
        DelegationLimits(max_steps=0)


SPECS = [
    ToolSpec("read_file", "", {}, Effect.READ_ONLY, permission_key="path"),
    ToolSpec("write_file", "", {}, Effect.WRITES, permission_key="path"),
    ToolSpec("shell", "", {}, Effect.DESTRUCTIVE, permission_key="command"),
]
CALLS = [{"path": "src/a.py"}, {"path": ".env"}, {"command": "git status"}, {"command": "rm -rf x"}]
RULES = [
    PermissionRule.parse("write_file(src/*)", Decision.ALLOW),
    PermissionRule.parse("shell(git *)", Decision.ALLOW),
    PermissionRule.parse("read_file(.env)", Decision.ASK),
    PermissionRule.parse("shell(rm *)", Decision.DENY),
    PermissionRule.parse("write_file", Decision.DENY),
]


@pytest.mark.parametrize("n", [0, 1, 2, 3])
def test_a_narrowed_policy_is_never_more_permissive(n):
    for rules in itertools.combinations(RULES, n):
        for always in ((), ("shell",), ("write_file", "shell")):
            parent = PermissionPolicy(rules=rules)
            for name in always:
                parent.always_allow(name)
            for allowed in (frozenset({"read_file"}), frozenset({"read_file", "shell"}),
                            frozenset(s.name for s in SPECS)):
                child = parent.narrowed(allowed)
                grandchild = child.narrowed(frozenset({"read_file", "write_file"}))
                for spec, inp in itertools.product(SPECS, CALLS):
                    call = ToolCall("c", spec.name, inp)
                    p, c, g = parent.decide(spec, call), child.decide(spec, call), grandchild.decide(spec, call)
                    assert at_least_as_strict(c, p) and at_least_as_strict(g, c)
                    if spec.name not in allowed:
                        assert c is Decision.DENY


def test_always_allowed_is_a_snapshot_that_does_not_flow_back():
    parent = PermissionPolicy()
    parent.always_allow("shell")
    child = parent.narrowed(frozenset({"shell", "write_file"}))
    write = ToolCall("c", "write_file", {"path": "a"})
    assert child.decide(SPECS[2], ToolCall("c", "shell", {"command": "ls"})) is Decision.ALLOW
    child.always_allow("write_file")
    assert parent.decide(SPECS[1], write) is Decision.ASK  # the sub-agent's "always" stays its own
    assert child.decide(SPECS[1], write) is Decision.ALLOW


def test_subagent_event_unwraps_nested_agents():
    inner = TextDelta("x")
    event = SubagentEvent("c1", "worker-1", "worker", 1, SubagentEvent("c2", "explorer-2", "explorer", 2, inner))
    assert event.innermost() == (("worker-1", "explorer-2"), inner)


def test_role_descriptions_are_sorted():
    text = describe_roles(DEFAULT_ROLES.values())
    assert text.splitlines()[0].startswith("- explorer:") and text.splitlines()[-1].startswith("- worker:")
