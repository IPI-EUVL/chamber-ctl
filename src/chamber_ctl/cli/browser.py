"""Open the experiment library without starting chamber-control services."""
from __future__ import annotations

import argparse
import os
from pathlib import Path


def add_parser(subparsers):
    parser = subparsers.add_parser("browse", help="Open the offline experiment browser and analysis tools.")
    parser.add_argument("--type", choices=("exposure", "langmuir"), default="exposure",
                        dest="experiment_type", help="Experiment type shown initially.")
    parser.add_argument("--data-path", help="Library directory; defaults to EUVL_PATH/datasets.")
    parser.set_defaults(func=main)


def data_path(value):
    if value:
        path = Path(value).expanduser()
    elif os.environ.get("EUVL_PATH"):
        path = Path(os.environ["EUVL_PATH"]) / "datasets"
    else:
        raise ValueError("Set EUVL_PATH or provide --data-path to the experiment library.")
    if not (path / "library.sqlite3").is_file():
        raise ValueError(f"No experiment library found at {path}.")
    return path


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
    main()
