"""Safety checks for the manual Yandex Disk import command."""
import os
import subprocess
import sys

from PIL import Image

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "src"))

import import_yandex_screenshots as importer  # noqa: E402


def test_remote_root_is_rejected():
    for remote_dir in (
            "yandex:", "yandex:/", "yandex:.", "yandex:/Phone/..",
            "not-a-remote"):
        try:
            importer._validate_remote_dir(remote_dir)
        except ValueError as error:
            assert "--remote-dir" in str(error)
        else:
            raise AssertionError(f"accepted unsafe remote path: {remote_dir}")


def test_import_copies_only_supported_image_types_and_keeps_source(
        tmp_path, monkeypatch):
    remote_image = tmp_path / "remote.png"
    Image.new("RGB", (576, 1280)).save(remote_image)
    output = tmp_path / "organized"
    commands = []

    def fake_run(command, check):
        commands.append(command)
        assert check is True
        download_dir = command[3]
        with Image.open(remote_image) as image:
            image.save(os.path.join(download_dir, remote_image.name))
        return subprocess.CompletedProcess(command, 0)

    organized = []

    def fake_organize(*args, **kwargs):
        organized.append((args, kwargs))
        assert os.path.isfile(os.path.join(args[0], "remote.png"))
        return 0

    monkeypatch.setattr(importer.subprocess, "run", fake_run)
    monkeypatch.setattr(importer, "organize_screenshots", fake_organize)

    failures = importer.import_screenshots(
        "yandex:/Phone/Screenshots", output, dry_run=False)

    assert failures == 0
    assert commands[0][1:3] == ["copy", "yandex:/Phone/Screenshots"]
    assert "--progress" in commands[0]
    assert "--include" in commands[0]
    assert "*.JPG" in commands[0]
    assert organized[0][1] == {
        "output_dir": output, "dry_run": False}
    assert remote_image.exists()
