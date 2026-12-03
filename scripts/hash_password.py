"""Make one LEAD_AGENT_USERS entry: asks for the password (never on the command line) and prints name:role:hash.

    uv run --project api python scripts/hash_password.py anna reviewer
"""

from __future__ import annotations

import getpass
import sys

from lead_agent.auth import ROLES, hash_password


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in ROLES or ":" in argv[0] or "," in argv[0]:
        print(f"usage: hash_password.py <name> <{'|'.join(ROLES)}>", file=sys.stderr)
        return 2
    pw = getpass.getpass("password: ")
    if len(pw) < 12 or pw != getpass.getpass("again: "):
        print("passwords differ, or shorter than 12 characters", file=sys.stderr)
        return 1
    print(f"{argv[0]}:{argv[1]}:{hash_password(pw)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
