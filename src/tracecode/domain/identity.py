"""Who a request acts for (phase 5).

Every service-side store is reached through a `Principal`, so "forgot the
tenant filter" cannot be written: there is no unscoped way to get a session
repository, a memory service or a lock key.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# Ids become directory names, Redis key parts and memory owner ids.
_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class InvalidIdentityError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Principal:
    tenant_id: str
    user_id: str

    def __post_init__(self) -> None:
        for name, value in (("tenant_id", self.tenant_id), ("user_id", self.user_id)):
            if not isinstance(value, str) or not _ID.match(value):
                raise InvalidIdentityError(f"{name} must match {_ID.pattern}, got {value!r}")

    @property
    def key(self) -> str:
        """Stable owner key, e.g. "acme:alice" (the memory store's `user_id`)."""
        return f"{self.tenant_id}:{self.user_id}"
