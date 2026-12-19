"""ciwf-hello: greets, reports HOME isolation, and fails on unknown options."""

import os
import sys


def main() -> int:
    args = sys.argv[1:]
    if args and args[0].startswith("-") and args[0] != "--home":
        print(f"ciwf-hello: unknown option {args[0]}", file=sys.stderr)
        return 2
    if args == ["--home"]:
        home = os.path.expanduser("~")
        print("home empty" if not os.listdir(home) else "home not empty")
        return 0
    print(f"hello, {args[0] if args else 'world'}")
    return 0
