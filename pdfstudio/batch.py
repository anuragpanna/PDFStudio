"""Batch processing engine.

A job = one input file + an ordered pipeline of operations + an output
naming pattern.  Jobs run on a thread pool (``max_parallel_jobs`` from
settings); the pause gate and per-job cancel flags make pause/resume
and cancellation safe.  Every finished job is written to the history
store and reported through the ``on_update`` callback.
"""
from __future__ import annotations

import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from . import core
from . import ocr as ocr_engine


def output_name(pattern, src, op, index=0):
    stem = Path(src).stem
    name = (pattern or "{stem}_{op}.pdf")
    name = (name.replace("{stem}", stem).replace("{name}", stem)
            .replace("{op}", op).replace("{n}", str(index + 1)))
    # Strip any directory components: outputs always land inside out_dir,
    # even if a (shared) naming pattern contains paths like ../x.pdf.
    safe = Path(name).name
    return safe if safe not in ("", ".", "..") else f"{stem}_{op}.pdf"


def _dispatch(op, src, dst, kw):
    """Run one pipeline step; returns list of produced output paths."""
    if op == "compress":
        r = core.compress(src, dst, mode=kw.get("mode", "balanced"),
                          dpi=kw.get("dpi"), jpeg_quality=kw.get("jpeg_quality"),
                          convert=kw.get("convert"), overwrite=kw.get("overwrite", False))
        return [r["dst"]]
    if op == "to_pdf":
        return [core.to_pdf(src, str(Path(dst).parent), overwrite=kw.get("overwrite", False))]
    if op == "to_text":
        return [core.pdf_to_text(src, dst, overwrite=kw.get("overwrite", False))]
    if op == "to_html":
        return [core.pdf_to_html(src, dst, overwrite=kw.get("overwrite", False))]
    if op == "to_images":
        return core.pdf_to_images(src, str(Path(dst).parent), fmt=kw.get("fmt", "png"),
                                   dpi=kw.get("dpi", 200))
    if op == "to_svg":
        return [core.pdf_to_svg(src, dst, overwrite=kw.get("overwrite", False))]
    if op == "to_docx":
        return [core.pdf_to_docx(src, dst, overwrite=kw.get("overwrite", False))]
    if op == "to_xlsx":
        return [core.pdf_to_xlsx(src, dst, overwrite=kw.get("overwrite", False))]
    if op == "to_pptx":
        return [core.pdf_to_pptx(src, dst, overwrite=kw.get("overwrite", False))]
    if op == "to_epub":
        return [core.pdf_to_epub(src, dst, overwrite=kw.get("overwrite", False))]
    if op == "ocr":
        return [ocr_engine.make_searchable(src, dst, lang=kw.get("lang", "eng"),
                                           dpi=kw.get("dpi", 300),
                                           overwrite=kw.get("overwrite", False))]
    if op == "encrypt":
        return [core.encrypt_file(src, dst, kw["user_password"],
                                  owner_password=kw.get("owner_password"),
                                  allow=tuple(kw.get("allow", ("print",))),
                                  overwrite=kw.get("overwrite", False))]
    if op == "decrypt":
        return [core.decrypt_file(src, dst, kw["password"], overwrite=kw.get("overwrite", False))]
    if op == "repair":
        core.repair(src, dst, overwrite=kw.get("overwrite", False))
        return [dst]
    if op == "pdfa":
        return [core.pdfa_convert(src, dst, overwrite=kw.get("overwrite", False))]
    if op in ("split_each",):
        return core.split_each(src, str(Path(dst).parent), overwrite=kw.get("overwrite", False))
    if op in ("images_extract",):
        return core.extract_images(src, str(Path(dst).parent))
    if op in ("remove_metadata",):
        return [core.remove_metadata_file(src, dst, overwrite=kw.get("overwrite", False))]
    raise core.EngineError(f"Unknown batch operation: {op}")


@dataclass
class Job:
    src: str
    ops: list                      # list of (op_name, kwargs-dict)
    out_dir: str
    pattern: str = "{stem}_{op}.pdf"
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    status: str = "queued"         # queued|running|paused|done|failed|cancelled
    progress: float = 0.0
    outputs: list = field(default_factory=list)
    error: str = ""
    attempts: int = 0
    cancel_flag: threading.Event = field(default_factory=threading.Event, repr=False)

    def cancel(self):
        self.cancel_flag.set()
        if self.status in ("queued", "paused"):
            self.status = "cancelled"

    _EXT = {"to_text": ".txt", "to_html": ".html", "to_docx": ".docx",
            "to_xlsx": ".xlsx", "to_pptx": ".pptx", "to_epub": ".epub",
            "to_svg": ".svg", "to_images": ".png"}

    def output_for(self, op, index):
        name = output_name(self.pattern, self.src, op, index)
        if op in self._EXT and name.lower().endswith(".pdf"):
            name = name[:-4] + self._EXT[op]
        return str(Path(self.out_dir) / name)


class BatchEngine:
    def __init__(self, max_workers=4, on_update=None, store=None):
        self.max_workers = max(1, int(max_workers))
        self.on_update = on_update or (lambda job: None)
        self.store = store
        self.jobs = {}
        self._pool = ThreadPoolExecutor(max_workers=self.max_workers, thread_name_prefix="pdfstudio-batch")
        self._gate = threading.Event()
        self._gate.set()  # set = running, clear = paused
        self.log = []

    # -- control ---------------------------------------------------------
    def pause(self):
        self._gate.clear()
        for j in self.jobs.values():
            if j.status == "running":
                j.status = "paused"

    def resume(self):
        self._gate.set()
        for j in self.jobs.values():
            if j.status == "paused":
                j.status = "running"

    def shutdown(self, wait=False):
        self._gate.set()
        self._pool.shutdown(wait=wait, cancel_futures=True)

    # -- submission ------------------------------------------------------
    def submit(self, src, ops, out_dir, pattern="{stem}_{op}.pdf"):
        job = Job(src=str(src), ops=list(ops), out_dir=str(out_dir), pattern=pattern)
        self.jobs[job.id] = job
        self._pool.submit(self._run, job)
        return job

    def retry(self, job_id):
        job = self.jobs[job_id]
        job.cancel_flag.clear()
        job.status = "queued"
        job.error = ""
        self._pool.submit(self._run, job)
        return job

    def _notify(self, job):
        try:
            self.on_update(job)
        except Exception:
            pass

    def _log(self, msg):
        self.log.append((time.time(), msg))

    # -- execution -------------------------------------------------------
    def _run(self, job):
        job.attempts += 1
        job.status = "running"
        self._notify(job)
        current = job.src
        try:
            for idx, (op, kw) in enumerate(job.ops):
                self._gate.wait()  # pause gate
                if job.cancel_flag.is_set():
                    job.status = "cancelled"
                    self._notify(job)
                    return
                dst = job.output_for(op, idx)
                Path(job.out_dir).mkdir(parents=True, exist_ok=True)
                self._log(f"[{job.id}] {op}: {current} -> {dst}")
                outs = _dispatch(op, current, dst, dict(kw or {}))
                job.outputs.extend(outs)
                current = outs[0] if outs else dst
                job.progress = round(100 * (idx + 1) / max(len(job.ops), 1), 1)
                self._notify(job)
                if self.store:
                    self.store.add_history(op, job.src, dst, status="ok")
            job.status = "done"
            job.progress = 100.0
        except Exception as e:
            if job.cancel_flag.is_set():
                job.status = "cancelled"
            else:
                job.status = "failed"
                job.error = str(e)
                self._log(f"[{job.id}] FAILED: {e}")
                if self.store:
                    self.store.add_history("batch", job.src, "", detail=str(e)[:200], status="failed")
        self._notify(job)
