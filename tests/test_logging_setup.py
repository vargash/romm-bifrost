from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest

from bifrost import logging_setup


@pytest.fixture
def clean_logger(monkeypatch: pytest.MonkeyPatch) -> Iterator[logging.Logger]:
    monkeypatch.delenv("BIFROST_DEBUG", raising=False)
    logger = logging.getLogger("bifrost")
    saved_handlers, saved_level, saved_propagate = logger.handlers[:], logger.level, logger.propagate
    logger.handlers.clear()
    yield logger
    for handler in logger.handlers:
        handler.close()
    logger.handlers[:] = saved_handlers
    logger.setLevel(saved_level)
    logger.propagate = saved_propagate
    logging_setup.set_verbose(False)


def test_default_level_is_info_without_stderr_echo(clean_logger: logging.Logger) -> None:
    logging_setup.set_verbose(False)
    logging_setup.setup_file_logging()

    assert clean_logger.level == logging.INFO
    assert [type(h) for h in clean_logger.handlers] == [
        logging_setup.RotatingFileHandler
    ]


def test_verbose_sets_debug_and_echoes_to_stderr(clean_logger: logging.Logger) -> None:
    logging_setup.set_verbose(True)
    logging_setup.setup_file_logging()

    assert clean_logger.level == logging.DEBUG
    assert any(
        type(h) is logging.StreamHandler for h in clean_logger.handlers
    )
