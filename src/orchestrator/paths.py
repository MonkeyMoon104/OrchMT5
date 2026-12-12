from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = ROOT / "config"
DATA_DIR = ROOT / "data"
TERMINALS_YAML = CONFIG_DIR / "terminals.yaml"
TERMINALS_EXAMPLE_YAML = CONFIG_DIR / "terminals.example.yaml"
TOKENS_ENV = CONFIG_DIR / "tokens.env"
STATE_JSON = DATA_DIR / "state.json"


def ensure_runtime_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
