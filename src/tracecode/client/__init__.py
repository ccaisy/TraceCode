"""Client for the TraceCode HTTP service (phase 5): an async SDK (`TraceCodeClient`) and a
terminal client (`tracecode-client`, `python -m tracecode.client`).

Standalone on purpose: it depends only on httpx and httpx-sse and never imports the
server side (domain / application / adapters), which tests/test_architecture.py checks.
"""

from .api import (
    ANSWERS,
    DEFAULT_URL,
    ApiError,
    ApprovalAnswer,
    ApprovalRequest,
    AuthenticationError,
    ConflictError,
    Event,
    ForbiddenError,
    NotFoundError,
    RateLimitedError,
    ServerInfo,
    SessionInfo,
    TraceCodeClient,
    TurnError,
    TurnResult,
)

__all__ = ["ANSWERS", "DEFAULT_URL", "ApiError", "ApprovalAnswer", "ApprovalRequest", "AuthenticationError",
           "ConflictError", "Event", "ForbiddenError", "NotFoundError", "RateLimitedError", "ServerInfo",
           "SessionInfo", "TraceCodeClient", "TurnError", "TurnResult"]
