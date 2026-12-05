"""Run pytest with IPv4/IPv6 socket creation denied (stdlib fallback).

This is a process-local guard, not an OS firewall or a substitute for
pytest-socket in the public CI matrix. AF_UNIX is left available for IPC.
"""
from __future__ import annotations

import socket
import sys


class InternetSocketDenied(socket.socket):
    def __init__(self, family=socket.AF_INET, type=socket.SOCK_STREAM, proto=0, fileno=None):
        # For fileno wrapping, inspect the actual family after construction.
        super().__init__(family=family, type=type, proto=proto, fileno=fileno)
        if self.family in (socket.AF_INET, socket.AF_INET6):
            super().close()
            raise OSError("Internet sockets are disabled in offline pytest")


def main(argv: list[str] | None = None) -> int:
    socket.socket = InternetSocketDenied
    # Modules are imported after the guard is installed, so accidental
    # HTTP requests in tests and dependencies also fail closed.
    import pytest
    return pytest.main(argv or ["-q", "-o", "addopts="])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
