"""Screenshot type classification and safe organizer behavior."""
import os
import sys

from PIL import Image, ImageDraw

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "src"))

from organize_screenshots import (  # noqa: E402
    classify_screenshot,
    organize_screenshots,
    verify_five_letters,
)


def test_classifies_quizy_using_configured_categories():
    assert classify_screenshot(
        Image.new("RGB", (576, 1280)),
        ocr_text="Технический прогресс Кто изобрел громоотвод?",
    ) == "quizy"


def test_classifies_five_letters_before_other_types():
    assert classify_screenshot(
        Image.new("RGB", (1080, 2400)),
        ocr_text="Угадай слово из 5 букв",
    ) == "5 букв"


def test_five_letters_verifier_returns_distinctive_ocr_evidence():
    assert verify_five_letters(
        Image.new("RGB", (1080, 2400)),
        ocr_text="Угадай слово из 5 букв",
    ) == "5 букв"
    assert verify_five_letters(
        Image.new("RGB", (1080, 2400)),
        ocr_text="Сколько букв в слове?",
    ) is None


def _five_tile_logo(tile_count):
    image = Image.new("RGB", (800, 1340), "black")
    draw = ImageDraw.Draw(image)
    for index in range(tile_count):
        left = 20 + index * 36
        draw.rectangle((left, 120, left + 32, 152), fill=(255, 220, 40))
    return image


def test_five_adjacent_yellow_logo_tiles_identify_five_letters():
    image = _five_tile_logo(5)

    assert verify_five_letters(image) == "five-tile game logo"
    assert classify_screenshot(image) == "5 букв"


def test_four_tile_logo_near_match_is_not_five_letters():
    assert classify_screenshot(_five_tile_logo(4)) == "other"


def test_five_tile_logo_in_older_screen_layout_is_recognized():
    image = Image.new("RGB", (720, 1280), "black")
    draw = ImageDraw.Draw(image)
    for index in range(5):
        left = 30 + index * 55
        draw.rectangle((left, 160, left + 50, 210), fill=(255, 220, 40))

    assert classify_screenshot(image) == "5 букв"


def test_rotated_portrait_screenshot_is_classified_after_exif_transpose():
    image = Image.new("RGB", (1340, 800))
    exif = Image.Exif()
    exif[274] = 6
    image.info["exif"] = exif.tobytes()

    assert classify_screenshot(
        image, ocr_text="Угадай слово из 5 букв") == "5 букв"


def test_landscape_image_does_not_pass_five_letters_verification():
    assert verify_five_letters(
        Image.new("RGB", (2400, 1080)),
        ocr_text="Угадай слово из 5 букв",
    ) is None


def test_unknown_screenshot_goes_to_other():
    assert classify_screenshot(
        Image.new("RGB", (1080, 2400)),
        ocr_text="Обычный снимок экрана",
    ) == "other"


def test_dry_run_does_not_move_images(tmp_path, monkeypatch):
    source = tmp_path / "Screenshot.png"
    Image.new("RGB", (576, 1280)).save(source)
    monkeypatch.setattr(
        "organize_screenshots.classify_screenshot",
        lambda image: "quizy")

    failures = organize_screenshots(tmp_path, dry_run=True)

    assert failures == 0
    assert source.exists()
    assert not (tmp_path / "quizy").exists()


def test_organizer_moves_images_and_avoids_name_collisions(tmp_path, monkeypatch):
    nested = tmp_path / "takeout"
    nested.mkdir()
    Image.new("RGB", (576, 1280)).save(nested / "Screenshot.png")
    Image.new("RGB", (576, 1280)).save(tmp_path / "Screenshot.png")
    monkeypatch.setattr(
        "organize_screenshots.classify_screenshot",
        lambda image: "quizy")

    failures = organize_screenshots(tmp_path)

    quizy = tmp_path / "quizy"
    assert failures == 0
    assert sorted(path.name for path in quizy.iterdir()) == [
        "Screenshot (2).png", "Screenshot.png"]
    assert list(nested.iterdir()) == []


def test_organizer_copies_to_output_and_skips_imported_content(
        tmp_path, monkeypatch):
    source = tmp_path / "source"
    output = tmp_path / "output"
    source.mkdir()
    image_path = source / "Screenshot.png"
    Image.new("RGB", (576, 1280), (12, 34, 56)).save(image_path)
    monkeypatch.setattr(
        "organize_screenshots.classify_screenshot",
        lambda image: "quizy")

    assert organize_screenshots(source, output_dir=output) == 0
    assert image_path.exists()
    assert (output / "quizy" / image_path.name).exists()
    assert organize_screenshots(source, output_dir=output) == 0
    assert sorted(path.name for path in (output / "quizy").iterdir()) == [
        image_path.name]


def test_organizer_rejects_output_inside_source(tmp_path):
    source = tmp_path / "source"
    source.mkdir()

    try:
        organize_screenshots(source, output_dir=source / "organized")
    except ValueError as error:
        assert "must not be inside the source" in str(error)
    else:
        raise AssertionError("expected nested output directory to be rejected")


def test_landscape_screenshot_with_category_word_is_other():
    assert classify_screenshot(
        Image.new("RGB", (1345, 919)),
        ocr_text="ПРОФИЛЬ Спорт история сделок",
    ) == "other"


def test_category_substring_is_not_a_quiz_match():
    # "Спортовары" contains "Спорт" but is a cashback category, not a quiz.
    assert classify_screenshot(
        Image.new("RGB", (576, 1280)),
        ocr_text="Выбор категорий 5% Спортовары 5% Музыка",
    ) == "other"


def test_scaled_quiz_layout_is_still_recognized():
    assert classify_screenshot(
        Image.new("RGB", (1152, 2560)),
        ocr_text="Кинематограф Какой фильм заканчивается сценой?",
    ) == "quizy"


def test_portrait_quiz_at_different_aspect_ratio_is_not_misfiled():
    assert classify_screenshot(
        Image.new("RGB", (1080, 2340)),
        ocr_text="Кинематограф Какой фильм заканчивается сценой?",
    ) == "quizy"


def test_quizy_result_without_category_is_recognized():
    assert classify_screenshot(
        Image.new("RGB", (576, 1280)),
        ocr_text="Неверно Другой вопрос за 200",
    ) == "quizy"


def test_generic_wrong_answer_text_without_result_signature_is_other():
    assert classify_screenshot(
        Image.new("RGB", (576, 1280)),
        ocr_text="Неверно",
    ) == "other"
