#!/bin/sh
# Launcher used inside the Flatpak/AppImage bundles.
export PYTHONPATH="/app/share/pdfstudio/vendor:/app/share/pdfstudio${PYTHONPATH:+:$PYTHONPATH}"
exec python3 -m pdfstudio "$@"
