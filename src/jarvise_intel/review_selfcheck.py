"""Round self-check for hermes-ingest (r7 MED 5).

Run inside the container: `python -m jarvise_intel.review_selfcheck`. It prints one
JSON line (round, contract, the served profile path, the pin, and any problem)
and exits 0 only when the served reviewer profile is the pinned, probed one.
Reads no secret and calls nothing.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path

from jarvise_intel.hermes_profile import REVIEWER_PROFILE_SHA256, served_profile_problems
from jarvise_intel.review_settings import REVIEW_CONTRACT, REVIEWER_ROUND


def report(env: Mapping[str, str] | None = None) -> dict[str, object]:
    source = os.environ if env is None else env
    path = source.get("JARVISE_HERMES_REVIEW_PROFILE_CONFIG", "").strip()
    problems = served_profile_problems(Path(path)) if path else ["profile_config_unset"]
    return {
        "round": REVIEWER_ROUND,
        "contract": REVIEW_CONTRACT,
        "profile_config": path,
        "profile_sha256_pin": REVIEWER_PROFILE_SHA256,
        "problems": problems,
    }


def main(env: Mapping[str, str] | None = None) -> int:
    result = report(env)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["problems"] == [] else 1


if __name__ == "__main__":
    sys.exit(main())
