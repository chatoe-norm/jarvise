"""Headers that pass the dashboard write CSRF guard under TestClient.

TestClient's default host is ``testserver``, so Origin ``http://testserver`` is same-origin.
"""

from __future__ import annotations

TEST_ORIGIN = "http://testserver"


def ops_csrf_headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = {
        "X-Jarvise-Admin": "1",
        "Origin": TEST_ORIGIN,
    }
    if extra:
        headers.update(extra)
    return headers
