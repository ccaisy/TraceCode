"""Chart of accounts: a tree of named accounts with a type."""

from __future__ import annotations

from dataclasses import dataclass

from .errors import AccountError
from .money import fmt_money

TYPES = ("asset", "liability", "equity", "income", "expense")
DEBIT_NORMAL = frozenset({"asset", "expense"})


@dataclass(frozen=True, slots=True)
class Account:
    code: str
    name: str
    type: str
    parent: str | None = None

    def __post_init__(self) -> None:
        if self.type not in TYPES:
            raise AccountError(f"unknown account type {self.type!r} for {self.code}")
        if not self.code or " " in self.code:
            raise AccountError(f"invalid account code {self.code!r}")

    @property
    def debit_normal(self) -> bool:
        return self.type in DEBIT_NORMAL


class Chart:
    def __init__(self) -> None:
        self._accounts: dict[str, Account] = {}

    def add(self, account: Account) -> Account:
        if account.code in self._accounts:
            raise AccountError(f"duplicate account {account.code}")
        if account.parent is not None:
            parent = self.get(account.parent)
            if parent.type != account.type:
                raise AccountError(f"{account.code} ({account.type}) cannot sit under {parent.code} ({parent.type})")
        self._accounts[account.code] = account
        return account

    def get(self, code: str) -> Account:
        try:
            return self._accounts[code]
        except KeyError:
            raise AccountError(f"unknown account {code}") from None

    def __contains__(self, code: object) -> bool:
        return code in self._accounts

    def __len__(self) -> int:
        return len(self._accounts)

    def all(self) -> list[Account]:
        return [self._accounts[c] for c in sorted(self._accounts)]

    def children(self, code: str) -> list[Account]:
        self.get(code)
        return [a for a in self.all() if a.parent == code]

    def path(self, code: str) -> list[str]:
        """Codes from the root down to `code`."""
        chain = [code]
        while (parent := self.get(chain[-1]).parent) is not None:
            if parent in chain:
                raise AccountError(f"cycle at {parent}")
            chain.append(parent)
        return chain[::-1]

    def descendants(self, code: str) -> list[str]:
        out: list[str] = []
        stack = [code]
        while stack:
            current = stack.pop()
            for child in self.children(current):
                out.append(child.code)
                stack.append(child.code)
        return sorted(out)

    def of_type(self, type_: str) -> list[Account]:
        return [a for a in self.all() if a.type == type_]

    def describe(self, code: str) -> str:
        acct = self.get(code)
        return f"{acct.code} {acct.name} [{acct.type}]"

    def label(self, code: str, cents: int) -> str:
        """'1100 Cash: $12.50' - an account with an amount, for statements."""
        return f"{code} {self.get(code).name}: {fmt_money(cents)}"
