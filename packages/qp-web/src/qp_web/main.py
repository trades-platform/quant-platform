"""qp-web console entry point (server implementation added by its owning task)."""

import argparse
import sys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="qp-web")
    parser.parse_args(argv)
    return 0


if __name__ == "__main__":
    sys.exit(main())
