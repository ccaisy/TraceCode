"""RunTurn use case: the agent loop.

Phase 4 additions, in the order they act within a turn:

1. context providers (memory) and reminders are added to the user message
   before it is appended (stored, so the prefix stays byte-stable);
2. before each model call, the next request's size is estimated (the last
   call's reported input + output tokens, plus an estimate of what was appended
   since); over `threshold` x `context_window` the conversation is compacted
   into a checkpoint first;
3. a "prompt too long" error (or a response over the simulated window in evals)
   triggers one compaction and a retry of the step, else the turn ends with
   CONTEXT_OVERFLOW;
4. hooks wrap model calls, tool calls and the end of the turn.
"""

from __future__ import annotations

import asyncio
import random
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field

from ..domain import (
    ApprovalRequested,
    ApprovalResolved,
    Budget,
    Checkpoint,
    CompactionStarted,
    ContextCompacted,
    ContextInjected,
    Decision,
    Message,
    ModelCallFailed,
    ModelCallFinished,
    ModelCallStarted,
    ModelRetrying,
    Notice,
    PermissionPolicy,
    ReasoningDelta,
    ReminderInjected,
    RetryPolicy,
    Session,
    StopReason,
    TextBlock,
    TextDelta,
    ToolCall,
    ToolCallBlock,
    ToolCallDenied,
    ToolCallFinished,
    ToolCallInvalid,
    ToolCallStarted,
    ToolOutput,
    ToolResultBlock,
    TurnFinished,
    TurnOutcome,
    TurnStarted,
    Usage,
    validate_input,
)
from .compactor import CompactionError, Compactor, choose_cut
from .context import ContextBuilder, estimate_messages_tokens, estimate_request_tokens, system_reminder
from .hooks import Hook, HookPipeline, ToolCheck
from .ports import (
    ApprovalAnswer,
    ApprovalPort,
    ClockPort,
    ContextProviderPort,
    EventSinkPort,
    LLMError,
    LLMPort,
    ModelCompleted,
    ModelRequest,
    ModelResponse,
    NullSink,
    SessionRepositoryPort,
    SystemClock,
    ToolContext,
)
from .registry import ToolRegistry
from .reminders import ReminderContext, ReminderPort


class _DenyAll:
    async def ask(self, call, spec) -> ApprovalAnswer:  # noqa: ANN001
        return ApprovalAnswer.DENY


@dataclass
class _Prepared:
    block: ToolCallBlock
    call: ToolCall | None = None
    output: ToolOutput | None = None  # set when the call is rejected before running


@dataclass
class _Turn:
    steps: int = 0
    usage: Usage = field(default_factory=Usage)
    auto_compaction_failed: bool = False


@dataclass(frozen=True, slots=True)
class _Measure:
    """The last successful request of a session: its reported size, and the session
    length / checkpoint count when it was built."""

    input_tokens: int
    output_tokens: int
    length: int
    checkpoints: int


class AgentLoop:
    def __init__(
        self,
        llm: LLMPort,
        registry: ToolRegistry,
        *,
        context: ContextBuilder | None = None,
        policy: PermissionPolicy | None = None,
        approval: ApprovalPort | None = None,
        events: EventSinkPort | None = None,
        budget: Budget | None = None,
        retry: RetryPolicy | None = None,
        store: SessionRepositoryPort | None = None,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
        rng: Callable[[], float] = random.random,
        clock: ClockPort | None = None,
        context_providers: Sequence[ContextProviderPort] = (),
        hooks: Sequence[Hook] = (),
        reminders: Sequence[ReminderPort] = (),
        compactor: Compactor | None = None,
        context_window: int | None = None,
        simulate_window: bool = False,
    ) -> None:
        """`context_window` is the model's window in tokens (compaction thresholds are
        shares of it). With `simulate_window` the loop also enforces it, treating a
        call whose reported input exceeds it as rejected - evals use that to emulate
        a smaller model window."""
        self.llm = llm
        self.registry = registry
        self.context = context or ContextBuilder(registry)
        self.policy = policy or PermissionPolicy()
        self.approval = approval or _DenyAll()
        self.events = events or NullSink()
        self.budget = budget or Budget()
        self.retry = retry or RetryPolicy()
        self.store = store
        self._sleep = sleep
        self._rng = rng
        self.clock = clock or SystemClock()
        self.context_providers = tuple(context_providers)
        self.hooks = HookPipeline(hooks, self.events)
        self.reminders = tuple(reminders)
        self.compactor = compactor
        self.context_window = context_window
        self.simulate_window = simulate_window
        self._store_failed = False
        self._turn_start = 0.0
        self._measured: dict[str, _Measure] = {}
        self._reminder_failed: set[str] = set()

    async def run_turn(self, session: Session, user_input: str | Message) -> TurnFinished:
        start = len(session)
        result = await self._run_turn(session, user_input)
        await self.hooks.turn_end(session, start, result)
        return result

    async def drain(self) -> None:
        """Let hooks finish background work (call before exiting)."""
        await self.hooks.drain()

    # ------------------------------------------------------- context size

    def estimate_next_request(self, session: Session, request: ModelRequest | None = None) -> int:
        """Estimated input tokens of the next request: the last reported size plus what
        was appended since, or a character-based estimate of the whole request."""
        m = self._measured.get(session.id)
        if m is not None and m.checkpoints == len(session.checkpoints) and m.length <= len(session):
            new = session.messages[m.length:]
            if new and new[0].role == "assistant":
                new = new[1:]  # the reply itself is counted by output_tokens
            return m.input_tokens + m.output_tokens + estimate_messages_tokens(new)
        return estimate_request_tokens(request or self.context.build(session))

    async def compact(self, session: Session, reason: str = "manual") -> ContextCompacted | None:
        """Compact now (e.g. the /compact command). None if there is nothing to fold in."""
        result = await self._compact(session, None, reason)
        self._persist(session)
        return result

    # --------------------------------------------------------------- turn

    async def _run_turn(self, session: Session, user_input: str | Message) -> TurnFinished:
        message = Message.user_text(user_input) if isinstance(user_input, str) else user_input
        self._turn_start = self.clock.monotonic()
        self.events.publish(TurnStarted(session.id, len(session)))

        turn = _Turn()
        overflow_compacted = False
        self._store_failed = False
        try:
            # Inside the try: a cancellation during context recall still ends the turn (and its trace).
            message = await self._with_context(session, message)
            session.append(self._with_reminders(session, message, 0))
            while True:
                self._persist(session)
                if self.budget.exhausted(turn.steps, turn.usage):
                    session.close_pending("Not executed: the turn's budget is exhausted.")
                    return self._finish(TurnOutcome.BUDGET_EXHAUSTED, turn.steps, turn.usage)

                request = await self._next_request(session, turn)
                try:
                    response = await self._call_model(session, request, turn.steps + 1)
                except LLMError as exc:
                    if not exc.context_overflow:
                        raise
                    # One compaction per overflowing step; a second overflow ends the turn.
                    if not overflow_compacted and await self._compact(session, turn, "overflow"):
                        overflow_compacted = True
                        continue
                    return self._finish(TurnOutcome.CONTEXT_OVERFLOW, turn.steps, turn.usage, str(exc))
                overflow_compacted = False
                turn.steps += 1
                turn.usage = turn.usage + response.usage

                match response.stop_reason:
                    case StopReason.REFUSAL:
                        # Discard the (possibly partial) refused output; history stays valid.
                        return self._finish(TurnOutcome.REFUSAL, turn.steps, turn.usage, response.detail)
                    case StopReason.PAUSE:
                        session.append(response.message)
                        continue
                    case StopReason.MAX_TOKENS:
                        session.append(response.message)
                        session.close_pending(
                            "Not executed: the response hit max_tokens, so this tool "
                            "input may be truncated."
                        )
                        return self._finish(TurnOutcome.MAX_TOKENS, turn.steps, turn.usage)

                session.append(response.message)
                calls = response.message.tool_calls
                if not calls:
                    return self._finish(TurnOutcome.DONE, turn.steps, turn.usage)

                results, spent = await self._run_tools(calls, session, turn.usage)
                turn.usage = turn.usage + spent  # sub-agents: the caller's budget covers them
                session.append(self._with_reminders(session, Message(role="user", blocks=results), turn.steps))
        except asyncio.CancelledError:
            session.close_pending("Not executed: the turn was cancelled.")
            self._finish(TurnOutcome.CANCELLED, turn.steps, turn.usage)
            raise
        except Exception as exc:
            session.close_pending(f"Not executed: the harness failed ({type(exc).__name__}).")
            self._finish(TurnOutcome.ERROR, turn.steps, turn.usage, str(exc))
            raise
        finally:
            self._persist(session)

    # ------------------------------------------------------------ helpers

    async def _with_context(self, session: Session, message: Message) -> Message:
        """Append each provider's text to the user message as extra text blocks,
        after the user's own text (so titles and timelines still show the prompt).
        A failing provider is reported and skipped; it never fails the turn."""
        if not self.context_providers:
            return message
        extra: list[TextBlock] = []
        for provider in self.context_providers:
            start = self.clock.monotonic()
            try:
                ctx = await provider.provide(session, message.text)
            except Exception as exc:  # context is best effort
                source = getattr(provider, "source", type(provider).__name__)
                error = f"{type(exc).__name__}: {exc}"
                self.events.publish(ContextInjected(source, (), 0, self._ms_since(start), error=error))
                self.events.publish(Notice(f"{source} unavailable this turn ({error})"))
                continue
            if ctx is None or not ctx.text:
                source = ctx.source if ctx else getattr(provider, "source", type(provider).__name__)
                self.events.publish(ContextInjected(source, (), 0, self._ms_since(start)))
                continue
            extra.append(TextBlock(ctx.text))
            self.events.publish(ContextInjected(ctx.source, ctx.item_ids, len(ctx.text), self._ms_since(start)))
        if not extra:
            return message
        return Message(role=message.role, blocks=(*message.blocks, *extra), origin=message.origin)

    def _with_reminders(self, session: Session, message: Message, step: int) -> Message:
        """Append each reminder source's text as a <system-reminder> block. The message
        is not in the session yet, so sources see the conversation before it."""
        if not self.reminders:
            return message
        extra: list[TextBlock] = []
        ctx = ReminderContext(session, step, self.budget.max_steps)
        for source in self.reminders:
            try:
                text = source.remind(ctx)
            except Exception as exc:  # guidance is best effort
                if source.source not in self._reminder_failed:
                    self._reminder_failed.add(source.source)
                    self.events.publish(Notice(f"reminder {source.source} failed: {type(exc).__name__}: {exc}"))
                continue
            if text:
                block = TextBlock(system_reminder(text))
                extra.append(block)
                self.events.publish(ReminderInjected(source.source, len(block.text), step))
        if not extra:
            return message
        return Message(role=message.role, blocks=(*message.blocks, *extra), origin=message.origin)

    def _ms_since(self, start: float) -> float:
        return (self.clock.monotonic() - start) * 1000.0

    async def _next_request(self, session: Session, turn: _Turn) -> ModelRequest:
        request = self.context.build(session)
        if self.compactor is not None and self.context_window and not turn.auto_compaction_failed:
            estimate = self.estimate_next_request(session, request)
            if estimate > self.context_window * self.compactor.config.threshold:
                if await self._compact(session, turn, "auto", estimate, request):
                    request = self.context.build(session)
                else:
                    turn.auto_compaction_failed = True  # do not retry (and pay) on every step
        return await self.hooks.before_model(session, request, turn.steps + 1)

    async def _compact(
        self, session: Session, turn: _Turn | None, reason: str, estimate: int | None = None,
        request: ModelRequest | None = None,
    ) -> ContextCompacted | None:
        """Fold older messages into a checkpoint. Returns the event on success, None if
        there was nothing to fold in or the summary failed (reported, session unchanged)."""
        if self.compactor is None:
            return None
        request = request or self.context.build(session)
        before = estimate if estimate is not None else self.estimate_next_request(session, request)
        upto = choose_cut(session, self.compactor.keep_tokens(self.context_window))
        if upto is None:
            return None
        self.events.publish(CompactionStarted(session.id, reason, before))
        start = self.clock.monotonic()
        try:
            result = await self.compactor.compact(
                session, request, upto, self.context_window, retry=self.retry, sleep=self._sleep, rng=self._rng,
            )
        except (CompactionError, LLMError) as exc:
            usage = exc.usage if isinstance(exc, CompactionError) else Usage()
            if turn is not None:
                turn.usage = turn.usage + usage
            self.events.publish(ContextCompacted(
                session.id, reason, before, before, upto, 0, len(session) - upto, 0, "", self.compactor.llm.model,
                usage, self._ms_since(start), error=f"{type(exc).__name__}: {exc}",
            ))
            return None
        session.add_checkpoint(Checkpoint(upto, result.summary, self.clock.wall(), reason, before))
        self._measured.pop(session.id, None)
        if turn is not None:
            turn.usage = turn.usage + result.usage
        after = estimate_request_tokens(self.context.build(session))
        event = ContextCompacted(
            session.id, reason, before, after, result.upto, result.summarized, result.kept, len(result.summary),
            result.mode, result.model, result.usage, self._ms_since(start),
        )
        self.events.publish(event)
        return event

    async def _call_model(self, session: Session, request: ModelRequest, step: int) -> ModelResponse:
        length, checkpoints = len(session), len(session.checkpoints)
        provider, model = self.llm.name, self.llm.model
        attempt = 0
        while True:
            self.events.publish(ModelCallStarted(step, attempt, provider, model))
            start = self.clock.monotonic()
            ttft: float | None = None
            try:
                final: ModelResponse | None = None
                async for event in self.llm.stream(request):
                    if isinstance(event, ModelCompleted):
                        final = event.response
                    elif isinstance(event, (TextDelta, ReasoningDelta)):
                        if ttft is None:
                            ttft = self._ms_since(start)
                        self.events.publish(event)
                if final is None:
                    raise RuntimeError(f"LLM adapter '{self.llm.name}' ended without ModelCompleted")
            except Exception as exc:
                retry = isinstance(exc, LLMError) and exc.retryable and attempt < self.retry.max_retries
                self.events.publish(
                    ModelCallFailed(step, attempt, provider, model, f"{type(exc).__name__}: {exc}", retry,
                                    self._ms_since(start), ttft)
                )
                if not retry:
                    raise
                # Nothing from a failed attempt reaches the session, so a retry is
                # safe; only already-rendered deltas need the sink's attention.
                streamed = ttft is not None
                attempt += 1
                delay = self.retry.delay(attempt, exc.retry_after, self._rng())
                self.events.publish(ModelRetrying(attempt, self.retry.max_retries, delay, str(exc), streamed))
                await self._sleep(delay)
                continue
            window = self.context_window
            if self.simulate_window and window and final.usage.input_tokens > window:
                # What the provider would have done with a window this size: reject the prompt.
                error = (f"prompt is too long: {final.usage.input_tokens} tokens > {window} "
                         "(simulated context window)")
                self.events.publish(ModelCallFailed(step, attempt, provider, model, error, False,
                                                    self._ms_since(start), ttft))
                raise LLMError(error, context_overflow=True)
            self.events.publish(
                ModelCallFinished(step, attempt, provider, final.model or model, final.stop_reason, final.usage,
                                  self._ms_since(start), ttft)
            )
            self._measured[session.id] = _Measure(final.usage.input_tokens, final.usage.output_tokens,
                                                  length, checkpoints)
            return final

    def _persist(self, session: Session) -> None:
        if self.store is None:
            return
        try:
            self.store.sync(session)
        except Exception as exc:  # saving is best-effort; never kill the turn
            if not self._store_failed:
                self._store_failed = True
                self.events.publish(Notice(f"Could not save the session: {type(exc).__name__}: {exc}"))

    async def _run_tools(
        self, blocks: tuple[ToolCallBlock, ...], session: Session, turn_usage: Usage
    ) -> tuple[tuple[ToolResultBlock, ...], Usage]:
        """Results in call order, plus the model usage the tools themselves reported."""
        # 1) validate + permission + before_tool hooks, sequentially (approval prompts must not interleave)
        prepared = [await self._prepare(b, session) for b in blocks]
        running = Counter(p.call.name for p in prepared if p.output is None and p.call is not None)
        spent: list[Usage] = []

        # 2) execute approved calls concurrently
        async def execute(p: _Prepared) -> ToolOutput:
            if p.output is not None:
                return p.output
            assert p.call is not None
            tool = self.registry.get(p.call.name)
            assert tool is not None
            self.events.publish(ToolCallStarted(p.call))
            start = self.clock.monotonic()
            ctx = ToolContext(p.call.id, session.id, turn_usage, running[p.call.name])
            try:
                out = await tool.run(p.call.input, ctx)
            except Exception as exc:  # errors are results, never loop crashes
                out = ToolOutput.error(f"{type(exc).__name__}: {exc}")
            if out.usage is not None:
                spent.append(out.usage)
            latency = self._ms_since(start)
            raw = len(out.content)
            out = await self.hooks.after_tool(p.call, tool.spec, out)
            self.events.publish(ToolCallFinished(p.call, out, latency, None if raw == len(out.content) else raw))
            return out

        outputs = await asyncio.gather(*(execute(p) for p in prepared))
        results = tuple(
            ToolResultBlock(call_id=p.block.id, content=o.content, is_error=o.is_error)
            for p, o in zip(prepared, outputs, strict=True)
        )
        return results, sum(spent, Usage())

    def _invalid(self, block: ToolCallBlock, error: str) -> _Prepared:
        self.events.publish(ToolCallInvalid(block.id, block.name, error))
        return _Prepared(block, output=ToolOutput.error(error))

    async def _prepare(self, block: ToolCallBlock, session: Session) -> _Prepared:
        tool = self.registry.get(block.name)
        if tool is None:
            known = ", ".join(s.name for s in self.registry.specs())
            return self._invalid(block, f"Unknown tool '{block.name}'. Available: {known}")
        if block.input is None or block.parse_error:
            return self._invalid(block, f"INVALID_JSON: {block.parse_error or 'no input'}")
        errors = validate_input(tool.spec.input_schema, dict(block.input))
        if errors:
            return self._invalid(block, "Invalid input: " + "; ".join(errors))

        call = ToolCall(block.id, block.name, block.input)
        decision, rule = self.policy.evaluate(tool.spec, call)
        if rule is not None:
            by = "rule"
        elif decision is Decision.ALLOW:
            by = "auto" if tool.spec.effect in self.policy.auto_allow else "always"
        else:
            by = "policy"
        reason = f"Blocked by the permission rule '{rule}'." if rule else "Blocked by the permission policy."
        if decision is Decision.ASK:
            self.events.publish(ApprovalRequested(call))
            start = self.clock.monotonic()
            answer = await self.approval.ask(call, tool.spec)
            if answer is ApprovalAnswer.ALLOW_ALWAYS:
                self.policy.always_allow(tool.spec.name)
            decision = Decision.DENY if answer is ApprovalAnswer.DENY else Decision.ALLOW
            self.events.publish(
                ApprovalResolved(call, decision is Decision.ALLOW, answer is ApprovalAnswer.ALLOW_ALWAYS,
                                 self._ms_since(start))
            )
            by, reason = "user", "The user declined this tool call."
        check = ToolCheck(call, tool.spec, session.id, decision, by, str(rule) if rule else None)
        blocked = await self.hooks.before_tool(check)
        if decision is Decision.DENY:
            self.events.publish(ToolCallDenied(call, reason, by))
            return _Prepared(block, call, output=ToolOutput.error(reason))
        if blocked is not None:
            hook, why = blocked
            reason = f"Blocked by the {hook} hook: {why}"
            self.events.publish(ToolCallDenied(call, reason, "hook"))
            return _Prepared(block, call, output=ToolOutput.error(reason))
        return _Prepared(block, call)

    def _finish(self, outcome: TurnOutcome, steps: int, usage: Usage, detail: str = "") -> TurnFinished:
        if outcome is TurnOutcome.REFUSAL:
            self.events.publish(Notice(f"The model declined this request. {detail}".strip()))
        elif outcome is TurnOutcome.CONTEXT_OVERFLOW:
            self.events.publish(Notice(f"The conversation no longer fits the model's context window ({detail}). "
                                       "Start a new session, or compact it if compaction is off."))
        event = TurnFinished(outcome, steps, usage, detail, self._ms_since(self._turn_start))
        self.events.publish(event)
        return event
