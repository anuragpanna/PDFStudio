# PDF Studio — Ultimate PDF Manipulation Suite for Ubuntu Linux

A native **GTK4 + libadwaita** desktop application for creating, editing,
organizing, converting, compressing, OCR-ing, securing, comparing and
batch-processing PDF documents. Fully offline: documents never leave your
machine, there is no account and no telemetry.


## Quick start

### Install the .deb (Ubuntu 24.04 / 26.04+)

```sh
sudo apt install ./build/pdfstudio_1.0.0_amd64.deb
pdfstudio
```

Uninstall: `sudo apt remove pdfstudio`

Optional — make PDF Studio the default PDF viewer and add it to the
file-manager "Open With" menu:

```sh
xdg-mime default com.pdfstudio.PDFStudio.desktop application/pdf
update-desktop-database ~/.local/share/applications
```

### Run from source (no install)

```sh
./scripts/fetch-vendor.sh     # one-time: vendored PyMuPDF/segno/openpyxl + Tesseract (eng/hin)
./run.sh                      # GUI
./run.sh mydoc.pdf            # open a document
PYTHONPATH=vendor:. python3 -m pdfstudio.cli info mydoc.pdf
```

### Develop / test

```sh
PYTHONPATH=vendor:. python3 -m unittest discover -s tests -v   # 30 tests
./packaging/build-deb.sh                                       # rebuild .deb
```

Dependencies on the system: Python ≥ 3.12, PyGObject GTK 4 + libadwaita,
Pillow, pycairo, Poppler utils, Ghostscript, OpenSSL. LibreOffice and
Tesseract are optional but recommended (DOCX export quality, extra OCR
languages). PyMuPDF, segno, openpyxl and a vendored Tesseract (English +
Hindi) ship in `vendor/` / `vendor_tesseract/` so the app works offline
out of the box.

## What it does

| Area | Highlights |
|---|---|
| **Workspace** | Multi-tab, thumbnails (drag to reorder), zoom, single / two-page / continuous view, full-text search with highlighting, word selection by clicking, outline/bookmarks, freehand ink annotation, snapshot undo (Ctrl+Z), fullscreen, drag-&-drop files, keyboard shortcuts |
| **Organize** | Merge, split by ranges or per page, extract pages (combined or individual), delete, duplicate, reverse, shuffle, rotate, insert blank/from another PDF, replace page, crop, resize to A0–A6/Letter/Legal/Tabloid/custom, add margins, interleave two PDFs, divide into equal groups, remove blank pages, duplicate-page detection, auto-orientation, booklet & N-up imposition |
| **Edit** | Add text (font/size/color/position/box), find & replace, redaction-style text removal, insert images (with opacity), highlight/underline/strikethrough, sticky notes, callouts, shapes & arrows, stamps, watermarks, headers/footers/page numbers, page backgrounds, hyperlinks, bookmarks, QR codes & barcodes, Bates numbering, full metadata editor, AcroForm fill + flatten |
| **Convert** | PDF → TXT/HTML/PNG/JPG/TIFF/SVG/EPUB/DOCX/XLSX/PPTX/searchable PDF; DOC/DOCX/XLS(/X)/PPT(/X)/ODT/ODS/ODP/RTF/TXT/HTML/EPUB/images/SVG → PDF (LibreOffice + MuPDF). Single-file and batch |
| **Compress** | Maximum / balanced / high-quality / custom (image DPI, JPEG quality, grayscale/monochrome via Ghostscript), font subsetting, before/after sizes; output is never larger than the input |
| **OCR & Scan** | Tesseract OCR to searchable PDF (invisible text layer, original scan preserved), OSD auto-orientation/deskew, contrast/threshold preprocessing, multi-language (eng, hin vendored; install `tesseract-ocr-*` for more, incl. other Indic scripts), OCR text extraction |
| **Security** | AES-256 password encryption with per-permission control (print/copy/edit/annotate/forms), decryption, metadata & JavaScript removal, true redaction (content removed), detached CMS digital signatures + verification (OpenSSL), validation, repair, PDF/A conversion (Ghostscript) |
| **Compare** | Page-count, added/deleted/modified text, image & layout changes, side-by-side data in a report + exportable HTML report |
| **Batch** | Multi-file pipelines (e.g. OCR → compress → PNG), naming patterns (`{stem}_{op}.pdf`), parallel workers, pause/resume, cancel, retry, per-job log, history in SQLite |
| **Advanced** | Extract images/fonts/tables (CSV), embedded attachments manager, repair/validate, thumbnails & page rendering, QR/barcode stamps, form fill/export/flatten |

Settings (theme system/light/dark, default folders, OCR language/DPI,
parallel jobs, render DPI, autosave, notifications) persist to
`~/.config/pdfstudio/settings.json`; recents/favorites/history to
`~/.local/share/pdfstudio/pdfstudio.db`.

## CLI

Every engine operation is also available headlessly:

```sh
pdfstudio info in.pdf
pdfstudio merge out.pdf a.pdf b.pdf
pdfstudio split in.pdf 'part{n}.pdf' --ranges '1-10,11-20'
pdfstudio compress in.pdf out.pdf --mode balanced
pdfstudio encrypt in.pdf out.pdf --password SECRET --allow print,copy
pdfstudio ocr scan.pdf searchable.pdf --lang eng+hin
pdfstudio to-docx in.pdf out.docx
pdfstudio compare a.pdf b.pdf --report report.html
```

Run `python3 -m pdfstudio.cli --help` for the full list.

## Architecture

```
pdfstudio/
  core.py    PDF engine (PyMuPDF + Ghostscript + LibreOffice): organize,
             edit, convert, compress, security, compare, extract, sign
  ocr.py     Tesseract wrapper: searchable PDF layer, OSD deskew, preprocessing
  batch.py   Thread-pool pipeline engine: pause/resume/cancel/retry, naming
  store.py   JSON settings + SQLite recents/history/favorites
  app.py     GTK4/libadwaita UI (sidebar panels, multi-tab workspace)
  cli.py     Headless CLI mirroring the GUI operations
vendor/        PyMuPDF, segno, openpyxl wheels (offline)
vendor_tesseract/  Tesseract + eng/hin data (offline OCR)
packaging/     .deb builder, desktop entry, icon, MIME, Flatpak manifest, AppImage script
tests/         30 unittest cases over generated documents
```

Design notes and honest limitations are in [FEATURES.md](FEATURES.md);
the implementation also mirrors the development checklist there.

## A note on the tech stack choice

The specification recommended Rust + GTK4. This build targets the same
native GTK4/libadwaita desktop experience in Python/PyGObject because the
development machine has no GTK4 development headers and no passwordless
sudo to install them, while a Python build runs and is fully testable
today. The engine/UI separation (`core.py` behind a clean file-level API)
keeps the door open to re-implementing the engine in Rust (e.g. lopdf)
without touching the UI. Nothing is an Electron/web wrapper.
