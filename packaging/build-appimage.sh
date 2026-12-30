#!/bin/sh
# Build an AppImage with linuxdeploy (downloads the tool on first run).
# Requires squashfs-tools + network for the linuxdeploy download.
# The .deb is the primary, verified package; the AppImage bundles the app
# and its vendored wheels and uses the host's GTK4/libadwaita/Python.
set -eu
cd "$(dirname "$0")/.."
export ARCH=x86_64
mkdir -p ${TMPDIR:-/tmp}/pdfstudio-appimage-tools
if [ ! -x ${TMPDIR:-/tmp}/pdfstudio-appimage-tools/linuxdeploy-x86_64.AppImage ]; then
  curl -L -o ${TMPDIR:-/tmp}/pdfstudio-appimage-tools/linuxdeploy-x86_64.AppImage \
    https://github.com/linuxdeploy/linuxdeploy/releases/download/1-alpha-20240109-1/linuxdeploy-x86_64.AppImage
  chmod +x ${TMPDIR:-/tmp}/pdfstudio-appimage-tools/linuxdeploy-x86_64.AppImage
fi
APPDIR=${TMPDIR:-/tmp}/PDFStudio.AppDir
rm -rf "$APPDIR"
mkdir -p "$APPDIR/usr/share/pdfstudio" "$APPDIR/usr/bin" \
         "$APPDIR/usr/share/applications" \
         "$APPDIR/usr/share/icons/hicolor/scalable/apps"
cp packaging/com.pdfstudio.PDFStudio.desktop "$APPDIR/usr/share/applications/"
cp packaging/icons/com.pdfstudio.PDFStudio.svg "$APPDIR/usr/share/icons/hicolor/scalable/apps/"
cp -r pdfstudio vendor vendor_tesseract "$APPDIR/usr/share/pdfstudio/"
cat > "$APPDIR/usr/bin/pdfstudio" <<'EOS'
#!/bin/sh
HERE=$(dirname "$0")
export PYTHONPATH="$HERE/../share/pdfstudio/vendor:$HERE/../share/pdfstudio${PYTHONPATH:+:$PYTHONPATH}"
exec python3 -m pdfstudio "$@"
EOS
chmod +x "$APPDIR/usr/bin/pdfstudio"
cp packaging/com.pdfstudio.PDFStudio.desktop "$APPDIR/"
${TMPDIR:-/tmp}/pdfstudio-appimage-tools/linuxdeploy-x86_64.AppImage --appdir "$APPDIR" \
  --executable "$APPDIR/usr/bin/pdfstudio" --desktop-file "$APPDIR/usr/share/applications/com.pdfstudio.PDFStudio.desktop" \
  --icon-file "$APPDIR/usr/share/icons/hicolor/scalable/apps/com.pdfstudio.PDFStudio.svg" \
  --output appimage
echo "Built: PDF_Studio*.AppImage in $(pwd)"
