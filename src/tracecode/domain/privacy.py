"""Privacy screening for memory writes (pure).

Each rule is a regex with an action:
- "reject": the memory is not stored at all (secrets, credentials);
- "redact": matches are replaced by `[<name>]` and the rest is stored;
- "off":    disables a default rule of the same name (settings override).

Screening runs on every write path (the remember tool, automatic extraction,
consolidation), and over stored memories when rules change (`sweep`).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum


class PrivacyAction(StrEnum):
    REJECT = "reject"
    REDACT = "redact"
    OFF = "off"


@dataclass(frozen=True, slots=True)
class PrivacyRule:
    name: str
    pattern: str
    action: PrivacyAction
    _regex: re.Pattern[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        try:
            object.__setattr__(self, "_regex", re.compile(self.pattern, re.IGNORECASE))
        except re.error as e:
            raise ValueError(f"privacy rule {self.name!r}: invalid pattern ({e})") from e


@dataclass(frozen=True, slots=True)
class Screened:
    text: str  # redacted text ("" when rejected)
    rejected_by: tuple[str, ...] = ()
    redacted_by: tuple[str, ...] = ()

    @property
    def rejected(self) -> bool:
        return bool(self.rejected_by)


DEFAULT_PRIVACY_RULES: tuple[PrivacyRule, ...] = (
    # credentials -> never stored
    PrivacyRule("private_key", r"-----BEGIN [A-Z ]*PRIVATE KEY-----", PrivacyAction.REJECT),
    PrivacyRule("api_key", r"\b(?:sk|pk|rk)-[A-Za-z0-9_\-]{16,}", PrivacyAction.REJECT),
    PrivacyRule("aws_key", r"\bAKIA[0-9A-Z]{16}\b", PrivacyAction.REJECT),
    PrivacyRule("github_token", r"\bgh[pousr]_[A-Za-z0-9]{30,}\b", PrivacyAction.REJECT),
    PrivacyRule(
        "password",
        r"(?:password|passwd|pwd|secret|token|api[_ -]?key|密码|口令|密钥)\s*(?:is|是|为|[:=：])\s*\S+",
        PrivacyAction.REJECT,
    ),
    # personal identifiers -> redacted
    PrivacyRule("cn_id_card", r"(?<!\d)\d{17}[\dXx](?!\d)", PrivacyAction.REDACT),
    PrivacyRule("cn_phone", r"(?<!\d)1[3-9]\d{9}(?!\d)", PrivacyAction.REDACT),
    PrivacyRule("bank_card", r"(?<!\d)(?:\d[ -]?){15,18}\d(?!\d)", PrivacyAction.REDACT),
    PrivacyRule("email", r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b", PrivacyAction.REDACT),
)


def effective_rules(defaults: Iterable[PrivacyRule], overrides: Iterable[PrivacyRule]) -> tuple[PrivacyRule, ...]:
    """Overrides replace defaults by name; action "off" removes the rule."""
    merged = {r.name: r for r in defaults}
    for r in overrides:
        merged[r.name] = r
    return tuple(r for r in merged.values() if r.action is not PrivacyAction.OFF)


def screen(text: str, rules: Sequence[PrivacyRule]) -> Screened:
    rejected = tuple(r.name for r in rules if r.action is PrivacyAction.REJECT and r._regex.search(text))
    if rejected:
        return Screened("", rejected_by=rejected)
    redacted: list[str] = []
    for r in rules:
        if r.action is PrivacyAction.REDACT and r._regex.search(text):
            text = r._regex.sub(f"[{r.name}]", text)
            redacted.append(r.name)
    return Screened(text, redacted_by=tuple(redacted))
