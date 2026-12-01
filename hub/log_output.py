"""Private rotating operational logs for the local Hub."""

from contextlib import contextmanager
from copy import copy
import logging
from logging.handlers import TimedRotatingFileHandler
import os
from pathlib import Path


class _OperationalFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        safe = copy(record)
        safe.exc_text = None
        safe.stack_info = None
        return super().format(safe)

    def formatException(self, exc_info) -> str:
        # Exception text can contain user filenames or input values.
        return exc_info[0].__name__


class _PrivateDailyLog(TimedRotatingFileHandler):
    def _open(self):
        def private_file(name: str, flags: int) -> int:
            fd = os.open(name, flags | os.O_NOFOLLOW, 0o600)
            try:
                os.fchmod(fd, 0o600)
            except BaseException:
                os.close(fd)
                raise
            return fd

        return open(self.baseFilename, self.mode, encoding=self.encoding, errors=self.errors, opener=private_file)


@contextmanager
def log_output(directory: Path | None):
    if directory is None:
        yield
        return
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    handler = _PrivateDailyLog(
        directory / "operations.log", when="midnight", backupCount=7, encoding="utf-8",
    )
    handler.setFormatter(_OperationalFormatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root = logging.getLogger()
    level = root.level
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    try:
        yield
    finally:
        root.removeHandler(handler)
        root.setLevel(level)
        handler.close()
