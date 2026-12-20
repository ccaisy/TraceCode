import io
from pathlib import Path

from ledger.cli import run

SAMPLE = str(Path(__file__).parent.parent / "data" / "sample.csv")


def call(*argv):
    out = io.StringIO()
    code = run(list(argv), out)
    return code, out.getvalue()


def test_balance():
    code, text = call("balance", SAMPLE, "1100")
    assert code == 0
    assert text.strip() == "1100 Cash [asset]: $11,071.50"


def test_check_and_trial():
    assert call("check", SAMPLE) == (0, "balanced\n")
    code, text = call("trial", SAMPLE)
    assert code == 0 and "TOTAL" in text


def test_income_range():
    code, text = call("income", SAMPLE, "2026-01-01", "2026-01-31")
    assert code == 0
    assert "Net       $1,213.60" in text


def test_errors():
    assert call("balance", "/nonexistent.csv")[0] == 1
    assert call("frobnicate", SAMPLE)[0] == 2
    assert call()[0] == 2
