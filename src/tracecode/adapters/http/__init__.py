"""HTTP inbound adapter (phase 5a): FastAPI, SSE event streams, remote approval, API keys."""

from .app import HttpDeps, create_app
from .approval import ApprovalBroker, HttpApproval
from .auth import ApiKeyAuth
from .sse import EventStream, event_name, to_jsonable

__all__ = ["ApiKeyAuth", "ApprovalBroker", "EventStream", "HttpApproval", "HttpDeps", "create_app", "event_name",
           "to_jsonable"]
