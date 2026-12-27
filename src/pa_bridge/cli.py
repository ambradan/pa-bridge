"""python -m pa_bridge <connector> <subject>   ->  one envelope as JSON on stdout.

Exit code 0 when the envelope status is ok or not_found (both are answers),
1 otherwise, so a shell loop can tell "no record" from "couldn't ask".
"""

from __future__ import annotations

import argparse
import sys

from .connectors import REGISTRY, run_connector
from .envelope import Status


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="pa_bridge")
    ap.add_argument("connector", choices=sorted(REGISTRY))
    ap.add_argument("subject", help="partita IVA, 'lat,lon', or codice fiscale depending on the connector")
    args = ap.parse_args(argv)
    env = run_connector(REGISTRY[args.connector](), args.subject)
    print(env.to_json(indent=2))
    return 0 if env.status in (Status.OK, Status.NOT_FOUND) else 1


if __name__ == "__main__":
    sys.exit(main())
