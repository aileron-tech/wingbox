"""Persistent Unix-domain socket and optional HTTP/HTTPS daemon transport for Wingbox."""
from __future__ import annotations

import os
import sys

from wingbox_daemon.server import main


def run() -> None:
    sys.exit(main(sys.argv[1:], os.getcwd()))


__all__ = ["main", "run"]
