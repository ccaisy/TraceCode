"""Exception hierarchy."""


class LedgerError(Exception):
    """Base class of every error raised by this package."""


class MoneyError(LedgerError):
    """An amount could not be parsed or is not valid."""


class DateError(LedgerError):
    """A date could not be parsed."""


class RateError(LedgerError):
    """A currency rate is missing or invalid."""


class AccountError(LedgerError):
    """An account is unknown, duplicated or misplaced in the chart."""


class JournalError(LedgerError):
    """A journal entry is invalid (for example not balanced)."""


class ImportFormatError(LedgerError):
    """An input file has an unexpected format."""

    def __init__(self, message: str, line_no: int | None = None) -> None:
        super().__init__(message if line_no is None else f"line {line_no}: {message}")
        self.line_no = line_no
