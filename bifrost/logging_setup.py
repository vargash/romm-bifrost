"""Structured file-based logging for headless/unattended operation."""

from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path

_LOG_MAX_BYTES = 10 * 1024 * 1024  # 10 MB
_LOG_BACKUP_COUNT = 5
_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
_DATE_FORMAT = "%Y-%m-%dT%H:%M:%S"


_verbose = False


def set_verbose(enabled: bool = True) -> None:
    """Force DEBUG logging for this process (the CLI's -v/--verbose flag)."""
    global _verbose
    _verbose = enabled


def _log_dir() -> Path:
    xdg_data_home = os.environ.get("XDG_DATA_HOME")
    base = (
        Path(xdg_data_home).expanduser()
        if xdg_data_home
        else Path.home() / ".local" / "share"
    )
    return base / "bifrost" / "logs"


def setup_file_logging() -> Path:
    """Configure rotating file logger. Returns the log file path.

    Idempotent: safe to call multiple times per process.
    DEBUG level when -v/--verbose was given (see set_verbose) or BIFROST_DEBUG=1 is set;
    with -v the records are also echoed to stderr.
    """
    log_dir = _log_dir()
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "bifrost.log"

    level = logging.DEBUG if (_verbose or os.environ.get("BIFROST_DEBUG") == "1") else logging.INFO

    logger = logging.getLogger("bifrost")
    if logger.handlers:
        logger.setLevel(level)
        return log_path

    handler = RotatingFileHandler(
        log_path,
        maxBytes=_LOG_MAX_BYTES,
        backupCount=_LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter(_LOG_FORMAT, datefmt=_DATE_FORMAT))

    logger.setLevel(level)
    logger.addHandler(handler)
    if _verbose:
        echo = logging.StreamHandler()
        echo.setLevel(level)
        echo.setFormatter(logging.Formatter(_LOG_FORMAT, datefmt=_DATE_FORMAT))
        logger.addHandler(echo)
    logger.propagate = False

    return log_path
