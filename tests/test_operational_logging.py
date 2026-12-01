import logging
import logging.handlers
import stat

from hub.log_output import log_output


def test_operational_log_is_private_rotating_and_omits_exception_values(tmp_path):
    reporter = logging.getLogger("hub.tests")
    directory = tmp_path / "logs"
    with log_output(directory):
        handler, = (item for item in logging.getLogger().handlers if isinstance(
            item, logging.handlers.TimedRotatingFileHandler,
        ))
        try:
            raise ValueError("synthetic-secret")
        except ValueError:
            reporter.exception("Storage maintenance failed")
        handler.rolloverAt = 1
        reporter.info("Hub started")
    active = directory / "operations.log"
    rotated, = directory.glob("operations.log.*")
    assert stat.S_IMODE(active.stat().st_mode) == stat.S_IMODE(rotated.stat().st_mode) == 0o600
    assert "Hub started" in active.read_text()
    previous = rotated.read_text()
    assert "Storage maintenance failed" in previous and "ValueError" in previous
    assert "synthetic-secret" not in previous
