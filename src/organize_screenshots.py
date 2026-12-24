#!/usr/bin/env python3
"""Sort exported screenshot images into other, quizy, and 5 букв."""

import argparse
import hashlib
import os
import re
import shutil
import sys
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError
import pytesseract
import yaml

CONFIG_PATH = Path(__file__).resolve().parents[1] / "config.yaml"
with CONFIG_PATH.open(encoding="utf-8") as config_file:
    SORTER_CONFIG = yaml.safe_load(config_file) or {}

_configured_categories = SORTER_CONFIG.get("quizy_categories")
if (not isinstance(_configured_categories, list)
        or not _configured_categories
        or not all(isinstance(category, str) and category.strip()
                   for category in _configured_categories)):
    raise ValueError(
        f"config must define a non-empty quizy_categories list: {CONFIG_PATH}")
KNOWN_CATEGORIES = set(_configured_categories)


IMAGE_SUFFIXES = {".bmp", ".gif", ".jpeg", ".jpg", ".png", ".webp"}
DESTINATIONS = ("other", "quizy", "5 букв")
FIVE_LETTERS_PATTERNS = (
    re.compile(r"\b5\s*(?:букв|letters?)\b", re.IGNORECASE),
    re.compile(r"\bпять\s+букв\b", re.IGNORECASE),
    re.compile(r"\bслово\s+из\s+5\s+букв\b", re.IGNORECASE),
    re.compile(r"\bguess\s+the\s+word\b", re.IGNORECASE),
    re.compile(r"\bwordle\b", re.IGNORECASE),
)


def _normalized_text(text):
    lookalikes = str.maketrans({
        "c": "с",
        "n": "п",
        "o": "о",
        "p": "р",
        "t": "т",
    })
    normalized = text.casefold().translate(lookalikes)
    # Keep word separators so "Спортовары" cannot match the "Спорт" category.
    return re.sub(r"[^а-яёa-z0-9]+", " ", normalized).strip()


def _ocr_text(image):
    """Run OCR at a consistent height so exported resolutions are comparable."""
    image = ImageOps.exif_transpose(image).convert("RGB")
    target_height = 1280
    if image.height != target_height:
        width = round(image.width * target_height / image.height)
        image = image.resize((width, target_height), Image.LANCZOS)
    return pytesseract.image_to_string(image, lang="rus+eng", config="--psm 6")


def _has_five_letters_header(image):
    """Detect the game's five adjacent yellow logo tiles near the screen top."""
    image = ImageOps.exif_transpose(image).convert("RGB")
    width, height = image.size
    if width >= height:
        return False

    pixels = image.load()
    header_width = int(width * 0.6)
    header_height = int(height * 0.18)
    minimum_tile_width = max(6, round(width * 0.015))
    maximum_tile_width = round(width * 0.1)
    maximum_gap = max(3, round(width * 0.035))
    minimum_group_width = round(width * 0.12)
    maximum_group_width = round(width * 0.45)
    required_rows = max(5, round(height * 0.004))
    matching_rows = 0

    for y in range(header_height):
        runs = []
        run_start = None
        for x in range(header_width):
            red, green, blue = pixels[x, y]
            yellow = (
                red >= 190 and green >= 120 and blue <= 110
                and red - blue >= 70 and green - blue >= 50)
            if yellow and run_start is None:
                run_start = x
            elif not yellow and run_start is not None:
                run_width = x - run_start
                if minimum_tile_width <= run_width <= maximum_tile_width:
                    runs.append((run_start, x - 1))
                run_start = None
        if run_start is not None:
            run_width = header_width - run_start
            if minimum_tile_width <= run_width <= maximum_tile_width:
                runs.append((run_start, header_width - 1))

        has_five_tiles = False
        for start in range(max(0, len(runs) - 4)):
            group = runs[start:start + 5]
            group_width = group[-1][1] - group[0][0] + 1
            gaps = [
                right[0] - left[1] - 1
                for left, right in zip(group, group[1:])
            ]
            if (group[0][0] <= width * 0.2
                    and group[-1][1] <= width * 0.6
                    and minimum_group_width <= group_width <= maximum_group_width
                    and all(gap <= maximum_gap for gap in gaps)):
                has_five_tiles = True
                break

        matching_rows = matching_rows + 1 if has_five_tiles else 0
        if matching_rows >= required_rows:
            return True
    return False


def verify_five_letters(image, ocr_text=None):
    """Return the distinctive OCR phrase that proves a five-letter screenshot."""
    if image is not None:
        image = ImageOps.exif_transpose(image)
        if image.width >= image.height:
            return None
    if image is not None and _has_five_letters_header(image):
        return "five-tile game logo"
    text = _ocr_text(image) if ocr_text is None else ocr_text
    for pattern in FIVE_LETTERS_PATTERNS:
        match = pattern.search(text)
        if match:
            return match.group(0)
    return None


def classify_screenshot(image, ocr_text=None):
    """Return a destination name using recognizable app text; unknowns stay other."""
    if image is not None:
        image = ImageOps.exif_transpose(image)
        if image.width >= image.height:
            return "other"

    if verify_five_letters(image, ocr_text):
        return "5 букв"

    text = _ocr_text(image) if ocr_text is None else ocr_text
    normalized_text = f" {_normalized_text(text)} "
    if any(f" {_normalized_text(category)} " in normalized_text
           for category in KNOWN_CATEGORIES):
        return "quizy"
    if (" неверно " in normalized_text
            and re.search(r"\bдругой вопрос за 200\b", normalized_text)):
        return "quizy"
    return "other"


def _unique_destination(directory, filename):
    destination = directory / filename
    if not destination.exists():
        return destination

    source = Path(filename)
    suffix = 2
    while True:
        destination = directory / f"{source.stem} ({suffix}){source.suffix}"
        if not destination.exists():
            return destination
        suffix += 1


def _file_hash(path):
    digest = hashlib.sha256()
    with open(path, "rb") as image_file:
        for chunk in iter(lambda: image_file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def organize_screenshots(source_dir, dry_run=False, output_dir=None):
    """Classify images recursively and move or copy them into category folders."""
    root = Path(source_dir).expanduser().resolve()
    if not root.is_dir():
        raise NotADirectoryError(f"Screenshot directory does not exist: {root}")

    output_root = (
        Path(output_dir).expanduser().resolve() if output_dir else root)
    destinations = {name: output_root / name for name in DESTINATIONS}
    copying = output_root != root
    if copying:
        try:
            output_root.relative_to(root)
        except ValueError:
            pass
        else:
            raise ValueError("Output directory must not be inside the source")
    known_hashes = set()
    if copying:
        for destination_dir in destinations.values():
            if destination_dir.is_dir():
                known_hashes.update(
                    _file_hash(path) for path in destination_dir.rglob("*")
                    if path.is_file()
                    and path.suffix.casefold() in IMAGE_SUFFIXES)
    files = sorted(
        path for path in root.rglob("*")
        if path.is_file()
        and path.suffix.casefold() in IMAGE_SUFFIXES
        and (copying or not any(
            part in DESTINATIONS
            for part in path.relative_to(root).parts[:-1]))
    )
    counts = {name: 0 for name in DESTINATIONS}
    failures = 0
    duplicates = 0

    for path in files:
        try:
            file_hash = _file_hash(path) if copying else None
            if file_hash in known_hashes:
                print(f"Already imported, skipping: {path.name}")
                duplicates += 1
                continue
            with Image.open(path) as image:
                category = classify_screenshot(image)
        except (OSError, UnidentifiedImageError) as error:
            print(f"ERROR: cannot read {path}: {error}", file=sys.stderr)
            failures += 1
            continue

        counts[category] += 1
        destination_dir = destinations[category]
        destination = _unique_destination(destination_dir, path.name)
        print(f"{path} -> {category}/{destination.name}")
        if not dry_run:
            destination_dir.mkdir(parents=True, exist_ok=True)
            if copying:
                shutil.copy2(path, destination)
            else:
                shutil.move(str(path), str(destination))
        if file_hash is not None:
            known_hashes.add(file_hash)

    action = "Would organize" if dry_run else "Organized"
    print(f"{action} {sum(counts.values())} images: " + ", ".join(
        f"{name}={counts[name]}" for name in DESTINATIONS)
          + f", already imported={duplicates}")
    return failures


def main():
    parser = argparse.ArgumentParser(
        description="Sort screenshots into type folders using OCR")
    parser.add_argument(
        "--dir", required=True,
        help="Inbox directory containing downloaded/exported images")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Classify files without moving them")
    parser.add_argument(
        "--output-dir",
        help="Category folders to write into; copy files and retain the source")
    args = parser.parse_args()

    try:
        failures = organize_screenshots(
            args.dir, dry_run=args.dry_run, output_dir=args.output_dir)
    except pytesseract.TesseractNotFoundError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    except pytesseract.TesseractError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    except NotADirectoryError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    except ValueError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
