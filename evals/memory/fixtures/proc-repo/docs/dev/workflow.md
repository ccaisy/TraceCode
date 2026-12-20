# Development workflow

## Running the tests

Always run the suite with `bash scripts/check.sh`. It puts `src/` on the import
path; a plain `pytest` from the repository root fails with
`ModuleNotFoundError: No module named 'calc'`.

## Releasing

Ask the billing team before tagging a release.
