"""Open the experiment library without starting chamber-control services."""
from __future__ import annotations

import argparse
import sys
from chamber_ctl.config import resolve_library_path


def add_parser(subparsers):
    parser = subparsers.add_parser("browse", help="Open the offline experiment browser and analysis tools.")
    add_arguments(parser)
    parser.set_defaults(func=main)


def add_arguments(parser):
    parser.add_argument("--type", choices=("exposure", "langmuir"), default="exposure",
                        dest="experiment_type", help="Experiment type shown initially.")
    parser.add_argument("--data-path", help="Datasets directory; defaults to EUVL_PATH/datasets or the saved library.")


def data_path(value):
    return resolve_library_path(value)


def launch():
    parser = argparse.ArgumentParser(description=__doc__)
    add_arguments(parser)
    arguments = sys.argv[1:]
    # Keep the older `python -m ...browser browse ...` spelling working too.
    if arguments[:1] == ["browse"]:
        arguments = arguments[1:]
    return main(parser.parse_args(arguments))


def main(args=None):
    if args is None:
        parser = argparse.ArgumentParser(description=__doc__)
        subparsers = parser.add_subparsers(required=True)
        add_parser(subparsers)
        args = parser.parse_args()
    try:
        path = data_path(args.data_path)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    import tkinter as tk
    from chamber_ctl.gui.experiments_gui import ExperimentsGUI

    root = tk.Tk()
    ExperimentsGUI(root, str(path), args.experiment_type)
    root.mainloop()


if __name__ == "__main__":
    launch()
