"""Process exit codes shared by every `qp` entry point (stdlib only, safe for the strategy host)."""

from __future__ import annotations

OK = 0
FAILED = 1
USAGE = 2
OUTCOME_UNKNOWN = 3
UNREACHABLE = 4
REFUSED = 5

LOCK_HELD = 70
OUTER_JOB = 71
BOOT_REFUSED = 72
MANIFEST_MISMATCH = 73
PORT_IN_USE = 74
HOST_PROTOCOL = 75
