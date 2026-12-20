"""Remote approval (phase 5a.2): `ApprovalPort` over HTTP.

The turn runs on the server and the user is somewhere else, so asking means:
push an `approval_required` frame on the turn's SSE stream, then wait on a
future until the client answers with `POST /approvals/{id}`, or the timeout
passes (answered as DENY). A denial is an ordinary `is_error` tool result, so
the model is told and the turn carries on.

- Approval ids are random, not the model's tool call id: call ids are chosen
  by the provider, may repeat across sessions and are visible to the model.
- Only the owner of the session can answer; anyone else gets the same "not
  found" as for an unknown id.
- The broker is per process. With several API replicas the answer must reach
  the replica that runs the turn (sticky routing, or a Redis pub/sub relay).
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field

from ...application.ports import ApprovalAnswer, ClockPort, SystemClock
from ...domain import Principal, ToolCall, ToolSpec
from .sse import EventStream, to_jsonable


class ApprovalNotFoundError(LookupError):
    pass


class ApprovalAlreadyAnsweredError(RuntimeError):
    pass


@dataclass
class PendingApproval:
    id: str
    owner: Principal
    session_id: str
    call: ToolCall
    future: asyncio.Future[ApprovalAnswer] = field(repr=False)


class ApprovalBroker:
    """Process-wide table of approvals waiting for an answer."""

    def __init__(self) -> None:
        self._pending: dict[str, PendingApproval] = {}

    def open(self, owner: Principal, session_id: str, call: ToolCall) -> PendingApproval:
        future: asyncio.Future[ApprovalAnswer] = asyncio.get_running_loop().create_future()
        pending = PendingApproval(uuid.uuid4().hex, owner, session_id, call, future)
        self._pending[pending.id] = pending
        return pending

    def close(self, approval_id: str) -> None:
        self._pending.pop(approval_id, None)

    def resolve(self, owner: Principal, approval_id: str, answer: ApprovalAnswer) -> PendingApproval:
        pending = self._pending.get(approval_id)
        if pending is None or pending.owner != owner:
            raise ApprovalNotFoundError(approval_id)
        if pending.future.done():
            raise ApprovalAlreadyAnsweredError(approval_id)
        pending.future.set_result(answer)
        return pending

    def pending_for(self, owner: Principal) -> list[PendingApproval]:
        return [p for p in self._pending.values() if p.owner == owner and not p.future.done()]


class HttpApproval:
    """ApprovalPort for one turn: asks through `stream`, answers arrive via `broker`."""

    def __init__(
        self, broker: ApprovalBroker, owner: Principal, session_id: str, stream: EventStream,
        *, timeout_s: float = 300.0, clock: ClockPort | None = None,
    ) -> None:
        self.broker = broker
        self.owner = owner
        self.session_id = session_id
        self.stream = stream
        self.timeout_s = timeout_s
        self.clock = clock or SystemClock()

    async def ask(self, call: ToolCall, spec: ToolSpec) -> ApprovalAnswer:
        pending = self.broker.open(self.owner, self.session_id, call)
        self.stream.send("approval_required", {
            "approval_id": pending.id,
            "session_id": self.session_id,
            "call": to_jsonable(call),
            "effect": spec.effect.value,
            "timeout_s": self.timeout_s,
            "answers": [a.value for a in ApprovalAnswer],
        })
        try:
            answer = await asyncio.wait_for(asyncio.shield(pending.future), self.timeout_s)
            reason = "answered"
        except TimeoutError:
            answer, reason = ApprovalAnswer.DENY, "timeout"
        finally:  # also on cancellation (client gone, lock lost): a late answer finds nothing
            self.broker.close(pending.id)
            if not pending.future.done():
                pending.future.cancel()
        self.stream.send("approval_closed", {"approval_id": pending.id, "answer": answer.value, "reason": reason})
        return answer
