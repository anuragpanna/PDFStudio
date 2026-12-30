"""Settings (JSON) and history/recents (SQLite) storage."""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

APP_ID = "pdfstudio"


def _config_dir():
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    p = Path(base) / APP_ID
    p.mkdir(parents=True, exist_ok=True)
    return p


def _data_dir():
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    p = Path(base) / APP_ID
    p.mkdir(parents=True, exist_ok=True)
    return p


DEFAULT_SETTINGS = {
    "theme": "system",          # system | light | dark
    "default_out_dir": "",
    "default_export_format": "pdf",
    "default_compression": "balanced",
    "ocr_lang": "eng",
    "ocr_dpi": 300,
    "render_dpi": 150,
    "max_parallel_jobs": 4,
    "cache_mb": 256,
    "autosave": False,
    "notifications": True,
    "density": "comfortable",   # comfortable | compact
    "accent": "",
}


class Settings:
    def __init__(self):
        self.path = _config_dir() / "settings.json"
        self.data = dict(DEFAULT_SETTINGS)
        if self.path.exists():
            try:
                self.data.update(json.loads(self.path.read_text()))
            except Exception:
                pass

    def get(self, key, default=None):
        return self.data.get(key, DEFAULT_SETTINGS.get(key, default))

    def set(self, key, value):
        self.data[key] = value
        self.save()

    def save(self):
        self.path.write_text(json.dumps(self.data, indent=2))


class Store:
    """SQLite-backed recents, favorites and processing history."""

    def __init__(self, db_path=None):
        self.db_path = str(db_path or (_data_dir() / "pdfstudio.db"))
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init()

    def _conn(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init(self):
        with self._conn() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS recents(
                path TEXT PRIMARY KEY, title TEXT, fav INTEGER DEFAULT 0, opened REAL)""")
            c.execute("""CREATE TABLE IF NOT EXISTS history(
                id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, op TEXT,
                src TEXT, dst TEXT, detail TEXT, status TEXT)""")

    def add_recent(self, path, title=""):
        with self._conn() as c:
            c.execute("""INSERT INTO recents(path,title,opened) VALUES(?,?,?)
                         ON CONFLICT(path) DO UPDATE SET title=excluded.title, opened=excluded.opened""",
                      (path, title or Path(path).stem, time.time()))

    def list_recents(self, fav_only=False, limit=50):
        q = "SELECT * FROM recents"
        if fav_only:
            q += " WHERE fav=1"
        q += " ORDER BY opened DESC LIMIT ?"
        with self._conn() as c:
            return [dict(r) for r in c.execute(q, (limit,))]

    def toggle_fav(self, path):
        with self._conn() as c:
            row = c.execute("SELECT fav FROM recents WHERE path=?", (path,)).fetchone()
            if row:
                c.execute("UPDATE recents SET fav=? WHERE path=?", (1 - row["fav"], path))

    def remove_recent(self, path):
        with self._conn() as c:
            c.execute("DELETE FROM recents WHERE path=?", (path,))

    def add_history(self, op, src, dst, detail="", status="ok"):
        with self._conn() as c:
            c.execute("INSERT INTO history(ts,op,src,dst,detail,status) VALUES(?,?,?,?,?,?)",
                      (time.time(), op, src, dst, detail, status))

    def list_history(self, limit=100):
        with self._conn() as c:
            return [dict(r) for r in c.execute(
                "SELECT * FROM history ORDER BY id DESC LIMIT ?", (limit,))]

    def clear_history(self):
        with self._conn() as c:
            c.execute("DELETE FROM history")
