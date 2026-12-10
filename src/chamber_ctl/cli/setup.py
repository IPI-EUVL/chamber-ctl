"""Remember the experiment library and optional chamber server for this user."""
from __future__ import annotations

import argparse

from chamber_ctl.config import config_path, load_user_config, resolve_library_path, save_user_config


def add_arguments(parser):
    parser.add_argument("--data-path", help="Datasets directory containing library.sqlite3; omit to choose it in a window.")
    parser.add_argument("--host", help="Optional ECS server hostname or IP address.")
    parser.add_argument("--reuse-existing", action="store_true",
                        help="Keep a valid saved library without opening setup dialogs; choose one if not configured.")


def add_parser(subparsers):
    parser = subparsers.add_parser("setup", help=__doc__)
    add_arguments(parser)
    parser.set_defaults(func=main)


def _choose_settings(args):
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog

    saved = load_user_config()
    root = tk.Tk()
    root.withdraw()
    try:
        initial = saved.get("library_path")
        while True:
            selected = filedialog.askdirectory(parent=root, title="Choose the datasets folder containing library.sqlite3", initialdir=initial, mustexist=True)
            if not selected:
                return None
            try:
                library = resolve_library_path(selected)
                break
            except ValueError as exc:
                messagebox.showerror("Choose an experiment library", str(exc), parent=root)
                initial = selected
        host = args.host
        if host is None:
            host = simpledialog.askstring("Chamber server (optional)", "ECS server hostname or IP address. Leave blank for this computer; offline browsing needs no server.", initialvalue=saved.get("ecs_host", ""), parent=root)
            if host is None:
                return None
            host = host.strip() or "127.0.0.1"
        path = save_user_config(library_path=library, ecs_host=host)
        messagebox.showinfo("Chamber setup complete", f"Experiment library: {library}\n\nYou can now open Chamber Browser or Chamber GUI.", parent=root)
        return path
    finally:
        root.destroy()


def main(args=None):
    if args is None:
        parser = argparse.ArgumentParser(description=__doc__)
        add_arguments(parser)
        args = parser.parse_args()
    try:
        if args.data_path is not None:
            path = save_user_config(library_path=args.data_path, ecs_host=args.host)
        else:
            path = None
            if getattr(args, "reuse_existing", False):
                saved_library = load_user_config().get("library_path")
                if saved_library is not None:
                    try:
                        # An installer update reuses the saved selection even when
                        # a developer shell has another EUVL_PATH configured.
                        resolve_library_path(saved_library)
                    except ValueError:
                        pass  # The saved location moved or has not been configured.
                    else:
                        path = save_user_config(ecs_host=args.host) if args.host is not None else config_path()
            if path is None:
                path = _choose_settings(args)
    except (OSError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
    if path is None:
        raise SystemExit("Setup cancelled. Client settings were not changed.")
    print(f"Client settings ready at {path}")


if __name__ == "__main__":
    main()
