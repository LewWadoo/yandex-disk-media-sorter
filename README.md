# Yandex Disk Media Sorter

Download photos, videos, and screenshots from a specific Yandex Disk folder,
sort them into local inboxes, and optionally process Quizy screenshots with
[`quizy-extractor`](https://github.com/LewWadoo/quizy-extractor).

## Requirements

- Python 3.10+
- `rclone` configured with access to Yandex Disk
- Tesseract OCR with Russian and English language data
- The `quizy-extractor` repository and its Python dependencies for the
  integrated Quizy workflow

Install this project's dependencies:

```bash
git clone https://github.com/LewWadoo/yandex-disk-media-sorter.git
cd yandex-disk-media-sorter
python3 -m pip install -r requirements.txt
```

By default, the integrated workflow expects `quizy-extractor` to be a sibling
directory of this repository. For a different location, set
`QUIZY_EXTRACTOR_SRC` to the extractor's `src` directory:

```bash
export QUIZY_EXTRACTOR_SRC=/path/to/quizy-extractor/src
```

Install the Python dependencies used by `quizy-extractor` as described in its
README before using the integrated workflow.

The sorter uses the `quizy_categories` list in `config.yaml` to classify
screenshots. Quizy result screens are also recognized when the category has
scrolled off-screen, using the paired “Неверно” and “Другой вопрос за 200”
labels. Keep the configured categories aligned with the extractor's
`known_categories`.

The intake recognizes Samsung Galaxy Tab A7 Lite screenshots from their
`SM-T220`, `SM-T225`, or `SM-T227` metadata and native 800×1340 screen size.
Device metadata alone does not classify camera photos as screenshots. The
`5 букв` detector also checks for the game's five adjacent yellow logo tiles,
so older screen layouts that lack readable OCR text can still be sorted.

## Integrated Yandex intake

First preview the source. Dry runs use temporary storage and do not write to
local category folders, extract questions, or modify Yandex Disk:

```bash
python3 src/process_yandex_screenshots.py \
    --remote-dir 'yandex:/Фотокамера' --dry-run
```

After reviewing the preview, run the workflow. By default, Yandex source files
are moved to Trash only after byte-identical local copies have been verified.
Use `--keep-source` to preserve all cloud originals:

```bash
python3 src/process_yandex_screenshots.py \
    --remote-dir 'yandex:/Фотокамера' --keep-source
```

The command accepts only a specific directory below the configured remote, not
the remote root. It skips exact local duplicates and repeated files within the
remote folder. Screenshots are classified into `quizy/unprocessed`, `5 букв`,
and `other` under `~/Pictures/Screenshots`, without device-specific category folders. Existing
device-specific `5 букв`, `quizy`, and `other` trees are consolidated into
those shared categories the next time the integrated workflow runs. Processed
Quizy screenshots are archived by the extractor. Camera photos go to
`~/Pictures/inbox/YYYY/MM/DD`; videos go to `~/Videos/inbox/YYYY/MM/DD`.
Media without a capture date goes under `undated`.

Run the command once for each Yandex source folder you want to import, for
example:

```bash
python3 src/process_yandex_screenshots.py \
    --remote-dir 'yandex:/Фото и видео' --dry-run
```

Useful options:

- `--dir`: screenshots root (default `~/Pictures/Screenshots`)
- `--org` and `--img-dir`: Quizy database and image destinations
- `--status`: extraction status ledger
- `--keep-source`: do not move remote items to Trash
- `--dry-run`: preview without persistent changes
- `--staging-dir`: reuse a workspace after an interrupted download
- `--reprocess`: retry extraction for all local Quizy screenshots

## Standalone tools

The non-destructive importer can copy and categorize images without invoking
the extractor or deleting cloud files:

```bash
python3 src/import_yandex_screenshots.py \
    --remote-dir 'yandex:/Скриншоты' --dry-run
```

To check that files in `5 букв` contain explicit OCR evidence:

```bash
python3 src/verify_five_letters.py ~/Pictures/Screenshots/5\ букв
```

## Tests

```bash
python3 -m pip install -r requirements-dev.txt
python3 -m pytest tests/ -q
```
