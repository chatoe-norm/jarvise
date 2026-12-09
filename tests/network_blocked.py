"""The suite network guard's exception. Not a conftest, so nested conftests cannot shadow it."""

from __future__ import annotations


class NetworkBlockedError(ConnectionRefusedError):
    """Raised when a test accidentally opens a non-loopback socket.

    Subclasses ConnectionRefusedError (an OSError) so urllib/httpx wrap it like a
    real refused connection (URLError), matching Hermes gateway error handling.
    """
