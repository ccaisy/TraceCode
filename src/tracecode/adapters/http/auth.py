"""API key authentication (phase 5a.3): credential -> `Principal`.

Keys are kept as SHA-256 digests, so the key file never holds a usable secret
and the lookup leaks nothing useful through timing. Two sources:

- a JSON file: {"keys": [{"sha256": "<hex>", "tenant": "acme", "user": "alice"}]}
- `TRACECODE_API_KEYS` for development: "key1=acme:alice,key2=acme:bob" (plain keys)

Clients send `Authorization: Bearer <key>` (or `X-API-Key: <key>`).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path

from ...domain import Principal


def digest(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


class ApiKeyAuth:
    def __init__(self, digests: Mapping[str, Principal]) -> None:
        self._by_digest = dict(digests)

    @classmethod
    def from_keys(cls, keys: Mapping[str, Principal]) -> ApiKeyAuth:
        return cls({digest(k): p for k, p in keys.items()})

    @classmethod
    def parse_spec(cls, spec: str) -> ApiKeyAuth:
        keys: dict[str, Principal] = {}
        for entry in filter(None, (e.strip() for e in spec.split(","))):
            key, sep, owner = entry.partition("=")
            tenant, sep2, user = owner.partition(":")
            if not sep or not sep2 or not key:
                raise ValueError(f"TRACECODE_API_KEYS entry must look like key=tenant:user, got {entry!r}")
            keys[key] = Principal(tenant, user)
        return cls.from_keys(keys)

    @classmethod
    def from_file(cls, path: Path) -> ApiKeyAuth:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        digests: dict[str, Principal] = {}
        for entry in data.get("keys", []):
            digests[str(entry["sha256"]).lower()] = Principal(str(entry["tenant"]), str(entry["user"]))
        return cls(digests)

    def merged(self, other: ApiKeyAuth) -> ApiKeyAuth:
        return ApiKeyAuth({**self._by_digest, **other._by_digest})

    def principals(self) -> set[Principal]:
        return set(self._by_digest.values())

    def __len__(self) -> int:
        return len(self._by_digest)

    def authenticate(self, authorization: str | None, api_key: str | None = None) -> Principal | None:
        key = api_key
        if not key and authorization:
            scheme, _, value = authorization.partition(" ")
            if scheme.lower() == "bearer":
                key = value.strip()
        if not key:
            return None
        return self._by_digest.get(digest(key))
