# Backend

Install from the repository root with `python -m pip install -e './backend[dev]'` using Python 3.12.

After configuring `.env`, run `python -m app.cli init-db` from the repository root to apply
application migrations and initialize LangGraph checkpoint tables. This command is repeatable.
