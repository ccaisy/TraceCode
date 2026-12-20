"""Memory evaluation (phase 3c).

    evals/memory/scenarios/*.yaml   multi-session scenarios (model.py)
    evals/memory/fixtures/<name>/   workspaces for scenarios that need files
    evals/memory/retrieval.yaml     fixed corpus + queries for the offline retrieval benchmark
    evals/results/memory/           run outputs (gitignored, under evals/results)

Entry points:

    python -m evals.memory.runner --variants none,inject,tools,extract-tools,full -k 2   # costs tokens
    python -m evals.memory.retrieval [--embedding local]                                # offline
    python -m evals.memory.report RUN [RUN ...] [--retrieval FILE]
    python -m evals.memory.runner --validate                                            # offline self-check

Like the phase 2 runner this is composition code: it builds the real AgentLoop,
MemoryService, MemoryCurator and SQLite store per attempt.
"""

from pathlib import Path

from .. import RESULTS_DIR

MEMORY_DIR = Path(__file__).resolve().parent
SCENARIOS_DIR = MEMORY_DIR / "scenarios"
MEMORY_FIXTURES_DIR = MEMORY_DIR / "fixtures"
RETRIEVAL_FILE = MEMORY_DIR / "retrieval.yaml"
MEMORY_RESULTS_DIR = RESULTS_DIR / "memory"
