"""Headless CLI mirroring the GUI operations (scriptable, testable)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import core
from . import ocr as ocr_engine


def build_parser():
    p = argparse.ArgumentParser(prog="pdfstudio", description="PDF Studio command line")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, **kw):
        return sub.add_parser(name, **kw)

    a = add("info"); a.add_argument("file")
    a = add("merge"); a.add_argument("out"); a.add_argument("inputs", nargs="+")
    a = add("split"); a.add_argument("file"); a.add_argument("out_pattern")
    a.add_argument("--ranges", required=True, help="'1-2,3-4' per output")
    a = add("split-each"); a.add_argument("file"); a.add_argument("out_dir")
    a = add("extract"); a.add_argument("file"); a.add_argument("pages"); a.add_argument("out")
    a = add("extract-each"); a.add_argument("file"); a.add_argument("pages"); a.add_argument("out_dir")
    a = add("delete"); a.add_argument("file"); a.add_argument("pages"); a.add_argument("out")
    a = add("interleave"); a.add_argument("a"); a.add_argument("b"); a.add_argument("out")
    a = add("divide"); a.add_argument("file"); a.add_argument("--groups", type=int, required=True)
    a.add_argument("out_pattern")
    a = add("booklet"); a.add_argument("file"); a.add_argument("out")
    a = add("compress"); a.add_argument("file"); a.add_argument("out")
    a.add_argument("--mode", default="balanced", choices=["maximum", "balanced", "high", "custom"])
    a.add_argument("--dpi", type=int); a.add_argument("--jpeg-quality", type=int)
    a.add_argument("--convert", choices=["gray", "mono"])
    a = add("encrypt"); a.add_argument("file"); a.add_argument("out")
    a.add_argument("--password", required=True); a.add_argument("--owner-password")
    a.add_argument("--allow", default="print", help="comma list: print,copy,modify,annotate,fill_form")
    a = add("decrypt"); a.add_argument("file"); a.add_argument("out"); a.add_argument("--password", required=True)
    a = add("to-pdf"); a.add_argument("file"); a.add_argument("out_dir")
    a = add("to-text"); a.add_argument("file"); a.add_argument("out")
    a = add("to-html"); a.add_argument("file"); a.add_argument("out")
    a = add("to-images"); a.add_argument("file"); a.add_argument("out_dir")
    a.add_argument("--fmt", default="png", choices=["png", "jpg", "tif", "svg"])
    a.add_argument("--dpi", type=int, default=200)
    a = add("to-svg"); a.add_argument("file"); a.add_argument("out"); a.add_argument("--page", type=int, default=0)
    a = add("to-epub"); a.add_argument("file"); a.add_argument("out")
    a = add("to-docx"); a.add_argument("file"); a.add_argument("out")
    a = add("to-xlsx"); a.add_argument("file"); a.add_argument("out")
    a = add("to-pptx"); a.add_argument("file"); a.add_argument("out")
    a = add("ocr"); a.add_argument("file"); a.add_argument("out")
    a.add_argument("--lang", default="eng"); a.add_argument("--dpi", type=int, default=300)
    a = add("compare"); a.add_argument("a"); a.add_argument("b"); a.add_argument("--report")
    a = add("repair"); a.add_argument("file"); a.add_argument("out")
    a = add("validate"); a.add_argument("file")
    a = add("pdfa"); a.add_argument("file"); a.add_argument("out")
    a = add("extract-images"); a.add_argument("file"); a.add_argument("out_dir")
    a = add("extract-fonts"); a.add_argument("file"); a.add_argument("out_dir")
    a = add("extract-tables"); a.add_argument("file"); a.add_argument("out_dir", nargs="?")
    a = add("remove-js"); a.add_argument("file"); a.add_argument("out")
    a = add("remove-metadata"); a.add_argument("file"); a.add_argument("out")
    a = add("ocr-text"); a.add_argument("file"); a.add_argument("--lang", default="eng")
    return p


def run(argv=None):
    args = build_parser().parse_args(argv)
    cmd = args.cmd
    try:
        if cmd == "info":
            print(json.dumps(core.info(args.file), indent=2, default=str))
        elif cmd == "merge":
            print(core.merge(args.inputs, args.out))
        elif cmd == "split":
            for o in core.split_ranges(args.file, args.ranges.split(","), args.out_pattern):
                print(o)
        elif cmd == "split-each":
            for o in core.split_each(args.file, args.out_dir):
                print(o)
        elif cmd == "extract":
            print(core.extract_file(args.file, args.pages, args.out))
        elif cmd == "extract-each":
            for o in core.extract_each(args.file, args.pages, args.out_dir):
                print(o)
        elif cmd == "delete":
            print(core.delete_pages_file(args.file, args.pages, args.out))
        elif cmd == "interleave":
            print(core.interleave_files(args.a, args.b, args.out))
        elif cmd == "divide":
            for o in core.divide_equal_file(args.file, args.groups, args.out_pattern):
                print(o)
        elif cmd == "booklet":
            print(core.booklet_file(args.file, args.out))
        elif cmd == "compress":
            r = core.compress(args.file, args.out, mode=args.mode, dpi=args.dpi,
                              jpeg_quality=args.jpeg_quality, convert=args.convert)
            print(f"{r['before']} -> {r['after']} bytes ({r['saved_pct']}% saved)")
        elif cmd == "encrypt":
            allow = tuple(x.strip() for x in args.allow.split(",") if x.strip())
            print(core.encrypt_file(args.file, args.out, args.password,
                                    owner_password=args.owner_password, allow=allow))
        elif cmd == "decrypt":
            print(core.decrypt_file(args.file, args.out, args.password))
        elif cmd == "to-pdf":
            print(core.to_pdf(args.file, args.out_dir))
        elif cmd == "to-text":
            print(core.pdf_to_text(args.file, args.out))
        elif cmd == "to-html":
            print(core.pdf_to_html(args.file, args.out))
        elif cmd == "to-images":
            for o in core.pdf_to_images(args.file, args.out_dir, fmt=args.fmt, dpi=args.dpi):
                print(o)
        elif cmd == "to-svg":
            print(core.pdf_to_svg(args.file, args.out, args.page))
        elif cmd == "to-epub":
            print(core.pdf_to_epub(args.file, args.out))
        elif cmd == "to-docx":
            print(core.pdf_to_docx(args.file, args.out))
        elif cmd == "to-xlsx":
            print(core.pdf_to_xlsx(args.file, args.out))
        elif cmd == "to-pptx":
            print(core.pdf_to_pptx(args.file, args.out))
        elif cmd == "ocr":
            print(ocr_engine.make_searchable(args.file, args.out, lang=args.lang, dpi=args.dpi))
        elif cmd == "ocr-text":
            print(ocr_engine.extract_text_ocr(args.file, lang=args.lang))
        elif cmd == "compare":
            result = core.compare(args.a, args.b)
            if args.report:
                Path(args.report).write_text(core.compare_report_html(result, args.a, args.b))
                print(args.report)
            print(json.dumps({k: result[k] for k in ("pages_a", "pages_b", "changed_pages")}))
        elif cmd == "repair":
            print(core.repair(args.file, args.out)["dst"])
        elif cmd == "validate":
            r = core.validate(args.file)
            print(json.dumps(r, indent=2, default=str))
            return 0 if r["valid"] else 2
        elif cmd == "pdfa":
            print(core.pdfa_convert(args.file, args.out))
        elif cmd == "extract-images":
            for o in core.extract_images(args.file, args.out_dir):
                print(o)
        elif cmd == "extract-fonts":
            for o in core.extract_fonts(args.file, args.out_dir):
                print(o)
        elif cmd == "extract-tables":
            print(json.dumps(core.extract_tables(args.file, args.out_dir), default=str))
        elif cmd == "remove-js":
            print(core.remove_javascript_file(args.file, args.out))
        elif cmd == "remove-metadata":
            print(core.remove_metadata_file(args.file, args.out))
    except core.EngineError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


def main():
    sys.exit(run())


if __name__ == "__main__":
    main()
