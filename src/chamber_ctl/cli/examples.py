"""Copy the packaged LP quickstart notebook without replacing user work."""
from __future__ import annotations

import argparse
from importlib.resources import files
from pathlib import Path


QUICKSTART_NAME = "LP_Data_Quickstart.ipynb"


def install_quickstart(output: str | Path) -> tuple[Path, bool]:
    """Return the notebook path and whether this call created its initial copy."""
    destination = Path(output).expanduser().resolve() / QUICKSTART_NAME
    if destination.exists():
        return destination, False
    content = files("chamber_ctl").joinpath("examples", QUICKSTART_NAME).read_bytes()
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        with destination.open("xb") as notebook:
            notebook.write(content)
    except FileExistsError:
        # Another setup process or the user created it while we loaded the
        # template. Exclusive creation keeps that file intact too.
        return destination, False
    return destination, True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="Directory for editable example notebooks.")
    args = parser.parse_args(argv)
    try:
        path, created = install_quickstart(args.output)
    except OSError as exc:
        raise SystemExit(f"Cannot install the LP quickstart notebook: {exc}") from exc
    print(f"{'Created' if created else 'Kept existing'} notebook: {path}")


if __name__ == "__main__":
    main()
