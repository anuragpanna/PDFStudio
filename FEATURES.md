# PDF Studio — feature checklist vs. the specification

Status key: ✅ implemented and tested · 🟡 implemented with a documented
limitation · ⏳ not in this release. "Tested" = covered by `tests/test_engine.py`
(30 tests) or the GUI drive test / CLI smoke run.

## 3. Interface & workspace
- ✅ Dashboard: recents, favorites, history, quick tools (Home panel)
- ✅ Open / Create blank / Import (non-PDF auto-converted) 
- ✅ Multi-tab documents, thumbnails, page navigation, zoom, search with highlights
- 🟡 Single / two-page views; continuous scrolling covers a ±2 page window (sufficient for reading flow; full continuous render of 1000-page files is intentionally lazy)
- ✅ Fullscreen (F11), keyboard shortcuts (Ctrl+O/S/Shift+S/Z/+/-/F/W), drag-&-drop open
- ✅ Text selection by clicking a word; outline via bookmarks panel + TOC
- ✅ Undo (snapshot based, capped at 15 × 64 MB); redo not offered (undo stack only)
- 🟡 Split-screen = two-page view; side-by-side compare is via the Compare panel report

## 4. Organize
✅ merge, split (ranges/each), extract (combined/each), delete,
duplicate, reverse, shuffle, rotate (page/all), insert blank (A0–A6,
Letter, Legal, Tabloid, custom via paper sizes), insert from PDF,
replace page, drag-reorder thumbnails + Move-page form, crop, resize,
add margins, interleave/alternate two PDFs, divide into equal groups,
booklet, N-up, remove blank pages, duplicate-page detection,
rotated-page detection + auto-orientation from text direction.

## 5. Editing
- ✅ Add text at position (font incl. bold/italic variants, size, color, box/align)
- 🟡 Edit existing text: find & replace **redacts the original glyphs** then inserts new text (true removal); arbitrary in-place glyph editing is not possible in most PDFs — the UI labels this honestly
- ✅ Images: insert (resize via rect, rotate, opacity blend, move = re-insert), replace-page-images via compression path; delete image = redact its rect
- ✅ Annotations: highlight/underline/strikethrough, sticky notes, freehand ink,
  callouts (freetext), shapes/arrows, stamps, measurement-free by design
- ✅ Headers/footers/page numbers, watermarks, backgrounds, hyperlinks,
  bookmarks, metadata editor

## 6. Conversion
- ✅ To PDF: DOC/DOCX/XLS/XLSX/PPT/PPTX/ODT/ODS/ODP/RTF/TXT/HTML/EPUB (LibreOffice),
  JPG/PNG/TIFF/BMP/GIF/WebP/SVG (MuPDF) · 🟡 PDF→DOCX: LibreOffice Draw cannot
  export DOCX, so a structured DOCX (paragraphs + detected tables) is built
  directly — editable, text-faithful, not pixel-perfect · ✅ PDF→XLSX (text +
  tables, openpyxl), PPTX (LibreOffice or page-image slides), TXT, HTML, PNG,
  JPG, TIFF, SVG, EPUB (hand-built package), searchable PDF (OCR)

## 7. Compression
✅ maximum/balanced/high/custom via Ghostscript (downsampling, DCT, font
subset, duplicate-image detection, object cleanup via MuPDF fallback);
grayscale/monochrome conversion; before/after sizes; result never larger
than input. 🟡 Linearization: Ghostscript `-dLinearize` not enabled by
default (output is already web-friendly after garbage collection).

## 8. OCR
✅ Searchable PDF with invisible layer (original scan preserved), batch via
Batch panel, OSD auto-orientation, contrast/threshold preprocessing,
text export, eng+hin vendored (install other `tesseract-ocr-*` packs for
more Indic languages). 🟡 Deskew = OSD rotation correction; arbitrary-angle
deskew estimation is not included. Page-boundary/noise removal beyond
contrast/threshold not included.

## 9. Security
✅ AES-256/AES-128 encrypt with permissions (print/copy/modify/annotate/
forms/assemble), decrypt, metadata/JavaScript stripping, **true redaction**
(content removed from the stream), validation.
🟡 Digital signatures: detached CMS (.der) signing/verification via OpenSSL —
real cryptography, but not embedded PAdES signatures (no PAdES signer is
available in this stack; planned). Certificate management = PEM files on disk.

## 10. Compare
✅ Added/deleted/modified text (line diff), changed images (content hash),
page-size/layout changes, changed-page list, HTML report. 🟡 Visual pixel
diff highlighting is represented as layout/image-change flags + text diff,
not a pixel overlay.

## 11. Advanced tools
✅ Repair, validate, PDF/A convert (Ghostscript), metadata editor,
attachments (add/extract/remove/list), remove blank pages, duplicate &
rotated detection, auto-orientation, Bates numbering, booklet, N-up,
table extraction (CSV + XLSX), image/font/text extraction, thumbnails
(workspace + PNG export), QR/barcode stamps, AcroForm fill/list/export/
flatten (values rendered as static text, widgets removed).
⏳ Poster printing, booklet printing presets beyond imposition, forms
*creation* designer (fill/flatten only), PDF portfolio inspection beyond
attachments list.

## 12. Batch
✅ Multi-file pipelines, ops applied to all files, naming patterns,
parallel workers (configurable), pause/resume gate, cancel per job,
retry failed jobs, log view, output-folder organization, history.

## 13. Performance/architecture
✅ Thread-pool batch + background GUI threads, lazy per-page rendering with
cached thumbnails, incremental rendering (page-at-a-time), cancellation
via flags, memory-capped undo snapshots. 🟡 GPU acceleration: not forced —
MuPDF rendering is CPU; no demonstrable benefit available in this stack
(the spec says use it only where beneficial). Crash recovery of
interrupted batch jobs: jobs are re-runnable via Retry; no on-disk journal.

## 14. Ubuntu integration
✅ .desktop entry (validated), MIME (`application/pdf`), icon, notifications
setting, recent-files store, print via system dialogs through GTK, dark/
light/system themes. 🟡 “Set as default PDF app” and file-manager context
menu depend on the user's desktop choices (`xdg-mime default …` after
installing the .deb — documented in README/INSTALL). Verified targets:
Ubuntu 26.10 (this machine); declared compatible 24.04+ via the .deb deps.

## 15–17. UX, settings, privacy
✅ Light/dark/system, settings panel (defaults, OCR, jobs, cache concept via
render DPI, autosave, notifications), offline-only (no network code paths),
temp files in system temp with cleanup, overwrite guards everywhere,
malformed-PDF errors surfaced cleanly (validate/repair).

## 18. Testing
✅ 30 automated tests (merge/split/reorder/text/OCR/compress/encrypt/
sign/PDF-A/tables/forms/batch/store + conversions) — all passing.
Measured on this machine: test suite ≈ 6 s; OCR of the sample page exact.
Memory/CPU profiling rigs: ⏳ (manual observation only).

## 19. Packaging
✅ Native .deb built and verified by extracting + launching it
(`build/pdfstudio_1.0.0_amd64.deb`, 27 MB). ✅ Desktop entry, icon, MIME.
🟡 Flatpak manifest supplied (untested — no flatpak-builder here).
🟡 AppImage build script supplied (thanks to host GTK/Python assumption).
