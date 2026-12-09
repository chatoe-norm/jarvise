"""Reader-directory fixture for the account snapshot tests."""

from __future__ import annotations

import stat
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest


def _under_temp(path: Path) -> bool:
    try:
        resolved = path.resolve()
        root = Path(tempfile.gettempdir()).resolve()
    except OSError:
        return False
    return resolved == root or root in resolved.parents


@pytest.fixture(autouse=True)
def _snapshot_reader_directory_not_writable(request: pytest.FixtureRequest) -> Iterator[None]:
    """Present snapshot directories as not writable while the reader runs.

    The reader refuses a directory its own credentials can write. Tests that
    assert that refusal are marked ``raw_reader`` and call the real loader.
    """
    if request.node.get_closest_marker("raw_reader"):
        yield
        return
    import jarvise_trader.account_snapshot as snapshot

    real = snapshot.load_account_context

    def _wrapped(directory: object, settings: object, now_ms: object = None) -> object:
        path = None
        original = None
        if isinstance(directory, (str, Path)):
            candidate = Path(directory)
            try:
                if candidate.is_dir() and _under_temp(candidate):
                    path = candidate
                    original = stat.S_IMODE(path.stat().st_mode)
                    path.chmod(original & ~0o222)
            except OSError:
                path = None
        try:
            return real(directory, settings, now_ms)
        finally:
            if path is not None and original is not None:
                try:
                    path.chmod(original)
                except OSError:
                    pass

    patched: list[object] = []
    for module in list(sys.modules.values()):
        if getattr(module, "load_account_context", None) is real:
            module.load_account_context = _wrapped
            patched.append(module)
    try:
        yield
    finally:
        for module in patched:
            if getattr(module, "load_account_context", None) is _wrapped:
                module.load_account_context = real
