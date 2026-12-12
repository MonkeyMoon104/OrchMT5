# Contributing to OrchMT5

Thanks for helping improve OrchMT5 (MCP MetaTrader Orchestrator).

## Ground rules

1. Do not commit secrets (`tokens.env`, real webhooks, personal absolute paths in tracked files).
2. Keep public docs free of private project details and machine-specific paths.
3. Prefer small, focused pull requests with a clear problem statement.
4. Keep API tool names stable (`orchestrator_*`) unless a breaking change is intentional and documented.

## Setup

```powershell
git clone https://github.com/MonkeyMoon104/OrchMT5.git
cd OrchMT5
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
copy config\terminals.example.yaml config\terminals.yaml
copy config\tokens.env.example config\tokens.env
$env:PYTHONPATH = "src"
```

## Tests

```powershell
.\.venv\Scripts\python scripts\smoke_test.py
.\.venv\Scripts\python scripts\test_suite_guards_v1613.py
.\.venv\Scripts\python scripts\test_mcp_ready_v1614.py
.\.venv\Scripts\python scripts\test_report_settle_v1615.py
```

## Code layout

- `src/orchestrator/engine.py` - orchestration use-cases
- `src/orchestrator/tester_guards.py` - report parsing and contamination checks
- `src/orchestrator/server.py` - MCP tool definitions
- `src/orchestrator/processctl.py` - Windows process control
- `AGENTS.md` - agent contract (keep aligned with tool behavior)
- `CHANGELOG.md` - user-facing release notes

## Version bumps

When behavior changes in a release-worthy way:

1. Bump `__version__` in `src/orchestrator/__init__.py`
2. Bump `version` in `pyproject.toml` to match
3. Update `CHANGELOG.md`
4. Tag `vX.Y.Z` on `main` after merge
