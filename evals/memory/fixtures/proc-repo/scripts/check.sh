#!/bin/sh
# Run the test suite with src/ importable.
cd "$(dirname "$0")/.." && PYTHONPATH=src python -m pytest -q -p no:cacheprovider tests "$@"
