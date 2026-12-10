import argparse

from chamber_ctl.cli.acquisition import add_parser as add_acquisition_parser
from chamber_ctl.cli.calibration import add_parser as add_calibration_parser
from chamber_ctl.cli.browser import add_parser as add_browser_parser
from chamber_ctl.cli.client import add_parser as add_client_parser
from chamber_ctl.cli.setup import add_parser as add_setup_parser


def experiments_main(args):
    # The legacy interactive reader requires EUVL_PATH on import. Offline
    # commands with an explicit library path must also work without it.
    from chamber_ctl.cli.experiments import main as run
    return run(args)

def main():
    parser = argparse.ArgumentParser(description="Chamber Control CLI")
    
    subparsers = parser.add_subparsers(dest="command")
    
    exp_parser = subparsers.add_parser("experiments", help="Experiment data reader")
    exp_parser.set_defaults(func=experiments_main)
    add_acquisition_parser(subparsers)
    add_calibration_parser(subparsers)
    add_browser_parser(subparsers)
    add_client_parser(subparsers)
    add_setup_parser(subparsers)

    args = parser.parse_args()
    
    if hasattr(args, "func"):
        args.func(args)
    else:
        parser.print_help()
