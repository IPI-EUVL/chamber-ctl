"""Launch the central chamber GUI using local client preferences."""
from __future__ import annotations

import argparse

from chamber_ctl.config import configure_process


def add_arguments(parser):
    parser.add_argument("--data-path", help="Datasets directory containing library.sqlite3.")
    parser.add_argument("--host", help="ECS server hostname or IP address.")


def add_parser(subparsers):
    parser = subparsers.add_parser("gui", help=__doc__)
    add_arguments(parser)
    parser.set_defaults(func=main)


def main(args=None):
    if args is None:
        parser = argparse.ArgumentParser(description=__doc__)
        add_arguments(parser)
        args = parser.parse_args()
    try:
        path = configure_process(data_path=args.data_path, host=args.host)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    from chamber_ctl.gui.central import main as launch
    launch(data_path=str(path))


if __name__ == "__main__":
    main()
