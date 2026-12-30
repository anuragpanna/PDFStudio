"""PDF Studio - native GTK4 PDF manipulation suite for Ubuntu Linux."""
import sys as _sys
from pathlib import Path as _Path

# Vendored wheels (PyMuPDF, segno, openpyxl, numpy) live beside the package
# so the app runs offline without pip.  In the .deb they sit in the same tree.
for _cand in (_Path(__file__).resolve().parent.parent / "vendor",
              _Path("/usr/share/pdfstudio/vendor")):
    if _cand.is_dir() and str(_cand) not in _sys.path:
        _sys.path.insert(0, str(_cand))
        break

__version__ = "1.0.0"
__all__ = ["core", "ocr", "batch", "store", "cli", "app"]
