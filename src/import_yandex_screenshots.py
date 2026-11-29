#!/usr/bin/env python3
"""One-shot, read-only Yandex Disk screenshot import via rclone."""

import argparse
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath

import pytesseract

from organize_screenshots import IMAGE_SUFFIXES, organize_screenshots


def _validate_remote_dir(remote_dir):
    remote_name, separator, remote_path = remote_dir.partition(":")
    path = PurePosixPath(remote_path)
    if (not separator or not remote_name.strip() or not path.parts
            or path == PurePosixPath("/")
            or ".." in path.parts):
        raise ValueError(
            "--remote-dir must name a folder below a configured rclone "
            "remote, for example yandex:/Screenshots")


def import_screenshots(remote_dir, output_dir, rclone="rclone", dry_run=False):
    """Copy remote images to temporary storage, then categorize local copies."""
    _validate_remote_dir(remote_dir)
    include_args = [
        argument
        for suffix in sorted(
            IMAGE_SUFFIXES | {suffix.upper() for suffix in IMAGE_SUFFIXES})
        for argument in ("--include", f"*{suffix}")
    ]

    with tempfile.TemporaryDirectory(prefix="quizy-yandex-import-") as temp_dir:
        command = [
            rclone, "copy", remote_dir, temp_dir, "--progress", *include_args,
        ]
        print("Copying supported images from Yandex Disk to temporary storage.")
        subprocess.run(command, check=True)
        return organize_screenshots(
            temp_dir, output_dir=output_dir, dry_run=dry_run)


def main():
    parser = argparse.ArgumentParser(
        description=(
            "Manually copy images from a Yandex Disk folder, sort them, "
            "and keep all cloud files unchanged"))
    parser.add_argument(
        "--remote-dir", required=True,
        help=(
            "Folder on a configured rclone remote, e.g. "
            "yandex:/Screenshots; the remote root is not accepted"))
    parser.add_argument(
        "--dir", default="~/Pictures/Screenshots/unprocessed",
        help="Local destination containing the category folders")
    parser.add_argument(
        "--rclone", default="rclone",
        help="rclone executable (default: rclone)")
    parser.add_argument(
        "--dry-run", action="store_true",
        help=(
            "Download to temporary storage and classify, without writing "
            "to the local category folders"))
    args = parser.parse_args()

    try:
        failures = import_screenshots(
            args.remote_dir, args.dir, rclone=args.rclone,
            dry_run=args.dry_run)
    except ValueError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    except FileNotFoundError as error:
        print(f"ERROR: rclone executable not found: {error}", file=sys.stderr)
        return 2
    except subprocess.CalledProcessError as error:
        print(
            f"ERROR: rclone copy failed with exit status {error.returncode}",
            file=sys.stderr)
        return 2
    except NotADirectoryError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    except pytesseract.TesseractNotFoundError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    except pytesseract.TesseractError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
