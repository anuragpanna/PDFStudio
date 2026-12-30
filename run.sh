#!/bin/sh
# PDF Studio launcher (dev tree). Installed systems use /usr/bin/pdfstudio.
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
export PYTHONPATH="$DIR/vendor:$DIR${PYTHONPATH:+:$PYTHONPATH}"
exec python3 -m pdfstudio "$@"
