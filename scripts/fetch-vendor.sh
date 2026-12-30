#!/bin/sh
# Fetch vendored dependencies into ./vendor and ./vendor_tesseract.
# Run once after cloning (needs network; Ubuntu/Debian with apt + dpkg).
# Versions are pinned to what PDF Studio was developed and tested against.
set -eu
cd "$(dirname "$0")/.."

echo ">> Python wheels (PyMuPDF, segno, openpyxl) ..."
python3 - <<'PYEOF'
import json, urllib.request, zipfile, io, os
PINNED = [("PyMuPDF", "2.3"), ("segno", "1.6.6"),
          ("openpyxl", "3.1.5"), ("et-xmlfile", "2.0.0")]
os.makedirs("vendor", exist_ok=True)
for pkg, ver in PINNED:
    data = json.load(urllib.request.urlopen(f"https://pypi.org/pypi/{pkg}/{ver}/json", timeout=60))
    wheel = None
    for f in data["urls"]:
        fn = f["filename"]
        if not fn.endswith(".whl"):
            continue
        if "manylinux" in fn and "x86_64" in fn:
            wheel = f; break
        if "none-any" in fn:
            wheel = f
    if wheel is None:
        raise SystemExit(f"no suitable wheel for {pkg}=={ver}")
    print(" ", wheel["filename"])
    blob = urllib.request.urlopen(wheel["url"], timeout=300).read()
    zipfile.ZipFile(io.BytesIO(blob)).extractall("vendor")
print("wheels extracted to vendor/")
PYEOF

echo ">> Tesseract (Ubuntu .debs, eng+hin) ..."
rm -rf .vendor-dl vendor_tesseract
mkdir -p .vendor-dl vendor_tesseract
(cd .vendor-dl && apt-get download tesseract-ocr libtesseract5 libleptonica6 \
    tesseract-ocr-eng tesseract-ocr-hin)
for f in .vendor-dl/*.deb; do dpkg -x "$f" vendor_tesseract; done
rm -rf .vendor-dl

find vendor -name __pycache__ -type d -prune -exec rm -rf {} + 2>/dev/null || true
echo "Done. Run the app with: ./run.sh"
