"""structlog JSON logging setup (Wave D)."""
from __future__ import annotations

import logging
import os
from pathlib import Path

try:
    import structlog
except Exception:  # pragma: no cover
    structlog = None  # type: ignore


def configure_logging(log_dir: Path | None = None) -> None:
    level = getattr(logging, (os.getenv("ORCH_LOG_LEVEL") or "INFO").upper(), logging.INFO)
    logging.basicConfig(level=level, format="%(message)s")
    if structlog is None:
        return
    processors = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        structlog.processors.JSONRenderer(),
    ]
    structlog.configure(
        processors=processors,
        wrapper_class=structlog.make_filtering_bound_logger(level),
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=True,
    )
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        path = log_dir / "orchmt5.jsonl"
        handler = logging.FileHandler(path, encoding="utf-8")
        handler.setLevel(level)
        logging.getLogger().addHandler(handler)


def get_logger(name: str = "orchmt5"):
    if structlog is None:
        return logging.getLogger(name)
    return structlog.get_logger(name)
