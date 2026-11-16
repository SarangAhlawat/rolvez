"""Centralized console + rotating file logging configuration."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path


def setup_logging(level_name: str = "INFO", log_file: Path | None = None) -> None:
    """Configure root logging with structured timestamps to stdout and a rotating log file."""
    level = getattr(logging, level_name.upper(), logging.INFO)
    fmt = "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"
    datefmt = "%Y-%m-%d %H:%M:%S"
    formatter = logging.Formatter(fmt=fmt, datefmt=datefmt)

    root = logging.getLogger()
    root.setLevel(level)

    # Avoid duplicating handlers if called more than once
    if not any(isinstance(h, logging.StreamHandler) and not isinstance(h, RotatingFileHandler) for h in root.handlers):
        stream_h = logging.StreamHandler()
        stream_h.setLevel(level)
        stream_h.setFormatter(formatter)
        root.addHandler(stream_h)

    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        abs_target = str(log_file.resolve())
        if not any(isinstance(h, RotatingFileHandler) and h.baseFilename == abs_target for h in root.handlers):
            file_h = RotatingFileHandler(
                abs_target,
                maxBytes=5 * 1024 * 1024,
                backupCount=5,
                encoding="utf-8",
            )
            file_h.setLevel(level)
            file_h.setFormatter(formatter)
            root.addHandler(file_h)

    # Silence overly verbose third-party loggers while keeping warnings/errors visible
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.INFO)
