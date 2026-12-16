"""SkyNet command line entry point."""

from __future__ import annotations

import argparse
from typing import NoReturn

from skynet_agent import __version__


def main(argv: list[str] | None = None) -> int:
    """Run the `skynet` command."""
    parser = argparse.ArgumentParser(
        prog="skynet",
        description="SkyNet local-first structured desktop agent",
    )
    parser.add_argument("--version", action="version", version=__version__)
    parser.parse_args(argv)
    return 0


def run() -> NoReturn:
    raise SystemExit(main())


if __name__ == "__main__":
    run()
