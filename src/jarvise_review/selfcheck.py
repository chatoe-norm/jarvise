"""Round self-check for jobs (r7 MED 5): `python -m jarvise_review.selfcheck`.

Prints the reviewer round and contract this jobs build serves, so the
cutover can tell a round-7 jobs (which expires claims while the reviewer is
off) from an older one. Reads no secret and touches no database.
"""

from __future__ import annotations

import json
import sys

from jarvise_intel.review_settings import REVIEW_CONTRACT, REVIEWER_ROUND


def main() -> int:
    print(json.dumps({"contract": REVIEW_CONTRACT, "round": REVIEWER_ROUND}, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
