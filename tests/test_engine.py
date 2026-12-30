"""Automated tests for PDF Studio engines (no GUI required).

Run:  PYTHONPATH=vendor:. python3 -m unittest discover -s tests -v
"""
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "vendor"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pymupdf as mu  # noqa: E402

from pdfstudio import core as C  # noqa: E402
from pdfstudio import ocr as OCR  # noqa: E402
from pdfstudio.batch import BatchEngine  # noqa: E402
from pdfstudio.store import Settings, Store  # noqa: E402


def make_pdf(path, texts, sizes=None):
    doc = mu.open()
    for i, t in enumerate(texts):
        w, h = (sizes[i] if sizes else (595, 842))
        p = doc.new_page(width=w, height=h)
        if t:
            p.insert_text((72, 72), t, fontsize=12)
    doc.save(path)
    doc.close()
    return path


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.a = make_pdf(os.path.join(self.dir, "a.pdf"),
                          ["Alpha secret one", "Beta two", "Gamma three", "Delta four"])
        self.b = make_pdf(os.path.join(self.dir, "b.pdf"), ["Bravo one"])
        self.out = lambda n: os.path.join(self.dir, n)  # noqa: E731


class TestOrganize(Base):
    def test_info(self):
        self.assertEqual(C.info(self.a)["pages"], 4)

    def test_merge(self):
        C.merge([self.a, self.b], self.out("m.pdf"))
        self.assertEqual(C.info(self.out("m.pdf"))["pages"], 5)

    def test_split_ranges(self):
        outs = C.split_ranges(self.a, ["1-2", "3-4"], self.out("s{n}.pdf"))
        self.assertEqual([C.info(o)["pages"] for o in outs], [2, 2])

    def test_split_each(self):
        outs = C.split_each(self.a, os.path.join(self.dir, "pages"))
        self.assertEqual(len(outs), 4)

    def test_extract_and_delete(self):
        C.extract_file(self.a, "2,4", self.out("e.pdf"))
        self.assertEqual(C.info(self.out("e.pdf"))["pages"], 2)
        C.delete_pages_file(self.a, "2", self.out("d.pdf"))
        self.assertEqual(C.info(self.out("d.pdf"))["pages"], 3)

    def test_extract_each(self):
        outs = C.extract_each(self.a, "1,3", os.path.join(self.dir, "each"))
        self.assertEqual(len(outs), 2)

    def test_rotate_duplicate_reverse(self):
        doc = C.open_doc(self.a)
        C.rotate_pages(doc, [0], 90)
        self.assertEqual(C.rotated_pages(doc), [0])
        C.duplicate_pages(doc, [1])
        self.assertEqual(doc.page_count, 5)
        C.reverse_pages(doc)
        self.assertIn("Beta", doc[3].get_text())
        doc.close()

    def test_reorder_shuffle_interleave(self):
        doc = C.open_doc(self.a)
        C.reorder(doc, [3, 2, 1, 0])
        self.assertIn("Delta", doc[0].get_text())
        doc.close()
        doc = C.open_doc(self.a)
        C.shuffle_pages(doc, seed=7)
        self.assertEqual(doc.page_count, 4)
        doc.close()
        C.interleave_files(self.a, self.b, self.out("il.pdf"))
        self.assertEqual(C.info(self.out("il.pdf"))["pages"], 5)

    def test_insert_blank_and_from(self):
        doc = C.open_doc(self.a)
        C.insert_blank(doc, 0)
        C.insert_pdf_from(doc, 2, self.b)
        self.assertEqual(doc.page_count, 6)
        doc.close()

    def test_crop_resize_margins(self):
        doc = C.open_doc(self.a)
        C.crop_pages(doc, [0], margins_pt=(10, 10, 10, 10))
        self.assertEqual(round(doc[0].rect.width), 575)
        doc.close()
        doc = C.open_doc(self.a)
        out = C.resize_pages(doc, [0], paper="A5")
        self.assertEqual(round(out[0].rect.width / 72 * 25.4), 148)
        doc.close(); out.close()
        doc = C.open_doc(self.a)
        C.add_margins(doc, 10)
        self.assertGreater(doc[0].rect.width, 595)
        doc.close()

    def test_replace_page_and_background(self):
        doc = C.open_doc(self.a)
        C.replace_page(doc, 0, self.b, 0)
        self.assertIn("Bravo", doc[0].get_text())
        doc.close()
        doc = C.open_doc(self.a)
        bg = C.background_color(doc, (0.9, 0.9, 1.0))
        self.assertEqual(bg.page_count, 4)
        doc.close(); bg.close()

    def test_divide_booklet_nup(self):
        outs = C.divide_equal_file(self.a, 2, self.out("g{n}.pdf"))
        self.assertEqual(len(outs), 2)
        C.booklet_file(self.a, self.out("book.pdf"))
        self.assertEqual(C.info(self.out("book.pdf"))["pages"], 2)
        C.nup_file(self.a, self.out("nup.pdf"), cols=2, rows=2)
        self.assertEqual(C.info(self.out("nup.pdf"))["pages"], 1)

    def test_remove_blank_and_duplicates(self):
        blank = make_pdf(self.out("blank.pdf"), ["", "content here"])
        doc = C.open_doc(blank)
        C.remove_blank_pages(doc)
        self.assertEqual(doc.page_count, 1)
        doc.close()
        doc = C.open_doc(self.a)
        C.duplicate_pages(doc, [0])
        self.assertEqual(C.duplicate_page_groups(doc), [[0, 1]])
        doc.close()

    def test_overwrite_refused(self):
        with self.assertRaises(C.EngineError):
            C.extract_file(self.a, "1", self.a)


class TestEdit(Base):
    def test_add_text_image_shapes(self):
        img = self.out("im.png")
        doc = mu.open(); p = doc.new_page(width=200, height=200)
        sh = p.new_shape(); sh.draw_rect(mu.Rect(10, 10, 50, 50))
        sh.finish(color=(1, 0, 0)); sh.commit()
        pix = p.get_pixmap(dpi=72); pix.save(img); doc.close()
        doc = C.open_doc(self.a)
        C.add_text(doc, 0, "AddedText", x=100, y=200, fontsize=14)
        C.add_image(doc, 0, img)
        C.add_image(doc, 0, img, opacity=0.5)
        C.draw_shape(doc, 0, "rect", (300, 300, 400, 350))
        C.draw_shape(doc, 0, "ellipse", (300, 400, 400, 450))
        C.draw_shape(doc, 0, "arrow", (100, 600, 300, 700))
        C.add_stamp_text(doc, 0, (300, 500, 520, 545), "APPROVED")
        C.add_qr_barcode(doc, 0, "https://example.org", kind="qr")
        C.add_qr_barcode(doc, 0, "12345", kind="barcode", y=300)
        C.save_doc(doc, self.out("edit.pdf"), src=self.a)
        doc.close()
        text = C.open_doc(self.out("edit.pdf"))[0].get_text()
        self.assertIn("AddedText", text)
        self.assertIn("APPROVED", text)

    def test_search_replace_and_redact(self):
        doc = C.open_doc(self.a)
        self.assertEqual(C.search_replace(doc, "secret", "REPLACED"), 1)
        self.assertIn("REPLACED", doc[0].get_text())
        self.assertNotIn("secret", doc[0].get_text())
        doc.close()
        doc = C.open_doc(self.a)
        self.assertEqual(C.redact_search(doc, ["secret"]), 1)
        self.assertNotIn("secret", doc[0].get_text())
        doc.close()

    def test_annotations_watermark_header_bates(self):
        doc = C.open_doc(self.a)
        C.add_highlight(doc, 0, query="Alpha")
        C.add_underline(doc, 1, query="Beta")
        C.add_strikeout(doc, 2, query="Gamma")
        C.add_note(doc, 0, (100, 100), "a note")
        C.add_freetext(doc, 1, (100, 200, 300, 230), "callout text")
        C.add_ink(doc, 2, [[(100, 300), (150, 330), (200, 310)]])
        C.watermark(doc, "DRAFT")
        C.header_footer(doc, header="HDR", page_numbers=True)
        C.bates_numbering(doc)
        C.add_link(doc, 0, (72, 100, 300, 120), "https://example.org")
        C.set_bookmarks(doc, [[1, "Chapter 1", 0]])
        C.set_metadata(doc, {"title": "MyDoc", "author": "Tester"})
        C.save_doc(doc, self.out("ann.pdf"), src=self.a)
        doc.close()
        doc = C.open_doc(self.out("ann.pdf"))
        self.assertEqual(doc.metadata["title"], "MyDoc")
        self.assertIn("DRAFT", doc[0].get_text())
        self.assertIn("HDR", doc[0].get_text())
        self.assertIn("BATES-000001", doc[0].get_text())
        self.assertEqual(doc.get_toc()[0][1], "Chapter 1")
        self.assertTrue(doc[0].get_links())
        doc.close()

    def test_attachments_and_forms(self):
        doc = mu.open(); p = doc.new_page(width=595, height=842)
        p.insert_text((72, 72), "form page")
        w = mu.Widget(); w.field_name = "customer"
        w.field_type = mu.PDF_WIDGET_TYPE_TEXT
        w.rect = mu.Rect(72, 120, 300, 145); w.text_fontsize = 11
        p.add_widget(w); w.update()
        path = self.out("form.pdf"); doc.save(path); doc.close()
        doc = C.open_doc(path)
        C.attachment_add(doc, "note.txt", b"hello attachment")
        self.assertEqual(C.forms_fill(doc, {"customer": "Acme Ltd"}), 1)
        C.save_doc(doc, self.out("form2.pdf"), src=path)
        doc.close()
        doc = C.open_doc(self.out("form2.pdf"))
        self.assertEqual(C.attachments_list(doc), ["note.txt"])
        self.assertEqual(C.attachment_extract(doc, "note.txt"), b"hello attachment")
        self.assertEqual(C.forms_export(doc)[0]["value"], "Acme Ltd")
        C.forms_flatten(doc)
        self.assertIn("Acme", doc[0].get_text())
        doc.close()


class TestConvertCompressSecurity(Base):
    def test_convert_text_html_images_svg_epub(self):
        C.pdf_to_text(self.a, self.out("o.txt"))
        self.assertIn("Alpha", Path(self.out("o.txt")).read_text())
        C.pdf_to_html(self.a, self.out("o.html"))
        self.assertIn("Alpha", Path(self.out("o.html")).read_text())
        outs = C.pdf_to_images(self.a, os.path.join(self.dir, "imgs"), fmt="png", dpi=72)
        self.assertEqual(len(outs), 4)
        self.assertGreater(os.path.getsize(outs[0]), 1000)
        C.pdf_to_images(self.a, os.path.join(self.dir, "imgsj"), fmt="jpg", dpi=72)
        C.pdf_to_svg(self.a, self.out("o.svg"))
        self.assertIn("<svg", Path(self.out("o.svg")).read_text())
        C.pdf_to_epub(self.a, self.out("o.epub"))
        self.assertTrue(zipfile.is_zipfile(self.out("o.epub")))

    def test_convert_office(self):
        C.pdf_to_docx(self.a, self.out("o.docx"))
        self.assertTrue(zipfile.is_zipfile(self.out("o.docx")))
        C.pdf_to_xlsx(self.a, self.out("o.xlsx"))
        self.assertTrue(zipfile.is_zipfile(self.out("o.xlsx")))
        C.pdf_to_pptx(self.a, self.out("o.pptx"))
        self.assertTrue(zipfile.is_zipfile(self.out("o.pptx")))

    def test_to_pdf_sources(self):
        Path(self.out("n.txt")).write_text("hello txt\nline2")
        self.assertEqual(C.info(C.to_pdf(self.out("n.txt"), self.dir))["pages"], 1)
        C.pdf_to_images(self.a, os.path.join(self.dir, "one"), fmt="png", dpi=72)
        png = os.path.join(self.dir, "one", "a_page-001.png")
        self.assertEqual(C.info(C.to_pdf(png, self.dir))["pages"], 1)

    def test_extract_tables_images(self):
        doc = mu.open(); p = doc.new_page(width=595, height=842)
        p.insert_text((72, 60), "Report")
        sh = p.new_shape()
        for r in range(3):
            for c in range(3):
                sh.draw_rect(mu.Rect(72 + c * 120, 350 + r * 30, 72 + (c + 1) * 120, 350 + (r + 1) * 30))
        sh.finish(color=(0, 0, 0), closePath=True); sh.commit()
        for r, row in enumerate([["Item", "Q1", "Q2"], ["A", "10", "20"], ["B", "30", "40"]]):
            for c, val in enumerate(row):
                p.insert_text((76 + c * 120, 370 + r * 30), val, fontsize=10)
        path = self.out("tab.pdf"); doc.save(path); doc.close()
        tabs = C.extract_tables(path)
        self.assertTrue(tabs)
        self.assertEqual(tabs[0]["rows"][0], ["Item", "Q1", "Q2"])
        self.assertEqual(tabs[0]["rows"][2], ["B", "30", "40"])

    def test_compress_never_grows(self):
        r = C.compress(self.a, self.out("c.pdf"), mode="balanced")
        self.assertLessEqual(r["after"], r["before"])
        r = C.compress(self.a, self.out("c2.pdf"), mode="custom", dpi=100,
                       jpeg_quality=60, convert="gray")
        self.assertLessEqual(r["after"], r["before"])

    def test_encrypt_decrypt_permissions(self):
        C.encrypt_file(self.a, self.out("enc.pdf"), "userpw", owner_password="ownerpw",
                       allow=("print",))
        raw = mu.open(self.out("enc.pdf"))
        self.assertTrue(raw.needs_pass)  # requires a password before opening
        raw.close()
        doc = C.open_doc(self.out("enc.pdf"), "userpw")
        self.assertTrue(doc.permissions & mu.PDF_PERM_PRINT)
        self.assertFalse(doc.permissions & mu.PDF_PERM_COPY)
        doc.close()
        C.decrypt_file(self.out("enc.pdf"), self.out("dec.pdf"), "ownerpw")
        self.assertEqual(C.info(self.out("dec.pdf"))["pages"], 4)

    def test_remove_js_metadata_validate_repair_pdfa(self):
        C.remove_metadata_file(self.a, self.out("nm.pdf"))
        C.remove_javascript_file(self.a, self.out("nojs.pdf"))
        self.assertNotIn(b"/JavaScript", Path(self.out("nojs.pdf")).read_bytes())
        self.assertTrue(C.validate(self.a)["valid"])
        self.assertFalse(C.validate("/etc/hosts")["valid"])
        C.repair(self.a, self.out("rep.pdf"))
        self.assertEqual(C.info(self.out("rep.pdf"))["pages"], 4)
        if C.shutil.which("gs"):
            C.pdfa_convert(self.a, self.out("pdfa.pdf"))
            self.assertEqual(C.info(self.out("pdfa.pdf"))["pages"], 4)

    def test_compare(self):
        other = make_pdf(self.out("other.pdf"),
                         ["Alpha secret one", "Beta CHANGED", "Gamma three", "Delta four"])
        r = C.compare(self.a, other)
        self.assertEqual(r["changed_pages"], [1])
        html = C.compare_report_html(r, self.a, other)
        self.assertIn("Beta CHANGED", html)

    def test_sign_verify(self):
        if not C.shutil.which("openssl"):
            self.skipTest("openssl missing")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048",
                        "-keyout", self.out("k.pem"), "-out", self.out("c.pem"),
                        "-days", "365", "-nodes", "-subj", "/CN=Test"],
                       capture_output=True, check=False)
        C.sign_detached(self.a, self.out("sig.der"), self.out("c.pem"), self.out("k.pem"))
        self.assertTrue(C.verify_signature(self.out("sig.der"), self.a)["valid"])


class TestOCRBatchStore(Base):
    def test_ocr_searchable(self):
        if not OCR.available():
            self.skipTest("tesseract not available")
        out = self.out("searchable.pdf")
        OCR.make_searchable(self.a, out)
        text = C.open_doc(out)[0].get_text()
        self.assertIn("Alpha", text)

    def test_batch_pipeline(self):
        import time
        done = []
        engine = BatchEngine(max_workers=2, on_update=lambda j: done.append(j.status))
        outdir = os.path.join(self.dir, "batch")
        job = engine.submit(self.a, [("compress", {"mode": "balanced"}),
                                     ("to_text", {})], outdir)
        for _ in range(100):
            if job.status in ("done", "failed"):
                break
            time.sleep(0.2)
        engine.shutdown()
        self.assertEqual(job.status, "done", job.error)
        self.assertTrue(job.outputs)

    def test_store_and_settings(self):
        db = os.path.join(self.dir, "test.db")
        st = Store(db)
        st.add_recent(self.a, "A")
        self.assertEqual(st.list_recents()[0]["title"], "A")
        st.toggle_fav(self.a)
        self.assertEqual(len(st.list_recents(fav_only=True)), 1)
        st.add_history("compress", self.a, self.out("x.pdf"))
        self.assertEqual(len(st.list_history()), 1)
        s = Settings()
        s.set("theme", "dark")
        self.assertEqual(Settings().get("theme"), "dark")
        s.set("theme", "system")  # restore user's preference (follow OS)


if __name__ == "__main__":
    unittest.main(verbosity=2)
