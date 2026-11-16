"""Terminal output helpers that also work when a windowed app has no console."""

import logging
import sys


def safe_print(*values, sep=" ", end="\n", file=None, flush=False):
    """Write to an available stream, falling back to the application logger."""
    stream = file if file is not None else sys.stdout
    text = sep.join(str(value) for value in values) + end
    if stream is None:
        logger = logging.getLogger("istj")
        for line in text.splitlines() or [""]:
            logger.info("%s", line, extra={"source_module": "terminal"})
        return
    encoding = getattr(stream, "encoding", None)
    if encoding:
        try:
            text.encode(encoding)
        except (UnicodeEncodeError, LookupError):
            text = text.encode(encoding, errors="backslashreplace").decode(encoding, errors="replace")
    try:
        stream.write(text)
        if flush:
            stream.flush()
    except (OSError, ValueError, AttributeError):
        # A detached GUI console can invalidate its stream between lookup and
        # write. Keep the diagnostic in the persistent application logger.
        logging.getLogger("istj").info(
            "%s", text.rstrip("\r\n"), extra={"source_module": "terminal"}
        )