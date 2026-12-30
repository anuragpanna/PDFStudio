#!/bin/sh
# Build the native Ubuntu .deb (no sudo needed to BUILD; install with sudo dpkg -i).
# Usage: packaging/build-deb.sh [version]
set -eu
cd "$(dirname "$0")/.."
VERSION="${1:-1.0.0}"
ROOT="$(pwd)/build/debroot"
rm -rf "$ROOT"
mkdir -p "$ROOT/usr/share/pdfstudio" "$ROOT/usr/bin" \
         "$ROOT/usr/share/applications" \
         "$ROOT/usr/share/icons/hicolor/scalable/apps" \
         "$ROOT/usr/share/mime/packages" \
         "$ROOT/DEBIAN"

cp -r pdfstudio vendor vendor_tesseract "$ROOT/usr/share/pdfstudio/"
find "$ROOT/usr/share/pdfstudio" -name __pycache__ -type d -prune -exec rm -rf {} + 2>/dev/null || true

cat > "$ROOT/usr/bin/pdfstudio" <<'EOS'
#!/bin/sh
export PYTHONPATH="/usr/share/pdfstudio/vendor:/usr/share/pdfstudio${PYTHONPATH:+:$PYTHONPATH}"
exec python3 -m pdfstudio "$@"
EOS
chmod 755 "$ROOT/usr/bin/pdfstudio"

cp packaging/com.pdfstudio.PDFStudio.desktop "$ROOT/usr/share/applications/"
cp packaging/icons/com.pdfstudio.PDFStudio.svg "$ROOT/usr/share/icons/hicolor/scalable/apps/"
for d in packaging/icons/hicolor/*/; do
  sz=$(basename "$d")
  mkdir -p "$ROOT/usr/share/icons/hicolor/$sz/apps"
  cp "$d"apps/*.png "$ROOT/usr/share/icons/hicolor/$sz/apps/"
done
cp packaging/com.pdfstudio.PDFStudio.xml "$ROOT/usr/share/mime/packages/"

cat > "$ROOT/DEBIAN/control" <<EOF
Package: pdfstudio
Version: $VERSION
Section: graphics
Priority: optional
Architecture: amd64
Maintainer: PDF Studio Contributors
Installed-Size: $(du -s --apparent-size "$ROOT/usr" | cut -f1)
Depends: python3 (>= 3.12), python3-gi, gir1.2-gtk-4.0, gir1.2-adw-1, gir1.2-gdkpixbuf-2.0, python3-pil, python3-cairo, poppler-utils, ghostscript, openssl
Recommends: tesseract-ocr, libreoffice-core
Description: PDF Studio - ultimate PDF manipulation suite for Ubuntu
 Create, edit, organize, merge, split, convert, compress, OCR, secure,
 compare and batch-process PDF documents in a native GTK4/libadwaita
 application. Fully offline; engines: PyMuPDF, Ghostscript, LibreOffice,
 Tesseract.
Homepage: https://example.org/pdfstudio
EOF

mkdir -p build
dpkg-deb --build --root-owner-group "$ROOT" "build/pdfstudio_${VERSION}_amd64.deb"
echo "Built: build/pdfstudio_${VERSION}_amd64.deb"
echo "Install (Ubuntu 24.04+): sudo apt install ./build/pdfstudio_${VERSION}_amd64.deb"
echo "Uninstall: sudo apt remove pdfstudio"
