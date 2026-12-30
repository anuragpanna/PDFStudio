"""OCR engine built on Tesseract.

Tesseract is located on PATH if installed, otherwise the vendored copy
under ``vendor_tesseract/`` (extracted Ubuntu debs, works offline) is
used.  Nothing is uploaded anywhere: OCR is 100% local.
"""
from __future__ import annotations

import csv
import io
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pymupdf as mu

from .core import EngineError, guard_overwrite, save_doc


def _vendored_root():
    # pdfstudio/ocr.py -> package dir -> install root containing vendor_tesseract/
    return Path(__file__).resolve().parent.parent / "vendor_tesseract"


def find_tesseract():
    exe = shutil.which("tesseract")
    if exe:
        return exe, dict(os.environ)
    root = _vendored_root()
    exe = root / "usr" / "bin" / "tesseract"
    if exe.exists():
        env = dict(os.environ)
        lib = str(root / "usr" / "lib" / "x86_64-linux-gnu")
        env["LD_LIBRARY_PATH"] = lib + (os.pathsep + env["LD_LIBRARY_PATH"] if env.get("LD_LIBRARY_PATH") else "")
        td = root / "usr" / "share" / "tesseract-ocr" / "5" / "tessdata"
        if td.exists():
            env["TESSDATA_PREFIX"] = str(td)
        return str(exe), env
    return None, dict(os.environ)


def available():
    exe, _ = find_tesseract()
    return exe is not None


def languages():
    """Installed Tesseract languages, discovered from tessdata directories
    (fast, no subprocess on the startup path; falls back to --list-langs)."""
    exe, env = find_tesseract()
    if not exe:
        return []
    found = set()
    roots = [_vendored_root() / "usr" / "share" / "tesseract-ocr",
             Path("/usr/share/tesseract-ocr"), Path("/usr/share/tessdata")]
    if env.get("TESSDATA_PREFIX"):
        roots.append(Path(env["TESSDATA_PREFIX"]).parent)
    for root in roots:
        try:
            for f in list(root.glob("*/tessdata/*.traineddata")) + list(root.glob("*.traineddata")):
                found.add(f.stem)
        except Exception:
            continue
    if found:
        return sorted(found)
    r = subprocess.run([exe, "--list-langs"], capture_output=True, text=True, env=env, timeout=60)
    lines = r.stdout.splitlines()
    return [l.strip() for l in lines[1:] if l.strip()] if lines else []


def _run_tsv(image_path, lang, psm=6):
    exe, env = find_tesseract()
    if not exe:
        raise EngineError("Tesseract OCR is not available (install tesseract-ocr)")
    r = subprocess.run([exe, str(image_path), "stdout", "--psm", str(psm),
                        "-l", lang, "tsv"],
                       capture_output=True, text=True, env=env, timeout=600)
    if r.returncode != 0:
        raise EngineError(f"Tesseract failed: {r.stderr.strip()[-300:]}")
    words = []
    reader = csv.DictReader(io.StringIO(r.stdout), delimiter="\t")
    for row in reader:
        try:
            conf = float(row.get("conf") or -1)
            text = (row.get("text") or "").strip()
            if conf <= 0 or not text:
                continue
            words.append({
                "text": text, "conf": conf,
                "left": int(row["left"]), "top": int(row["top"]),
                "width": int(row["width"]), "height": int(row["height"]),
            })
        except Exception:
            continue
    return words


def _osd_rotate(image_path):
    """page orientation in degrees via tesseract OSD (0 if unavailable)."""
    exe, env = find_tesseract()
    if not exe:
        return 0
    r = subprocess.run([exe, str(image_path), "stdout", "--psm", "0"],
                       capture_output=True, text=True, env=env, timeout=120)
    for line in (r.stdout or "").splitlines():
        if line.startswith("Rotate:"):
            try:
                return int(line.split(":", 1)[1].strip())
            except ValueError:
                return 0
    return 0


def _preprocess(pil_img, mode):
    from PIL import ImageOps
    img = pil_img.convert("L")
    if mode in ("auto", "contrast"):
        img = ImageOps.autocontrast(img)
    if mode == "threshold":
        img = img.point(lambda p: 255 if p > 150 else 0)
    return img


def make_searchable(src, dst, lang="eng", dpi=300, preprocess="auto",
                    deskew=True, overwrite=False, cancel_check=None):
    """Render each page, OCR it, and insert an invisible text layer.
    The original scanned image is preserved untouched underneath."""
    if not available():
        raise EngineError("Tesseract OCR is not available (install tesseract-ocr)")
    guard_overwrite(src, dst, overwrite)
    doc = mu.open(src)
    try:
        with tempfile.TemporaryDirectory() as td:
            for i, page in enumerate(doc):
                if cancel_check and cancel_check():
                    raise EngineError("cancelled")
                pix = page.get_pixmap(dpi=dpi)
                img_path = Path(td) / f"page{i}.png"
                pix.save(str(img_path))
                from PIL import Image
                pil = Image.open(img_path)
                if deskew:
                    angle = _osd_rotate(str(img_path))
                    if angle:
                        pil = pil.rotate(-angle, expand=False, fillcolor="white")
                pil = _preprocess(pil, preprocess)
                pil.save(str(img_path))
                words = _run_tsv(img_path, lang)
                scale = 72.0 / dpi
                for w in words:
                    x = w["left"] * scale
                    y = w["top"] * scale
                    h = max(w["height"] * scale, 4.0)
                    page.insert_text(mu.Point(x, y + h * 0.85), w["text"],
                                     fontsize=h * 0.85, fontname="helv",
                                     render_mode=3)  # invisible text layer
        save_doc(doc, dst, overwrite=overwrite, src=src)
    finally:
        doc.close()
    return dst


def extract_text_ocr(src, lang="eng", dpi=300):
    if not available():
        raise EngineError("Tesseract OCR is not available (install tesseract-ocr)")
    doc = mu.open(src)
    out = []
    try:
        with tempfile.TemporaryDirectory() as td:
            for i, page in enumerate(doc):
                pix = page.get_pixmap(dpi=dpi)
                p = Path(td) / f"p{i}.png"
                pix.save(str(p))
                words = _run_tsv(p, lang)
                out.append(" ".join(w["text"] for w in words))
    finally:
        doc.close()
    return "\n".join(out)
