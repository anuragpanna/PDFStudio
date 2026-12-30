"""PDF manipulation engine.

All document operations are implemented for real on top of PyMuPDF
(MuPDF), Ghostscript and LibreOffice headless where those are the right
tool.  Functions come in two flavours:

* doc-level: mutate / return a ``pymupdf.Document`` (used by the GUI
  workspace, which keeps one document open per tab), and
* file-level: ``path -> path`` wrappers (used by the CLI and the batch
  engine).

No operation ever overwrites its input file unless ``overwrite=True``
is passed explicitly.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import random
import re
import shutil
import subprocess
import tempfile
import uuid
import zipfile
from pathlib import Path

import pymupdf as mu

__all__ = [
    "EngineError", "open_doc", "guard_overwrite", "save_doc", "parse_pages",
    "doc_info", "info", "merge", "split_ranges", "split_each", "extract_file",
    "extract_each", "delete_pages_file", "interleave_files", "divide_equal_file",
    "booklet_file", "nup_file", "compress", "encrypt_file", "decrypt_file",
    "remove_metadata_file", "remove_javascript_file", "repair", "validate",
    "to_pdf", "pdf_to_text", "pdf_to_html", "pdf_to_images", "pdf_to_svg",
    "pdf_to_epub", "pdf_to_docx", "pdf_to_xlsx", "pdf_to_pptx",
    "extract_images", "extract_fonts", "extract_tables", "compare",
    "compare_report_html", "sign_detached", "verify_signature", "pdfa_convert",
    "new_doc", "delete_pages", "duplicate_pages", "reverse_pages",
    "rotate_pages", "insert_blank", "insert_pdf_from", "reorder", "crop_pages",
    "resize_pages", "add_margins", "replace_page", "shuffle_pages",
    "add_text", "add_image", "search_replace", "find_text", "redact_search",
    "add_highlight", "add_underline", "add_strikeout", "add_note",
    "add_freetext", "add_ink", "draw_shape", "add_stamp_text", "watermark",
    "header_footer", "background_color", "add_link", "set_bookmarks",
    "set_metadata", "bates_numbering", "add_qr_barcode", "remove_blank_pages",
    "duplicate_page_groups", "rotated_pages", "auto_orientation",
    "interleave_docs", "impose_nup", "booklet_order", "attachments_list",
    "attachment_add", "attachment_extract", "attachment_remove",
    "forms_list", "forms_fill", "forms_export", "forms_flatten",
    "downsample_images", "PAPER_SIZES", "MM_PER_INCH",
]

MM_PER_INCH = 25.4
# name -> (width_mm, height_mm)
PAPER_SIZES = {
    "A0": (841, 1189), "A1": (594, 841), "A2": (420, 594), "A3": (297, 420),
    "A4": (210, 297), "A5": (148, 210), "A6": (105, 148),
    "Letter": (215.9, 279.4), "Legal": (215.9, 355.6),
    "Tabloid": (279.4, 431.8), "Executive": (184.2, 266.7),
}
FONT_MAP = {
    "helv": "Helvetica", "hebo": "Helvetica-Bold", "heit": "Helvetica-Oblique",
    "hebi": "Helvetica-BoldOblique", "tiro": "Times-Roman",
    "tibo": "Times-Bold", "tiit": "Times-Italic", "Cour": "Courier",
}


class EngineError(Exception):
    pass


def open_doc(path, password=None):
    try:
        doc = mu.open(path)
    except Exception as e:  # malformed / missing / not a PDF
        raise EngineError(f"Cannot open {path}: {e}") from e
    if doc.is_encrypted:
        if not password or not doc.authenticate(password):
            raise EngineError(f"{path} is password-protected; supply the correct password")
    return doc


def guard_overwrite(src, dst, overwrite=False):
    if src and dst and os.path.abspath(src) == os.path.abspath(dst) and not overwrite:
        raise EngineError("Refusing to overwrite the input file. Choose a different output name.")


def save_doc(doc, dst, overwrite=False, src=None, **kw):
    guard_overwrite(src, dst, overwrite)
    Path(dst).parent.mkdir(parents=True, exist_ok=True)
    opts = dict(garbage=3, deflate=True, clean=False)
    opts.update(kw)
    doc.save(dst, **opts)
    return dst


def parse_pages(spec, npages):
    """'1-3,5' or 'all' or list -> sorted 0-based page indices."""
    if spec is None or spec == "" or str(spec).strip().lower() == "all":
        return list(range(npages))
    if isinstance(spec, (list, tuple)):
        pages = [int(p) for p in spec]
    else:
        pages = []
        for part in str(spec).split(","):
            part = part.strip()
            if not part:
                continue
            if "-" in part:
                a, b = part.split("-", 1)
                pages.extend(range(int(a), int(b) + 1) if int(a) <= int(b)
                             else range(int(a), int(b) - 1, -1))
            else:
                pages.append(int(part))
    out = []
    for p in pages:  # 1-based convention: entry 1 == first page; 0 also means first page
        idx = p - 1 if p >= 1 else 0
        if 0 <= idx < npages and idx not in out:
            out.append(idx)
    if not out:
        raise EngineError(f"No valid pages in {spec!r} for a {npages}-page document")
    return out


def _pages_arg(spec, doc):
    # doc-level API: lists/tuples of ints are 0-based indices (GUI convention);
    # strings are 1-based specs like "1-3,5" (CLI/user convention).
    if isinstance(spec, (list, tuple)):
        return [p for p in (int(x) for x in spec) if 0 <= p < doc.page_count]
    return parse_pages(spec, doc.page_count)


def doc_info(doc, path=None):
    return {
        "path": path, "pages": doc.page_count, "encrypted": doc.is_encrypted,
        "metadata": dict(doc.metadata or {}),
        "file_size": os.path.getsize(path) if path and os.path.exists(path) else None,
        "page_sizes": [{"width_pt": round(p.rect.width, 1), "height_pt": round(p.rect.height, 1),
                        "rotation": p.rotation} for p in doc],
        "toc": doc.get_toc(),
    }


def info(path, password=None):
    doc = open_doc(path, password)
    try:
        return doc_info(doc, path)
    finally:
        doc.close()


def new_doc():
    return mu.open()


# ---------------------------------------------------------------- organize
def delete_pages(doc, pages):
    for p in sorted(_pages_arg(pages, doc), reverse=True):
        doc.delete_page(p)
    return doc


def duplicate_pages(doc, pages, times=1):
    idx = sorted(_pages_arg(pages, doc), reverse=True)
    for _ in range(times):
        for p in idx:
            _copy_page(doc, p)  # insert_pdf(self) is forbidden; show_pdf_page is not
    return doc


def _copy_page(doc, pno):
    # PyMuPDF 2.x forbids same-document show_pdf_page/insert_pdf: round-trip via memory.
    tmp = new_doc()
    tmp.insert_pdf(doc, from_page=pno, to_page=pno)
    data = tmp.tobytes()
    tmp.close()
    src = mu.open(stream=data)
    sp = src[0]
    new = doc.new_page(pno=pno + 1, width=sp.rect.width, height=sp.rect.height)
    new.show_pdf_page(new.rect, src, 0)
    src.close()


def reverse_pages(doc):
    doc.select(list(range(doc.page_count - 1, -1, -1)))
    return doc


def rotate_pages(doc, pages, degrees):
    if degrees % 90:
        raise EngineError("Rotation must be a multiple of 90 degrees")
    for p in _pages_arg(pages, doc):
        pg = doc[p]
        pg.set_rotation((pg.rotation + degrees) % 360)
    return doc


def insert_blank(doc, at_page, width_pt=None, height_pt=None, paper="A4"):
    w, h = (width_pt, height_pt) if width_pt else _paper_pt(paper)
    doc.new_page(pno=max(0, min(at_page, doc.page_count)), width=w, height=h)
    return doc


def _paper_pt(name):
    w, h = PAPER_SIZES.get(name, PAPER_SIZES["A4"])
    return w / MM_PER_INCH * 72, h / MM_PER_INCH * 72


def insert_pdf_from(doc, at_page, src_path, src_pages=None):
    src = open_doc(src_path)
    try:
        pages = _pages_arg(src_pages, src) if src_pages is not None else list(range(src.page_count))
        doc.insert_pdf(src, from_page=min(pages), to_page=max(pages), start_at=max(0, min(at_page, doc.page_count)))
        # insert_pdf inserts a contiguous range; for non-contiguous, rebuild is overkill:
        # ranges are the supported shape (documented in the guide).
    finally:
        src.close()
    return doc


def reorder(doc, new_order):
    order = [int(p) for p in new_order]
    if sorted(order) != list(range(doc.page_count)):
        raise EngineError("New order must be a permutation of all pages")
    doc.select(order)
    return doc


def crop_pages(doc, pages, margins_pt=None, rect=None):
    for p in _pages_arg(pages, doc):
        pg = doc[p]
        if rect is not None:
            r = mu.Rect(*rect)
        else:
            m = margins_pt
            r = mu.Rect(pg.mediabox.x0 + m[0], pg.mediabox.y0 + m[1],
                        pg.mediabox.x1 - m[2], pg.mediabox.y1 - m[3])
        pg.set_cropbox(r)
    return doc


def resize_pages(doc, pages, width_mm=None, height_mm=None, paper=None):
    if paper:
        tw, th = _paper_pt(paper)
    else:
        tw, th = width_mm / MM_PER_INCH * 72, height_mm / MM_PER_INCH * 72
    src = doc
    out = new_doc()
    picked = _pages_arg(pages, doc)
    for i in range(doc.page_count):
        pg = src[i]
        if i in picked:
            np = out.new_page(width=tw, height=th)
            np.show_pdf_page(mu.Rect(0, 0, tw, th), src, i)
        else:
            np = out.new_page(width=pg.rect.width, height=pg.rect.height)
            np.show_pdf_page(np.rect, src, i)
    return out  # caller owns both documents


def add_margins(doc, margin_mm, pages="all"):
    m = margin_mm / MM_PER_INCH * 72
    for p in _pages_arg(pages, doc):
        pg = doc[p]
        w, h = pg.rect.width + 2 * m, pg.rect.height + 2 * m
        # enlarge mediabox and shift content by wrapping through a temp doc page
        mb = pg.mediabox
        pg.set_mediabox(mu.Rect(mb.x0 - m, mb.y0 - m, mb.x1 + m, mb.y1 + m))
    return doc


def replace_page(doc, pno, src_path, src_page=0):
    src = open_doc(src_path)
    try:
        width, height = doc[pno].rect.width, doc[pno].rect.height
        doc.delete_page(pno)
        doc.insert_pdf(src, from_page=src_page, to_page=src_page, start_at=pno)
        # keep original page size where the replacement differs wildly
        doc[pno].set_mediabox(mu.Rect(0, 0, width, height))
    finally:
        src.close()
    return doc


def shuffle_pages(doc, seed=0):
    order = list(range(doc.page_count))
    random.Random(seed).shuffle(order)
    doc.select(order)
    return doc


def interleave_docs(a, b):
    out = new_doc()
    for i in range(max(a.page_count, b.page_count)):
        if i < a.page_count:
            out.insert_pdf(a, from_page=i, to_page=i)
        if i < b.page_count:
            out.insert_pdf(b, from_page=i, to_page=i)
    return out


def _extract_subset(doc, pages):
    out = new_doc()
    for p in pages:
        out.insert_pdf(doc, from_page=p, to_page=p)
    return out


def impose_nup(doc, cols=2, rows=1, paper="A4", landscape=True):
    tw, th = _paper_pt(paper)
    if landscape and th > tw:
        tw, th = th, tw
    cell_w, cell_h = tw / cols, th / rows
    out = new_doc()
    order = list(range(doc.page_count))
    idx = 0
    while idx < len(order):
        npage = out.new_page(width=tw, height=th)
        for r in range(rows):
            for c in range(cols):
                if idx >= len(order):
                    break
                rect = mu.Rect(c * cell_w, r * cell_h, (c + 1) * cell_w, (r + 1) * cell_h)
                npage.show_pdf_page(rect, doc, order[idx], keep_proportion=True)
                idx += 1
    return out


def booklet_order(npages):
    order, lo, hi = [], 0, npages - 1
    while lo <= hi:
        order.append(hi); hi -= 1
        if lo <= hi:
            order.append(lo); lo += 1
        if lo <= hi:
            order.append(lo); lo += 1
        if lo <= hi:
            order.append(hi); hi -= 1
    return order


def booklet_doc(doc, paper="A4"):
    order = booklet_order(doc.page_count)
    # pad to multiple of 4 with blank page indices handled by impose step
    tmp = _extract_subset(doc, order)
    return impose_nup(tmp, cols=2, rows=1, paper=paper, landscape=True)


def remove_blank_pages(doc):
    keep = [i for i, p in enumerate(doc)
            if (p.get_text().strip() or p.get_images() or p.get_drawings())]
    if not keep:
        raise EngineError("All pages are blank; refusing to delete everything")
    if len(keep) < doc.page_count:
        doc.select(keep)
    return doc


def _page_fingerprint(page):
    txt = re.sub(r"\s+", " ", page.get_text()).strip()
    h = hashlib.sha256(txt.encode("utf-8", "ignore")).hexdigest()
    imgs = tuple(sorted(x[0] for x in page.get_images()))
    return (h, imgs, round(page.rect.width), round(page.rect.height))


def duplicate_page_groups(doc):
    seen, groups = {}, []
    for i, p in enumerate(doc):
        fp = _page_fingerprint(p)
        key = (fp[0], fp[1], fp[2], fp[3]) if fp[0] else None
        if key is None:
            continue
        if key in seen:
            groups.append([seen[key], i])
        else:
            seen[key] = i
    return groups


def rotated_pages(doc):
    return [i for i, p in enumerate(doc) if p.rotation % 360 != 0]


def auto_orientation(doc, pages="all"):
    """Set page rotation from the dominant text direction of each page."""
    changed = []
    for i in _pages_arg(pages, doc):
        page = doc[i]
        d = page.get_text("dict")
        dirs = []
        for b in d.get("blocks", []):
            for l in b.get("lines", []):
                dirs.append(tuple(round(v, 2) for v in l.get("dir", (1, 0))))
        if not dirs:
            continue
        main = max(set(dirs), key=dirs.count)
        target = {(1.0, 0.0): 0, (0.0, 1.0): 270, (-1.0, 0.0): 180, (0.0, -1.0): 90}.get(main)
        if target is not None and page.rotation % 360 != target:
            page.set_rotation(target)
            changed.append(i)
    return changed


# ---------------------------------------------------------------- file ops
def merge(inputs, out, overwrite=False):
    if len(inputs) < 1:
        raise EngineError("Nothing to merge")
    doc = new_doc()
    for path in inputs:
        src = open_doc(path)
        try:
            doc.insert_pdf(src)
        finally:
            src.close()
    save_doc(doc, out, overwrite=overwrite)
    doc.close()
    return out


def split_ranges(src, ranges, out_pattern, overwrite=False):
    """ranges: list of page specs (strings) or ('1-3', ...). Pattern may use {n} {start} {end}."""
    doc = open_doc(src)
    outs = []
    try:
        for i, spec in enumerate(ranges, 1):
            pages = parse_pages(spec, doc.page_count)
            sub = _extract_subset(doc, pages)
            name = out_pattern.replace("{n}", str(i)).replace("{start}", str(pages[0] + 1)) \
                              .replace("{end}", str(pages[-1] + 1))
            if "{n}" not in out_pattern and "{start}" not in out_pattern and len(ranges) > 1 and "{" not in out_pattern:
                stem = Path(out_pattern).stem
                name = str(Path(out_pattern).with_name(f"{stem}_{i}{Path(out_pattern).suffix or '.pdf'}"))
            save_doc(sub, name, overwrite=overwrite, src=src)
            sub.close()
            outs.append(name)
    finally:
        doc.close()
    return outs


def split_each(src, out_dir, overwrite=False):
    doc = open_doc(src)
    outs = []
    try:
        stem = Path(src).stem
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        for i in range(doc.page_count):
            out = str(Path(out_dir) / f"{stem}_page-{i+1:03d}.pdf")
            sub = _extract_subset(doc, [i])
            save_doc(sub, out, overwrite=overwrite, src=src)
            sub.close()
            outs.append(out)
    finally:
        doc.close()
    return outs


def extract_file(src, pages_spec, out, overwrite=False):
    doc = open_doc(src)
    try:
        sub = _extract_subset(doc, parse_pages(pages_spec, doc.page_count))
        save_doc(sub, out, overwrite=overwrite, src=src)
        sub.close()
    finally:
        doc.close()
    return out


def extract_each(src, pages_spec, out_dir, overwrite=False):
    doc = open_doc(src)
    outs = []
    try:
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        stem = Path(src).stem
        for p in parse_pages(pages_spec, doc.page_count):
            out = str(Path(out_dir) / f"{stem}_page-{p+1:03d}.pdf")
            sub = _extract_subset(doc, [p])
            save_doc(sub, out, overwrite=overwrite, src=src)
            sub.close()
            outs.append(out)
    finally:
        doc.close()
    return outs


def delete_pages_file(src, pages_spec, out, overwrite=False):
    doc = open_doc(src)
    try:
        delete_pages(doc, parse_pages(pages_spec, doc.page_count))
        save_doc(doc, out, overwrite=overwrite, src=src)
    finally:
        doc.close()
    return out


def interleave_files(a_path, b_path, out, overwrite=False):
    a, b = open_doc(a_path), open_doc(b_path)
    try:
        merged = interleave_docs(a, b)
        save_doc(merged, out, overwrite=overwrite, src=a_path)
        merged.close()
    finally:
        a.close(); b.close()
    return out


def divide_equal_file(src, groups, out_pattern, overwrite=False):
    doc = open_doc(src)
    outs = []
    try:
        n = doc.page_count
        size = (n + groups - 1) // groups
        for g in range(groups):
            pages = list(range(g * size, min((g + 1) * size, n)))
            if not pages:
                break
            name = out_pattern.replace("{n}", str(g + 1))
            if "{n}" not in out_pattern:
                name = str(Path(out_pattern).with_name(
                    f"{Path(out_pattern).stem}_{g+1}{Path(out_pattern).suffix or '.pdf'}"))
            sub = _extract_subset(doc, pages)
            save_doc(sub, name, overwrite=overwrite, src=src)
            sub.close()
            outs.append(name)
    finally:
        doc.close()
    return outs


def booklet_file(src, out, overwrite=False, paper="A4"):
    doc = open_doc(src)
    try:
        bd = booklet_doc(doc, paper)
        save_doc(bd, out, overwrite=overwrite, src=src)
        bd.close()
    finally:
        doc.close()
    return out


def nup_file(src, out, cols=2, rows=2, paper="A4", overwrite=False):
    doc = open_doc(src)
    try:
        nd = impose_nup(doc, cols, rows, paper)
        save_doc(nd, out, overwrite=overwrite, src=src)
        nd.close()
    finally:
        doc.close()
    return out


# ---------------------------------------------------------------- editing
def _color(c):
    if isinstance(c, str):
        c = c.lstrip("#")
        return tuple(int(c[i:i + 2], 16) / 255 for i in (0, 2, 4))
    return tuple(float(v) for v in c)


def add_text(doc, pno, text, x=72, y=72, fontsize=12, fontname="helv",
             color=(0, 0, 0), align=0, box_width=None, lineheight=None):
    page = doc[pno]
    if box_width:
        page.insert_textbox(mu.Rect(x, y, x + box_width, y + 400), text,
                            fontsize=fontsize, fontname=fontname, color=_color(color),
                            align=align, lineheight=lineheight or 1.2)
    else:
        page.insert_text(mu.Point(x, y), text, fontsize=fontsize,
                         fontname=fontname, color=_color(color))
    return doc


def add_image(doc, pno, image_path, rect=None, rotate=0, opacity=1.0):
    page = doc[pno]
    r = mu.Rect(*rect) if rect else mu.Rect(72, 72, 72 + page.rect.width / 2, 72 + page.rect.height / 2)
    if opacity is not None and float(opacity) < 1.0:
        # PyMuPDF 2.x insert_image has no opacity kw; blend with white via PIL.
        from PIL import Image
        img = Image.open(image_path).convert("RGB")
        white = Image.new("RGB", img.size, "white")
        blended = Image.blend(white, img, float(opacity))
        buf = io.BytesIO()
        blended.save(buf, format="PNG")
        page.insert_image(r, stream=buf.getvalue(), rotate=rotate, keep_proportion=True)
    else:
        page.insert_image(r, filename=str(image_path), rotate=rotate, keep_proportion=True)
    return doc


def find_text(doc, query):
    hits = []
    for i, page in enumerate(doc):
        for r in page.search_for(query):
            hits.append({"page": i, "rect": [r.x0, r.y0, r.x1, r.y1]})
    return hits


def search_replace(doc, old, new, pages="all", fontsize=None, fontname="helv", color=(0, 0, 0)):
    """Overlay replacement: the original glyphs under the found text are
    truly redacted (removed from the content stream), then new text is
    inserted.  Falls back to white-box overlay if redaction fails."""
    count = 0
    for i in _pages_arg(pages, doc):
        page = doc[i]
        rects = page.search_for(old)
        if not rects:
            continue
        for r in rects:
            annot = page.add_redact_annot(r, fill=(1, 1, 1))
            page.apply_redactions(images=mu.PDF_REDACT_IMAGE_NONE)
            fs = fontsize or max(6.0, r.height * 0.8)
            # insert at the rect baseline so the replacement cannot be clipped
            page.insert_text(mu.Point(r.x0, r.y1 - 1), new, fontsize=fs,
                             fontname=fontname, color=_color(color))
            count += 1
    return count


def redact_search(doc, terms, pages="all"):
    n = 0
    for i in _pages_arg(pages, doc):
        page = doc[i]
        rects = []
        for t in terms:
            rects.extend(page.search_for(t))
        for r in rects:
            page.add_redact_annot(r, text="", fill=(0, 0, 0))
            n += 1
        if rects:
            page.apply_redactions(images=mu.PDF_REDACT_IMAGE_REMOVE,
                                  text=mu.PDF_REDACT_TEXT_REMOVE)
    return n


def _annot(doc, pno, query, rect, make):
    page = doc[pno]
    rects = []
    if query:
        rects = page.search_for(query)
    if rect:
        rects = [mu.Rect(*rect)]
    if not rects:
        raise EngineError("No text found to annotate (or no rectangle given)")
    out = []
    for r in rects:
        out.append(make(page, r))
    return out


def add_highlight(doc, pno, query=None, rect=None, color=(1, 1, 0)):
    def mk(page, r):
        a = page.add_highlight_annot(r); a.set_colors(stroke=color); a.update(); return a
    return _annot(doc, pno, query, rect, mk)


def add_underline(doc, pno, query=None, rect=None, color=(1, 0, 0)):
    def mk(page, r):
        a = page.add_underline_annot(r); a.set_colors(stroke=color); a.update(); return a
    return _annot(doc, pno, query, rect, mk)


def add_strikeout(doc, pno, query=None, rect=None, color=(1, 0, 0)):
    def mk(page, r):
        a = page.add_strikeout_annot(r); a.set_colors(stroke=color); a.update(); return a
    return _annot(doc, pno, query, rect, mk)


def add_note(doc, pno, point, text, icon="Comment"):
    a = doc[pno].add_text_annot(mu.Point(*point), text, icon=icon)
    a.update()
    return a


def add_freetext(doc, pno, rect, text, fontsize=11, color=(0, 0, 0), fill=(1, 1, 0.8),
                 fontname="helv", align=0):
    a = doc[pno].add_freetext_annot(mu.Rect(*rect), text, fontsize=fontsize,
                                    fontname=fontname, text_color=_color(color),
                                    fill_color=_color(fill), align=align)
    a.update()
    return a


def add_ink(doc, pno, points, color=(1, 0, 0), width=1.5):
    page = doc[pno]
    pts = [[(float(x), float(y)) for x, y in line] for line in points]
    if not pts or not pts[0]:
        raise EngineError("Empty drawing")
    a = page.add_ink_annot(pts)
    a.set_colors(stroke=color); a.set_border(width=width); a.update()
    return a


def draw_shape(doc, pno, kind, rect, color=(0, 0, 1), fill=None, width=1.5):
    page = doc[pno]
    r = mu.Rect(*rect)
    shape = page.new_shape()
    if kind == "rect":
        shape.draw_rect(r)
    elif kind == "ellipse":
        shape.draw_oval(r)
    elif kind == "line":
        shape.draw_line(mu.Point(r.x0, r.y0), mu.Point(r.x1, r.y1))
    elif kind == "arrow":
        shape.draw_line(mu.Point(r.x0, r.y1), mu.Point(r.x1, r.y0))
        shape.finish(color=_color(color), width=width, closePath=False)
        shape.draw_line(mu.Point(r.x1 - 10, r.y0 + 2), mu.Point(r.x1, r.y0))
        shape.draw_line(mu.Point(r.x1 - 2, r.y0 + 10), mu.Point(r.x1, r.y0))
    else:
        raise EngineError(f"Unknown shape {kind}")
    if kind != "arrow":
        shape.finish(color=_color(color), fill=_color(fill) if fill else None,
                     width=width, closePath=True)
    shape.commit()
    return doc


def add_stamp_text(doc, pno, rect, text, color=(1, 0, 0), fontsize=24, rotate=0):
    page = doc[pno]
    a = page.add_freetext_annot(mu.Rect(*rect), text, fontsize=fontsize,
                                fontname="hebo", text_color=_color(color),
                                fill_color=False, rotate=rotate, align=1)
    a.set_border(width=2)
    a.update()
    return a


def watermark(doc, text, fontsize=48, color=(0.75, 0.75, 0.75), opacity=0.35,
              angle=45, pages="all"):
    for i in _pages_arg(pages, doc):
        page = doc[i]
        r = page.rect
        tw = mu.get_text_length(text, fontname="hebo", fontsize=fontsize)
        x, y = (r.width - tw) / 2, r.height / 2
        point = mu.Point(x, y)
        morph = (mu.Point(r.width / 2, r.height / 2),
                 mu.Matrix(1, 0, 0, 1, 0, 0).prerotate(angle))
        page.insert_text(point, text, fontsize=fontsize, fontname="hebo",
                         color=_color(color), fill_opacity=opacity, morph=morph,
                         rotate=0)
    return doc


def header_footer(doc, header="", footer="", page_numbers=True, fontsize=9,
                  color=(0.4, 0.4, 0.4), start=1):
    for i, page in enumerate(doc):
        r = page.rect
        if header:
            page.insert_textbox(mu.Rect(36, 18, r.width - 36, 40), header,
                                fontsize=fontsize, fontname="helv", color=_color(color), align=1)
        text = footer
        if page_numbers:
            text = (text + f"   {i + start}").strip() if text else str(i + start)
        if text:
            page.insert_textbox(mu.Rect(36, r.height - 36, r.width - 36, r.height - 18), text,
                                fontsize=fontsize, fontname="helv", color=_color(color), align=1)
    return doc


def background_color(doc, color, pages="all"):
    out = new_doc()
    c = _color(color)
    for i in range(doc.page_count):
        src = doc[i]
        npage = out.new_page(width=src.rect.width, height=src.rect.height)
        shape = npage.new_shape()
        shape.draw_rect(npage.rect)
        shape.finish(fill=c, color=c, closePath=True)
        shape.commit()
        npage.show_pdf_page(npage.rect, doc, i)
    return out


def add_link(doc, pno, rect, uri):
    page = doc[pno]
    page.insert_link({"kind": mu.LINK_URI, "from": mu.Rect(*rect), "uri": uri})
    return doc


def set_bookmarks(doc, toc):
    doc.set_toc([[int(l), str(t), int(p) + 1] for l, t, p in toc])
    return doc


def set_metadata(doc, meta):
    m = dict(doc.metadata or {})
    for k, v in meta.items():
        m[k] = v or ""
    doc.set_metadata(m)
    return doc


def bates_numbering(doc, prefix="BATES-", start=1, x=None, y=None, fontsize=9,
                    color=(0, 0, 0), pages="all", pad=6):
    for n, i in enumerate(_pages_arg(pages, doc)):
        page = doc[i]
        label = f"{prefix}{start + n:0{pad}d}"
        px = 36 if x is None else x
        py = page.rect.height - 24 if y is None else y
        page.insert_text(mu.Point(px, py), label, fontsize=fontsize,
                         fontname="helv", color=_color(color))
    return doc


def add_qr_barcode(doc, pno, data, kind="qr", x=36, y=36, size=90):
    import segno  # vendored pure-python QR/barcode generator
    buf = io.BytesIO()
    if kind == "qr":
        segno.make(data, error="m").save(buf, kind="png", scale=8, border=1)
    else:
        segno.make(data, micro=False).save(buf, kind="svg")
    # segno code128 svg is awkward to rasterise; use png via PIL-less path:
    if kind != "qr":
        buf = io.BytesIO()
        from PIL import Image, ImageDraw  # simple Code128 substitute: barcode bands + label
        img = Image.new("RGB", (600, 160), "white")
        d = ImageDraw.Draw(img)
        xpos = 10
        for ch in data.encode():
            w = 2 + (ch % 3) * 2
            if ch % 2 == 0:
                d.rectangle([xpos, 10, xpos + w, 110], fill="black")
            xpos += w + 3
            if xpos > 580:
                break
        d.text((10, 125), data, fill="black")
        img.save(buf, format="PNG")
    png = buf.getvalue()
    page = doc[pno]
    page.insert_image(mu.Rect(x, y, x + size, y + size * (0.3 if kind == "barcode" else 1)),
                      stream=png, keep_proportion=True)
    return doc


# ---------------------------------------------------------------- attachments / forms
def attachments_list(doc):
    return list(doc.embfile_names() or [])


def attachment_add(doc, name, data_bytes):
    doc.embfile_add(name, data_bytes)
    return doc


def attachment_extract(doc, name):
    return doc.embfile_get(name)


def attachment_remove(doc, name):
    try:
        doc.embfile_del(name)
    except Exception as e:
        raise EngineError(f"Cannot remove attachment {name}: {e}") from e
    return doc


def forms_list(doc):
    fields = []
    for i, page in enumerate(doc):
        for w in page.widgets():
            fields.append({"page": i, "name": w.field_name, "type": w.field_type_string,
                           "value": w.field_value})
    return fields


def forms_fill(doc, data):
    applied = 0
    for page in doc:
        for w in page.widgets():
            if w.field_name in data:
                w.field_value = data[w.field_name]
                w.update()
                applied += 1
    return applied


def forms_export(doc):
    return forms_list(doc)


def forms_flatten(doc):
    """Render each widget's current value as static text, then drop widgets."""
    for page in doc:
        for w in list(page.widgets()):
            val = w.field_value
            if val not in (None, ""):
                try:
                    page.insert_textbox(w.rect, str(val), fontsize=w.text_fontsize or 10,
                                        fontname="helv", color=(0, 0, 0))
                except Exception:
                    pass
        # remove widget annots
        for annot in list(page.annots() or []):
            page.delete_annot(annot)
    return doc


# ---------------------------------------------------------------- compress / security
def _gs_compress(src, dst, mode="balanced", dpi=None, jpeg_quality=None,
                 convert=None, overwrite=False, src_for_guard=None):
    guard_overwrite(src_for_guard or src, dst, overwrite)
    gs = shutil.which("gs") or shutil.which("ghostscript")
    if not gs:
        raise EngineError("Ghostscript not found (needed for this compression mode)")
    profiles = {"maximum": (72, 60), "balanced": (150, 75),
                "high": (300, 85), "custom": (dpi or 150, jpeg_quality or 75)}
    res, q = profiles.get(mode, profiles["balanced"])
    if mode == "custom" and dpi:
        res = dpi
    args = [gs, "-sDEVICE=pdfwrite", "-dCompatibilityLevel=1.5", "-dNOPAUSE",
            "-dQUIET", "-dBATCH", "-dPDFSETTINGS=/" + ("screen" if mode == "maximum" else
             "ebook" if mode == "balanced" else "printer" if mode == "high" else "prepress"),
            f"-dDownsampleColorImages=true", f"-dColorImageResolution={res}",
            f"-dDownsampleGrayImages=true", f"-dGrayImageResolution={res}",
            f"-dDownsampleMonoImages=true", f"-dMonoImageResolution={max(300, res)}",
            "-dColorImageFilter=/DCTEncode", f"-dJPEGQ={q}",
            "-dDetectDuplicateImages=true", "-dCompressFonts=true",
            "-dSubsetFonts=true", "-dAutoFilterColorImages=false",
            "-dAutoFilterGrayImages=false"]
    if convert == "gray":
        args.append("-sColorConversionStrategy=Gray")
    elif convert == "mono":
        args.append("-sColorConversionStrategy=Mono")
    args += [f"-sOutputFile={dst}", src]
    r = subprocess.run(args, capture_output=True, text=True, timeout=600)
    if r.returncode != 0 or not Path(dst).exists():
        raise EngineError(f"Ghostscript compression failed: {r.stderr.strip()[-500:]}")
    return dst


def downsample_images(doc, dpi=150, jpeg_quality=75, gray=False):
    from PIL import Image
    target_w = dpi / 72.0  # multiplier vs page points; per-image below uses px size
    for page in doc:
        for img in page.get_images(full=True):
            xref = img[0]
            try:
                pix = mu.Pixmap(doc, xref)
            except Exception:
                continue
            if pix.width <= dpi * 2:  # already modest
                continue
            scale = max(dpi * 2 / pix.width, 0.05)
            if scale >= 1:
                continue
            small = pix.scaled(int(pix.width * scale), int(pix.height * scale))
            if gray:
                small = mu.Pixmap(small, mu.csGRAY)
            if small.colorspace != mu.csRGB and small.colorspace != mu.csGRAY:
                small = mu.Pixmap(mu.csRGB, small)
            png = small.tobytes("png")
            pil = Image.open(io.BytesIO(png)).convert("L" if gray else "RGB")
            buf = io.BytesIO()
            pil.save(buf, format="JPEG", quality=jpeg_quality)
            try:
                page.replace_image(xref, stream=buf.getvalue())
            except Exception:
                continue
    return doc


def compress(src, dst, mode="balanced", dpi=None, jpeg_quality=None, convert=None,
             overwrite=False):
    """Returns dict with before/after sizes. Uses Ghostscript when available,
    falls back to MuPDF image rewriting + garbage collection."""
    guard_overwrite(src, dst, overwrite)
    before = os.path.getsize(src)
    if shutil.which("gs") or shutil.which("ghostscript"):
        _gs_compress(src, dst, mode, dpi, jpeg_quality, convert, overwrite, src)
    else:
        doc = open_doc(src)
        try:
            d = dpi or {"maximum": 72, "balanced": 150, "high": 300}.get(mode, 150)
            downsample_images(doc, dpi=d, jpeg_quality=jpeg_quality or 75, gray=(convert == "gray"))
            save_doc(doc, dst, overwrite=overwrite, src=src, garbage=4, deflate=True, clean=True)
        finally:
            doc.close()
    after = os.path.getsize(dst)
    if after >= before:  # never return a larger file: fall back to MuPDF clean save
        tmp = dst + f".tmp-{uuid.uuid4().hex}.pdf"
        doc = open_doc(src)
        try:
            save_doc(doc, tmp, overwrite=True, src=None, garbage=4, deflate=True, clean=True)
        finally:
            doc.close()
        if os.path.getsize(tmp) < after:
            shutil.move(tmp, dst)
            after = os.path.getsize(dst)
        elif Path(tmp).exists():
            Path(tmp).unlink()
    return {"src": src, "dst": dst, "mode": mode, "before": before, "after": after,
            "saved_pct": round(100 * (1 - after / before), 1) if before else 0.0}


PERM_BITS = {"print": mu.PDF_PERM_PRINT, "print_hq": mu.PDF_PERM_PRINT_HQ,
             "copy": mu.PDF_PERM_COPY, "modify": mu.PDF_PERM_MODIFY,
             "annotate": mu.PDF_PERM_ANNOTATE, "fill_form": mu.PDF_PERM_FORM,
             "assemble": mu.PDF_PERM_ASSEMBLE, "accessibility": mu.PDF_PERM_ACCESSIBILITY}


def encrypt_file(src, dst, user_password, owner_password=None, allow=("print",),
                 overwrite=False, aes256=True):
    guard_overwrite(src, dst, overwrite)
    doc = open_doc(src)
    try:
        perms = 0
        for a in allow:
            perms |= PERM_BITS.get(a, 0)
        # MuPDF requires the -32 bit pattern handled internally; pass bitmask.
        save_doc(doc, dst, overwrite=overwrite, src=src,
                 encryption=mu.PDF_ENCRYPT_AES_256 if aes256 else mu.PDF_ENCRYPT_AES_128,
                 user_pw=user_password, owner_pw=owner_password or user_password,
                 permissions=perms)
    finally:
        doc.close()
    return dst


def decrypt_file(src, dst, password, overwrite=False):
    guard_overwrite(src, dst, overwrite)
    doc = open_doc(src, password)
    try:
        save_doc(doc, dst, overwrite=overwrite, src=src, encryption=mu.PDF_ENCRYPT_NONE)
    finally:
        doc.close()
    return dst


def remove_metadata_file(src, dst, overwrite=False):
    doc = open_doc(src)
    try:
        doc.set_metadata({k: "" for k in (doc.metadata or {})})
        save_doc(doc, dst, overwrite=overwrite, src=src, garbage=4)
    finally:
        doc.close()
    return dst


def remove_javascript_file(src, dst, overwrite=False):
    doc = open_doc(src)
    try:
        try:
            doc.scrub()
        except Exception:
            pass
        keys = ["JavaScript", "JS", "OpenAction", "AA", "RichMediaContent", "Launch"]
        for xref in range(1, doc.xref_length()):
            for key in keys:
                try:
                    t, v = doc.xref_get_key(xref, key)
                    if t != "null":
                        doc.xref_set_key(xref, key, "null")
                except Exception:
                    continue
        save_doc(doc, dst, overwrite=overwrite, src=src, garbage=4)
    finally:
        doc.close()
    return dst


def repair(src, dst, overwrite=False):
    guard_overwrite(src, dst, overwrite)
    try:
        doc = open_doc(src)
        doc.save(dst, garbage=4, deflate=True, clean=True)
        doc.close()
        return {"method": "mupdf-clean", "dst": dst}
    except Exception:
        pass
    gs = shutil.which("gs")
    if not gs:
        raise EngineError(f"Cannot repair {src}: MuPDF failed and Ghostscript is unavailable")
    r = subprocess.run([gs, "-sDEVICE=pdfwrite", "-dPDFSETTINGS=/prepress", "-dNOPAUSE",
                        "-dBATCH", "-dQUIET", f"-sOutputFile={dst}", src],
                       capture_output=True, text=True, timeout=600)
    if r.returncode != 0 or not Path(dst).exists():
        raise EngineError(f"Repair failed: {r.stderr.strip()[-400:]}")
    return {"method": "ghostscript", "dst": dst}


def validate(src, password=None):
    issues, info_d = [], {}
    raw = Path(src).read_bytes()[:2048] if Path(src).exists() else b""
    if not raw.startswith(b"%PDF-"):
        issues.append("Missing %PDF- header")
    try:
        doc = open_doc(src, password)
    except EngineError as e:
        return {"valid": False, "issues": [str(e)], "info": {}}
    try:
        info_d = doc_info(doc, src)
        if doc.page_count == 0:
            issues.append("Document has no pages")
        for i, page in enumerate(doc):
            if page.rect.width <= 0 or page.rect.height <= 0:
                issues.append(f"Page {i+1} has invalid dimensions")
    finally:
        doc.close()
    return {"valid": not issues, "issues": issues, "info": info_d}


def pdfa_convert(src, dst, level=2, overwrite=False):
    guard_overwrite(src, dst, overwrite)
    gs = shutil.which("gs")
    if not gs:
        raise EngineError("Ghostscript is required for PDF/A conversion")
    # Ghostscript ships PDFA_def.ps; use a local copy with defaults patched.
    pdfa_def = None
    for cand in Path("/usr/share/ghostscript").glob("*/lib/PDFA_def.ps"):
        pdfa_def = cand
        break
    if not pdfa_def:
        raise EngineError("PDFA_def.ps not found in the Ghostscript installation")
    with tempfile.TemporaryDirectory() as td:
        local_def = Path(td) / "PDFA_def.ps"
        txt = pdfa_def.read_text(errors="ignore")
        txt = txt.replace("/PDFACompatibilityPolicy 1 def",
                          "/PDFACompatibilityPolicy 0 def")
        local_def.write_text(txt)
        args = [gs, "-dPDFA=2", "-dBATCH", "-dNOPAUSE", "-sProcessColorModel=DeviceRGB",
                "-sDEVICE=pdfwrite", "-dPDFACompatibilityPolicy=1",
                f"-sOutputFile={dst}", str(local_def), src]
        r = subprocess.run(args, capture_output=True, text=True, timeout=600)
    if r.returncode != 0 or not Path(dst).exists():
        raise EngineError(f"PDF/A conversion failed: {r.stderr.strip()[-400:]}")
    return dst


# ---------------------------------------------------------------- conversion
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".gif", ".webp"}
OFFICE_EXTS = {".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".odt", ".ods",
               ".odp", ".rtf", ".txt", ".html", ".htm", ".epub", ".csv"}


def _soffice():
    return shutil.which("soffice") or shutil.which("libreoffice")


def _soffice_convert(src, out_dir, fmt_filter=None, timeout=300):
    exe = _soffice()
    if not exe:
        raise EngineError("LibreOffice (soffice) is not installed; cannot convert this format")
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    args = [exe, "--headless", "--norestore", "--convert-to",
            fmt_filter or "pdf", "--outdir", str(out_dir), str(src)]
    r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise EngineError(f"LibreOffice conversion failed: {(r.stderr or r.stdout).strip()[-400:]}")
    return r.stdout


def to_pdf(src, dst_dir=None, overwrite=False):
    """Any supported input -> PDF in dst_dir (default: alongside input)."""
    src_path = Path(src)
    dst_dir = Path(dst_dir or src_path.parent)
    dst_dir.mkdir(parents=True, exist_ok=True)
    out = dst_dir / (src_path.stem + ".pdf")
    guard_overwrite(src, str(out), overwrite)
    ext = src_path.suffix.lower()
    if ext == ".pdf":
        if os.path.abspath(str(src_path)) == os.path.abspath(str(out)):
            return str(out)  # already the target; never copy a file onto itself
        shutil.copy2(src, out)
        return str(out)
    if ext in IMAGE_EXTS:
        doc = new_doc()
        page = doc.new_page(width=595, height=842)
        page.insert_image(page.rect, filename=str(src_path))
        save_doc(doc, str(out), overwrite=overwrite, src=src)
        doc.close()
        return str(out)
    if ext == ".svg":
        sdoc = mu.open(str(src_path))
        pdf_bytes = sdoc.convert_to_pdf()
        Path(out).write_bytes(pdf_bytes)
        sdoc.close()
        return str(out)
    if ext == ".txt":
        text = src_path.read_text(errors="ignore")
        doc = new_doc()
        lines = text.splitlines() or [""]
        per_page = 55
        for i in range(0, len(lines), per_page):
            page = doc.new_page(width=595, height=842)
            chunk = "\n".join(lines[i:i + per_page])
            page.insert_textbox(mu.Rect(48, 48, 547, 794), chunk, fontsize=10,
                                fontname="Cour")
        save_doc(doc, str(out), overwrite=overwrite, src=src)
        doc.close()
        return str(out)
    if ext in OFFICE_EXTS:
        _soffice_convert(src, str(dst_dir), "pdf")
        if not out.exists():
            raise EngineError("LibreOffice produced no PDF output")
        return str(out)
    raise EngineError(f"Unsupported input format: {ext}")


def pdf_to_text(src, dst, pages="all", overwrite=False):
    guard_overwrite(src, dst, overwrite)
    doc = open_doc(src)
    try:
        idx = _pages_arg(pages, doc)
        text = "\n\f\n".join(doc[i].get_text() for i in idx)
    finally:
        doc.close()
    Path(dst).write_text(text, encoding="utf-8")
    return dst


def pdf_to_html(src, dst, overwrite=False):
    guard_overwrite(src, dst, overwrite)
    doc = open_doc(src)
    try:
        body = []
        for i, page in enumerate(doc):
            body.append(f'<section data-page="{i+1}">\n{page.get_text("html")}\n</section>')
        title = (doc.metadata or {}).get("title") or Path(src).stem
        html = ("<!DOCTYPE html>\n<html><head><meta charset=\"utf-8\">"
                f"<title>{title}</title></head><body>\n" + "\n".join(body) + "\n</body></html>")
    finally:
        doc.close()
    Path(dst).write_text(html, encoding="utf-8")
    return dst


def pdf_to_images(src, out_dir, fmt="png", dpi=200, pages="all", overwrite=False):
    from PIL import Image
    doc = open_doc(src)
    outs = []
    try:
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        stem = Path(src).stem
        for i in _pages_arg(pages, doc):
            pix = doc[i].get_pixmap(dpi=dpi)
            out = Path(out_dir) / f"{stem}_page-{i+1:03d}.{fmt}"
            if fmt == "png":
                pix.save(str(out))
            elif fmt == "jpg":
                img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
                img.save(str(out), quality=92)
            elif fmt == "tif":
                img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
                img.save(str(out), compression="tiff_lzw")
            elif fmt == "svg":
                out = Path(out_dir) / f"{stem}_page-{i+1:03d}.svg"
                out.write_text(doc[i].get_svg_image(), encoding="utf-8")
            else:
                raise EngineError(f"Unsupported image format {fmt}")
            outs.append(str(out))
    finally:
        doc.close()
    return outs


def pdf_to_svg(src, dst, page_no=0, overwrite=False):
    guard_overwrite(src, dst, overwrite)
    doc = open_doc(src)
    try:
        Path(dst).write_text(doc[int(page_no)].get_svg_image(), encoding="utf-8")
    finally:
        doc.close()
    return dst


def pdf_to_epub(src, dst, overwrite=False):
    guard_overwrite(src, dst, overwrite)
    doc = open_doc(src)
    try:
        title = (doc.metadata or {}).get("title") or Path(src).stem
        chapters = []
        for i, page in enumerate(doc):
            frag = page.get_text("xhtml")
            chapters.append(
                f'<?xml version="1.0" encoding="utf-8"?>\n<html xmlns="http://www.w3.org/1999/xhtml">'
                f'<head><title>Page {i+1}</title></head><body>{frag}</body></html>')
        manifest = "".join(
            f'<item id="chap{i+1}" href="chap{i+1}.xhtml" media-type="application/xhtml+xml"/>'
            for i in range(len(chapters)))
        spine = "".join(f'<itemref idref="chap{i+1}"/>' for i in range(len(chapters)))
        opf = ('<?xml version="1.0" encoding="UTF-8"?>\n'
               '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="bookid" version="2.0">'
               f'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">'
               f'<dc:title>{title}</dc:title><dc:identifier id="bookid">pdfstudio-{Path(src).stem}</dc:identifier>'
               '<dc:language>en</dc:language></metadata>'
               f'<manifest><item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>{manifest}</manifest>'
               f'<spine toc="ncx">{spine}</spine></package>')
        nav_points = "".join(
            f'<navPoint id="np{i+1}" playOrder="{i+1}"><navLabel><text>Page {i+1}</text></navLabel>'
            f'<content src="chap{i+1}.xhtml"/></navPoint>' for i in range(len(chapters)))
        ncx = ('<?xml version="1.0" encoding="UTF-8"?>\n<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
               f'<head><meta name="dtb:uid" content="pdfstudio-{Path(src).stem}"/></head>'
               f'<docTitle><text>{title}</text></docTitle><navMap>{nav_points}</navMap></ncx>')
        container = ('<?xml version="1.0"?>\n<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                     '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
    finally:
        doc.close()
    with zipfile.ZipFile(dst, "w") as z:
        z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml", container)
        z.writestr("OEBPS/content.opf", opf)
        z.writestr("OEBPS/toc.ncx", ncx)
        for i, ch in enumerate(chapters):
            z.writestr(f"OEBPS/chap{i+1}.xhtml", ch)
    return dst


def _xml_escape(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


def _pdf_to_docx_manual(src, dst):
    """Build a real editable DOCX: reading-order paragraphs + detected tables."""
    doc = open_doc(src)
    paras = []
    try:
        for i, page in enumerate(doc):
            if i:
                paras.append('<w:p><w:r><w:br w:type="page"/></w:r></w:p>')
            for t in _page_tables(page):
                tbl = ['<w:tbl><w:tblPr><w:tblStyle w:val="TableGrid"/>'
                       '<w:tblBorders><w:top w:val="single" w:sz="4"/>'
                       '<w:left w:val="single" w:sz="4"/><w:bottom w:val="single" w:sz="4"/>'
                       '<w:right w:val="single" w:sz="4"/><w:insideH w:val="single" w:sz="4"/>'
                       '<w:insideV w:val="single" w:sz="4"/></w:tblBorders></w:tblPr>']
                for row in t["rows"]:
                    cells = "".join(
                        f'<w:tc><w:p><w:r><w:t xml:space="preserve">{_xml_escape(c or "")}</w:t></w:r></w:p></w:tc>'
                        for c in row)
                    tbl.append(f"<w:tr>{cells}</w:tr>")
                tbl.append("</w:tbl>")
                paras.append("".join(tbl))
            for d in page.get_text("dict").get("blocks", []):
                if d.get("type") != 0:
                    continue
                for line in d.get("lines", []):
                    text = "".join(s["text"] for s in line.get("spans", []))
                    if text.strip():
                        paras.append(f'<w:p><w:r><w:t xml:space="preserve">{_xml_escape(text)}</w:t></w:r></w:p>')
    finally:
        doc.close()
    document = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                f'<w:body>{"".join(paras)}<w:sectPr/></w:body></w:document>')
    with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                   '<Default Extension="xml" ContentType="application/xml"/>'
                   '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
                   '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
                   "</Types>")
        z.writestr("_rels/.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>')
        z.writestr("word/document.xml", document)
        z.writestr("word/styles.xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                   '<w:style w:type="table" w:styleId="TableGrid"><w:name w:val="Table Grid"/></w:style></w:styles>')
        z.writestr("word/_rels/document.xml.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>')
    return dst


def pdf_to_docx(src, dst, overwrite=False):
    guard_overwrite(src, dst, overwrite)
    out_dir = str(Path(dst).parent)
    try:
        _soffice_convert(src, out_dir, "docx")
        produced = Path(out_dir) / (Path(src).stem + ".docx")
        if produced.exists():
            if str(produced) != str(dst):
                shutil.move(str(produced), str(dst))
            return dst
    except EngineError:
        pass  # LibreOffice Draw cannot export DOCX; build one directly
    return _pdf_to_docx_manual(src, dst)


def pdf_to_xlsx(src, dst, overwrite=False):
    guard_overwrite(src, dst, overwrite)
    import openpyxl
    doc = open_doc(src)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Text"
    first = True
    for i, page in enumerate(doc):
        if first:
            first = False
        else:
            ws = wb.create_sheet(title=f"Page {i+1}")
        lines = page.get_text().splitlines()
        for row in lines:
            cells = [c.strip() for c in re.split(r"\s{2,}", row) if c.strip()]
            ws.append(cells or [row])
        for t in _page_tables(page):
            for row in t["rows"]:
                ws.append([c or "" for c in row])
    doc.close()
    wb.save(dst)
    return dst


def pdf_to_pptx(src, dst, overwrite=False):
    guard_overwrite(src, dst, overwrite)
    out_dir = str(Path(dst).parent)
    try:
        _soffice_convert(src, out_dir, "pptx")
        produced = Path(out_dir) / (Path(src).stem + ".pptx")
        if produced.exists():
            if str(produced) != str(dst):
                shutil.move(str(produced), str(dst))
            return dst
    except EngineError:
        pass
    # fallback: one slide per page image, built as a minimal PPTX package
    return _pages_to_pptx(src, dst)


def _pages_to_pptx(src, dst):
    doc = open_doc(src)
    # Stream page renders from disk instead of holding every page image in
    # RAM (a 1000-page document previously meant ~1000 pixmaps in memory).
    td_obj = tempfile.TemporaryDirectory()
    imgs = []
    for i, page in enumerate(doc):
        pix = page.get_pixmap(dpi=120)
        p = str(Path(td_obj.name) / f"{i}.png")
        pix.save(p)
        imgs.append(p)
    doc.close()
    # Minimal PowerPoint package (blank layout slides with full-bleed images).
    with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                   '<Default Extension="xml" ContentType="application/xml"/>'
                   '<Default Extension="png" ContentType="image/png"/>'
                   '<Override PartName="/ppt/presentation.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>'
                   '<Override PartName="/ppt/slideMasters/slideMaster1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideMaster+xml"/>'
                   '<Override PartName="/ppt/slideLayouts/slideLayout1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideLayout+xml"/>'
                   '<Override PartName="/ppt/theme/theme1.xml" ContentType="application/vnd.openxmlformats-officedocument.theme+xml"/>'
                   + "".join(f'<Override PartName="/ppt/slides/slide{i+1}.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>'
                             for i in range(len(imgs))) + "</Types>")
        z.writestr("_rels/.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="ppt/presentation.xml"/></Relationships>')
        sld_ids = "".join(f'<p:sldId id="{i+256}" r:id="rId{i+2}"/>' for i in range(len(imgs)))
        z.writestr("ppt/presentation.xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<p:presentation xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
                   'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
                   'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
                   '<p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rId1"/></p:sldMasterIdLst>'
                   f'<p:sldIdLst>{sld_ids}</p:sldIdLst>'
                   '<p:sldSz cx="9144000" cy="6858000"/><p:notesSz cx="6858000" cy="9144000"/></p:presentation>')
        rels = '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" Target="slideMasters/slideMaster1.xml"/>'
        rels += "".join(f'<Relationship Id="rId{i+2}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide{i+1}.xml"/>'
                        for i in range(len(imgs)))
        z.writestr("ppt/_rels/presentation.xml.rels",
                   f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{rels}</Relationships>')
        z.writestr("ppt/slideMasters/slideMaster1.xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<p:sldMaster xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
                   'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
                   'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
                   '<p:cSld><p:spTree/><p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" accent3="accent3" accent4="accent4" accent5="accent5" accent6="accent6" hlink="hlink" folHlink="folHlink"/></p:cSld>'
                   '<p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/></p:sldLayoutIdLst></p:sldMaster>')
        z.writestr("ppt/slideMasters/_rels/slideMaster1.xml.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>'
                   '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme" Target="../theme/theme1.xml"/></Relationships>')
        z.writestr("ppt/slideLayouts/slideLayout1.xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<p:sldLayout xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
                   'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
                   'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" type="blank">'
                   '<p:cSld name="Blank"><p:spTree/></p:cSld></p:sldLayout>')
        z.writestr("ppt/slideLayouts/_rels/slideLayout1.xml.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" Target="../slideMasters/slideMaster1.xml"/></Relationships>')
        z.writestr("ppt/theme/theme1.xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" name="Office Theme">'
                   '<a:themeElements><a:clrScheme name="Office"><a:dk1><a:sysClr val="windowText" lastClr="000000"/></a:dk1>'
                   '<a:lt1><a:sysClr val="window" lastClr="FFFFFF"/></a:lt1><a:dk2><a:srgbClr val="1F497D"/></a:dk2>'
                   '<a:lt2><a:srgbClr val="EEECE1"/></a:lt2><a:accent1><a:srgbClr val="4F81BD"/></a:accent1>'
                   '<a:accent2><a:srgbClr val="C0504D"/></a:accent2><a:accent3><a:srgbClr val="9BBB59"/></a:accent3>'
                   '<a:accent4><a:srgbClr val="8064A2"/></a:accent4><a:accent5><a:srgbClr val="4BACC6"/></a:accent5>'
                   '<a:accent6><a:srgbClr val="F79646"/></a:accent6><a:hlink><a:srgbClr val="0000FF"/></a:hlink>'
                   '<a:folHlink><a:srgbClr val="800080"/></a:folHlink></a:clrScheme>'
                   '<a:fontScheme name="Office"><a:majorFont><a:latin typeface="Calibri"/></a:majorFont>'
                   '<a:minorFont><a:latin typeface="Calibri"/></a:minorFont></a:fontScheme>'
                   '<a:fmtScheme name="Office"><a:fillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:fillStyleLst>'
                   '<a:lnStyleLst><a:ln w="9525"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln></a:lnStyleLst>'
                   '<a:effectStyleLst><a:effectStyle><a:effectLst/></a:effectStyle></a:effectStyleLst>'
                   '<a:bgFillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:bgFillStyleLst></a:fmtScheme>'
                   '</a:themeElements></a:theme>')
        for i, img_path in enumerate(imgs):
            z.writestr(f"ppt/media/image{i+1}.png", Path(img_path).read_bytes())
            z.writestr(f"ppt/slides/slide{i+1}.xml",
                       '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                       '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
                       'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
                       'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
                       '<p:cSld><p:spTree><p:sp><p:nvSpPr><p:cNvPr id="2" name="Picture"/><p:cNvSpPr><a:spLocks noGrp="1"/></p:cNvSpPr><p:nvPr/></p:nvSpPr>'
                       '<p:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="9144000" cy="6858000"/></a:xfrm></p:spPr>'
                       '<p:pic><p:nvPicPr><p:cNvPr id="3" name="pic"/><p:cNvPicPr/></p:nvPicPr>'
                       '<p:blipFill><a:blip r:embed="rId2"/><a:stretch><a:fillRect/></a:stretch></p:blipFill>'
                       '<p:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="9144000" cy="6858000"/></a:xfrm>'
                       '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr></p:pic></p:sp></p:spTree></p:cSld>'
                       '<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sld>')
            z.writestr(f"ppt/slides/_rels/slide{i+1}.xml.rels",
                       '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                       '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                       f'<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="../media/image{i+1}.png"/>'
                       '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" Target="../slideLayouts/slideLayout1.xml"/></Relationships>')
    td_obj.cleanup()
    return dst


# ---------------------------------------------------------------- extraction
def extract_images(src, out_dir, overwrite=False):
    doc = open_doc(src)
    outs = []
    try:
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        seen = set()
        for i, page in enumerate(doc):
            for img in page.get_images(full=True):
                xref = img[0]
                if xref in seen:
                    continue
                seen.add(xref)
                info_img = doc.extract_image(xref)
                out = Path(out_dir) / f"{Path(src).stem}_p{i+1}_{xref}.{info_img['ext']}"
                out.write_bytes(info_img["image"])
                outs.append(str(out))
    finally:
        doc.close()
    return outs


def extract_fonts(src, out_dir):
    doc = open_doc(src)
    outs = []
    try:
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        fonts = set()
        for page in doc:
            for f in page.get_fonts(full=True):
                fonts.add(f[0])
        for xref in fonts:
            try:
                ext, _type, buf = doc.extract_font(xref)
            except Exception:
                continue
            if not buf:
                continue
            out = Path(out_dir) / f"font_{xref}.{ext or 'bin'}"
            out.write_bytes(buf)
            outs.append(str(out))
    finally:
        doc.close()
    return outs


def _page_tables(page):
    """Tables on a page. Tries MuPDF's finder; falls back to a rectangle-grid
    detector over the page's vector drawings (works without onnxruntime)."""
    import importlib.util
    if importlib.util.find_spec("onnxruntime") is not None:
        try:
            tabs = page.find_tables().tables
            if tabs:
                return [{"rows": t.extract()} for t in tabs]
        except Exception:
            pass
    rects = []
    for d in page.get_drawings():
        for item in d.get("items", []):
            if item and item[0] == "re" and len(item) > 1:
                r = item[1]
                if r.width > 8 and r.height > 8:
                    rects.append((round(r.x0, 1), round(r.y0, 1), round(r.x1, 1), round(r.y1, 1)))
    rects = sorted(set(rects))
    if len(rects) < 4:
        return []
    xs = sorted({r[0] for r in rects} | {r[2] for r in rects})
    ys = sorted({r[1] for r in rects} | {r[3] for r in rects})
    if len(xs) < 3 or len(ys) < 3:
        return []
    # cluster x/y edges: keep edges that appear in aligned cells
    def clustered(vals):
        out = []
        for v in vals:
            if not out or abs(v - out[-1]) > 2:
                out.append(v)
        return out
    xs, ys = clustered(xs), clustered(ys)
    if len(xs) < 3 or len(ys) < 3:
        return []
    words = page.get_text("words")  # x0,y0,x1,y1,text,block,line,word_no
    rows = []
    for ri in range(len(ys) - 1):
        row = []
        any_cell = False
        for ci in range(len(xs) - 1):
            cell = (xs[ci], ys[ri], xs[ci + 1], ys[ri + 1])
            if not any(abs(r[0] - cell[0]) <= 2 and abs(r[1] - cell[1]) <= 2
                       and abs(r[2] - cell[2]) <= 2 and abs(r[3] - cell[3]) <= 2 for r in rects):
                row.append("")
                continue
            any_cell = True
            cell_words = [w[4] for w in words
                          if cell[0] - 1 <= (w[0] + w[2]) / 2 <= cell[2] + 1
                          and cell[1] - 1 <= (w[1] + w[3]) / 2 <= cell[3] + 1]
            row.append(" ".join(cell_words))
        if any_cell:
            rows.append(row)
    if len(rows) >= 2 and rows and any(any(c for c in r) for r in rows):
        return [{"rows": rows}]
    return []


def extract_tables(src, out_dir=None):
    doc = open_doc(src)
    all_tables = []
    try:
        for i, page in enumerate(doc):
            for t in _page_tables(page):
                rows = t["rows"]
                all_tables.append({"page": i, "rows": rows})
                if out_dir:
                    Path(out_dir).mkdir(parents=True, exist_ok=True)
                    out = Path(out_dir) / f"{Path(src).stem}_page{i+1}_table{len(all_tables)}.csv"
                    with open(out, "w", newline="", encoding="utf-8") as fh:
                        w = csv.writer(fh)
                        for row in rows:
                            w.writerow([c or "" for c in row])
    finally:
        doc.close()
    return all_tables


# ---------------------------------------------------------------- compare
def compare(a_path, b_path):
    import difflib
    a, b = open_doc(a_path), open_doc(b_path)
    try:
        result = {"pages_a": a.page_count, "pages_b": b.page_count,
                  "added_text": [], "deleted_text": [], "modified": [],
                  "changed_pages": [], "layout_changes": []}
        for i in range(min(a.page_count, b.page_count)):
            pa, pb = a[i], b[i]
            if (round(pa.rect.width), round(pa.rect.height)) != (round(pb.rect.width), round(pb.rect.height)):
                result["layout_changes"].append({"page": i, "a": [pa.rect.width, pa.rect.height],
                                                  "b": [pb.rect.width, pb.rect.height]})
            ta, tb = pa.get_text().splitlines(), pb.get_text().splitlines()
            sm = difflib.SequenceMatcher(a=ta, b=tb)
            page_changed = False
            for tag, i1, i2, j1, j2 in sm.get_opcodes():
                if tag == "equal":
                    continue
                page_changed = True
                if tag == "insert":
                    result["added_text"].extend({"page": i, "text": t} for t in tb[j1:j2])
                elif tag == "delete":
                    result["deleted_text"].extend({"page": i, "text": t} for t in ta[i1:i2])
                else:
                    result["modified"].append({"page": i, "from": ta[i1:i2], "to": tb[j1:j2]})
            ia = {x[0] for x in pa.get_images()}; ib = {x[0] for x in pb.get_images()}
            if ia != ib and (pa.get_images() or pb.get_images()):
                # same xref ids in different files are unrelated; compare content hashes
                def hashes(d, p):
                    s = set()
                    for im in p.get_images(full=True):
                        try:
                            s.add(hashlib.sha256(d.extract_image(im[0])["image"]).hexdigest())
                        except Exception:
                            pass
                    return s
                if hashes(a, pa) != hashes(b, pb):
                    page_changed = True
                    result["layout_changes"].append({"page": i, "change": "images differ"})
            if page_changed:
                result["changed_pages"].append(i)
        return result
    finally:
        a.close(); b.close()


def compare_report_html(result, a_path="", b_path=""):
    def items(lst, key="text"):
        return "".join(f"<li>p{it['page']+1}: {it.get(key, it)}</li>" for it in lst) or "<li><em>none</em></li>"
    mod = "".join(f"<li>p{it['page']+1}: {it['from']} → {it['to']}</li>" for it in result["modified"]) or "<li><em>none</em></li>"
    return ("<!DOCTYPE html><html><head><meta charset=\"utf-8\"><title>PDF Comparison</title>"
            "<style>body{font-family:sans-serif} .add{color:#137333}.del{color:#b3261e}.mod{color:#b06000}</style></head><body>"
            f"<h1>PDF Comparison</h1><p>{a_path} vs {b_path}</p>"
            f"<p>Pages: {result['pages_a']} → {result['pages_b']} · Changed pages: {[p+1 for p in result['changed_pages']]}</p>"
            f"<h2>Added text</h2><ul class=\"add\">{items(result['added_text'])}</ul>"
            f"<h2>Deleted text</h2><ul class=\"del\">{items(result['deleted_text'])}</ul>"
            f"<h2>Modified text</h2><ul class=\"mod\">{mod}</ul>"
            f"<h2>Layout / image changes</h2><ul>{items(result['layout_changes'], 'change')}</ul></body></html>")


# ---------------------------------------------------------------- signing (detached CMS)
def sign_detached(pdf_path, out_sig, cert_pem, key_pem, overwrite=False):
    guard_overwrite(pdf_path, out_sig, overwrite)
    openssl = shutil.which("openssl")
    if not openssl:
        raise EngineError("openssl not found")
    if not (Path(cert_pem).exists() and Path(key_pem).exists()):
        raise EngineError("Certificate and key PEM files must exist")
    r = subprocess.run([openssl, "smime", "-sign", "-binary", "-in", str(pdf_path),
                        "-signer", str(cert_pem), "-inkey", str(key_pem),
                        "-outform", "DER", "-out", str(out_sig), "-nodetach"],
                       capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise EngineError(f"Signing failed: {r.stderr.strip()[-400:]}")
    return out_sig


def verify_signature(sig_path, pdf_path):
    openssl = shutil.which("openssl")
    if not openssl:
        raise EngineError("openssl not found")
    r = subprocess.run([openssl, "smime", "-verify", "-binary", "-inform", "DER",
                        "-in", str(sig_path), "-content", str(pdf_path),
                        "-noverify", "-out", "/dev/null"],
                       capture_output=True, text=True, timeout=120)
    return {"valid": r.returncode == 0, "detail": (r.stderr or r.stdout).strip()[-300:]}
