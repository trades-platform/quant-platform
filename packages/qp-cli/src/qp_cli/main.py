"""qp console entry point (subcommands are added lazily by later tasks)."""

import argparse
import sys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="qp")
    parser.parse_args(argv)
    return 0


if __name__ == "__main__":
    sys.exit(main())
