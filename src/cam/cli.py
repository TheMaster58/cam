"""`cam` command-line entry point. Commands arrive in Phase 9."""

import sys

from cam import __version__


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args in (["--version"], ["-V"]):
        print(f"cam {__version__}")
        return 0
    print("cam: no commands yet (see IMPLEMENTATION_PLAN.md, Phase 9)", file=sys.stderr)
    return 2
