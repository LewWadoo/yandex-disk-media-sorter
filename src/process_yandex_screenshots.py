#!/usr/bin/env python3
"""Import Yandex images, organize screenshots, and process Quizy questions."""

import argparse
from contextlib import nullcontext
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import date, datetime
from pathlib import Path, PurePosixPath

import pytesseract
from PIL import Image, ImageOps, UnidentifiedImageError

DEFAULT_EXTRACTOR_SRC = (
    Path(__file__).resolve().parents[2] / "quizy-extractor" / "src")
EXTRACTOR_SRC = Path(os.environ.get(
    "QUIZY_EXTRACTOR_SRC", str(DEFAULT_EXTRACTOR_SRC))).expanduser().resolve()
if not EXTRACTOR_SRC.is_dir():
    raise FileNotFoundError(
        "Quizy extractor source directory not found; set "
        f"QUIZY_EXTRACTOR_SRC to its src directory: {EXTRACTOR_SRC}")
sys.path.append(str(EXTRACTOR_SRC))

from extract_quiz import (
    DEFAULT_IMG_DIR,
    DEFAULT_ORG_FILE,
    LAYOUT,
    default_ledger_path,
    extract_full_text,
    load_ledger,
    normalize_question,
    repo_root,
    sort_added_questions,
    validate_category,
)
from import_yandex_screenshots import _validate_remote_dir
from organize_screenshots import (
    IMAGE_SUFFIXES,
    _file_hash,
    _unique_destination,
    classify_screenshot,
    verify_five_letters,
)


SCREENSHOT_SUFFIXES = {".jpg", ".jpeg", ".png"}
CAPTURE_DATE_PATTERN = re.compile(r"(?<!\d)(20\d{2})[-_](\d{2})[-_](\d{2})(?!\d)")
COMPACT_CAPTURE_DATE_PATTERN = re.compile(r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)")
VIDEO_SUFFIXES = {
    ".3gp", ".avi", ".m4v", ".mkv", ".mov", ".mp4", ".mpeg", ".mpg",
    ".webm", ".wmv",
}
LEGACY_CATEGORY_DIRS = {
    "quizy": Path("quizy") / "unprocessed",
    "5 letters": Path("5 букв"),
    "5 букв": Path("5 букв"),
    "other": Path("other"),
}


def _remote_media(remote_dir, rclone):
    result = subprocess.run(
        [rclone, "lsjson", remote_dir, "--recursive", "--files-only",
         "--hash", "--hash-type", "md5"],
        check=True, capture_output=True, text=True)
    entries = json.loads(result.stdout)
    if not isinstance(entries, list):
        raise ValueError("rclone returned an unexpected file listing")

    media = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("rclone returned an invalid file listing entry")
        relative = entry.get("Path")
        if not isinstance(relative, str):
            raise ValueError("rclone returned a file without a relative path")
        path = PurePosixPath(relative)
        if path.is_absolute() or ".." in path.parts or not path.parts:
            raise ValueError(f"unsafe relative path from rclone: {relative}")
        suffix = path.suffix.casefold()
        if suffix not in IMAGE_SUFFIXES | VIDEO_SUFFIXES:
            continue
        size = entry.get("Size")
        if not isinstance(size, int) or size < 0:
            raise ValueError(f"rclone returned an invalid size for {relative}")
        hashes = entry.get("Hashes") or {}
        md5 = hashes.get("md5") if isinstance(hashes, dict) else None
        if md5 is not None and (
                not isinstance(md5, str)
                or not re.fullmatch(r"[0-9a-fA-F]{32}", md5)):
            raise ValueError(f"rclone returned an invalid MD5 for {relative}")
        media.append({
            "path": path, "size": size, "suffix": suffix,
            "md5": md5.lower() if md5 else None,
        })
    return sorted(media, key=lambda item: str(item["path"]))


def _file_md5(path):
    digest = hashlib.md5(usedforsecurity=False)
    with open(path, "rb") as media_file:
        for chunk in iter(lambda: media_file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _build_md5_index(roots):
    index = {}
    suffixes = IMAGE_SUFFIXES | VIDEO_SUFFIXES
    for root in roots:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path.suffix.casefold() not in suffixes:
                continue
            key = (path.stat().st_size, _file_md5(path))
            index.setdefault(key, path)
    return index


def _select_download_items(items, local_hashes):
    representatives = {}
    downloads = []
    for item in items:
        md5 = item.get("md5")
        key = (item["size"], md5) if md5 else None
        if key is not None and key in local_hashes:
            item["existing_local"] = local_hashes[key]
        elif key is not None and key in representatives:
            item["duplicate_of"] = representatives[key]
        else:
            downloads.append(item)
            if key is not None:
                representatives[key] = item
    return downloads


def _copy_remote_media(remote_dir, media, destination, rclone, transfers):
    list_file = destination.parent / "rclone-files-from.txt"
    list_file.write_text(
        "".join(f"{item['path']}\n" for item in media), encoding="utf-8")
    subprocess.run(
        [rclone, "copy", remote_dir, str(destination),
         "--files-from-raw", str(list_file),
         "--transfers", str(transfers)],
        check=True)
    staged = {}
    for item in media:
        relative = item["path"]
        local_path = destination.joinpath(*relative.parts)
        if not local_path.is_file() or local_path.stat().st_size != item["size"]:
            raise RuntimeError(
                f"Downloaded file did not match remote metadata: {relative}")
        if item.get("md5") and _file_md5(local_path) != item["md5"]:
            raise RuntimeError(
                f"Downloaded file did not match the remote MD5: {relative}")
        staged[str(relative)] = local_path
    return staged


def _source_is_screenshots(remote_dir):
    _, _, remote_path = remote_dir.partition(":")
    return any(
        marker in part.casefold()
        for part in PurePosixPath(remote_path).parts
        for marker in ("screenshot", "скриншот"))


def _screenshot_device(image):
    exif = image.getexif()
    metadata = " ".join(
        str(exif.get(tag, "")) for tag in (271, 272, 305)).casefold()
    if "cubot_p60" in metadata:
        return "Cubot P60"
    if ("galaxy tab a7 lite" in metadata
            or re.search(r"(?<![a-z0-9])(?:sm[-_ ]?)?t22[057](?!\d)", metadata)):
        return "Samsung Galaxy Tab A7 Lite"
    return None


def _is_screenshot(image, filename="", source_is_screenshots=False, device=None):
    exif = image.getexif()
    software = str(exif.get(305, "")).casefold()
    if (source_is_screenshots
            or "screenshot" in software
            or "screen capture" in software
            or any(marker in Path(filename).name.casefold()
                   for marker in ("screenshot", "скриншот"))):
        return True

    native_screen_sizes = {
        "Cubot P60": {(720, 1600), (1600, 720)},
        "Samsung Galaxy Tab A7 Lite": {(800, 1340), (1340, 800)},
    }
    return (
        device in native_screen_sizes
        and ImageOps.exif_transpose(image).size in native_screen_sizes[device])


def _capture_date(relative_path, image=None):
    name = Path(relative_path).name
    for pattern in (CAPTURE_DATE_PATTERN, COMPACT_CAPTURE_DATE_PATTERN):
        match = pattern.search(name)
        if match:
            try:
                return date(*(int(part) for part in match.groups()))
            except ValueError:
                pass

    if image is not None:
        exif = image.getexif()
        for tag in (36867, 36868, 306):
            value = exif.get(tag)
            if not value:
                continue
            try:
                return datetime.strptime(str(value)[:10], "%Y:%m:%d").date()
            except ValueError:
                continue
    return None


def _copy_verified(source, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        dir=destination.parent, prefix=f".{destination.name}.",
        suffix=".part", delete=False)
    temporary = Path(handle.name)
    handle.close()
    try:
        shutil.copy2(source, temporary)
        if (_file_hash(source) != _file_hash(temporary)
                or source.stat().st_size != temporary.stat().st_size):
            raise RuntimeError(f"Local copy verification failed: {destination}")
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def _copy_to_inbox(source, relative, inbox):
    destination = inbox.joinpath(*relative.parts)
    if destination.exists():
        if _file_hash(source) == _file_hash(destination):
            return destination
        destination = _unique_destination(destination.parent, destination.name)
    _copy_verified(source, destination)
    return destination


def _build_hash_index(root, suffixes=IMAGE_SUFFIXES):
    index = {}
    if root.is_dir():
        for path in root.rglob("*"):
            if path.is_file() and path.suffix.casefold() in suffixes:
                index.setdefault(_file_hash(path), path)
    return index


def _indexed_destination(root, source, indexes):
    if root not in indexes:
        indexes[root] = _build_hash_index(root)
    return indexes[root].get(_file_hash(source))


def _screenshot_category_root(screenshot_root, category, device=None):
    """Return a shared category path, independent of the source device.

    DEVICE is accepted for compatibility with callers from older versions.
    """
    if category == "quizy":
        return screenshot_root / "quizy" / "unprocessed"
    if category == "5 букв":
        return screenshot_root / "5 букв"
    return screenshot_root / "other"


def _persist_classified_image(
        source, screenshot_root, category, indexes, device=None, dry_run=False):
    target_root = _screenshot_category_root(screenshot_root, category)

    duplicate = _indexed_destination(target_root, source, indexes)
    if duplicate is not None:
        return duplicate

    destination = _unique_destination(target_root, source.name)
    if not dry_run:
        _copy_verified(source, destination)
        indexes[target_root][_file_hash(source)] = destination
    return destination


def _org_image_status(org_file):
    if not org_file.is_file():
        return {}
    text = org_file.read_text(encoding="utf-8")
    statuses = {}
    for match in re.finditer(r"(?m)^\*\* (.+)$", text):
        next_entry = re.search(r"(?m)^\*\* ", text[match.end():])
        end = match.end() + next_entry.start() if next_entry else len(text)
        body = text[match.end():end]
        id_match = re.search(r"(?m)^:ID:\s*(\S+)", body)
        image_match = re.search(r"(?m)^:IMAGE_LINK:\s*(\S+)", body)
        if id_match:
            statuses[id_match.group(1)] = bool(
                image_match and image_match.group(1).casefold() != "nil")
    return statuses


def _org_question_status(org_file):
    if not org_file.is_file():
        return {}
    text = org_file.read_text(encoding="utf-8")
    statuses = {}
    for match in re.finditer(r"(?m)^\*\* (.+)$", text):
        next_entry = re.search(r"(?m)^\*\* ", text[match.end():])
        end = match.end() + next_entry.start() if next_entry else len(text)
        body = text[match.end():end]
        image_match = re.search(r"(?m)^:IMAGE_LINK:\s*(\S+)", body)
        statuses[normalize_question(match.group(1))] = bool(
            image_match and image_match.group(1).casefold() != "nil")
    return statuses


def _org_question_catalog(org_file):
    if not org_file.is_file():
        return {}
    text = org_file.read_text(encoding="utf-8")
    catalog = {}
    for match in re.finditer(r"(?m)^\*\* (.+)$", text):
        next_entry = re.search(r"(?m)^\*\* ", text[match.end():])
        end = match.end() + next_entry.start() if next_entry else len(text)
        body = text[match.end():end]
        category_match = re.search(r"(?m)^:CATEGORY:\s*(.*?)\s*$", body)
        if category_match:
            category = category_match.group(1)
            catalog.setdefault(category, set()).add(
                normalize_question(match.group(1)))
    return catalog


def _ocr_question_matches_catalog(source, catalog):
    try:
        with Image.open(source) as image:
            expected_size = (LAYOUT["width"], LAYOUT["height"])
            if image.size != expected_size:
                image = image.resize(expected_size, Image.Resampling.LANCZOS)
            text = extract_full_text(image)
    except (OSError, UnidentifiedImageError, pytesseract.TesseractError) as error:
        print(f"WARNING: could not check duplicate question in {source}: {error}",
              file=sys.stderr)
        return False

    category = validate_category(text)
    titles = catalog.get(category, ())
    if not titles:
        return False

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    category_index = next(
        (index for index, line in enumerate(lines)
         if validate_category(line) == category),
        -1)
    if category_index < 0:
        return False

    candidates = set()
    for start in range(category_index + 1, len(lines)):
        for end in range(start + 1, min(len(lines), start + 5) + 1):
            candidate = normalize_question(
                " ".join(lines[start:end]).lstrip("0123456789 .,:;|-"))
            if len(candidate) >= 20:
                candidates.add(candidate)

    return any(
        candidate == title
        or SequenceMatcher(None, candidate, title).ratio() >= 0.9
        for candidate in candidates
        for title in titles)


def _processed_destination(path, ledger, org_images, org_questions=None):
    record = ledger.get(path.name, {})
    if record.get("status") not in ("extracted", "duplicate"):
        return None
    question_id = record.get("id")
    has_image = org_images.get(question_id)
    if has_image is None:
        question = normalize_question(record.get("question", ""))
        has_image = (org_questions or {}).get(question, False)
    image_folder = "with images" if has_image else "without images"
    return Path("quizy") / "processed" / image_folder


def _move_verified(
        source, target_root, relative_path, indexes, dry_run=False):
    target = target_root.joinpath(*relative_path.parts)
    digest = _file_hash(source)
    duplicate = _indexed_destination(target_root, source, indexes)
    if duplicate is not None:
        if not dry_run:
            source.unlink()
        return duplicate
    if target.exists():
        target = _unique_destination(target.parent, target.name)
    if not dry_run:
        _copy_verified(source, target)
        source.unlink()
        indexes[target_root][digest] = target
    return target


def migrate_legacy_screenshots(
        screenshot_root, pictures_root, ledger, org_images, dry_run=False):
    """Consolidate prior intake folders without touching unrelated Pictures."""
    screenshot_root = Path(screenshot_root)
    pictures_root = Path(pictures_root)
    moves = []
    failures = 0
    hash_indexes = {}

    def add_tree(
            source_root, target_relative, preserve_tree=True, recursive=True):
        if not source_root.is_dir():
            return
        candidates = source_root.rglob("*") if recursive else source_root.iterdir()
        for source in sorted(candidates):
            if not source.is_file() or source.suffix.casefold() not in IMAGE_SUFFIXES:
                continue
            relative = source.relative_to(source_root) if preserve_tree else Path(source.name)
            target = Path(target_relative)
            if str(target) == "quizy/processed":
                target = _processed_destination(source, ledger, org_images)
                if target is None:
                    target = Path("quizy") / "unprocessed"
            moves.append((source, target, relative))

    add_tree(
        screenshot_root / "unprocessed" / "quizy",
        LEGACY_CATEGORY_DIRS["quizy"])
    add_tree(
        screenshot_root / "unprocessed" / "other",
        LEGACY_CATEGORY_DIRS["other"])
    add_tree(
        screenshot_root / "unprocessed" / "5 letters",
        LEGACY_CATEGORY_DIRS["5 letters"])
    add_tree(
        screenshot_root / "unprocessed" / "5 букв",
        LEGACY_CATEGORY_DIRS["5 букв"])
    add_tree(screenshot_root / "Квизи" / "processed", "quizy/processed")
    add_tree(
        screenshot_root / "Квизи", "quizy/unprocessed", recursive=False)
    add_tree(pictures_root / "5 букв", "5 букв")

    for source in sorted(screenshot_root.iterdir()) if screenshot_root.is_dir() else ():
        if not source.is_file() or source.suffix.casefold() not in IMAGE_SUFFIXES:
            continue
        try:
            with Image.open(source) as image:
                category = classify_screenshot(image)
            target = LEGACY_CATEGORY_DIRS[category]
            moves.append((source, target, Path(source.name)))
        except (OSError, UnidentifiedImageError, pytesseract.TesseractError) as error:
            print(f"ERROR: cannot classify legacy screenshot {source}: {error}",
                  file=sys.stderr)
            failures += 1

    counts = {}
    for source, target, relative in moves:
        if target == Path("5 букв"):
            try:
                with Image.open(source) as image:
                    if not verify_five_letters(image):
                        target = Path("other")
                        print(
                            f"Not verified as 5 букв; routing to other: {source}")
            except (OSError, UnidentifiedImageError,
                    pytesseract.TesseractError) as error:
                print(f"ERROR: cannot verify five-letter screenshot {source}: "
                      f"{error}", file=sys.stderr)
                failures += 1
                continue
        target_root = screenshot_root.joinpath(*target.parts)
        counts[str(target)] = counts.get(str(target), 0) + 1
        try:
            _move_verified(
                source, target_root, relative, hash_indexes,
                dry_run=dry_run)
        except OSError as error:
            print(f"ERROR: could not organize {source}: {error}", file=sys.stderr)
            failures += 1

    if counts:
        print("Legacy screenshot organization: " + ", ".join(
            f"{path}={count}" for path, count in sorted(counts.items())))
    if not dry_run:
        legacy_dirs = (
            screenshot_root / "unprocessed" / "quizy",
            screenshot_root / "unprocessed" / "other",
            screenshot_root / "unprocessed" / "5 letters",
            screenshot_root / "unprocessed" / "5 букв",
            screenshot_root / "unprocessed",
            screenshot_root / "Квизи" / "processed",
            screenshot_root / "Квизи",
            pictures_root / "5 букв",
        )
        for directory in legacy_dirs:
            if directory.is_dir():
                try:
                    directory.rmdir()
                except OSError:
                    pass
    return failures


def consolidate_device_screenshots(screenshot_root, dry_run=False):
    """Move device-specific category folders into shared category trees."""
    screenshot_root = Path(screenshot_root)
    if not screenshot_root.is_dir():
        return 0

    indexes = {}
    failures = 0
    counts = {}
    categories = {
        "5 букв": screenshot_root / "5 букв",
        "other": screenshot_root / "other",
        "quizy": screenshot_root / "quizy",
    }
    reserved_roots = {
        "5 букв", "other", "quizy", "inbox", "undated", "unprocessed",
        "Квизи",
    }

    for device_root in sorted(screenshot_root.iterdir()):
        if (not device_root.is_dir()
                or device_root.name in reserved_roots):
            continue
        for category, target_root in categories.items():
            source_root = device_root / category
            if not source_root.is_dir():
                continue
            for source in sorted(source_root.rglob("*")):
                if (not source.is_file()
                        or source.suffix.casefold() not in IMAGE_SUFFIXES):
                    continue
                try:
                    relative = source.relative_to(source_root)
                    target = _move_verified(
                        source, target_root, relative, indexes,
                        dry_run=dry_run)
                    counts[category] = counts.get(category, 0) + 1
                    print(
                        f"{'Would consolidate' if dry_run else 'Consolidated'} "
                        f"{category} screenshot: {source} -> {target}")
                except OSError as error:
                    print(f"ERROR: could not consolidate {source}: {error}",
                          file=sys.stderr)
                    failures += 1

            if not dry_run:
                directories = [
                    path for path in source_root.rglob("*") if path.is_dir()
                ] + [source_root]
                for directory in sorted(
                        directories,
                        key=lambda path: len(path.parts),
                        reverse=True):
                    try:
                        directory.rmdir()
                    except OSError:
                        pass
        if not dry_run:
            try:
                device_root.rmdir()
            except OSError:
                pass

    if counts:
        print("Consolidated device-specific screenshots: " + ", ".join(
            f"{category}={count}" for category, count in sorted(counts.items())))
    return failures


def consolidate_device_quizy(screenshot_root, dry_run=False):
    """Backward-compatible alias for device screenshot consolidation."""
    return consolidate_device_screenshots(screenshot_root, dry_run=dry_run)


def _sort_screenshot_inbox(screenshot_root, dry_run=False):
    inbox = screenshot_root / "inbox"
    if not inbox.is_dir():
        return {}, 0
    persistent = {}
    failures = 0
    hash_indexes = {}
    for source in sorted(inbox.rglob("*")):
        if not source.is_file() or source.suffix.casefold() not in IMAGE_SUFFIXES:
            continue
        try:
            with Image.open(source) as image:
                category = classify_screenshot(image)
                device = _screenshot_device(image)
            target = _persist_classified_image(
                source, screenshot_root, category, hash_indexes,
                dry_run=dry_run)
            persistent[source] = target
            print(f"{'Would sort' if dry_run else 'Sorted'} {source.name} -> "
                  f"{target}")
            if not dry_run and source != target:
                source.unlink()
        except (OSError, UnidentifiedImageError, pytesseract.TesseractError) as error:
            print(f"ERROR: cannot sort screenshot {source}: {error}",
                  file=sys.stderr)
            failures += 1
    return persistent, failures


def _persist_dated_media(
        source, relative, inbox_root, image=None, dry_run=False,
        hash_index=None):
    digest = _file_hash(source)
    if hash_index is not None and digest in hash_index:
        return hash_index[digest]

    capture_date = _capture_date(relative, image)
    date_path = (
        Path(f"{capture_date:%Y/%m/%d}") if capture_date else Path("undated"))
    destination = inbox_root.joinpath(*date_path.parts, Path(relative).name)
    if destination.exists():
        if _file_hash(destination) == digest:
            if hash_index is not None:
                hash_index[digest] = destination
            return destination
        destination = _unique_destination(destination.parent, destination.name)
    print(f"{'Would save' if dry_run else 'Saving'} media: {relative} -> {destination}")
    if not dry_run:
        _copy_verified(source, destination)
    if hash_index is not None:
        hash_index[digest] = destination
    return destination


def _persist_photos(staged, items, pictures_root, videos_root, dry_run=False):
    persistent = {}
    failures = 0
    suffixes = IMAGE_SUFFIXES | VIDEO_SUFFIXES
    indexes = {
        pictures_root / "inbox": _build_hash_index(
            pictures_root / "inbox", suffixes),
        videos_root / "inbox": _build_hash_index(
            videos_root / "inbox", suffixes),
    }
    for item in items:
        relative = item["path"]
        source = staged[str(relative)]
        item["staged"] = source
        if item["suffix"] in VIDEO_SUFFIXES:
            inbox_root = videos_root / "inbox"
        else:
            inbox_root = pictures_root / "inbox"
        try:
            if item["suffix"] in IMAGE_SUFFIXES:
                try:
                    image = Image.open(source)
                except (OSError, UnidentifiedImageError):
                    print(
                        f"WARNING: preserving undecodable image bytes: {relative}",
                        file=sys.stderr)
                    destination = _persist_dated_media(
                        source, relative, inbox_root, dry_run=dry_run,
                        hash_index=indexes[inbox_root])
                else:
                    with image:
                        destination = _persist_dated_media(
                            source, relative, inbox_root, image=image,
                            dry_run=dry_run,
                            hash_index=indexes[inbox_root])
            else:
                destination = _persist_dated_media(
                    source, relative, inbox_root, dry_run=dry_run,
                    hash_index=indexes[inbox_root])
        except (OSError, UnidentifiedImageError, RuntimeError) as error:
            print(f"ERROR: could not store media {relative}: {error}",
                  file=sys.stderr)
            failures += 1
            continue
        persistent[str(relative)] = destination
    return persistent, failures


def _delete_remote_sources(
        remote_dir, items, persistent, rclone, max_workers=8):
    failures = 0
    remote_base = remote_dir.rstrip("/")
    verified_paths = []
    for item in items:
        relative = str(item["path"])
        local_path = persistent.get(relative)
        if local_path is None or not local_path.is_file():
            print(f"Keeping cloud source; no persistent local copy: {relative}")
            continue
        source = item.get("staged")
        if source is not None and _file_hash(local_path) != _file_hash(source):
            print(f"Keeping cloud source; local copy hash mismatch: {relative}")
            failures += 1
            continue
        if source is None:
            md5 = item.get("md5")
            if (not md5 or local_path.stat().st_size != item["size"]
                    or _file_md5(local_path) != md5):
                print(
                    f"Keeping cloud source; existing local copy is not verified: "
                    f"{relative}")
                failures += 1
                continue
        verified_paths.append((relative, f"{remote_base}/{relative}"))

    def delete_verified(relative_and_remote):
        relative, remote_path = relative_and_remote
        try:
            subprocess.run(
                [rclone, "deletefile", remote_path],
                check=True)
        except subprocess.CalledProcessError as error:
            print(
                f"ERROR: could not delete cloud source {relative} "
                f"(exit status {error.returncode})",
                file=sys.stderr)
            return 1
        else:
            print(f"Trashed verified Yandex copy: {relative}")
            return 0

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        failures += sum(executor.map(delete_verified, verified_paths))
    return failures


def _run_extractor(quiz_dir, org_file, img_dir, ledger_file, reprocess):
    command = [
        sys.executable,
        str(Path(repo_root()) / "src" / "extract_quiz.py"),
        "--all", "--dir", str(quiz_dir),
        "--org", str(org_file),
        "--img-dir", str(img_dir),
        "--status", str(ledger_file),
    ]
    if reprocess:
        command.append("--reprocess")
    subprocess.run(command, check=True, cwd=repo_root())


def archive_processed_screenshots(
        quiz_dir, screenshot_root, ledger, org_images, org_questions=None,
        org_catalog=None, device=None, dry_run=False):
    archived = 0
    removed_duplicates = 0
    failures = 0
    if not quiz_dir.is_dir():
        return archived, removed_duplicates, failures
    org_questions = org_questions or {}
    org_catalog = org_catalog or {}
    hash_indexes = {}
    for source in sorted(quiz_dir.rglob("*")):
        if not source.is_file() or source.suffix.casefold() not in SCREENSHOT_SUFFIXES:
            continue
        record = ledger.get(source.name, {})
        ledger_duplicate = (
            record.get("status") == "duplicate"
            and record.get("question")
            and normalize_question(record["question"]) in org_questions)
        ocr_duplicate = (
            record.get("status") in ("duplicate", "skipped", "failed")
            and not ledger_duplicate and bool(org_catalog)
            and _ocr_question_matches_catalog(source, org_catalog))
        if ledger_duplicate or ocr_duplicate:
            try:
                if not dry_run:
                    source.unlink()
                print(
                    f"{'Would remove' if dry_run else 'Removed'} duplicate "
                    f"Quizy screenshot: {source}")
                removed_duplicates += 1
            except OSError as error:
                print(
                    f"ERROR: could not remove duplicate {source}: {error}",
                    file=sys.stderr)
                failures += 1
            continue
        target_relative = _processed_destination(
            source, ledger, org_images, org_questions)
        if target_relative is None:
            continue
        target_root = screenshot_root
        if device:
            target_root = target_root / device
        target_root = target_root.joinpath(*target_relative.parts)
        try:
            _move_verified(
                source, target_root, Path(source.name), hash_indexes,
                dry_run=dry_run)
            archived += 1
        except OSError as error:
            print(f"ERROR: could not archive {source}: {error}", file=sys.stderr)
            failures += 1
    return archived, removed_duplicates, failures


def process_screenshots(
        remote_dir,
        output_dir=Path.home() / "Pictures" / "Screenshots",
        org_file=DEFAULT_ORG_FILE,
        img_dir=DEFAULT_IMG_DIR,
        ledger_file=None,
        rclone="rclone",
        delete_source=True,
        dry_run=False,
        reprocess=False,
        transfers=8,
        staging_dir=None):
    """Import and sort media; source deletion follows verified local storage."""
    _validate_remote_dir(remote_dir)
    if transfers < 1:
        raise ValueError("transfers must be at least 1")
    screenshot_root = Path(output_dir).expanduser().resolve()
    pictures_root = screenshot_root.parent
    org_file = Path(org_file).expanduser().resolve()
    img_dir = Path(img_dir).expanduser().resolve()
    ledger_file = Path(ledger_file or default_ledger_path()).expanduser().resolve()
    ledger = load_ledger(ledger_file)
    org_images = _org_image_status(org_file)
    failures = migrate_legacy_screenshots(
        screenshot_root, pictures_root, ledger, org_images, dry_run=dry_run)
    failures += consolidate_device_screenshots(
        screenshot_root, dry_run=dry_run)

    if staging_dir:
        stage_root = Path(staging_dir).expanduser().resolve()
        stage_root.mkdir(parents=True, exist_ok=True)
        stage_context = nullcontext(stage_root)
    else:
        stage_context = tempfile.TemporaryDirectory(
            prefix="quizy-yandex-process-")

    items = _remote_media(remote_dir, rclone)
    video_root = pictures_root.parent / "Videos"
    local_hashes = _build_md5_index((
        screenshot_root, pictures_root / "inbox", video_root / "inbox"))
    download_items = _select_download_items(items, local_hashes)
    print(
        f"Remote media: {len(items)}; exact local or in-batch duplicates: "
        f"{len(items) - len(download_items)}; files to download: "
        f"{len(download_items)}")
    persistent = {}
    for item in items:
        if "existing_local" in item:
            persistent[str(item["path"])] = item["existing_local"]
    is_screenshots = _source_is_screenshots(remote_dir)
    with stage_context as temp:
        staged = _copy_remote_media(
            remote_dir, download_items, Path(temp) / "download", rclone,
            transfers) if download_items else {}
        screenshot_items = []
        photo_items = []

        for item in download_items:
            relative = item["path"]
            incoming = staged[str(relative)]
            item["staged"] = incoming
            if item["suffix"] in VIDEO_SUFFIXES:
                photo_items.append(item)
                continue

            try:
                with Image.open(incoming) as image:
                    device = _screenshot_device(image)
                    is_screenshot = _is_screenshot(
                        image, relative.name, is_screenshots, device)
                    if is_screenshot:
                        screenshot_items.append(item)
                    else:
                        item["capture_date"] = _capture_date(relative, image)
                        photo_items.append(item)
            except (OSError, UnidentifiedImageError) as error:
                if is_screenshots:
                    print(
                        f"ERROR: cannot inspect screenshot {relative}: {error}",
                        file=sys.stderr)
                    failures += 1
                else:
                    print(
                        f"WARNING: treating undecodable image as a photo "
                        f"for safe local preservation: {relative}",
                        file=sys.stderr)
                    item["capture_date"] = _capture_date(relative)
                    photo_items.append(item)

        inbox = screenshot_root / "inbox"
        for item in screenshot_items:
            incoming = staged[str(item["path"])]
            try:
                with Image.open(incoming) as image:
                    category = classify_screenshot(image)
                target = _screenshot_category_root(
                    screenshot_root, category) / incoming.name
                if dry_run:
                    print(f"Would sort {item['path']} -> {target}")
                else:
                    staged_inbox = _copy_to_inbox(
                        incoming, item["path"], inbox)
                    item["inbox_path"] = staged_inbox
                    persistent[str(item["path"])] = staged_inbox
            except (OSError, UnidentifiedImageError,
                    pytesseract.TesseractError) as error:
                print(f"ERROR: cannot classify {item['path']}: {error}",
                      file=sys.stderr)
                failures += 1

        if not dry_run:
            sorted_inbox, sort_failures = _sort_screenshot_inbox(
                screenshot_root, dry_run=False)
            failures += sort_failures
            for item in screenshot_items:
                staged_inbox = item.get("inbox_path")
                if staged_inbox in sorted_inbox:
                    persistent[str(item["path"])] = sorted_inbox[staged_inbox]

        if photo_items:
            photo_copies, photo_failures = _persist_photos(
                staged, photo_items, pictures_root,
                video_root, dry_run=dry_run)
            persistent.update(photo_copies)
            failures += photo_failures

        for item in items:
            representative = item.get("duplicate_of")
            if representative is not None:
                local_copy = persistent.get(str(representative["path"]))
                if local_copy is not None:
                    persistent[str(item["path"])] = local_copy

        if dry_run:
            print(
                f"Dry run: {len(items) - len(download_items)} exact local or "
                f"in-batch duplicates; extraction, archive moves, and cloud "
                "deletion skipped.")
            return 1 if failures else 0

        if delete_source and items:
            failures += _delete_remote_sources(
                remote_dir, items, persistent, rclone, max_workers=transfers)
        elif items:
            print("Cloud source files were left unchanged.")

        quiz_dir = screenshot_root / "quizy" / "unprocessed"
        if quiz_dir.is_dir():
            _run_extractor(quiz_dir, org_file, img_dir, ledger_file, reprocess)
            if org_file.is_file():
                sort_added_questions(org_file)
            ledger = load_ledger(ledger_file)
            org_images = _org_image_status(org_file)
            org_questions = _org_question_status(org_file)
            org_catalog = _org_question_catalog(org_file)
            archived, removed_duplicates, archive_failures = (
                archive_processed_screenshots(
                    quiz_dir, screenshot_root, ledger, org_images,
                    org_questions, org_catalog))
            print(f"Archived processed Quizy screenshots: {archived}")
            print(
                f"Removed Quizy screenshots for existing questions: "
                f"{removed_duplicates}")
            failures += archive_failures
            pending = sum(
                1 for path in quiz_dir.rglob("*")
                if path.is_file() and path.suffix.casefold() in IMAGE_SUFFIXES)
            if pending:
                print(f"Quizy screenshots kept unprocessed: {pending}")
                failures += 1

    print(f"Persistent local copies verified: {len(persistent)}")
    return 1 if failures else 0


def main():
    parser = argparse.ArgumentParser(
        description=(
            "Download Yandex media, sort screenshots, date-organize photos "
            "and videos, process Quizy questions, and clear verified copies"))
    parser.add_argument(
        "--remote-dir", required=True,
        help="Specific folder on a configured rclone remote; remote root is rejected")
    parser.add_argument(
        "--dir", default="~/Pictures/Screenshots",
        help="Screenshots root directory (default: ~/Pictures/Screenshots)")
    parser.add_argument("--org", default=DEFAULT_ORG_FILE, help="Org database path")
    parser.add_argument("--img-dir", default=DEFAULT_IMG_DIR, help="Question image output")
    parser.add_argument("--status", default=default_ledger_path(), help="Extraction ledger")
    parser.add_argument("--rclone", default="rclone", help="rclone executable")
    parser.add_argument(
        "--transfers", type=int, default=8,
        help="Parallel rclone transfers (default: 8)")
    parser.add_argument(
        "--staging-dir",
        help="Reuse a persistent download workspace to resume interrupted imports")
    source_group = parser.add_mutually_exclusive_group()
    source_group.add_argument(
        "--delete-source", dest="delete_source", action="store_true",
        help="Move Yandex originals to Trash after verified local copies exist (default)")
    source_group.add_argument(
        "--keep-source", dest="delete_source", action="store_false",
        help="Keep Yandex originals after download")
    parser.set_defaults(delete_source=True)
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Download and classify temporarily; do not move, extract, or delete")
    parser.add_argument(
        "--reprocess", action="store_true",
        help="Re-run extraction for all local Quizy screenshots")
    args = parser.parse_args()

    try:
        return process_screenshots(
            args.remote_dir, args.dir, org_file=args.org, img_dir=args.img_dir,
            ledger_file=args.status, rclone=args.rclone,
            delete_source=args.delete_source, dry_run=args.dry_run,
            reprocess=args.reprocess, transfers=args.transfers,
            staging_dir=args.staging_dir)
    except ValueError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    except FileNotFoundError as error:
        print(f"ERROR: required command or path not found: {error}", file=sys.stderr)
        return 2
    except pytesseract.TesseractNotFoundError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    except pytesseract.TesseractError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    except subprocess.CalledProcessError as error:
        detail = error.stderr or error.stdout
        if detail:
            print(detail.strip(), file=sys.stderr)
        print(f"ERROR: screenshot processing stopped: {error}", file=sys.stderr)
        return 2
    except (OSError, RuntimeError) as error:
        print(f"ERROR: screenshot processing stopped: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
