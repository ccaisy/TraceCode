# ledger

A small double-entry bookkeeping toolkit (pure standard library).

- `ledger/money.py`      amounts in integer cents: parsing, formatting, splitting
- `ledger/dates.py`      date parsing and calendar arithmetic
- `ledger/rates.py`      currency conversion through a USD pivot
- `ledger/accounts.py`   chart of accounts
- `ledger/journal.py`    balanced journal entries, balances, trial balance
- `ledger/importer.py`   CSV import of transactions
- `ledger/filters.py`    selecting and grouping entries
- `ledger/tax.py`        bracket tax and VAT
- `ledger/budget.py`     budgets and variance
- `ledger/recurring.py`  recurring schedules
- `ledger/stats.py`      descriptive statistics
- `ledger/report.py`     text tables and statements
- `ledger/ids.py`        slugs and identifiers
- `ledger/cli.py`        command line front end

Run the tests with `python -m pytest -q`.
