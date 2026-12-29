#!/usr/bin/env python3
"""Prepare the image datasets of deployments that train on images."""

import argparse
import subprocess
import sys

from configlib import ROOT, deployment_kind, load_yaml, resolve_path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--testbed", required=True)
    parser.add_argument("--config-dir")
    parser.add_argument("action", choices=("generate", "check", "show"))
    args = parser.parse_args()

    if deployment_kind(load_yaml(resolve_path(args.testbed))) == "integrated-hierarchical":
        print("The replayed traffic is part of the config set; config-create generates it.")
        return 0

    interpreter = ROOT / "ML" / "PyMTLF" / ".venv" / "bin" / "python"
    if not interpreter.is_file():
        print(
            "ERROR: PyMTLF project environment is missing: {}".format(interpreter),
            file=sys.stderr,
        )
        return 1
    command = [
        str(interpreter),
        str(ROOT / "scripts" / "host" / "image_dataset.py"),
        "--testbed",
        args.testbed,
    ]
    if args.config_dir:
        command.extend(["--config-dir", args.config_dir])
    command.append(args.action)
    return subprocess.run(command, check=False).returncode


if __name__ == "__main__":
    sys.exit(main())
