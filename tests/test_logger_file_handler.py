"""
The bot logger writes bot.log (the dashboard tails it), but the test suite must not: run on a
dev machine, the tests appended their fixture log lines to the host's /tmp/ikalogs/bot.log
(#50). conftest sets IKABOT_NO_FILE_LOG=1 before any bot module is imported.
"""
import logging
import logging.handlers

import empire_utils


def _file_handlers(log):
    return [h for h in log.handlers if isinstance(h, logging.FileHandler)]


def test_suite_logger_has_no_file_handler():
    assert _file_handlers(logging.getLogger("ikabot")) == []


def test_file_handler_is_added_when_not_disabled(monkeypatch, tmp_path):
    """Production (no IKABOT_NO_FILE_LOG) still gets the rotating bot.log handler."""
    log = logging.getLogger("ikabot")
    saved = list(log.handlers)
    monkeypatch.delenv("IKABOT_NO_FILE_LOG", raising=False)
    monkeypatch.setattr(empire_utils, "LOGS_DIR", str(tmp_path))
    monkeypatch.setattr(empire_utils, "LOG_FILE_PATH", str(tmp_path / "bot.log"))
    log.handlers = []
    try:
        empire_utils._setup_logger()
        fh = _file_handlers(log)
        assert len(fh) == 1
        assert isinstance(fh[0], logging.handlers.RotatingFileHandler)
        assert fh[0].baseFilename == str(tmp_path / "bot.log")
        assert fh[0].level == logging.DEBUG
    finally:
        for h in log.handlers:
            h.close()
        log.handlers = saved
