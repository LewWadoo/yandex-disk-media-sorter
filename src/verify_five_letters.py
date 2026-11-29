#!/usr/bin/env python3
"""Verify that images contain explicit OCR evidence of the 5 букв game."""

import argparse
import shutil
import sys
from pathlib import Path

import pytesseract
from PIL import Image, UnidentifiedImageError

from organize_screenshots import (
    IMAGE_SUFFIXES,
    _unique_destination,
    verify_five_letters,
)


def verify_paths(paths, move_unverified_to=None):
    """Report proof for image paths, optionally moving unverified images aside."""
    input_paths = [Path(path).expanduser().resolve() for path in paths]
    images = []
    for path in input_paths:
        if path.is_dir():
            images.extend(
                item for item in sorted(path.rglob("*"))
                if item.is_file() and item.suffix.casefold() in IMAGE_SUFFIXES)
        elif path.is_file() and path.suffix.casefold() in IMAGE_SUFFIXES:
            images.append(path)
        else:
            raise FileNotFoundError(f"Image or directory not found: {path}")

    destination_root = (
        Path(move_unverified_to).expanduser().resolve()
        if move_unverified_to else None)
    if destination_root is not None:
        for path in input_paths:
            if path.is_dir() and (
                    destination_root == path or path in destination_root.parents):
                raise ValueError("Move destination must be outside input directories")
            if path.is_file() and destination_root == path.parent:
                raise ValueError("Move destination must differ from the input directory")

    failed = 0
    for path in images:
        try:
            with Image.open(path) as image:
                proof = verify_five_letters(image)
        except (OSError, UnidentifiedImageError, pytesseract.TesseractError) as error:
            print(f"ERROR: could not verify {path}: {error}", file=sys.stderr)
            failed += 1
            continue

        if proof:
            print(f"VERIFIED: {path} (OCR: {proof})")
            continue

        print(f"NOT VERIFIED: {path}")
        if destination_root is None:
            failed += 1
            continue

        destination = _unique_destination(destination_root, path.name)
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(path), str(destination))
        except OSError as error:
            print(f"ERROR: could not move {path}: {error}", file=sys.stderr)
            failed += 1
        else:
            print(f"Moved unverified image to {destination}")
    return failed


def main():
    parser = argparse.ArgumentParser(
        description="Require explicit OCR evidence before calling an image 5 букв")
    parser.add_argument("paths", nargs="+", help="Images and/or directories to verify")
    parser.add_argument(
        "--move-unverified-to",
        help="Move images without proof to this directory after verification")
    args = parser.parse_args()

    try:
        return 1 if verify_paths(args.paths, args.move_unverified_to) else 0
    except (FileNotFoundError, ValueError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    except pytesseract.TesseractNotFoundError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
