"""Safety tests for the one-command Yandex screenshot workflow."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from PIL import Image

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "src"))

import process_yandex_screenshots as processor  # noqa: E402
import extract_quiz as quiz  # noqa: E402
import verify_five_letters as five_letters_verifier  # noqa: E402


def test_remote_root_is_rejected():
    for remote_dir in (
            "yandex:", "yandex:/", "yandex:.", "yandex:/Phone/..",
            "not-a-remote"):
        try:
            processor._validate_remote_dir(remote_dir)
        except ValueError as error:
            assert "--remote-dir" in str(error)
        else:
            raise AssertionError(f"accepted unsafe remote path: {remote_dir}")


def test_cli_reports_rclone_authorization_error(monkeypatch, capsys):
    monkeypatch.setattr(
        sys, "argv",
        ["process_yandex_screenshots.py", "--remote-dir", "yandex:/Phone"])
    monkeypatch.setattr(
        processor, "process_screenshots",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            subprocess.CalledProcessError(
                1, ["rclone", "lsjson"], stderr="invalid_grant")))

    assert processor.main() == 2
    assert "invalid_grant" in capsys.readouterr().err


def _remote_files(root):
    files = {}
    colors = ((255, 0, 0), (0, 255, 0), (0, 0, 255))
    for color, name in zip(
            colors, ("new.jpg", "failed.jpg", "other.png")):
        path = root / name
        Image.new("RGB", (64, 64), color=color).save(path)
        files[name] = path
    return files


def _fake_rclone(files, deleted):
    def run(command, check, **kwargs):
        assert check is True
        if command[1] == "lsjson":
            listing = [
                {
                    "Path": name,
                    "Size": path.stat().st_size,
                    "Hashes": {
                        "md5": hashlib.md5(path.read_bytes()).hexdigest()
                    },
                }
                for name, path in files.items()
            ]
            return subprocess.CompletedProcess(
                command, 0, stdout=json.dumps(listing), stderr="")
        if command[1] == "copy":
            list_file = command[command.index("--files-from-raw") + 1]
            destination = command[3]
            for name in open(list_file, encoding="utf-8").read().splitlines():
                target = os.path.join(destination, name)
                os.makedirs(os.path.dirname(target), exist_ok=True)
                shutil.copy2(files[name], target)
            return subprocess.CompletedProcess(command, 0)
        if command[1] == "deletefile":
            deleted.append(command[2])
            return subprocess.CompletedProcess(command, 0)
        raise AssertionError(f"unexpected command: {command}")
    return run


def _classify_by_name(image):
    return "5 букв" if image.filename.endswith("other.png") else "quizy"


def test_screenshot_flow_archives_processed_and_clears_cloud_after_copy(
        tmp_path, monkeypatch):
    remote = _remote_files(tmp_path)
    deleted = []
    monkeypatch.setattr(
        processor.subprocess, "run", _fake_rclone(remote, deleted))
    monkeypatch.setattr(processor, "classify_screenshot", _classify_by_name)

    def run_extractor(quiz_dir, org_file, img_dir, ledger_file, reprocess):
        quiz.save_ledger(
            os.fspath(ledger_file),
            {"new.jpg": {"status": "extracted", "id": "new-id"},
             "failed.jpg": {"status": "failed"}})
        org_file.write_text(
            "** New question\n:PROPERTIES:\n:ID: new-id\n"
            ":IMAGE_LINK: nil\n:END:\n",
            encoding="utf-8")

    monkeypatch.setattr(processor, "_run_extractor", run_extractor)
    sorted_orgs = []
    monkeypatch.setattr(
        processor, "sort_added_questions",
        lambda org: sorted_orgs.append(os.fspath(org)))

    result = processor.process_screenshots(
        "yandex:/Phone/Screenshots", tmp_path / "organized",
        org_file=tmp_path / "quizy.org", img_dir=tmp_path / "images",
        ledger_file=tmp_path / "status.yaml")

    assert result == 1
    assert sorted_orgs == [os.fspath((tmp_path / "quizy.org").resolve())]
    assert sorted(deleted) == sorted([
        "yandex:/Phone/Screenshots/failed.jpg",
        "yandex:/Phone/Screenshots/new.jpg",
        "yandex:/Phone/Screenshots/other.png",
    ])
    assert (tmp_path / "organized/quizy/processed/without images/new.jpg").is_file()
    assert (tmp_path / "organized/quizy/unprocessed/failed.jpg").is_file()
    assert (tmp_path / "organized/5 букв/other.png").is_file()


def test_extractor_failure_keeps_local_copy_and_source_already_cleared(
        tmp_path, monkeypatch):
    remote = _remote_files(tmp_path)
    deleted = []
    monkeypatch.setattr(
        processor.subprocess, "run", _fake_rclone(remote, deleted))
    monkeypatch.setattr(processor, "classify_screenshot", _classify_by_name)
    monkeypatch.setattr(
        processor, "_run_extractor",
        lambda *args: (_ for _ in ()).throw(
            subprocess.CalledProcessError(1, ["extractor"])))

    try:
        processor.process_screenshots(
            "yandex:/Phone/Screenshots", tmp_path / "organized",
            org_file=tmp_path / "quizy.org", img_dir=tmp_path / "images",
            ledger_file=tmp_path / "status.yaml")
    except subprocess.CalledProcessError:
        pass
    else:
        raise AssertionError("extraction failure was ignored")
    assert len(deleted) == 3
    assert (tmp_path / "organized/quizy/unprocessed/new.jpg").is_file()


def test_missing_download_prevents_classification_and_deletion(
        tmp_path, monkeypatch):
    remote = _remote_files(tmp_path)
    deleted = []
    fake_run = _fake_rclone(remote, deleted)

    def incomplete_copy(command, check, **kwargs):
        result = fake_run(command, check, **kwargs)
        if command[1] == "copy":
            os.unlink(os.path.join(command[3], "failed.jpg"))
        return result

    monkeypatch.setattr(processor.subprocess, "run", incomplete_copy)
    monkeypatch.setattr(
        processor, "classify_screenshot",
        lambda image: (_ for _ in ()).throw(
            AssertionError("unverified download was categorized")))

    try:
        processor.process_screenshots(
            "yandex:/Phone/Screenshots", tmp_path / "organized",
            org_file=tmp_path / "quizy.org", img_dir=tmp_path / "images",
            ledger_file=tmp_path / "status.yaml")
    except RuntimeError as error:
        assert "did not match remote metadata" in str(error)
    else:
        raise AssertionError("incomplete download was accepted")
    assert deleted == []


def test_dry_run_never_extracts_or_deletes(tmp_path, monkeypatch):
    remote = _remote_files(tmp_path)
    deleted = []
    monkeypatch.setattr(
        processor.subprocess, "run", _fake_rclone(remote, deleted))
    monkeypatch.setattr(processor, "classify_screenshot", _classify_by_name)
    monkeypatch.setattr(
        processor, "_run_extractor",
        lambda *args: (_ for _ in ()).throw(
            AssertionError("dry run invoked extraction")))

    result = processor.process_screenshots(
        "yandex:/Phone/Screenshots", tmp_path / "organized",
        org_file=tmp_path / "quizy.org", img_dir=tmp_path / "images",
        ledger_file=tmp_path / "status.yaml",
        dry_run=True)

    assert result == 0
    assert deleted == []
    assert not (tmp_path / "organized").exists()


def test_non_screenshot_source_is_saved_in_pictures_inbox(
        tmp_path, monkeypatch):
    remote = _remote_files(tmp_path)
    deleted = []
    monkeypatch.setattr(
        processor.subprocess, "run", _fake_rclone(remote, deleted))

    result = processor.process_screenshots(
        "yandex:/Фото и видео", tmp_path / "Pictures" / "Screenshots",
        org_file=tmp_path / "quizy.org", img_dir=tmp_path / "images",
        ledger_file=tmp_path / "status.yaml")

    assert result == 0
    assert len(deleted) == 3
    assert (tmp_path / "Pictures/inbox/undated/new.jpg").is_file()
    assert not (tmp_path / "Pictures/Screenshots/inbox").exists()


def test_staging_directory_is_reused_and_kept_for_resume(
        tmp_path, monkeypatch):
    remote = _remote_files(tmp_path)
    deleted = []
    commands = []
    fake_run = _fake_rclone(remote, deleted)

    def record_run(command, check, **kwargs):
        commands.append(command)
        return fake_run(command, check, **kwargs)

    monkeypatch.setattr(processor.subprocess, "run", record_run)
    staging = tmp_path / "staging"

    result = processor.process_screenshots(
        "yandex:/Фото и видео", tmp_path / "Pictures" / "Screenshots",
        org_file=tmp_path / "quizy.org", img_dir=tmp_path / "images",
        ledger_file=tmp_path / "status.yaml", transfers=12,
        staging_dir=staging)

    assert result == 0
    copy_command = next(command for command in commands if command[1] == "copy")
    assert "--transfers" in copy_command
    assert copy_command[copy_command.index("--transfers") + 1] == "12"
    assert (staging / "download/new.jpg").is_file()
    assert not list(tmp_path.glob("quizy-yandex-process-*"))


def test_fotocamera_import_routes_only_marked_screenshots_as_screenshots(
        tmp_path, monkeypatch):
    files = {}
    for name in (
            "2026-11-15 00-00-00.PNG",
            "2026-11-15 00-00-01.JPG"):
        path = tmp_path / name
        image = Image.new("RGB", (720, 1600), color="red")
        if name.endswith(".PNG"):
            exif = Image.Exif()
            exif[305] = "Android CUBOT_P60_C061C_V1.7"
            image.save(path, exif=exif)
        else:
            image.save(path)
        files[name] = path
    deleted = []
    monkeypatch.setattr(
        processor.subprocess, "run", _fake_rclone(files, deleted))
    monkeypatch.setattr(processor, "classify_screenshot", lambda _: "5 букв")
    monkeypatch.setattr(
        processor, "verify_five_letters", lambda _: "5 букв")

    result = processor.process_screenshots(
        "yandex:/Фотокамера", tmp_path / "Pictures" / "Screenshots",
        org_file=tmp_path / "quizy.org", img_dir=tmp_path / "images",
        ledger_file=tmp_path / "status.yaml")

    assert result == 0
    assert sorted(deleted) == sorted([
        "yandex:/Фотокамера/2026-11-15 00-00-00.PNG",
        "yandex:/Фотокамера/2026-11-15 00-00-01.JPG",
    ])
    assert (
        tmp_path / "Pictures/Screenshots/5 букв/"
        "2026-11-15 00-00-00.PNG").is_file()
    assert (
        tmp_path / "Pictures/inbox/2026/11/15/2026-11-15 00-00-01.JPG"
    ).is_file()


def test_tab_a7_lite_screenshot_metadata_does_not_mark_camera_photos(
        tmp_path, monkeypatch):
    files = {}
    for name, size in (
            ("2026-11-15 00-00-00.JPG", (800, 1340)),
            ("2026-11-15 00-00-01.JPG", (1600, 1200))):
        path = tmp_path / name
        image = Image.new("RGB", size, color="red")
        exif = Image.Exif()
        exif[305] = "Android UP1A.231005.007.T220XXSAEYE4"
        image.save(path, exif=exif)
        files[name] = path
    deleted = []
    monkeypatch.setattr(
        processor.subprocess, "run", _fake_rclone(files, deleted))
    monkeypatch.setattr(processor, "classify_screenshot", lambda _: "5 букв")

    result = processor.process_screenshots(
        "yandex:/Фотокамера", tmp_path / "Pictures" / "Screenshots",
        org_file=tmp_path / "quizy.org", img_dir=tmp_path / "images",
        ledger_file=tmp_path / "status.yaml")

    assert result == 0
    assert sorted(deleted) == [
        "yandex:/Фотокамера/2026-11-15 00-00-00.JPG",
        "yandex:/Фотокамера/2026-11-15 00-00-01.JPG",
    ]
    assert (
        tmp_path / "Pictures/Screenshots/5 букв/"
        "2026-11-15 00-00-00.JPG").is_file()
    assert (
        tmp_path / "Pictures/inbox/2026/11/15/2026-11-15 00-00-01.JPG"
    ).is_file()


def test_tab_a7_lite_models_are_recognized():
    for model in ("SM-T220", "SM-T225", "SM-T227"):
        image = Image.new("RGB", (800, 1340))
        exif = Image.Exif()
        exif[272] = model
        image.info["exif"] = exif.tobytes()
        assert processor._screenshot_device(image) == "Samsung Galaxy Tab A7 Lite"


def test_tab_camera_photo_dimensions_are_not_a_screenshot():
    image = Image.new("RGB", (1600, 1200))
    exif = Image.Exif()
    exif[305] = "Android UP1A.231005.007.T220XXSAEYE4"
    image.info["exif"] = exif.tobytes()

    assert processor._is_screenshot(
        image, "2026-11-15 00-00-00.JPG", device="Samsung Galaxy Tab A7 Lite"
    ) is False


def test_screenshots_use_shared_category_directories_regardless_of_device(
        tmp_path):
    root = tmp_path / "Screenshots"

    for category, expected in (
            ("5 букв", root / "5 букв"),
            ("other", root / "other"),
            ("quizy", root / "quizy" / "unprocessed")):
        assert processor._screenshot_category_root(
            root, category, "Cubot P60") == expected
        assert processor._screenshot_category_root(
            root, category, "Samsung Galaxy Tab A7 Lite") == expected


def test_cubot_quizy_import_and_archive_use_shared_quizy_tree(
        tmp_path, monkeypatch):
    source = tmp_path / "new.png"
    image = Image.new("RGB", (720, 1600), "blue")
    exif = Image.Exif()
    exif[305] = "Android CUBOT_P60_C061C_V1.7"
    image.save(source, exif=exif)
    remote = {source.name: source}
    deleted = []
    screenshots = tmp_path / "Pictures" / "Screenshots"
    org_file = tmp_path / "quizy.org"
    ledger_records = {}

    monkeypatch.setattr(
        processor.subprocess, "run", _fake_rclone(remote, deleted))
    monkeypatch.setattr(processor, "classify_screenshot", lambda _: "quizy")
    monkeypatch.setattr(
        processor, "load_ledger", lambda _: dict(ledger_records))

    def run_extractor(quiz_dir, org_path, *_args):
        assert quiz_dir == screenshots / "quizy" / "unprocessed"
        ledger_records[source.name] = {"status": "extracted", "id": "q1"}
        org_path.write_text(
            "** Question\n:PROPERTIES:\n:ID: q1\n"
            ":IMAGE_LINK: nil\n:END:\n",
            encoding="utf-8")

    monkeypatch.setattr(processor, "_run_extractor", run_extractor)
    monkeypatch.setattr(processor, "sort_added_questions", lambda _: False)

    result = processor.process_screenshots(
        "yandex:/Фотокамера", screenshots,
        org_file=org_file, img_dir=tmp_path / "images",
        ledger_file=tmp_path / "status.yaml")

    assert result == 0
    assert deleted == [f"yandex:/Фотокамера/{source.name}"]
    assert (
        screenshots / "quizy" / "processed" / "without images" / source.name
    ).is_file()
    assert not (screenshots / "Cubot P60" / "quizy").exists()


def test_archive_reconciles_old_processed_and_duplicate_screenshots(tmp_path):
    screenshot_root = tmp_path / "Screenshots"
    quiz_dir = screenshot_root / "quizy" / "unprocessed"
    quiz_dir.mkdir(parents=True)
    extracted = quiz_dir / "removed-question.png"
    extracted.write_bytes(b"already extracted")
    duplicate = quiz_dir / "existing-question.png"
    duplicate.write_bytes(b"duplicate question")
    failed = quiz_dir / "failed.png"
    failed.write_bytes(b"needs review")

    org_file = tmp_path / "quizy.org"
    org_file.write_text(
        "** Existing question?\n:PROPERTIES:\n:ID: canonical-id\n"
        ":IMAGE_LINK: nil\n:END:\n",
        encoding="utf-8")
    org_images = processor._org_image_status(org_file)
    org_questions = processor._org_question_status(org_file)
    ledger = {
        extracted.name: {
            "status": "extracted", "id": "removed-id",
            "question": "Removed question?",
        },
        duplicate.name: {
            "status": "duplicate", "id": "old-duplicate-id",
            "question": "Existing question?:",
        },
        failed.name: {"status": "failed"},
    }

    archived, removed, failures = processor.archive_processed_screenshots(
        quiz_dir, screenshot_root, ledger, org_images, org_questions)

    assert (archived, removed, failures) == (1, 1, 0)
    assert (
        screenshot_root / "quizy/processed/without images/"
        "removed-question.png"
    ).read_bytes() == b"already extracted"
    assert not duplicate.exists()
    assert failed.is_file()


def test_archive_uses_ocr_to_remove_skipped_duplicate_questions(
        tmp_path, monkeypatch):
    screenshot_root = tmp_path / "Screenshots"
    quiz_dir = screenshot_root / "quizy" / "unprocessed"
    quiz_dir.mkdir(parents=True)
    duplicate = quiz_dir / "duplicate.png"
    Image.new("RGB", (720, 1600), "red").save(duplicate)
    extracted = quiz_dir / "extracted.png"
    Image.new("RGB", (720, 1600), "green").save(extracted)
    unique = quiz_dir / "unique.png"
    Image.new("RGB", (720, 1600), "blue").save(unique)

    org_file = tmp_path / "quizy.org"
    org_file.write_text(
        "** Какой композитор написал «Полет шмеля»?\n"
        ":PROPERTIES:\n:ID: composer-id\n:CATEGORY: Искусство\n"
        ":ANSWER1: Римский-Корсаков\n:IMAGE_LINK: nil\n:END:\n",
        encoding="utf-8")
    recognized_text = iter((
        "Искусство\nКакой композитор написал\n«Полет шмеля»",
        "Искусство\nКакой композитор написал другой вопрос",
    ))
    monkeypatch.setattr(
        processor, "extract_full_text", lambda _: next(recognized_text))

    archived, removed, failures = processor.archive_processed_screenshots(
        quiz_dir, screenshot_root,
        {duplicate.name: {"status": "skipped"},
         extracted.name: {"status": "extracted", "id": "composer-id"},
         unique.name: {"status": "skipped"}},
        processor._org_image_status(org_file),
        processor._org_question_status(org_file),
        processor._org_question_catalog(org_file))

    assert (archived, removed, failures) == (1, 1, 0)
    assert not duplicate.exists()
    assert (
        screenshot_root / "quizy/processed/without images/extracted.png"
    ).is_file()
    assert not extracted.exists()
    assert unique.is_file()


def test_device_quizy_tree_is_consolidated_without_overwriting(tmp_path):
    root = tmp_path / "Screenshots"
    source = root / "Cubot P60" / "quizy" / "processed" / "without images"
    target = root / "quizy" / "processed" / "without images"
    source.mkdir(parents=True)
    target.mkdir(parents=True)
    (source / "same.png").write_bytes(b"identical")
    (target / "same.png").write_bytes(b"identical")
    (source / "different.png").write_bytes(b"source")
    (target / "different.png").write_bytes(b"existing")

    failures = processor.consolidate_device_quizy(root)

    assert failures == 0
    assert (target / "same.png").read_bytes() == b"identical"
    assert (target / "different.png").read_bytes() == b"existing"
    assert (target / "different (2).png").read_bytes() == b"source"
    assert not (root / "Cubot P60" / "quizy").exists()


def test_device_categories_are_consolidated_into_shared_trees(tmp_path):
    root = tmp_path / "Screenshots"
    cubot = root / "Cubot P60"
    tablet = root / "Samsung Galaxy Tab A7 Lite"
    shared = root / "5 букв"
    (cubot / "5 букв").mkdir(parents=True)
    (tablet / "5 букв").mkdir(parents=True)
    shared.mkdir(parents=True)
    (cubot / "5 букв" / "older.png").write_bytes(b"older")
    (tablet / "5 букв" / "same.png").write_bytes(b"identical")
    (shared / "same.png").write_bytes(b"identical")
    (cubot / "5 букв" / "collision.png").write_bytes(b"source")
    (shared / "collision.png").write_bytes(b"existing")

    failures = processor.consolidate_device_screenshots(root)

    assert failures == 0
    assert (shared / "older.png").read_bytes() == b"older"
    assert (shared / "same.png").read_bytes() == b"identical"
    assert (shared / "collision.png").read_bytes() == b"existing"
    assert (shared / "collision (2).png").read_bytes() == b"source"
    assert not cubot.exists()
    assert not tablet.exists()


def test_device_category_consolidation_dry_run_preserves_sources(tmp_path):
    root = tmp_path / "Screenshots"
    source = root / "Cubot P60" / "other" / "screen.png"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"screenshot")

    failures = processor.consolidate_device_screenshots(root, dry_run=True)

    assert failures == 0
    assert source.is_file()
    assert not (root / "other" / "screen.png").exists()


def test_videos_are_saved_by_capture_date_before_cloud_deletion(
        tmp_path, monkeypatch):
    remote = tmp_path / "2026-11-18 17-00-00.mp4"
    remote.write_bytes(b"video-content")
    deleted = []
    monkeypatch.setattr(
        processor.subprocess, "run",
        _fake_rclone({remote.name: remote}, deleted))

    result = processor.process_screenshots(
        "yandex:/Фотокамера", tmp_path / "Pictures" / "Screenshots",
        org_file=tmp_path / "quizy.org", img_dir=tmp_path / "images",
        ledger_file=tmp_path / "status.yaml")

    assert result == 0
    assert deleted == ["yandex:/Фотокамера/2026-11-18 17-00-00.mp4"]
    assert (
        tmp_path / "Videos/inbox/2026/11/18/2026-11-18 17-00-00.mp4"
    ).read_bytes() == b"video-content"


def test_identical_photos_are_not_copied_twice(tmp_path):
    pictures = tmp_path / "Pictures"
    inbox = pictures / "inbox" / "2026" / "11" / "18"
    inbox.mkdir(parents=True)
    existing = inbox / "already.jpg"
    existing.write_bytes(b"identical-photo")
    staged = {}
    items = []
    for relative in (
            Path("2026-11-18 17-00-00.jpg"),
            Path("2026-11-19 17-00-00.jpg")):
        source = tmp_path / relative.name
        source.write_bytes(b"identical-photo")
        staged[str(relative)] = source
        items.append({"path": relative, "suffix": ".jpg"})

    persistent, failures = processor._persist_photos(
        staged, items, pictures, tmp_path / "Videos")

    assert failures == 0
    assert persistent == {
        str(item["path"]): existing for item in items
    }
    assert list((pictures / "inbox").rglob("*.*")) == [existing]


def test_remote_duplicates_reuse_verified_local_copies(
        tmp_path, monkeypatch):
    picture = tmp_path / "Pictures" / "inbox" / "2019" / "existing.png"
    picture.parent.mkdir(parents=True)
    Image.new("RGB", (64, 64), "red").save(picture)
    existing_bytes = picture.read_bytes()
    remote = {}
    for name in ("existing-again.png", "new-a.png", "new-b.png"):
        source = tmp_path / name
        if name == "existing-again.png":
            source.write_bytes(existing_bytes)
        else:
            Image.new("RGB", (64, 64), "blue").save(source)
        remote[name] = source

    deleted = []
    copied = []
    run_rclone = _fake_rclone(remote, deleted)

    def record_run(command, check, **kwargs):
        if command[1] == "copy":
            list_file = command[command.index("--files-from-raw") + 1]
            copied.extend(Path(list_file).read_text(encoding="utf-8").splitlines())
        return run_rclone(command, check, **kwargs)

    monkeypatch.setattr(processor.subprocess, "run", record_run)
    result = processor.process_screenshots(
        "yandex:/Фото и видео", tmp_path / "Pictures" / "Screenshots",
        org_file=tmp_path / "quizy.org", img_dir=tmp_path / "images",
        ledger_file=tmp_path / "status.yaml")

    assert result == 0
    assert sorted(deleted) == sorted(
        f"yandex:/Фото и видео/{name}" for name in remote)
    assert len(list((tmp_path / "Pictures" / "inbox").rglob("*.png"))) == 2
    assert copied == ["new-a.png"]
    assert (
        tmp_path / "Pictures/inbox/2019/existing.png"
    ).read_bytes() == existing_bytes


def test_undecodable_phone_image_is_preserved_as_photo_before_deletion(
        tmp_path, monkeypatch):
    source = tmp_path / "2026-11-18 17-00-00.JPG"
    source.write_bytes(b"unrecognized-image-bytes")
    deleted = []
    monkeypatch.setattr(
        processor.subprocess, "run",
        _fake_rclone({source.name: source}, deleted))

    result = processor.process_screenshots(
        "yandex:/Фотокамера", tmp_path / "Pictures" / "Screenshots",
        org_file=tmp_path / "quizy.org", img_dir=tmp_path / "images",
        ledger_file=tmp_path / "status.yaml")

    assert result == 0
    assert deleted == [f"yandex:/Фотокамера/{source.name}"]
    assert (
        tmp_path / f"Pictures/inbox/2026/11/18/{source.name}"
    ).read_bytes() == b"unrecognized-image-bytes"


def test_five_letters_verifier_can_move_unverified_files_out_of_category(
        tmp_path, monkeypatch):
    category = tmp_path / "Screenshots" / "5 букв"
    category.mkdir(parents=True)
    verified = category / "word.png"
    unverified = category / "ordinary.png"
    Image.new("RGB", (720, 1600), "red").save(verified)
    Image.new("RGB", (720, 1600), "blue").save(unverified)
    monkeypatch.setattr(
        five_letters_verifier, "verify_five_letters",
        lambda image: "5 букв" if Path(image.filename).name == "word.png" else None)

    failures = five_letters_verifier.verify_paths(
        [category], tmp_path / "Screenshots" / "other")

    assert failures == 0
    assert verified.is_file()
    assert not unverified.exists()
    assert (tmp_path / "Screenshots/other/ordinary.png").is_file()


def test_legacy_folders_migrate_into_new_hierarchy(tmp_path, monkeypatch):
    screenshots = tmp_path / "Pictures" / "Screenshots"
    pictures = tmp_path / "Pictures"
    old_quizy = screenshots / "Квизи"
    old_processed = old_quizy / "processed"
    old_other = screenshots / "unprocessed" / "other"
    old_five_letters = pictures / "5 букв" / "source"
    for folder in (old_processed, old_other, old_five_letters):
        folder.mkdir(parents=True)

    Image.new("RGB", (4, 8), "red").save(old_quizy / "new.png")
    Image.new("RGB", (4, 8), "green").save(old_processed / "done.png")
    Image.new("RGB", (4, 8), "blue").save(old_other / "other.png")
    Image.new("RGB", (4, 8), "yellow").save(old_five_letters / "word.png")
    (screenshots / "root.png").parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (4, 8), "white").save(screenshots / "root.png")
    monkeypatch.setattr(
        processor, "classify_screenshot", lambda image: "5 букв")
    monkeypatch.setattr(processor, "verify_five_letters", lambda image: "5 букв")

    failures = processor.migrate_legacy_screenshots(
        screenshots, pictures,
        {"done.png": {"status": "extracted", "id": "with-image"}},
        {"with-image": True})

    assert failures == 0
    assert (screenshots / "quizy/unprocessed/new.png").is_file()
    assert (screenshots / "quizy/processed/with images/done.png").is_file()
    assert (screenshots / "other/other.png").is_file()
    assert (screenshots / "5 букв/source/word.png").is_file()
    assert (screenshots / "5 букв/root.png").is_file()
    assert not old_quizy.exists()
    assert not old_other.exists()
