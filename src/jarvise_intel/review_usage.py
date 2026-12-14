"""Token counts from one Hermes run's usage. Shared by hermes-ingest and jobs.

Hermes v0.23.4 run usage names the split ``input_tokens``/``output_tokens``.
OpenAI-style payloads name it ``prompt_tokens``/``completion_tokens``. Both are
read, so a renamed field cannot switch the per-run cap or the token estimate off.
"""

from __future__ import annotations

from collections.abc import Mapping

_INPUT_KEYS = ("input_tokens", "prompt_tokens")
_OUTPUT_KEYS = ("output_tokens", "completion_tokens")


def _count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _first(usage: Mapping[str, object], names: tuple[str, ...]) -> int | None:
    for name in names:
        number = _count(usage.get(name))
        if number is not None:
            return number
    return None


def token_counts(usage: object) -> tuple[int | None, int | None, int | None]:
    """``(input, output, total)``. A missing or bad count is None."""
    if not isinstance(usage, Mapping):
        return None, None, None
    return _first(usage, _INPUT_KEYS), _first(usage, _OUTPUT_KEYS), _count(usage.get("total_tokens"))


def run_tokens(usage: object) -> int:
    """The larger of total_tokens and input plus output. Bad values count as 0."""
    incoming, outgoing, total = token_counts(usage)
    return max(total or 0, (incoming or 0) + (outgoing or 0))
