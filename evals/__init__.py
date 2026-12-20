"""TraceCode evaluation framework (phase 2).

    evals/tasks/*.yaml      task definitions (model.py)
    evals/fixtures/<name>/  initial workspaces, copied per attempt
    evals/hidden/           files injected only when checking (hidden tests)
    evals/results/          run outputs (gitignored)

Entry points: `python -m evals.runner`, `python -m evals.report`, `python -m evals.replay`.
Like `tracecode.bootstrap`, this package is composition code: it may import any
TraceCode adapter, but nothing under `src/tracecode` may import it.
"""

from pathlib import Path

EVALS_DIR = Path(__file__).resolve().parent
TASKS_DIR = EVALS_DIR / "tasks"
FIXTURES_DIR = EVALS_DIR / "fixtures"
HIDDEN_DIR = EVALS_DIR / "hidden"
RESULTS_DIR = EVALS_DIR / "results"
