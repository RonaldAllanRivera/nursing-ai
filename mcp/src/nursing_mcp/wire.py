"""Taking the real standard output for the protocol, before anything else can write to it.

Light on purpose: it imports only the standard library, so `python -m nursing_mcp stdio` can take
the wire before any other module is imported.
"""

import os
import sys
from typing import BinaryIO

_wire: BinaryIO | None = None


def claim() -> BinaryIO:
    """Keeps the real standard output for protocol messages and points everything else at
    standard error, from now until the process ends. Idempotent.

    File descriptor 1 is never pointed back at the wire, and `sys.stdout` becomes `sys.stderr`,
    so a `print` anywhere (even an unflushed one, even in a child process) can't reach it.
    """
    global _wire
    if _wire is None:
        sys.stdout.flush()
        duplicate = os.dup(1)
        os.dup2(2, 1)
        sys.stdout = sys.stderr
        _wire = os.fdopen(duplicate, "wb")
    return _wire
