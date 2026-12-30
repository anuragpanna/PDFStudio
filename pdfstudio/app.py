"""PDF Studio GUI - native GTK4 + libadwaita desktop application.

Sidebar navigation (Home / Workspace / Organize / Edit / Convert /
Compress / OCR & Scan / Security / Compare / Batch / Settings),
multi-tab workspace with thumbnails, search, zoom, two-page view,
freehand ink annotation and snapshot-based undo.  Every control is
wired to a real operation in ``pdfstudio.core`` / ``ocr`` / ``batch``;
heavy work runs on worker threads so the UI stays responsive.
"""
from __future__ import annotations

import io
import os
from collections import OrderedDict
import re
import sys
import threading
import time
from pathlib import Path

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Adw, Gdk, GdkPixbuf, Gio, GLib, GObject, Gtk  # noqa: E402

# make `import pymupdf` (via core) work when launched any way at all
_root = Path(__file__).resolve().parent.parent
if (_root / "vendor").is_dir():
    sys.path.insert(0, str(_root / "vendor"))

import pymupdf as mu  # noqa: E402

from . import core  # noqa: E402
from . import ocr as ocr_engine  # noqa: E402
from .batch import BatchEngine  # noqa: E402
from .store import Settings, Store  # noqa: E402

APP_ID = "com.pdfstudio.PDFStudio"
UNDO_MAX_BYTES = 64 * 1024 * 1024
UNDO_TOTAL_MAX_BYTES = 128 * 1024 * 1024
RENDER_CACHE_MAX_BYTES = 96 * 1024 * 1024



# ---------------------------------------------------------------- helpers
def _pixbuf_from_png(png_bytes):
    loader = GdkPixbuf.PixbufLoader()
    loader.write(png_bytes)
    loader.close()
    return loader.get_pixbuf()


def _texture_from_png(png_bytes):
    return Gdk.Texture.new_from_bytes(GLib.Bytes.new(png_bytes))


def _fmt_size(n):
    if n is None:
        return "-"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


def _parse_font_family(font_name):
    """'Ubuntu Sans 11' -> 'Ubuntu Sans'; 'Cantarell Bold 11' -> 'Cantarell'."""
    parts = (font_name or "").strip().split()
    if not parts:
        return ""
    if re.fullmatch(r"[0-9]+(\.[0-9]+)?", parts[-1]):
        parts.pop()
    styles = {"bold", "italic", "oblique", "light", "regular", "medium",
              "semibold", "demibold", "heavy", "black", "thin", "normal",
              "roman", "condensed", "expanded", "ultrabold", "extrabold",
              "extralight", "book", "demi"}
    while len(parts) > 1 and parts[-1].lower() in styles:
        parts.pop()
    return " ".join(parts)


class DocTab:
    """One open document in the workspace."""

    def __init__(self, path=None, doc=None, password=None):
        self.path = path
        self.doc = doc if doc is not None else core.open_doc(path, password)
        self.page = 0
        self.zoom = 1.0
        self.view = "single"          # single | two | continuous
        self.search_hits = []
        self.search_idx = 0
        self.cache = OrderedDict()
        self.undo_stack = []
        self._rev = 0
        self._thumbs_sig = None
        self._thumbs_gen = 0
        self._thumb_pics = {}
        self.modified = False
        self.selected_word = None
        self.freehand = False
        self._stroke = []

    @property
    def title(self):
        if self.path:
            return Path(self.path).name + (" *" if self.modified else "")
        return "Untitled" + (" *" if self.modified else "")

    def snapshot(self):
        try:
            data = self.doc.tobytes()
        except Exception:
            return
        if len(data) <= UNDO_MAX_BYTES:
            self.undo_stack.append(data)
            del self.undo_stack[:-15]
            total = sum(len(x) for x in self.undo_stack)
            while len(self.undo_stack) > 1 and total > UNDO_TOTAL_MAX_BYTES:
                total -= len(self.undo_stack.pop(0))

    def undo(self):
        if not self.undo_stack:
            return False
        self.doc.close()
        self.doc = mu.open(stream=self.undo_stack.pop())
        self.cache.clear()
        self._rev += 1
        self.page = min(self.page, self.doc.page_count - 1)
        self.modified = True
        return True

    def render_png(self, pno, dpi):
        key = (pno, dpi)
        if key in self.cache:
            self.cache.move_to_end(key)
            return self.cache[key]
        pix = self.doc[pno].get_pixmap(dpi=dpi)
        data = pix.tobytes("png")
        self.cache[key] = data
        total = sum(len(v) for v in self.cache.values())
        while len(self.cache) > 1 and total > RENDER_CACHE_MAX_BYTES:
            _k, v = self.cache.popitem(last=False)
            total -= len(v)
        return data

    def dpi(self, settings):
        return max(36, int(settings.get("render_dpi", 150) * self.zoom))


# ---------------------------------------------------------------- window
class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app)
        self.app = app
        self.settings = app.settings
        self.store = app.store
        self.tabs = {}                # notebook page index -> DocTab
        self.batch_engine = None
        self._build()
        self.connect("close-request", self._on_close_request)
        self._apply_theme()
        self._drop_files()
        self._shortcuts()
        if self.settings.get("autosave"):
            GLib.timeout_add_seconds(60, self._autosave_tick)

    # ------------------------------------------------------------- build
    def _build(self):
        self.set_title("PDF Studio")
        self.set_default_size(1320, 860)
        self.page_widgets = {}
        self._panel_boxes = []
        self._panel_clamps = []

        self.toolbar_view = Adw.ToolbarView.new()
        self.set_content(self.toolbar_view)
        self.toast_overlay = Adw.ToastOverlay.new()
        self.toolbar_view.set_content(self.toast_overlay)

        # Use the system font (org.gnome.desktop.interface font-name) for the
        # whole UI, and follow it live if the user changes it in Settings.
        self._font_provider = Gtk.CssProvider.new()
        self.get_style_context().add_provider(
            self._font_provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self._apply_system_font()
        try:
            self._gs_interface = Gio.Settings.new("org.gnome.desktop.interface")
            self._gs_interface.connect("changed::font-name",
                                       lambda *_: self._apply_system_font())
            self._gs_interface.connect("changed::monospace-font-name",
                                       lambda *_: self._apply_system_font())
        except Exception:
            pass
        self._ui_provider = Gtk.CssProvider.new()
        self._ui_provider.load_from_string("""
.quick-tool { padding: 14px 12px; border-radius: 14px; transition: all 150ms ease; }
.quick-tool:hover { box-shadow: 0 3px 10px rgba(0,0,0,0.18); }
.quick-tool:active { box-shadow: none; }
.tool-card { padding: 24px; border-radius: 16px; box-shadow: 0 2px 8px rgba(0,0,0,0.15); }
.tool-input { border-radius: 10px; }
textview.tool-input text { padding: 8px; }
""")
        self.get_style_context().add_provider(
            self._ui_provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        header = Adw.HeaderBar.new()
        self.win_title = Adw.WindowTitle.new("PDF Studio", "Your documents, tools and workspace")
        header.set_title_widget(self.win_title)

        self.sidebar_toggle = Gtk.ToggleButton(icon_name="panel-left-symbolic",
                                               tooltip_text="Show or hide navigation")
        self.sidebar_toggle.set_active(False)  # start collapsed (icon-only)
        self.sidebar_toggle.connect("toggled", self._on_sidebar_toggled)
        header.pack_start(self.sidebar_toggle)

        about_b = Gtk.Button(icon_name="help-about-symbolic", tooltip_text="About PDF Studio")
        about_b.set_has_frame(False)
        about_b.connect("clicked", lambda *_: self._show_about())
        header.pack_end(about_b)

        self.inspector_toggle = Gtk.ToggleButton(icon_name="panel-right-symbolic",
                                                 tooltip_text="Show or hide inspector (pages, outline, properties)")
        self.inspector_toggle.connect("toggled", self._on_inspector_toggled)
        header.pack_end(self.inspector_toggle)

        for icon, cb, tip in [
            ("edit-undo-symbolic", self.on_undo, "Undo (Ctrl+Z)"),
            ("document-save-as-symbolic", self.on_save_as, "Save As (Ctrl+Shift+S)"),
            ("document-save-symbolic", self.on_save, "Save (Ctrl+S)"),
            ("document-open-symbolic", self.on_open, "Open PDF (Ctrl+O)"),
        ]:
            b = Gtk.Button(icon_name=icon, tooltip_text=tip)
            b.set_has_frame(False)
            b.connect("clicked", cb)
            header.pack_end(b)
        self.toolbar_view.add_top_bar(header)

        # ---- three panes: navigation | content | inspector -----------------
        body = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        self.toast_overlay.set_child(body)

        self.stack = Gtk.Stack()
        self.stack.set_transition_type(Gtk.StackTransitionType.SLIDE_LEFT_RIGHT)
        self.stack.set_vexpand(True)
        self.stack.set_hexpand(True)

        self.paned = Gtk.Paned.new(Gtk.Orientation.HORIZONTAL)
        self.paned.set_resize_start_child(True)
        self.paned.set_resize_end_child(False)
        self.paned.set_shrink_end_child(False)
        self.paned.set_start_child(self.stack)
        self.paned.set_end_child(self._build_inspector())

        # Left sidebar can collapse to an icon-only strip (like Discord's rail
        # or a collapsed GNOME sidebar): same destination, icons only.
        # NOTE: plain Box + visibility, not Gtk.Stack — a GtkStack's minimum
        # width is driven by ALL children, so the hidden full sidebar would
        # keep the strip 240px wide even when "collapsed" to icons.
        self.left_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.sidebar_full = self._build_sidebar()
        self.sidebar_icons = self._build_sidebar_icons()
        self.sidebar_full.set_visible(False)  # default: icon-only sidebar
        self.left_box.append(self.sidebar_full)
        self.left_box.append(self.sidebar_icons)
        self._sidebar_mode = "icons"
        self.left_box.set_size_request(60, -1)
        body.append(self.left_box)
        body.append(self.paned)

        def place_paned(*_):
            try:
                self.paned.set_position(max(520, self.get_width() - self._sidebar_width() - 332))
            except Exception:
                pass
            return False
        self.connect("map", lambda *_: GLib.idle_add(place_paned))
        self._last_w = -1
        GLib.timeout_add(400, self._resize_poll)
        GLib.idle_add(lambda: self.inspector_toggle.set_active(
            bool(self.settings.get("inspector_visible", True))) or False)
        try:
            Adw.StyleManager.get_default().connect(
                "notify::dark", lambda *_: self._update_theme_status())
        except Exception:
            pass

        self._build_home(); self._build_workspace(); self._build_organize()
        self._build_edit(); self._build_convert(); self._build_compress()
        self._build_ocr(); self._build_security(); self._build_compare()
        self._build_batch(); self._build_settings()
        self.select_nav("Home")

    def _apply_system_font(self, font_name=None, mono_name=None):
        """Apply the desktop's font to the UI: GtkSettings (base font/size)
        plus an application-level CSS font-family so libadwaita's bundled
        font stack cannot substitute a different family."""
        full = mono_full = None
        fam = mono_fam = None
        if font_name:
            full, fam = font_name, _parse_font_family(font_name)
        if mono_name:
            mono_full, mono_fam = mono_name, _parse_font_family(mono_name)
        if not fam or not mono_fam:
            try:
                gs = Gio.Settings.new("org.gnome.desktop.interface")
                if not full:
                    full = gs.get_string("font-name") or None
                if not mono_full:
                    mono_full = gs.get_string("monospace-font-name") or None
            except Exception:
                pass
        if not full:
            try:
                full = Gtk.Settings.get_default().get_property("gtk-font-name")
            except Exception:
                full = None
        fam = fam or _parse_font_family(full or "") or "sans-serif"
        mono_fam = mono_fam or _parse_font_family(mono_full or "") or fam
        try:
            if full:
                Gtk.Settings.get_default().set_property("gtk-font-name", full)
        except Exception:
            pass

        def q(name):
            return '"' + str(name).replace('"', '') + '"'

        css = (f"* {{ font-family: {q(fam)}, sans-serif; }}\n"
               f".mono-view, .mono-view text {{ font-family: {q(mono_fam)}, monospace; }}")
        try:
            self._font_provider.load_from_string(css)
        except Exception:
            pass
        self._ui_font_family = fam
        self._ui_mono_family = mono_fam
        self._ui_font_full = full

    def _resize_poll(self):
        w = self.get_width()
        if w > 0 and w != getattr(self, "_last_w", -1):
            self._last_w = w
            self._on_resize(w)
        return True

    def _on_resize(self, alloc):
        """Responsive layout: panel column follows available width; panes
        auto-collapse on narrow windows and restore on wide ones."""
        w = alloc.width if hasattr(alloc, "width") else int(alloc)
        if w <= 0:
            return
        if w < 1020:
            if not getattr(self, "_auto_hidden_inspector", False):
                self._auto_hidden_inspector = True
                self._refresh_pane_visibility()
        elif w > 1280 and getattr(self, "_auto_hidden_inspector", False):
            self._auto_hidden_inspector = False
            self._refresh_pane_visibility()
        if w < 820 and getattr(self, "_sidebar_mode", "full") == "full":
            self._auto_icon_sidebar = True
            self.sidebar_toggle.set_active(False)
        elif w > 1020 and getattr(self, "_auto_icon_sidebar", False):
            self._auto_icon_sidebar = False
            self.sidebar_toggle.set_active(True)
        sidebar_w = self._sidebar_width()
        insp_visible = self.inspector_box.get_visible()
        insp_w = 328 if insp_visible else 0
        avail_w = max(330, w - sidebar_w - insp_w - 40)
        for b, cap in getattr(self, "_panel_boxes", []):
            try:
                b.set_size_request(min(avail_w, cap), -1)
            except Exception:
                pass
        for c, cap in getattr(self, "_panel_clamps", []):
            try:
                c.set_maximum_size(min(avail_w, cap))
            except Exception:
                pass
        if insp_visible:
            try:
                want = w - sidebar_w - 340
                if want > 400 and self.paned.get_position() > want:
                    self.paned.set_position(want)
            except Exception:
                pass

    def select_nav(self, name):
        i = 0
        while True:
            row = self.nav_list.get_row_at_index(i)
            if row is None:
                return
            if getattr(row, "_page", None) == name:
                self._sync_icon_buttons(name)
                self.nav_list.select_row(row)
                return
            i += 1
        self._refresh_pane_visibility()

    def _sidebar_width(self):
        return 248 if getattr(self, "_sidebar_mode", "full") == "full" else 60

    def _on_sidebar_toggled(self, btn):
        self._set_sidebar_mode("full" if btn.get_active() else "icons")

    def _set_sidebar_mode(self, mode):
        self._sidebar_mode = mode
        if hasattr(self, "left_box"):
            self.sidebar_full.set_visible(mode == "full")
            self.sidebar_icons.set_visible(mode == "icons")
            self.left_box.set_size_request(248 if mode == "full" else 60, -1)
        try:
            self.paned.set_position(max(520, self.get_width() - self._sidebar_width() - 332))
        except Exception:
            pass
        try:
            self.queue_resize()
        except Exception:
            pass

    def _sync_icon_buttons(self, current):
        for page, btn in getattr(self, "icon_buttons", {}).items():
            if page == current:
                btn.add_css_class("suggested-action")
            else:
                btn.remove_css_class("suggested-action")

    def _build_sidebar_icons(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.set_margin_top(12); box.set_margin_bottom(10)
        self.icon_buttons = {}

        def icon_btn(page, icon, tip):
            b = Gtk.Button(icon_name=icon, tooltip_text=tip)
            b.set_size_request(46, 46)
            b.set_halign(Gtk.Align.CENTER)
            b.add_css_class("flat")
            b.connect("clicked", lambda *_b, pg=page: self.select_nav(pg))
            box.append(b)
            self.icon_buttons[page] = b
            return b

        icon_btn("Home", "user-home-symbolic", "Home")
        box.append(Gtk.Separator())
        icon_btn("Workspace", "x-office-document-symbolic", "Workspace")
        icon_btn("Organize PDF", "view-grid-symbolic", "Organize PDF")
        icon_btn("Edit PDF", "document-edit-symbolic", "Edit PDF")
        icon_btn("Convert PDF", "document-send-symbolic", "Convert PDF")
        icon_btn("Compress PDF", "package-x-generic-symbolic", "Compress PDF")
        icon_btn("OCR & Scan", "scanner-symbolic", "OCR & Scan")
        icon_btn("Security", "security-high-symbolic", "Security")
        icon_btn("Compare PDF", "view-refresh-symbolic", "Compare PDF")
        icon_btn("Batch Tools", "emblem-documents-symbolic", "Batch Tools")
        spacer = Gtk.Box(); spacer.set_vexpand(True)
        box.append(spacer)
        icon_btn("Settings", "preferences-system-symbolic", "Settings")
        about = Gtk.Button(icon_name="help-about-symbolic", tooltip_text="About PDF Studio")
        about.set_size_request(46, 46); about.set_halign(Gtk.Align.CENTER); about.add_css_class("flat")
        about.connect("clicked", lambda *_: self._show_about())
        box.append(about)
        return box

    def _build_sidebar(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_size_request(240, -1)
        brand = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        brand.set_margin_start(14); brand.set_margin_end(14)
        brand.set_margin_top(12); brand.set_margin_bottom(6)
        img = Gtk.Image.new_from_icon_name("x-office-document-symbolic")
        img.set_pixel_size(34)
        brand.append(img)
        texts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        t1 = Gtk.Label(label="PDF Studio", xalign=0); t1.add_css_class("title3")
        t2 = Gtk.Label(label="Documents & tools", xalign=0); t2.add_css_class("caption")
        texts.append(t1); texts.append(t2)
        brand.append(texts)
        box.append(brand)
        sep = Gtk.Separator()
        sep.set_margin_start(14); sep.set_margin_end(14)
        box.append(sep)

        self.nav_list = Gtk.ListBox()
        self.nav_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.nav_list.add_css_class("navigation-sidebar")
        self.nav_list.set_vexpand(False)
        box.append(self.nav_list)
        items = [
            ("HEADER", "LIBRARY", None),
            ("Home", "Home", "user-home-symbolic"),
            ("Workspace", "Workspace", "x-office-document-symbolic"),
            ("HEADER", "TOOLS", None),
            ("Organize PDF", "Organize", "view-grid-symbolic"),
            ("Edit PDF", "Edit", "document-edit-symbolic"),
            ("Convert PDF", "Convert", "document-send-symbolic"),
            ("Compress PDF", "Compress", "package-x-generic-symbolic"),
            ("OCR & Scan", "OCR & Scan", "scanner-symbolic"),
            ("Security", "Security", "security-high-symbolic"),
            ("Compare PDF", "Compare", "view-refresh-symbolic"),
            ("Batch Tools", "Batch", "emblem-documents-symbolic"),
            ("HEADER", "GENERAL", None),
            ("Settings", "Settings", "preferences-system-symbolic"),
        ]
        for kind, name, icon in items:
            lrow = Gtk.ListBoxRow()
            if kind == "HEADER":
                lab = Gtk.Label(label=name, xalign=0)
                lab.add_css_class("caption")
                lab.add_css_class("heading")
                lab.set_margin_start(14); lab.set_margin_top(12); lab.set_margin_bottom(2)
                lrow.set_child(lab)
                lrow.set_selectable(False)
                lrow.set_activatable(False)
                lrow._page = None
            else:
                rbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
                rbox.set_margin_start(10); rbox.set_margin_end(10)
                rbox.set_margin_top(7); rbox.set_margin_bottom(7)
                ic = Gtk.Image.new_from_icon_name(icon)
                ic.set_pixel_size(18)
                rbox.append(ic)
                rbox.append(Gtk.Label(label=name, xalign=0))
                lrow.set_child(rbox)
                lrow._page = kind
            self.nav_list.append(lrow)
        self.nav_list.connect("row-selected", self._on_nav)

        spacer = Gtk.Box(); spacer.set_vexpand(True)
        box.append(spacer)
        shortcuts_b = Gtk.Button.new_with_label("Keyboard shortcuts")
        shortcuts_b.set_has_frame(False)
        shortcuts_b.connect("clicked", lambda *_: self._show_shortcuts())
        box.append(shortcuts_b)
        about_b = Gtk.Button.new_with_label("About PDF Studio")
        about_b.set_has_frame(False)
        about_b.connect("clicked", lambda *_: self._show_about())
        box.append(about_b)
        ver = Gtk.Label(label="PDF Studio 1.0", xalign=0.5)
        ver.add_css_class("caption")
        ver.set_margin_bottom(10)
        box.append(ver)
        return box

    def _refresh_pane_visibility(self):
        """3-pane layout only while viewing a PDF page (Workspace with a
        document open): everywhere else the inspector (right pane) is
        hidden, leaving navigation + content."""
        tab = self.active_tab() if hasattr(self, "notebook") else None
        on_workspace = (hasattr(self, "stack")
                        and self.stack.get_visible_child_name() == "Workspace")
        show = (tab is not None and on_workspace
                and getattr(self, "_insp_wanted", True)
                and not getattr(self, "_auto_hidden_inspector", False))
        if hasattr(self, "inspector_box"):
            self.inspector_box.set_visible(show)
        if show:
            GLib.idle_add(lambda: (self.paned.set_position(
                max(520, self.get_width() - self._sidebar_width() - 332)), False)[1])

    def _on_inspector_toggled(self, btn):
        self._insp_wanted = btn.get_active()
        if not getattr(self, "_insp_silent", False):
            self.settings.set("inspector_visible", self._insp_wanted)
        self._refresh_pane_visibility()

    def _show_about(self):
        try:
            dlg = Adw.AboutDialog.new()
            dlg.set_application_name("PDF Studio")
            dlg.set_application_icon("x-office-document-symbolic")
            dlg.set_version("1.0.0")
            dlg.set_developer_name("PDF Studio Contributors")
            dlg.set_comments("The ultimate PDF manipulation suite for Ubuntu Linux. "
                             "Create, edit, organize, convert, compress, OCR, secure and compare PDFs — fully offline.")
            dlg.set_website("https://example.org/pdfstudio")
            dlg.present(self)
        except Exception:
            self.toast("PDF Studio 1.0 — offline PDF suite (GTK4/libadwaita)")

    def _show_shortcuts(self):
        dlg = Adw.MessageDialog.new(self, "Keyboard shortcuts",
                                    "Ctrl+O  Open PDF\nCtrl+S  Save\nCtrl+Shift+S  Save As\n"
                                    "Ctrl+Z  Undo\nCtrl++ / Ctrl+-  Zoom\nCtrl+F  Search in document\n"
                                    "F11  Fullscreen\nCtrl+W  Close tab")
        dlg.add_response("ok", "OK")
        dlg.set_default_response("ok")
        dlg.present()

    def _build_inspector(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.inspector_box = box
        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        head.set_margin_start(12); head.set_margin_end(8)
        head.set_margin_top(10); head.set_margin_bottom(2)
        lab = Gtk.Label(label="Inspector", xalign=0); lab.add_css_class("title3")
        lab.set_hexpand(True)
        head.append(lab)
        box.append(head)
        sep = Gtk.Separator(); sep.set_margin_start(12); sep.set_margin_end(12)
        box.append(sep)

        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True); scroll.set_hexpand(True)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        content.set_margin_start(16); content.set_margin_end(16)
        content.set_margin_top(10); content.set_margin_bottom(14)
        scroll.set_child(content)
        box.append(scroll)
        box.set_size_request(300, -1)

        self.insp_empty = Gtk.Label(label="Open a PDF to see its pages, "
                                          "outline and properties here.")
        self.insp_empty.set_wrap(True); self.insp_empty.set_xalign(0)
        content.append(self.insp_empty)
        self._insp_sections = []

        def section(title):
            b = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            content.append(b)
            self._insp_sections.append(b)
            b.append(self.section(title))
            return b

        pages_box = section("Pages")
        hint = Gtk.Label(label="Click a thumbnail to jump to that page. "
                               "Drag thumbnails to reorder pages.")
        hint.set_wrap(True); hint.add_css_class("caption"); hint.set_xalign(0)
        pages_box.append(hint)
        self.insp_thumbs = Gtk.FlowBox()
        self.insp_thumbs.set_selection_mode(Gtk.SelectionMode.NONE)
        self.insp_thumbs.set_max_children_per_line(2)
        self.insp_thumbs.set_min_children_per_line(2)
        self.insp_thumbs.set_homogeneous(True)
        self.insp_thumbs.set_row_spacing(10)
        self.insp_thumbs.set_column_spacing(10)
        pages_box.append(self.insp_thumbs)

        outline_box = section("Outline & bookmarks")
        self.outline_list = Gtk.ListBox()
        self.outline_list.add_css_class("boxed-list")
        outline_box.append(self.outline_list)
        self.outline_list.connect("row-activated", self._on_outline_activated)

        props_box = section("Properties")
        self.props_list = Gtk.ListBox()
        self.props_list.add_css_class("boxed-list")
        self.prop_rows = {}
        for key, title in [("file", "File"), ("pages", "Pages"), ("pgsize", "Page size"),
                           ("fsize", "File size"), ("enc", "Encrypted"),
                           ("title", "Title"), ("author", "Author")]:
            r = Adw.ActionRow.new()
            r.set_title(title)
            self.props_list.append(r)
            self.prop_rows[key] = r
        props_box.append(self.props_list)

        actions_box = section("This page")
        self.insp_export_btn = self.button("Export page as PNG…", self._insp_export_page)
        self.insp_copy_btn = self.button("Copy page text", self._insp_copy_text)
        actions_box.append(self.insp_export_btn)
        actions_box.append(self.insp_copy_btn)
        return box

    def _refresh_inspector(self, tab):
        self._insp_tab = tab
        empty = tab is None
        self.insp_empty.set_visible(empty)
        for b in self._insp_sections:
            b.set_visible(not empty)
        # outline
        while True:
            row = self.outline_list.get_row_at_index(0)
            if row is None:
                break
            self.outline_list.remove(row)
        if empty:
            for r in self.prop_rows.values():
                r.set_subtitle("—")
            return
        toc = []
        try:
            toc = tab.doc.get_toc()
        except Exception:
            pass
        if not toc:
            row = Gtk.ListBoxRow()
            row.set_child(Gtk.Label(label="No bookmarks yet — add one in Edit PDF.", xalign=0))
            row.set_margin_start(10); row.set_margin_top(6); row.set_margin_bottom(6)
            self.outline_list.append(row)
        for level, title, pno in toc:
            row = Gtk.ListBoxRow()
            b = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            b.set_margin_start(8 + 16 * max(0, level - 1))
            b.set_margin_top(5); b.set_margin_bottom(5)
            b.append(Gtk.Label(label=f"{title}   ·   p{pno}", xalign=0))
            row.set_child(b)
            row._goto = max(0, pno - 1)
            row.connect("activate", lambda r: self._on_outline_activated(self.outline_list, r))
            self.outline_list.append(row)
        self._refresh_props(tab)

    def _refresh_props(self, tab):
        if tab is None:
            return
        try:
            doc = tab.doc
            page = doc[tab.page]
            meta = doc.metadata or {}
            values = {
                "file": Path(tab.path).name if tab.path else "Untitled (not saved yet)",
                "pages": str(doc.page_count),
                "pgsize": f"{page.rect.width / 72 * 25.4:.0f} × {page.rect.height / 72 * 25.4:.0f} mm",
                "fsize": _fmt_size(os.path.getsize(tab.path)) if tab.path and os.path.exists(tab.path) else "—",
                "enc": "Yes" if doc.is_encrypted else "No",
                "title": meta.get("title") or "—",
                "author": meta.get("author") or "—",
            }
            for k, v in values.items():
                self.prop_rows[k].set_subtitle(v)
        except Exception:
            pass

    def _on_outline_activated(self, _list, row):
        tab = getattr(self, "_insp_tab", None)
        goto = getattr(row, "_goto", None)
        if tab is not None and goto is not None:
            self.goto_page(tab, goto)

    def _insp_export_page(self, *_):
        tab = getattr(self, "_insp_tab", None)
        if not tab:
            return
        def cb(path):
            if path:
                pix = tab.doc[tab.page].get_pixmap(dpi=200)
                pix.save(path)
                self.toast(f"Saved {Path(path).name}")
        self.file_dialog("Export page as PNG", cb, save_name=f"page-{tab.page + 1}.png")

    def _insp_copy_text(self, *_):
        tab = getattr(self, "_insp_tab", None)
        if not tab:
            return
        text = tab.doc[tab.page].get_text()
        clipboard = Gdk.Display.get_default().get_clipboard()
        clipboard.set_text(text)
        self.toast("Page text copied to clipboard")

    # ------------------------------------------------------------ generic UI helpers
    def toast(self, msg):
        self.toast_overlay.add_toast(Adw.Toast.new(msg))

    @staticmethod
    def section(title):
        lab = Gtk.Label(label=title, xalign=0)
        lab.add_css_class("title3")
        lab.set_margin_top(14); lab.set_margin_bottom(4)
        return lab

    @staticmethod
    def entry(placeholder="", text=""):
        e = Gtk.Entry()
        e.set_placeholder_text(placeholder)
        e.set_width_chars(30)
        if text:
            e.set_text(text)
        e.set_hexpand(False)
        return e

    @staticmethod
    def spin(value, lo, hi, step=1):
        adj = Gtk.Adjustment(value=value, lower=lo, upper=hi, step_increment=step)
        s = Gtk.SpinButton.new(adj, 1, 0 if step >= 1 else 2)
        s.set_hexpand(False)
        try:
            s.set_width_chars(7)
        except Exception:
            pass
        return s

    @staticmethod
    def dropdown(items, active=0):
        model = Gtk.StringList.new(items)
        d = Gtk.DropDown.new(model, None)
        d.set_selected(active)
        d.set_hexpand(False)
        return d

    @staticmethod
    def btn_row(*buttons, spacing=12):
        """Clean horizontal button row: natural widths, no ragged wrapping."""
        b = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=spacing)
        for w in buttons:
            b.append(w)
        return b

    def button(self, label, cb, icon=None, style=None):
        # GtkButtonContent path: icon first, then label — new_with_label()
        # followed by set_icon_name() drops the label in GTK4.
        b = Gtk.Button()
        if icon:
            b.set_icon_name(icon)
        b.set_label(label)
        if style:
            b.add_css_class(style)
        b.connect("clicked", cb)
        return b

    def check(self, label, active=False):
        c = Gtk.CheckButton.new_with_label(label)
        c.set_active(active)
        return c

    def page_box(self, name, full=False, max_width=700):
        # Tool panels get a readable centered column (like GNOME Settings);
        # the Workspace uses the full width.
        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.set_hexpand(True)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        if full:
            scroll.set_child(box)
        else:
            outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            clamp = Adw.Clamp.new()
            clamp.set_maximum_size(max_width)
            clamp.set_child(box)
            box.set_margin_start(18); box.set_margin_end(18)
            box.set_margin_top(14); box.set_margin_bottom(22)
            outer.append(clamp)
            scroll.set_child(outer)
            self._panel_clamps.append((clamp, max_width))
        if not full:
            self._panel_boxes.append((box, max_width))
        self.stack.add_titled(scroll, name, name)
        self.page_widgets[name] = box
        return box

    def file_dialog(self, title, cb, multiple=False, folder=False, save_name=None,
                    filters=None):
        fd = Gtk.FileDialog.new()
        fd.set_title(title)
        if filters:
            f = Gtk.FileFilter()
            for mime in filters:
                f.add_mime_type(mime)
            fd.set_default_filter(f)
        win = self
        if folder:
            def done(dialog, result, *_):
                try:
                    cb(dialog.select_folder_finish(result).get_path())
                except Exception:
                    pass
            fd.select_folder(win, None, done, None)
        elif save_name:
            fd.set_initial_name(save_name)

            def done(dialog, result, *_):
                try:
                    cb(dialog.save_finish(result).get_path())
                except Exception:
                    pass
            fd.save(win, None, done, None)
        elif multiple:
            def done(dialog, result, *_):
                try:
                    files = dialog.open_multiple_finish(result)
                    cb([files.get_item(i).get_path() for i in range(files.get_n_items())])
                except Exception:
                    pass
            fd.open_multiple(win, None, done, None)
        else:
            def done(dialog, result, *_):
                try:
                    cb(dialog.open_finish(result).get_path())
                except Exception:
                    pass
            fd.open(win, None, done, None)

    def run_bg(self, fn, on_done, err_prefix="Operation failed"):
        def thread():
            try:
                result = fn()
                GLib.idle_add(lambda: on_done(result) or False)
            except Exception as e:
                GLib.idle_add(lambda e=e: self.toast(f"{err_prefix}: {e}") or False)
        threading.Thread(target=thread, daemon=True).start()

    def spinner_row(self, box):
        self._spinner = Gtk.Spinner()
        self._spinner.set_size_request(22, 22)
        box.append(self._spinner)
        return self._spinner

    # ------------------------------------------------------------ tabs / documents
    def active_tab(self):
        idx = self.notebook.get_current_page()
        return self.tabs.get(idx)

    def require_tab(self):
        tab = self.active_tab()
        if tab is None:
            self.toast("Open a PDF first (Ctrl+O)")
            self.select_nav("Workspace")
        return tab

    def mutate(self, tab, fn, message="Done"):
        tab.snapshot()
        try:
            result = fn()
        except Exception as e:
            self.toast(f"Failed: {e}")
            return None
        tab.modified = True
        tab._rev = getattr(tab, "_rev", 0) + 1
        tab.cache.clear()
        tab.page = min(tab.page, max(0, tab.doc.page_count - 1))
        self.refresh_tab(tab)
        self.toast(message)
        return result

    def open_path(self, path, password=None):
        try:
            tab = DocTab(path=path, password=password)
        except core.EngineError as e:
            if "password" in str(e).lower():
                self._ask_password(path)
                return
            self.toast(str(e))
            return
        self.add_tab(tab)
        self.store.add_recent(path, Path(path).stem)
        self.refresh_home_recents()

    def _ask_password(self, path):
        dlg = Adw.MessageDialog.new(self, "Password required", f"{Path(path).name} is protected.")
        entry = Gtk.PasswordEntry.new()
        dlg.set_extra_child(entry)
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("open", "Open")
        dlg.set_response_appearance("open", Adw.ResponseAppearance.SUGGESTED)
        dlg.connect("response", lambda d, r: (self.open_path(path, entry.get_text())
                                              if r == "open" else None))
        dlg.present()

    def add_tab(self, tab):
        content = self._build_tab_content(tab)
        label = Gtk.Label(label=tab.title)
        self.notebook.append_page(content, label)
        idx = self.notebook.get_n_pages() - 1
        self.tabs[idx] = tab
        tab._nb_index = idx
        tab._content = content
        tab._label = label
        self.notebook.set_current_page(idx)
        self.refresh_tab(tab)
        self.select_nav("Workspace")
        self._remap_tabs()

    def _remap_tabs(self):
        # notebook indices shift on close; rebuild mapping from content widgets
        mapping, new_tabs = {}, {}
        for i in range(self.notebook.get_n_pages()):
            page = self.notebook.get_nth_page(i)
            for tab in self.tabs.values():
                if getattr(tab, "_content", None) is page:
                    tab._nb_index = i
                    new_tabs[i] = tab
        self.tabs = new_tabs

    def close_tab(self, tab):
        if getattr(tab, "modified", False):
            dlg = Adw.MessageDialog.new(
                self, "Close without saving?",
                f"\u201c{tab.title}\u201d has unsaved changes.")
            dlg.add_response("cancel", "Cancel")
            dlg.add_response("close", "Close without saving")
            dlg.set_response_appearance("close", Adw.ResponseAppearance.DESTRUCTIVE)
            dlg.set_default_response("cancel")
            dlg.connect("response", lambda d, r, t=tab: r == "close" and self._close_tab_now(t))
            dlg.present()
            return
        self._close_tab_now(tab)

    def _close_tab_now(self, tab):
        idx = getattr(tab, "_nb_index", None)
        if idx is not None:
            self.notebook.remove_page(idx)
        try:
            tab.doc.close()
        except Exception:
            pass
        self._remap_tabs()
        self._refresh_inspector(self.active_tab())
        self._refresh_pane_visibility()

    def refresh_tab(self, tab):
        if tab is None:
            return
        tab._label.set_text(tab.title)
        _sig = (tab.doc.page_count, getattr(tab, "_rev", 0), id(tab.doc))
        if _sig != getattr(tab, "_thumbs_sig", None):
            tab._thumbs_sig = _sig
            self._build_thumbs(tab)
        else:
            self._highlight_thumb(tab)
        self._render_view(tab)
        self._update_meta_labels(tab)
        self._refresh_inspector(tab)
        self._refresh_pane_visibility()
        if tab.path:
            self.store.add_recent(tab.path, Path(tab.path).stem)

    def _update_meta_labels(self, tab):
        try:
            pages = tab.doc.page_count
        except Exception:
            pages = 0
        tab.page_label.set_text(f"Page {tab.page + 1} / {pages}")
        tab.zoom_label.set_text(f"{int(tab.zoom * 100)}%")
        self._refresh_props(tab)
        if self.stack.get_visible_child_name() == "Workspace":
            self.win_title.set_subtitle(tab.title + " — PDF Studio")

    # ------------------------------------------------------------ workspace
    def _build_workspace(self):
        box = self.page_box("Workspace", full=True)
        self.notebook = Gtk.Notebook()
        self.notebook.set_scrollable(True)
        self.notebook.set_vexpand(True)
        # page_box returns the inner box; workspace uses the notebook directly
        box.append(self.notebook)
        empty = Gtk.Label(label="No document open.\nUse Home → Open PDF or drag & drop a PDF here.")
        empty.add_css_class("title4")
        empty.set_vexpand(True)
        self.notebook.append_page(empty, Gtk.Label(label="Start"))
        self.notebook.connect("switch-page", lambda *_: self._workspace_shown())
        self._ws_empty_index = 0

    def _workspace_shown(self):
        self._remap_tabs()
        tab = self.active_tab()
        if tab:
            self.refresh_tab(tab)

    def _build_tab_content(self, tab):
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        outer.append(toolbar)
        for icon, tip, cb in [
            ("go-previous-symbolic", "Previous page", lambda *_: self.goto_page(tab, tab.page - 1)),
            ("go-next-symbolic", "Next page", lambda *_: self.goto_page(tab, tab.page + 1)),
        ]:
            b = Gtk.Button(icon_name=icon, tooltip_text=tip)
            b.set_has_frame(False)
            b.connect("clicked", cb)
            toolbar.append(b)
        tab.page_label = Gtk.Label(label="Page -")
        tab.zoom_label = Gtk.Label(label="100%")
        for icon, tip, cb in [
            ("zoom-out-symbolic", "Zoom out (Ctrl+-)", lambda *_: self.zoom_by(0.85, tab)),
            ("zoom-in-symbolic", "Zoom in (Ctrl++)", lambda *_: self.zoom_by(1.18, tab)),
            ("object-rotate-right-symbolic", "Rotate page 90°", lambda *_: self.rotate_current(tab)),
            ("view-fullscreen-symbolic", "Fullscreen (F11)", lambda *_: self.on_fullscreen()),
        ]:
            b = Gtk.Button(icon_name=icon, tooltip_text=tip)
            b.set_has_frame(False)
            b.connect("clicked", cb)
            toolbar.append(b)
        tab.view_drop = self.dropdown(["Single page", "Two pages", "Continuous"])
        tab.view_drop.connect("notify::selected", lambda d, _: self._set_view(tab))
        tab.view_drop.set_size_request(140, -1)
        toolbar.append(tab.view_drop)
        tab.freehand_check = self.check("Freehand drawing")
        tab.freehand_check.connect("toggled", lambda c: setattr(tab, "freehand", c.get_active()))
        toolbar.append(tab.freehand_check)
        tab.search_entry = self.entry("Search text (Enter)")
        tab.search_entry.set_width_chars(20)
        tab.search_entry.set_hexpand(False)
        tab.search_entry.connect("activate", lambda *_: self.do_search(tab, next_=True))
        toolbar.append(tab.search_entry)
        sb = Gtk.Button(icon_name="system-search-symbolic", tooltip_text="Find next (Ctrl+F focus)")
        sb.set_has_frame(False)
        sb.connect("clicked", lambda *_: self.do_search(tab, next_=True))
        toolbar.append(sb)

        tab.view_scroll = Gtk.ScrolledWindow()
        tab.view_scroll.set_vexpand(True)
        tab.view_scroll.set_hexpand(True)
        tab.view_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        tab.view_box.set_margin_start(16); tab.view_box.set_margin_end(16)
        tab.view_box.set_margin_top(16); tab.view_box.set_margin_bottom(16)
        tab.view_box.set_vexpand(True)
        tab.view_scroll.set_child(tab.view_box)
        outer.append(tab.view_scroll)

        outer.append(Gtk.Separator())
        statusbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        statusbar.set_margin_start(10); statusbar.set_margin_end(10)
        statusbar.set_margin_top(5); statusbar.set_margin_bottom(5)
        tab.status = Gtk.Label(label="Pages are in the Inspector on the right. "
                                     "Click a word to select it.", xalign=0)
        tab.status.add_css_class("caption")
        tab.status.set_hexpand(True)
        statusbar.append(tab.status)
        statusbar.append(tab.page_label)
        statusbar.append(tab.zoom_label)
        outer.append(statusbar)
        return outer

    def _highlight_thumb(self, tab):
        for i, pic in getattr(tab, "_thumb_pics", {}).items():
            if i == tab.page:
                pic.add_css_class("card")
            elif pic.has_css_class("card"):
                pic.remove_css_class("card")

    def _build_thumbs(self, tab):
        """Build thumbnails incrementally (8 per idle tick) so opening a
        large document never freezes the UI on a synchronous loop."""
        thumbs = self.insp_thumbs
        while True:
            child = thumbs.get_child_at_index(0)
            if child is None:
                break
            thumbs.remove(child)
        tab._thumb_pics = {}
        gen = getattr(tab, "_thumbs_gen", 0) + 1
        tab._thumbs_gen = gen
        state = {"i": 0}

        def chunk():
            if gen != getattr(tab, "_thumbs_gen", None):
                return False
            if tab not in self.tabs.values():
                return False
            for _ in range(8):
                i = state["i"]
                if i >= tab.doc.page_count:
                    self._highlight_thumb(tab)
                    return False
                state["i"] += 1
                try:
                    png = tab.render_png(i, 42)
                except Exception:
                    continue
                pic = Gtk.Picture.new_for_paintable(_texture_from_png(png))
                pic.set_content_fit(Gtk.ContentFit.SCALE_DOWN)
                pic.set_size_request(126, 166)
                tab._thumb_pics[i] = pic
                lab = Gtk.Label(label=str(i + 1))
                b = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
                b.append(pic); b.append(lab)
                btn = Gtk.Button(child=b)
                btn.set_has_frame(False)
                btn._pdf_page = i
                btn.connect("clicked", lambda _b, p=i: self.goto_page(tab, p))
                self._thumb_drag(btn, tab, i)
                thumbs.insert(btn, i)
            return True

        GLib.idle_add(chunk)

    def _thumb_drag(self, widget, tab, page_index):
        try:
            src = Gtk.DragSource.new()
            src.set_actions(Gdk.DragAction.MOVE)
            value = GObject.Value.new(GObject.TYPE_INT)
            value.set_int(page_index)
            src.set_content(Gdk.ContentProvider.new_for_value(value))
            widget.add_controller(src)
            tgt = Gtk.DropTarget.new(GObject.TYPE_INT, Gdk.DragAction.MOVE)
            tgt.connect("drop", lambda _t, v, _x, _y, ti=page_index: self._thumb_drop(tab, v, ti))
            widget.add_controller(tgt)
        except Exception:
            pass  # drag reorder is an enhancement; buttons in Organize always work

    def _thumb_drop(self, tab, value, target_index):
        try:
            src_index = value.get_int()
        except Exception:
            return False
        order = list(range(tab.doc.page_count))
        order.remove(src_index)
        order.insert(target_index, src_index)

        def do():
            core.reorder(tab.doc, order)
        self.mutate(tab, do, "Pages reordered")
        return True

    def _render_view(self, tab):
        # clear view box
        child = tab.view_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            tab.view_box.remove(child)
            child = nxt
        dpi = tab.dpi(self.settings)
        if tab.view == "continuous":
            lo = max(0, tab.page - 2)
            hi = min(tab.doc.page_count, tab.page + 3)
            for pno in range(lo, hi):
                self._append_page_picture(tab, pno, dpi)
        elif tab.view == "two":
            area = self._page_area(tab, [tab.page, tab.page + 1] if tab.page + 1 < tab.doc.page_count else [tab.page], dpi)
            tab.view_box.append(area)
        else:
            area = self._page_area(tab, [tab.page], dpi)
            tab.view_box.append(area)
        self._update_meta_labels(tab)

    def _append_page_picture(self, tab, pno, dpi):
        pic = self._page_picture(tab, pno, dpi)
        ev = Gtk.GestureClick.new()
        ev.connect("pressed", lambda g, n, x, y, p=pno: self._canvas_click(tab, p, x, y, dpi, n))
        pic.add_controller(ev)
        self._canvas_gestures(tab, pic, pno, dpi)
        frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        lab = Gtk.Label(label=f"Page {pno + 1}", xalign=0)
        lab.add_css_class("caption")
        frame.append(lab); frame.append(pic)
        tab.view_box.append(frame)

    def _composite_png(self, tab, pno, dpi):
        """Page PNG with search/selected-word highlights burned in via PIL."""
        png = tab.render_png(pno, dpi)
        rects = [r for (hp, r) in getattr(tab, "search_rects", []) if hp == pno]
        sel = tab.selected_word[1] if getattr(tab, "selected_word", None) and tab.selected_word[0] == pno else None
        if not rects and not sel:
            return png
        from PIL import Image, ImageDraw
        img = Image.open(io.BytesIO(png)).convert("RGBA")
        d = ImageDraw.Draw(img, "RGBA")
        s = dpi / 72.0
        for r in rects:
            d.rectangle([r[0] * s, r[1] * s, r[2] * s, r[3] * s],
                        fill=(255, 60, 60, 90), outline=(200, 0, 0, 255), width=2)
        if sel:
            d.rectangle([sel[0] * s, sel[1] * s, sel[2] * s, sel[3] * s],
                        outline=(0, 100, 255, 255), width=3)
        out = io.BytesIO()
        img.save(out, format="PNG")
        return out.getvalue()

    def _page_picture(self, tab, pno, dpi):
        png = self._composite_png(tab, pno, dpi)
        pixbuf = _pixbuf_from_png(png)
        pic = Gtk.Picture.new_for_paintable(_texture_from_png(png))
        pic.set_content_fit(Gtk.ContentFit.SCALE_DOWN)
        pic.set_size_request(pixbuf.get_width(), pixbuf.get_height())
        return pic

    def _page_area(self, tab, pages, dpi):
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        box.set_halign(Gtk.Align.CENTER)
        for pno in pages:
            pic = self._page_picture(tab, pno, dpi)
            ev = Gtk.GestureClick.new()
            ev.connect("pressed", lambda g, n, x, y, p=pno: self._canvas_click(tab, p, x, y, dpi, n))
            pic.add_controller(ev)
            self._canvas_gestures(tab, pic, pno, dpi)
            box.append(pic)
        return box

    def _canvas_gestures(self, tab, widget, pno, dpi):
        drag = Gtk.GestureDrag.new()
        widget.add_controller(drag)

        def begin(g, x, y):
            if tab.freehand:
                tab._stroke = [(x * 72 / dpi, y * 72 / dpi)]

        def update(g, offx, offy):
            if tab.freehand and tab._stroke:
                x0, y0 = g.get_start_point()[1], g.get_start_point()[2]
                tab._stroke.append(((x0 + offx) * 72 / dpi, (y0 + offy) * 72 / dpi))

        def end(g, offx, offy):
            if tab.freehand and len(tab._stroke) >= 2:
                stroke = [list(tab._stroke)]

                def do():
                    core.add_ink(tab.doc, pno, stroke)
                self.mutate(tab, do, "Drawing added — untick Freehand to stop")
                tab._stroke = []

        drag.connect("drag-begin", begin)
        drag.connect("drag-update", update)
        drag.connect("drag-end", end)

    def _canvas_click(self, tab, pno, x, y, dpi, n=1):
        if pno >= tab.doc.page_count:
            return
        pt = mu.Point(x * 72 / dpi, y * 72 / dpi)
        page = tab.doc[pno]
        words = page.get_text("words")
        hit = None
        for w in words:
            if w[0] <= pt.x <= w[2] and w[1] <= pt.y <= w[3]:
                hit = w
                break
        if hit:
            tab.selected_word = (pno, (hit[0], hit[1], hit[2], hit[3]))
            tab.status.set_text(f"Selected: “{hit[4]}”  (page {pno + 1}, "
                                f"{hit[0]:.0f},{hit[1]:.0f} pt) — use Edit → Highlight selected word")
            self._render_view(tab)
        else:
            tab.status.set_text(f"Page {pno + 1} — click a word to select it; "
                                "tick Freehand and drag to draw.")

    def goto_page(self, tab, pno):
        tab.page = max(0, min(pno, tab.doc.page_count - 1))
        self._render_view(tab)
        self._highlight_thumb(tab)

    def zoom_by(self, factor, tab=None):
        tab = tab or self.active_tab()
        if not tab:
            return
        tab.zoom = max(0.25, min(4.0, tab.zoom * factor))
        tab.cache.clear()
        self._render_view(tab)

    def rotate_current(self, tab=None):
        tab = tab or self.active_tab()
        if not tab:
            return
        p = tab.page
        self.mutate(tab, lambda: core.rotate_pages(tab.doc, [p], 90), f"Page {p + 1} rotated 90°")

    def _set_view(self, tab):
        tab.view = ["single", "two", "continuous"][tab.view_drop.get_selected()]
        self._render_view(tab)

    def do_search(self, tab, next_=True):
        q = tab.search_entry.get_text().strip()
        if not q:
            return
        if getattr(tab, "_last_query", None) != q:
            tab.search_hits = core.find_text(tab.doc, q)
            tab.search_idx = 0
            tab._last_query = q
        if not tab.search_hits:
            tab.status.set_text(f'No matches for "{q}"')
            tab.search_rects = []
            return
        tab.search_idx = (tab.search_idx + (1 if next_ else -1)) % len(tab.search_hits)
        hit = tab.search_hits[tab.search_idx]
        tab.page = hit["page"]
        tab.search_rects = [(h["page"], h["rect"]) for h in tab.search_hits]
        tab.status.set_text(f'Match {tab.search_idx + 1} of {len(tab.search_hits)} for "{q}" — page {hit["page"] + 1}')
        self._render_view(tab)
        self._build_thumbs(tab)

    def _autosave_tick(self):
        for tab in self.tabs.values():
            if tab.modified and tab.path:
                try:
                    core.save_doc(tab.doc, tab.path, overwrite=True)
                    tab.modified = False
                except Exception:
                    pass
        return True

    # ------------------------------------------------------------ home
    @staticmethod
    def _find_button(widget, label):
        if isinstance(widget, Gtk.Button) and widget.get_label() == label:
            return widget
        child = widget.get_first_child()
        while child is not None:
            found = MainWindow._find_button(child, label)
            if found is not None:
                return found
            child = child.get_next_sibling()
        return None

    def _goto_organize_tool(self, button_label):
        self.select_nav("Organize PDF")

        def focus():
            btn = self._find_button(self.page_widgets["Organize PDF"], button_label)
            if btn is not None:
                btn.grab_focus()
            return False

        GLib.idle_add(focus)

    def _build_home(self):
        box = self.page_box("Home", max_width=1150)
        hero_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        hero_row.append(self.button("Open PDF", lambda *_: self.on_open(), "document-open-symbolic", "suggested-action"))
        hero_row.append(self.button("Create PDF", lambda *_: self.on_create(), "document-new-symbolic"))
        hero_row.append(self.button("Import documents", lambda *_: self.on_import(), "folder-open-symbolic"))
        hero = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        hero.set_margin_top(20); hero.set_margin_bottom(8)
        hero_img = Gtk.Image.new_from_icon_name("x-office-document-symbolic")
        hero_img.set_pixel_size(56)
        hero_img.set_halign(Gtk.Align.CENTER)
        hero.append(hero_img)
        hero_title = Gtk.Label(label="PDF Studio")
        hero_title.add_css_class("title1")
        hero_title.set_halign(Gtk.Align.CENTER); hero_title.set_xalign(0.5)
        hero.append(hero_title)
        hero_desc = Gtk.Label(label="Create, edit, organize, convert, compress, OCR and secure PDFs \u2014 fully offline, on Ubuntu.")
        hero_desc.add_css_class("caption")
        hero_desc.set_wrap(True); hero_desc.set_justify(Gtk.Justification.CENTER)
        hero_desc.set_halign(Gtk.Align.CENTER); hero_desc.set_xalign(0.5)
        hero_desc.set_size_request(520, -1)
        hero.append(hero_desc)
        hero_row.set_halign(Gtk.Align.CENTER)
        hero.append(hero_row)
        box.append(hero)
        box.append(self.section("All tools"))
        tools = [("workspace", "Workspace", "x-office-document-symbolic", "Read & edit documents"),
                 ("organize", "Organize pages", "view-grid-symbolic", "Merge, split, reorder"),
                 ("edit", "Edit & annotate", "document-edit-symbolic", "Text, images, notes"),
                 ("convert", "Convert", "document-send-symbolic", "Office formats \u2194 PDF"),
                 ("compress", "Compress", "package-x-generic-symbolic", "Shrink file size"),
                 ("ocr", "OCR & Scan", "scanner-symbolic", "Make scans searchable"),
                 ("security", "Security", "security-high-symbolic", "Passwords & redaction"),
                 ("compare", "Compare", "view-refresh-symbolic", "Diff two documents"),
                 ("batch", "Batch tools", "emblem-documents-symbolic", "Pipelines for many files"),
                 ("settings", "Settings", "preferences-system-symbolic", "Appearance & defaults")]
        grid = Gtk.FlowBox()
        grid.set_selection_mode(Gtk.SelectionMode.NONE)
        grid.set_homogeneous(True)
        grid.set_max_children_per_line(4)
        grid.set_min_children_per_line(2)
        grid.set_row_spacing(10)
        grid.set_column_spacing(10)
        box.append(grid)
        navmap = {"workspace": "Workspace", "organize": "Organize PDF", "edit": "Edit PDF", "convert": "Convert PDF",
                  "compress": "Compress PDF", "ocr": "OCR & Scan", "security": "Security",
                  "compare": "Compare PDF", "batch": "Batch Tools", "settings": "Settings"}
        self._quick_tool_btns = {}
        for key, label, icon, desc in tools:
            inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            inner.set_halign(Gtk.Align.CENTER)
            inner.set_valign(Gtk.Align.CENTER)
            img = Gtk.Image.new_from_icon_name(icon)
            img.set_pixel_size(24)
            img.set_halign(Gtk.Align.CENTER)
            inner.append(img)
            t = Gtk.Label(label=label)
            t.add_css_class("heading")
            t.set_halign(Gtk.Align.CENTER); t.set_xalign(0.5)
            inner.append(t)
            d = Gtk.Label(label=desc)
            d.add_css_class("caption")
            d.set_halign(Gtk.Align.CENTER); d.set_xalign(0.5)
            d.set_wrap(True); d.set_justify(Gtk.Justification.CENTER)
            inner.append(d)
            b = Gtk.Button(child=inner)
            b.add_css_class("card")
            b.add_css_class("quick-tool")
            b.set_size_request(150, 96)
            b.set_hexpand(True)
            b.connect("clicked", lambda _b, nm=navmap[key]: self.select_nav(nm))
            grid.append(b)
            self._quick_tool_btns[key] = b
        box.append(self.section("Organize tools"))
        org_tools = [
            ("Merge files", "Combine multiple PDFs into one", "Merge files\u2026"),
            ("Split by ranges", "Split into parts by page ranges", "Split by ranges\u2026"),
            ("Split every page", "Export each page as its own PDF", "Split every page"),
            ("Extract pages", "Save selected pages as a new PDF", "Extract pages"),
            ("Extract each page", "Selected pages as individual PDFs", "Extract each page"),
            ("Delete pages", "Remove pages from the document", "Delete pages"),
            ("Duplicate pages", "Copy pages within the document", "Duplicate pages"),
            ("Reverse order", "Flip the page order", "Reverse order"),
            ("Rotate pages", "Rotate selected pages by 90\u00b0", "Rotate pages 90\u00b0"),
            ("Insert blank page", "Add a blank sheet", "Insert blank page"),
            ("Insert pages from PDF", "Insert pages from another file", "Insert pages from PDF\u2026"),
            ("Replace page", "Swap a page with one from another PDF", "Replace page\u2026"),
            ("Move page", "Reorder by page numbers", "Move page"),
            ("Shuffle pages", "Randomize the page order", "Shuffle (seed 42)"),
            ("Resize pages", "Change paper size (A4, A5, Letter\u2026)", "Resize selected"),
            ("Crop pages", "Trim page margins by millimetres", "Crop pages"),
            ("Add margins", "Pad pages with new margins", "Add margins"),
            ("Interleave PDFs", "Alternate pages from two documents", "Interleave with\u2026"),
            ("Divide into groups", "Split into equal page-count groups", "Divide into equal groups\u2026"),
            ("Booklet", "Impose pages for booklet printing", "Booklet"),
            ("Remove blank pages", "Drop empty pages automatically", "Remove blank pages"),
            ("Auto-orient pages", "Fix rotated pages from text direction", "Auto-orient pages"),
            ("Find duplicate pages", "Detect identical pages", "Find duplicate pages"),
            ("N-up layout", "Multiple pages per sheet (2\u00d72)", "N-up layout (2\u00d72)"),
        ]
        org_columns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        box.append(org_columns)
        self.organize_lists = []
        half = (len(org_tools) + 1) // 2
        for part in (org_tools[:half], org_tools[half:]):
            lst = Gtk.ListBox()
            lst.add_css_class("boxed-list")
            lst.set_hexpand(True)
            lst.set_valign(Gtk.Align.START)
            for title, desc, btn_label in part:
                row = Adw.ActionRow.new()
                row.set_title(title)
                row.set_subtitle(desc)
                row.set_activatable(True)
                chev = Gtk.Image.new_from_icon_name("go-next-symbolic")
                chev.set_valign(Gtk.Align.CENTER)
                row.add_suffix(chev)
                row._focus_label = btn_label
                row.connect("activate", lambda r: self._goto_organize_tool(r._focus_label))
                lst.append(row)
            lst.connect(
                "row-activated",
                lambda _l, r: getattr(r, "_focus_label", None)
                and self._goto_organize_tool(r._focus_label))
            org_columns.append(lst)
            self.organize_lists.append(lst)
        self.organize_list = self.organize_lists[0]
        box.append(self.section("Recent documents"))
        self.recents_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.append(self.recents_box)
        box.append(self.section("Processing history"))
        self.history_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.append(self.history_box)
        self.refresh_home_recents()

    def refresh_home_recents(self):
        for child in list(self.recents_box):
            self.recents_box.remove(child)
        for child in list(self.history_box):
            self.history_box.remove(child)
        for rec in self.store.list_recents(limit=12):
            path = rec["path"]
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            title = Gtk.Button.new_with_label(f"{'★ ' if rec['fav'] else ''}{rec['title']}")
            title.set_hexpand(True); title.set_halign(Gtk.Align.START)
            title.set_has_frame(False)
            title.connect("clicked", lambda _b, p=path: self.open_path(p))
            fav = Gtk.Button(icon_name="starred-symbolic" if rec["fav"] else "non-starred-symbolic")
            fav.set_has_frame(False)
            fav.connect("clicked", lambda _b, p=path: (self.store.toggle_fav(p), self.refresh_home_recents()))
            rm = Gtk.Button(icon_name="user-trash-symbolic", tooltip_text="Remove from recents")
            rm.set_has_frame(False)
            rm.connect("clicked", lambda _b, p=path: (self.store.remove_recent(p), self.refresh_home_recents()))
            row.append(title); row.append(fav); row.append(rm)
            self.recents_box.append(row)
        for h in self.store.list_history(limit=10):
            lab = Gtk.Label(label=f"{time.strftime('%H:%M', time.localtime(h['ts']))}  {h['op']}  {Path(h['src'] or '').name} — {h['status']}", xalign=0)
            lab.add_css_class("caption")
            self.history_box.append(lab)

    def on_create(self):
        doc = mu.open()
        page = doc.new_page(width=595, height=842)
        page.insert_text((72, 72), "New document — use Edit PDF to add content.", fontsize=14)
        tab = DocTab(path=None, doc=doc)
        self.add_tab(tab)
        self.toast("New blank PDF created (Save As to keep it)")

    def on_import(self):
        def cb(paths):
            if not paths:
                return
            for p in paths:
                if p.lower().endswith(".pdf"):
                    self.open_path(p)
                else:
                    outdir = str(Path(p).parent)
                    self.run_bg(lambda p=p, outdir=outdir: core.to_pdf(p, outdir),
                                lambda out: self.open_path(out), "Import conversion failed")
        self.file_dialog("Import documents", cb, multiple=True)

    # ------------------------------------------------------------ header actions
    def on_open(self, *_):
        self.file_dialog("Open PDF", lambda p: self.open_path(p) if p else None,
                         filters=["application/pdf"])

    def on_save(self, *_):
        tab = self.active_tab()
        if not tab:
            return
        if not tab.path:
            self.on_save_as()
            return
        try:
            core.save_doc(tab.doc, tab.path, overwrite=True)
            tab.modified = False
            self.refresh_tab(tab)
            self.toast("Saved")
        except Exception as e:
            self.toast(f"Save failed: {e}")

    def on_save_as(self, *_):
        tab = self.active_tab()
        if not tab:
            return
        name = Path(tab.path).name if tab.path else "document.pdf"

        def cb(path):
            if not path:
                return
            core.save_doc(tab.doc, path, overwrite=True)
            tab.path = path
            tab.modified = False
            self.store.add_recent(path, Path(path).stem)
            self.refresh_tab(tab)
            self.refresh_home_recents()
            self.toast(f"Saved to {path}")

        self.file_dialog("Save As", cb, save_name=name, filters=["application/pdf"])

    def on_undo(self, *_):
        tab = self.active_tab()
        if tab and tab.undo():
            self.refresh_tab(tab)
            self.toast("Undone")
        elif tab:
            self.toast("Nothing to undo")

    def on_fullscreen(self, *_):
        if self.is_fullscreen():
            self.unfullscreen()
        else:
            self.fullscreen()

    # ------------------------------------------------------------ organize panel
    def _tool_card(self, box, title, icon=None):
        """A titled, separated card section (icon + heading + divider)."""
        c = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        c.add_css_class("card")
        c.add_css_class("tool-card")
        c.set_margin_top(24)
        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        if icon:
            img = Gtk.Image.new_from_icon_name(icon)
            img.set_pixel_size(18)
            head.append(img)
        lab = Gtk.Label(label=title, xalign=0)
        lab.add_css_class("title3")
        head.append(lab)
        c.append(head)
        c.append(Gtk.Separator())
        box.append(c)
        return c

    def _build_organize(self):
        box = self.page_box("Organize PDF")
        c = self._tool_card(box, "Merge & split", "view-grid-symbolic")
        self.org_pages = self.entry("Pages, e.g. 1-3,5  (blank = all/current)")
        self.org_pages.set_hexpand(True)
        c.append(self.org_pages)
        row = self.btn_row()
        row.append(self.button("Merge files\u2026", self._org_merge))
        row.append(self.button("Split by ranges\u2026", self._org_split_ranges))
        row.append(self.button("Split every page", self._org_split_each))
        c.append(row)
        row = self.btn_row()
        row.append(self.button("Extract pages", self._org_extract))
        row.append(self.button("Extract each page", self._org_extract_each))
        c.append(row)

        c = self._tool_card(box, "Page operations", "emblem-documents-symbolic")
        hint = Gtk.Label(label="Applies to the active document.", xalign=0)
        hint.add_css_class("caption")
        c.append(hint)
        row = self.btn_row()
        row.append(self.button("Delete pages", self._org_delete))
        row.append(self.button("Duplicate pages", self._org_duplicate))
        row.append(self.button("Reverse order", self._org_reverse))
        row.append(self.button("Rotate pages 90\u00b0", self._org_rotate))
        c.append(row)
        row = self.btn_row()
        row.append(self.button("Insert blank page", self._org_insert_blank))
        row.append(self.button("Insert pages from PDF\u2026", self._org_insert_from))
        row.append(self.button("Replace page\u2026", self._org_replace))
        c.append(row)
        self.org_from = self.entry("From page"); self.org_from.set_width_chars(10)
        self.org_to = self.entry("To position"); self.org_to.set_width_chars(10)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        lab = Gtk.Label(label="Move page:"); row.append(lab)
        row.append(self.org_from); row.append(self.org_to)
        spacer = Gtk.Box(); spacer.set_hexpand(True); row.append(spacer)
        row.append(self.button("Move page", self._org_move))
        row.append(self.button("Shuffle (seed 42)", self._org_shuffle))
        c.append(row)

        c = self._tool_card(box, "Crop, resize & margins", "document-properties-symbolic")
        self.org_paper = self.dropdown(list(core.PAPER_SIZES.keys()), 4)
        self.org_paper.set_hexpand(True)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        lab = Gtk.Label(label="Paper:"); lab.set_width_chars(12); lab.set_xalign(1)
        row.append(lab); row.append(self.org_paper)
        row.append(self.button("Resize selected", self._org_resize))
        c.append(row)
        self.org_margin = self.spin(10, 0, 100)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        lab = Gtk.Label(label="Margin (mm):"); lab.set_width_chars(12); lab.set_xalign(1)
        row.append(lab); row.append(self.org_margin)
        row.append(self.button("Crop pages", self._org_crop))
        row.append(self.button("Add margins", self._org_margins))
        c.append(row)

        c = self._tool_card(box, "Two-document & print layouts", "document-send-symbolic")
        row = self.btn_row()
        row.append(self.button("Interleave with\u2026", self._org_interleave))
        row.append(self.button("Divide into equal groups\u2026", self._org_divide))
        row.append(self.button("Booklet", self._org_booklet))
        row.append(self.button("Remove blank pages", self._org_remove_blank))
        c.append(row)
        row = self.btn_row(
            self.button("Auto-orient pages", self._org_auto_orient),
            self.button("Find duplicate pages", self._org_find_dupes),
            self.button("N-up layout (2\u00d72)", self._org_nup))
        c.append(row)
        hint = Gtk.Label(label="Tip: drag page thumbnails in the Workspace to reorder, "
                               "or type page ranges above. Changes apply to the open document \u2014 Save to keep them.")
        hint.set_wrap(True); hint.set_xalign(0); hint.add_css_class("caption")
        c.append(hint)

    def _org_pages(self, tab):
        v = self.org_pages.get_text().strip()
        return list(range(tab.doc.page_count)) if not v else core.parse_pages(v, tab.doc.page_count)

    def _org_merge(self, *_):
        def cb(paths):
            if not paths:
                return
            self.file_dialog("Merged output", lambda out: self._merge(paths, out),
                             save_name="merged.pdf", filters=["application/pdf"])
        self.file_dialog("Files to merge (Ctrl-click for several)", cb, multiple=True,
                         filters=["application/pdf"])

    def _merge(self, inputs, out):
        if out:
            self.run_bg(lambda: core.merge(inputs, out),
                        lambda _r: (self.toast("Merged"), self.open_path(out)), "Merge failed")

    def _split_out_dir(self, cb):
        self.file_dialog("Output folder", cb, folder=True)

    def _org_split_ranges(self, *_):
        tab = self.require_tab()
        if not tab or not tab.path:
            return
        spec = self.org_pages.get_text().strip()
        ranges = [s.strip() for s in spec.split(";") if s.strip()] or ["1"]
        self._split_out_dir(lambda d: self.run_bg(
            lambda: core.split_ranges(tab.path, ranges, str(Path(d) / f"{Path(tab.path).stem}_part{{n}}.pdf")),
            lambda outs: self.toast(f"Split into {len(outs)} files"), "Split failed"))

    def _org_split_each(self, *_):
        tab = self.require_tab()
        if not tab or not tab.path:
            return
        self._split_out_dir(lambda d: self.run_bg(
            lambda: core.split_each(tab.path, d),
            lambda outs: self.toast(f"Exported {len(outs)} single-page PDFs"), "Split failed"))

    def _org_extract(self, *_):
        tab = self.require_tab()
        if not tab:
            return
        pages = self._org_pages(tab)
        self.file_dialog("Extract pages to", lambda out: out and self._extract_to(tab, pages, out),
                         save_name="extract.pdf")

    def _extract_to(self, tab, pages, out):
        sub = core._extract_subset(tab.doc, pages)
        core.save_doc(sub, out, overwrite=True)
        sub.close()
        self.toast(f"Extracted pages to {Path(out).name}")

    def _org_extract_each(self, *_):
        tab = self.require_tab()
        if not tab or not tab.path:
            return
        pages = self._org_pages(tab)
        self._split_out_dir(lambda d: self.run_bg(
            lambda: core.extract_each(tab.path, ",".join(str(p + 1) for p in pages), d),
            lambda outs: self.toast(f"Exported {len(outs)} PDFs"), "Extract failed"))

    def _org_delete(self, *_):
        tab = self.require_tab()
        if tab:
            pages = self._org_pages(tab)
            self.mutate(tab, lambda: core.delete_pages(tab.doc, pages), "Pages deleted")

    def _org_duplicate(self, *_):
        tab = self.require_tab()
        if tab:
            pages = self._org_pages(tab)
            self.mutate(tab, lambda: core.duplicate_pages(tab.doc, pages), "Pages duplicated")

    def _org_reverse(self, *_):
        tab = self.require_tab()
        if tab:
            self.mutate(tab, lambda: core.reverse_pages(tab.doc), "Page order reversed")

    def _org_rotate(self, *_):
        tab = self.require_tab()
        if tab:
            pages = self._org_pages(tab)
            self.mutate(tab, lambda: core.rotate_pages(tab.doc, pages, 90), "Pages rotated 90°")

    def _org_insert_blank(self, *_):
        tab = self.require_tab()
        if tab:
            at = tab.page + 1
            self.mutate(tab, lambda: core.insert_blank(tab.doc, at), "Blank page inserted")

    def _org_insert_from(self, *_):
        tab = self.require_tab()
        if not tab:
            return
        self.file_dialog("Insert pages from", lambda p: p and self.mutate(
            tab, lambda: core.insert_pdf_from(tab.doc, tab.page + 1, p), "Pages inserted"),
            filters=["application/pdf"])

    def _org_replace(self, *_):
        tab = self.require_tab()
        if not tab:
            return
        self.file_dialog("Replacement source PDF", lambda p: p and self.mutate(
            tab, lambda: core.replace_page(tab.doc, tab.page, p, 0), "Page replaced"),
            filters=["application/pdf"])

    def _org_move(self, *_):
        tab = self.require_tab()
        if not tab:
            return
        try:
            frm = int(self.org_from.get_text()) - 1
            to = int(self.org_to.get_text()) - 1
        except ValueError:
            self.toast("Enter page numbers for From and To")
            return
        order = list(range(tab.doc.page_count))
        order.remove(frm); order.insert(to, frm)
        self.mutate(tab, lambda: core.reorder(tab.doc, order), "Page moved")

    def _org_shuffle(self, *_):
        tab = self.require_tab()
        if tab:
            self.mutate(tab, lambda: core.shuffle_pages(tab.doc, seed=42), "Pages shuffled")

    def _org_resize(self, *_):
        tab = self.require_tab()
        if not tab:
            return
        pages = self._org_pages(tab)
        paper = list(core.PAPER_SIZES.keys())[self.org_paper.get_selected()]

        def do():
            new = core.resize_pages(tab.doc, pages, paper=paper)
            tab.doc.close()
            tab.doc = new

        def after(_r):
            tab.modified = True; tab.cache.clear(); self.refresh_tab(tab)
            self.toast(f"Resized to {paper}")
        tab.snapshot()
        try:
            do()
        except Exception as e:
            self.toast(f"Resize failed: {e}"); return
        after(None)

    def _org_crop(self, *_):
        tab = self.require_tab()
        if tab:
            pages = self._org_pages(tab)
            m = self.org_margin.get_value() / core.MM_PER_INCH * 72
            self.mutate(tab, lambda: core.crop_pages(tab.doc, pages, margins_pt=(m, m, m, m)),
                        "Pages cropped")

    def _org_margins(self, *_):
        tab = self.require_tab()
        if tab:
            pages = self._org_pages(tab)
            mm = self.org_margin.get_value()
            self.mutate(tab, lambda: core.add_margins(tab.doc, mm, pages=pages), "Margins added")

    def _org_interleave(self, *_):
        tab = self.require_tab()
        if not tab or not tab.path:
            return
        self.file_dialog("Second PDF to interleave", lambda p: p and self.file_dialog(
            "Interleaved output", lambda out: out and self.run_bg(
                lambda: core.interleave_files(tab.path, p, out),
                lambda _r: (self.toast("Interleaved"), self.open_path(out)), "Interleave failed"),
            save_name="interleaved.pdf"), filters=["application/pdf"])

    def _org_divide(self, *_):
        tab = self.require_tab()
        if not tab or not tab.path:
            return
        self._split_out_dir(lambda d: self.run_bg(
            lambda: core.divide_equal_file(tab.path, 2, str(Path(d) / f"{Path(tab.path).stem}_grp{{n}}.pdf")),
            lambda outs: self.toast(f"Divided into {len(outs)} groups"), "Divide failed"))

    def _org_booklet(self, *_):
        tab = self.require_tab()
        if not tab or not tab.path:
            return
        self.file_dialog("Booklet output", lambda out: out and self.run_bg(
            lambda: core.booklet_file(tab.path, out),
            lambda _r: (self.toast("Booklet created"), self.open_path(out)), "Booklet failed"),
            save_name="booklet.pdf")

    def _org_remove_blank(self, *_):
        tab = self.require_tab()
        if tab:
            self.mutate(tab, lambda: core.remove_blank_pages(tab.doc), "Blank pages removed")

    def _org_auto_orient(self, *_):
        tab = self.require_tab()
        if tab:
            def do():
                changed = core.auto_orientation(tab.doc)
                return changed
            result = self.mutate(tab, do, "Orientation checked")
            if result:
                self.toast(f"Rotated {len(result)} page(s)")

    def _org_find_dupes(self, *_):
        tab = self.require_tab()
        if tab:
            groups = core.duplicate_page_groups(tab.doc)
            self.toast(f"Duplicate page groups: {groups}" if groups else "No duplicate pages found")

    def _org_nup(self, *_):
        tab = self.require_tab()
        if not tab or not tab.path:
            return
        self.file_dialog("N-up output", lambda out: out and self.run_bg(
            lambda: core.nup_file(tab.path, out, cols=2, rows=2),
            lambda _r: (self.toast("N-up created"), self.open_path(out)), "N-up failed"),
            save_name="nup.pdf")

    # ------------------------------------------------------------ edit panel
    def _build_edit(self):
        box = self.page_box("Edit PDF")

        def card(title, icon=None):
            return self._tool_card(box, title, icon)

        def end_btn(b):
            b.set_halign(Gtk.Align.END)
            return b

        def labeled_spin(label_text, spin):
            lab = Gtk.Label(label=label_text)
            lab.set_width_chars(5)
            lab.set_xalign(1)
            b = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            b.append(lab); b.append(spin)
            return b

        # ---- Add text ----
        c = card("Add text", "text-x-generic-symbolic")
        hint = Gtk.Label(label="Inserts at the position below on the current page.", xalign=0)
        hint.add_css_class("caption")
        c.append(hint)
        self.ed_text = Gtk.TextView()
        self.ed_text.set_wrap_mode(Gtk.WrapMode.WORD)
        self.ed_text.set_size_request(-1, 64)
        self.ed_text.add_css_class("tool-input")
        self.ed_text.add_css_class("view")
        c.append(self.ed_text)
        self.ed_x = self.spin(72, 0, 5000); self.ed_y = self.spin(72, 0, 5000)
        self.ed_size = self.spin(12, 4, 144)
        self.ed_color = self.entry("Color #000000", "#000000"); self.ed_color.set_width_chars(12)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        row.append(labeled_spin("X", self.ed_x))
        row.append(labeled_spin("Y", self.ed_y))
        row.append(labeled_spin("Size", self.ed_size))
        row.append(labeled_spin("Color", self.ed_color))
        c.append(row)
        self.ed_font = self.dropdown(["Helvetica", "Bold", "Oblique", "Bold oblique",
                                      "Times", "Times bold", "Courier"], 0)
        self.ed_font.set_hexpand(True)
        c.append(self.ed_font)
        c.append(end_btn(self.button("Add text at position", self._edit_add_text,
                                     "text-x-generic-symbolic", "suggested-action")))

        # ---- Find & replace ----
        c = card("Find & replace / remove text", "edit-find-replace-symbolic")
        self.ed_find = self.entry("Text to find"); self.ed_find.set_hexpand(True)
        self.ed_replace = self.entry("Replacement text"); self.ed_replace.set_hexpand(True)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        row.append(self.ed_find); row.append(self.ed_replace)
        c.append(row)
        replace_b = self.button("Replace all (pages)", self._edit_replace, None, "suggested-action")
        redact_b = self.button("Redact found text", self._edit_redact)
        redact_b.add_css_class("destructive-action")
        replace_b.set_hexpand(True); redact_b.set_hexpand(True)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        row.append(replace_b); row.append(redact_b)
        c.append(row)

        # ---- Annotate ----
        c = card("Annotate found text", "format-text-bold-symbolic")
        hint = Gtk.Label(label="Uses the find text above — current page unless you search first.", xalign=0)
        hint.add_css_class("caption")
        c.append(hint)
        row = self.btn_row(
            self.button("Highlight", self._edit_highlight, "format-text-bold-symbolic"),
            self.button("Underline", self._edit_underline),
            self.button("Strikethrough", self._edit_strike),
            self.button("Highlight selected word", self._edit_highlight_selected, "edit-find-symbolic"))
        c.append(row)

        # ---- Notes, callouts & shapes ----
        c = card("Notes, callouts & shapes")
        self.ed_note = self.entry("Sticky note / callout text"); self.ed_note.set_hexpand(True)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        row.append(self.ed_note)
        row.append(self.button("Add sticky note at X,Y", self._edit_note))
        row.append(self.button("Add callout box", self._edit_freetext))
        c.append(row)
        self.ed_shape = self.dropdown(["rect", "ellipse", "line", "arrow"], 0)
        self.ed_sx = self.spin(150, 0, 5000); self.ed_sy = self.spin(150, 0, 5000)
        self.ed_sw = self.spin(150, 5, 5000); self.ed_sh = self.spin(45, 5, 5000)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        row.append(labeled_spin("X", self.ed_sx))
        row.append(labeled_spin("Y", self.ed_sy))
        self.ed_shape.set_hexpand(True)
        row.append(self.ed_shape)
        c.append(row)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        row.append(labeled_spin("W", self.ed_sw))
        row.append(labeled_spin("H", self.ed_sh))
        spacer = Gtk.Box(); spacer.set_hexpand(True)
        row.append(spacer)
        row.append(end_btn(self.button("Draw shape", self._edit_shape)))
        c.append(row)

        # ---- Insert image ----
        c = card("Insert image", "insert-image-symbolic")
        self.ed_img_path = Gtk.Label(label="No image chosen", xalign=0)
        self.ed_img_path.set_hexpand(True)
        self.ed_img_path.set_ellipsize(2)  # Pango.EllipsizeMode.END
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        row.append(self.ed_img_path)
        row.append(self.button("Choose image…", self._edit_pick_image))
        c.append(row)
        self.ed_opacity = self.spin(100, 5, 100)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        row.append(labeled_spin("Opacity %", self.ed_opacity))
        spacer = Gtk.Box(); spacer.set_hexpand(True)
        row.append(spacer)
        row.append(end_btn(self.button("Insert at X,Y (150×100pt)", self._edit_insert_image,
                                       "insert-image-symbolic", "suggested-action")))
        c.append(row)

        # ---- Stamps & furniture ----
        c = card("Document stamps & furniture", "emblem-ok-symbolic")
        self.ed_stamp = self.entry("Stamp text, e.g. APPROVED"); self.ed_stamp.set_hexpand(True)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        row.append(self.ed_stamp)
        row.append(self.button("Stamp on current page", self._edit_stamp))
        c.append(row)
        self.ed_wm = self.entry("Watermark text, e.g. DRAFT"); self.ed_wm.set_hexpand(True)
        self.ed_wm_opacity = self.spin(35, 5, 100)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        row.append(self.ed_wm)
        row.append(labeled_spin("Opacity %", self.ed_wm_opacity))
        row.append(self.button("Watermark all pages", self._edit_watermark))
        c.append(row)
        self.ed_header = self.entry("Header"); self.ed_header.set_hexpand(True)
        self.ed_footer = self.entry("Footer"); self.ed_footer.set_hexpand(True)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        row.append(self.ed_header); row.append(self.ed_footer)
        c.append(row)
        self.ed_pagenums = self.check("Page numbers", True)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        row.append(self.ed_pagenums)
        spacer = Gtk.Box(); spacer.set_hexpand(True)
        row.append(spacer)
        row.append(end_btn(self.button("Apply header/footer", self._edit_header,
                                       None, "suggested-action")))
        c.append(row)
        self.ed_bg = self.entry("Background #RRGGBB", "#E8EEF7"); self.ed_bg.set_width_chars(14)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        row.append(Gtk.Label(label="Background:"))
        row.append(self.ed_bg)
        row.append(self.button("Set page background", self._edit_background))
        c.append(row)

        # ---- Links, bookmarks & codes ----
        c = card("Links, bookmarks & codes", "bookmark-new-symbolic")
        self.ed_link_url = self.entry("Link URL"); self.ed_link_url.set_hexpand(True)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        row.append(self.ed_link_url)
        row.append(self.button("Link found text", self._edit_link))
        c.append(row)
        self.ed_bm_title = self.entry("Bookmark title"); self.ed_bm_title.set_hexpand(True)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        row.append(self.ed_bm_title)
        row.append(self.button("Bookmark current page", self._edit_bookmark))
        c.append(row)
        self.ed_qr = self.entry("QR / barcode content"); self.ed_qr.set_hexpand(True)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        row.append(self.ed_qr)
        row.append(self.button("Add QR code", self._edit_qr, "qr-code-symbolic"))
        row.append(self.button("Add barcode", self._edit_barcode))
        c.append(row)

        # ---- Metadata ----
        c = card("Metadata", "document-properties-symbolic")
        grid = Gtk.Grid(column_spacing=12, row_spacing=8)
        self.meta_entries = {}
        for i, key in enumerate(("title", "author", "subject", "keywords", "creator", "producer")):
            lab = Gtk.Label(label=key.title() + ":")
            lab.set_width_chars(12)
            lab.set_xalign(1)
            grid.attach(lab, 0, i, 1, 1)
            e = self.entry(key)
            e.set_hexpand(True)
            grid.attach(e, 1, i, 1, 1)
            self.meta_entries[key] = e
        c.append(grid)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        spacer = Gtk.Box(); spacer.set_hexpand(True)
        row.append(spacer)
        row.append(self.button("Load metadata", self._edit_load_meta))
        row.append(self.button("Save metadata to document", self._edit_save_meta,
                               None, "suggested-action"))
        c.append(row)

    def _edit_text_value(self):
        buf = self.ed_text.get_buffer()
        return buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False).strip()

    def _edit_add_text(self, *_):
        tab = self.require_tab()
        if not tab:
            return
        text = self._edit_text_value()
        if not text:
            self.toast("Type some text first")
            return
        fonts = ["helv", "hebo", "heit", "hebi", "tiro", "tibo", "Cour"]
        try:
            color = core._color(self.ed_color.get_text().strip() or "#000000")
        except Exception:
            color = (0, 0, 0)
        self.mutate(tab, lambda: core.add_text(
            tab.doc, tab.page, text, x=self.ed_x.get_value(), y=self.ed_y.get_value(),
            fontsize=self.ed_size.get_value(), fontname=fonts[self.ed_font.get_selected()],
            color=color, box_width=350), "Text added")

    def _edit_replace(self, *_):
        tab = self.require_tab()
        if not tab:
            return
        old, new = self.ed_find.get_text(), self.ed_replace.get_text()
        if not old:
            self.toast("Enter text to find")
            return

        def do():
            return core.search_replace(tab.doc, old, new)
        self.mutate(tab, do, f"Replaced occurrences of “{old}”")

    def _edit_redact(self, *_):
        tab = self.require_tab()
        if not tab:
            return
        term = self.ed_find.get_text().strip()
        if not term:
            self.toast("Enter text to redact")
            return

        def do():
            return core.redact_search(tab.doc, [term])
        self.mutate(tab, do, f"Redacted “{term}” (content removed, not just covered)")

    def _annot_found(self, fn):
        tab = self.require_tab()
        if not tab:
            return
        q = self.ed_find.get_text().strip()
        if not q:
            self.toast("Enter text to find in the box above")
            return
        self.mutate(tab, lambda: fn(tab.doc, tab.page, query=q), "Annotation added")

    def _edit_highlight(self, *_):
        self._annot_found(lambda d, p, query: core.add_highlight(d, p, query=query))

    def _edit_underline(self, *_):
        self._annot_found(lambda d, p, query: core.add_underline(d, p, query=query))

    def _edit_strike(self, *_):
        self._annot_found(lambda d, p, query: core.add_strikeout(d, p, query=query))

    def _edit_highlight_selected(self, *_):
        tab = self.require_tab()
        if not tab:
            return
        if not getattr(tab, "selected_word", None):
            self.toast("Click a word on the page first")
            return
        pno, rect = tab.selected_word
        self.mutate(tab, lambda: core.add_highlight(tab.doc, pno, rect=list(rect)),
                    "Selected word highlighted")

    def _edit_note(self, *_):
        tab = self.require_tab()
        if not tab:
            return
        txt = self.ed_note.get_text().strip() or "Note"
        self.mutate(tab, lambda: core.add_note(tab.doc, tab.page,
                                                (self.ed_x.get_value(), self.ed_y.get_value()), txt),
                    "Sticky note added")

    def _edit_freetext(self, *_):
        tab = self.require_tab()
        if not tab:
            return
        txt = self.ed_note.get_text().strip() or "Callout"
        rect = (self.ed_x.get_value(), self.ed_y.get_value(),
                self.ed_x.get_value() + 220, self.ed_y.get_value() + 60)
        self.mutate(tab, lambda: core.add_freetext(tab.doc, tab.page, rect, txt), "Callout added")

    def _edit_shape(self, *_):
        tab = self.require_tab()
        if not tab:
            return
        kind = ["rect", "ellipse", "line", "arrow"][self.ed_shape.get_selected()]
        rect = (self.ed_sx.get_value(), self.ed_sy.get_value(),
                self.ed_sx.get_value() + self.ed_sw.get_value(),
                self.ed_sy.get_value() + self.ed_sh.get_value())
        self.mutate(tab, lambda: core.draw_shape(tab.doc, tab.page, kind, rect), "Shape drawn")

    def _edit_pick_image(self, *_):
        self.file_dialog("Choose image", lambda p: p and self.ed_img_path.set_text(p),
                         filters=["image/png", "image/jpeg", "image/gif"])

    def _edit_insert_image(self, *_):
        tab = self.require_tab()
        if not tab:
            return
        path = self.ed_img_path.get_text().strip()
        if not path or path == "No image chosen":
            self.toast("Choose an image first")
            return
        x, y = self.ed_x.get_value(), self.ed_y.get_value()
        rect = (x, y, x + 150, y + 100)
        opacity = self.ed_opacity.get_value() / 100.0
        self.mutate(tab, lambda: core.add_image(tab.doc, tab.page, path, rect=rect, opacity=opacity),
                    "Image inserted")

    def _edit_stamp(self, *_):
        tab = self.require_tab()
        if not tab:
            return
        txt = self.ed_stamp.get_text().strip() or "APPROVED"
        rect = (150, 300, 450, 345)
        self.mutate(tab, lambda: core.add_stamp_text(tab.doc, tab.page, rect, txt), "Stamp added")

    def _edit_watermark(self, *_):
        tab = self.require_tab()
        if not tab:
            return
        txt = self.ed_wm.get_text().strip() or "DRAFT"
        op = self.ed_wm_opacity.get_value() / 100.0
        self.mutate(tab, lambda: core.watermark(tab.doc, txt, opacity=op), "Watermark applied")

    def _edit_header(self, *_):
        tab = self.require_tab()
        if tab:
            self.mutate(tab, lambda: core.header_footer(
                tab.doc, header=self.ed_header.get_text(), footer=self.ed_footer.get_text(),
                page_numbers=self.ed_pagenums.get_active()), "Header/footer applied")

    def _edit_background(self, *_):
        tab = self.require_tab()
        if not tab:
            return
        try:
            color = core._color(self.ed_bg.get_text().strip())
        except Exception:
            self.toast("Enter a hex color like #E8EEF7")
            return

        def do():
            new = core.background_color(tab.doc, color)
            tab.doc.close(); tab.doc = new

        tab.snapshot()
        try:
            do()
        except Exception as e:
            self.toast(f"Background failed: {e}")
            return
        tab.modified = True; tab.cache.clear(); self.refresh_tab(tab)
        self.toast("Background set")

    def _edit_link(self, *_):
        tab = self.require_tab()
        if not tab:
            return
        url = self.ed_link_url.get_text().strip()
        q = self.ed_find.get_text().strip()
        if not url or not q:
            self.toast("Enter a URL and the text to link (find box)")
            return
        rects = tab.doc[tab.page].search_for(q)
        if not rects:
            self.toast("Text not found on current page")
            return
        r = rects[0]
        self.mutate(tab, lambda: core.add_link(tab.doc, tab.page, (r.x0, r.y0, r.x1, r.y1), url),
                    "Link added")

    def _edit_bookmark(self, *_):
        tab = self.require_tab()
        if not tab:
            return
        title = self.ed_bm_title.get_text().strip() or f"Page {tab.page + 1}"
        toc = tab.doc.get_toc()
        toc.append([1, title, tab.page + 1])
        toc.sort(key=lambda e: e[2])

        def do():
            tab.doc.set_toc(toc)
        self.mutate(tab, do, "Bookmark added")

    def _edit_qr(self, *_):
        tab = self.require_tab()
        if tab:
            data = self.ed_qr.get_text().strip() or "https://example.org"
            self.mutate(tab, lambda: core.add_qr_barcode(tab.doc, tab.page, data, kind="qr"),
                        "QR code added")

    def _edit_barcode(self, *_):
        tab = self.require_tab()
        if tab:
            data = self.ed_qr.get_text().strip() or "123456789"
            self.mutate(tab, lambda: core.add_qr_barcode(tab.doc, tab.page, data, kind="barcode"),
                        "Barcode added")

    def _edit_load_meta(self, *_):
        tab = self.require_tab()
        if not tab:
            return
        meta = tab.doc.metadata or {}
        for k, e in self.meta_entries.items():
            e.set_text(meta.get(k) or "")

    def _edit_save_meta(self, *_):
        tab = self.require_tab()
        if not tab:
            return
        meta = {k: e.get_text() for k, e in self.meta_entries.items()}
        self.mutate(tab, lambda: core.set_metadata(tab.doc, meta), "Metadata saved")

    # ------------------------------------------------------------ convert panel
    def _build_convert(self):
        box = self.page_box("Convert PDF")
        c = self._tool_card(box, "Convert", "document-send-symbolic")
        self.conv_src = Gtk.Label(label="Source: active document (or pick a file)", xalign=0)
        self.conv_src.set_wrap(True)
        c.append(self.conv_src)
        row = self.btn_row(self.button("Pick source file\u2026", self._conv_pick))
        c.append(row)
        self.conv_src_path = None
        self.conv_fmt = self.dropdown(
            ["PDF", "TXT", "HTML", "PNG images", "JPG images", "TIFF images",
             "SVG", "EPUB", "DOCX", "XLSX", "PPTX", "Searchable PDF (OCR)"], 1)
        self.conv_fmt.set_hexpand(True)
        self.conv_dpi = self.spin(200, 36, 600)
        grid = Gtk.Grid(column_spacing=12, row_spacing=8)
        lab = Gtk.Label(label="Format:"); lab.set_width_chars(10); lab.set_xalign(1)
        grid.attach(lab, 0, 0, 1, 1); grid.attach(self.conv_fmt, 1, 0, 1, 1)
        lab = Gtk.Label(label="Image DPI:"); lab.set_width_chars(10); lab.set_xalign(1)
        grid.attach(lab, 0, 1, 1, 1); grid.attach(self.conv_dpi, 1, 1, 1, 1)
        c.append(grid)

        c = self._tool_card(box, "Output", "folder-open-symbolic")
        self.conv_out_label = Gtk.Label(label="Output folder: alongside source", xalign=0)
        self.conv_out_dir = None
        c.append(self.conv_out_label)
        conv_b = self.button("Convert now", self._conv_run, None, "suggested-action")
        conv_b.set_halign(Gtk.Align.END)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        row.append(self.button("Choose output folder\u2026", self._conv_outdir))
        _sp = Gtk.Box(); _sp.set_hexpand(True); row.append(_sp)
        row.append(conv_b)
        c.append(row)
        self.conv_status = Gtk.Label(label="", xalign=0)
        self.conv_status.set_wrap(True)
        c.append(self.conv_status)
        self.spinner_row(c)
        hint = Gtk.Label(label="Office formats (DOC/DOCX/XLS/PPT/ODT/RTF/HTML/EPUB\u2026) also convert TO PDF: "
                               "use Home \u2192 Import, or pick the file above and choose Format: PDF.")
        hint.set_wrap(True); hint.set_xalign(0); hint.add_css_class("caption")
        box.append(hint)

    def _conv_pick(self, *_):
        self.file_dialog("Source file", lambda p: p and setattr(self, "_conv_src_path", p) or
                         (p and self.conv_src.set_text("Source: " + p)))

    def _conv_outdir(self, *_):
        self.file_dialog("Output folder", lambda d: d and setattr(self, "conv_out_dir", d) or
                         (d and self.conv_out_label.set_text("Output folder: " + d)), folder=True)

    def _conv_run(self, *_):
        tab = self.active_tab()
        src = getattr(self, "conv_src_path", None) or (tab.path if tab else None)
        if tab and tab.modified:
            self.toast("Save the document first (Ctrl+S) so conversion uses the latest version")
            return
        if not src:
            self.toast("Open a PDF or pick a source file")
            return
        fmt = self.conv_fmt.get_selected_item().get_string() if hasattr(self.conv_fmt, "get_selected_item") else None
        formats = ["PDF", "TXT", "HTML", "PNG images", "JPG images", "TIFF images",
                   "SVG", "EPUB", "DOCX", "XLSX", "PPTX", "Searchable PDF (OCR)"]
        fmt = formats[self.conv_fmt.get_selected()]
        outdir = self.conv_out_dir or str(Path(src).parent)
        stem = Path(src).stem
        dpi = int(self.conv_dpi.get_value())
        self._spinner.start()
        self.conv_status.set_text(f"Converting {Path(src).name} → {fmt} …")

        def work():
            if fmt == "PDF":
                return [core.to_pdf(src, outdir)]
            if fmt == "TXT":
                return [core.pdf_to_text(src, str(Path(outdir) / f"{stem}.txt"))]
            if fmt == "HTML":
                return [core.pdf_to_html(src, str(Path(outdir) / f"{stem}.html"))]
            if fmt == "PNG images":
                return core.pdf_to_images(src, outdir, fmt="png", dpi=dpi)
            if fmt == "JPG images":
                return core.pdf_to_images(src, outdir, fmt="jpg", dpi=dpi)
            if fmt == "TIFF images":
                return core.pdf_to_images(src, outdir, fmt="tif", dpi=dpi)
            if fmt == "SVG":
                return [core.pdf_to_svg(src, str(Path(outdir) / f"{stem}.svg"))]
            if fmt == "EPUB":
                return [core.pdf_to_epub(src, str(Path(outdir) / f"{stem}.epub"))]
            if fmt == "DOCX":
                return [core.pdf_to_docx(src, str(Path(outdir) / f"{stem}.docx"))]
            if fmt == "XLSX":
                return [core.pdf_to_xlsx(src, str(Path(outdir) / f"{stem}.xlsx"))]
            if fmt == "PPTX":
                return [core.pdf_to_pptx(src, str(Path(outdir) / f"{stem}.pptx"))]
            return [ocr_engine.make_searchable(src, str(Path(outdir) / f"{stem}_searchable.pdf"))]

        def done(outs):
            self._spinner.stop()
            self.conv_status.set_text(f"Done: {len(outs)} file(s) in {outdir}")
            self.store.add_history("convert", src, outs[0] if outs else "", detail=fmt)
            self.toast("Conversion complete")

        self.run_bg(work, done, "Conversion failed")

    # ------------------------------------------------------------ compress panel
    def _build_compress(self):
        box = self.page_box("Compress PDF")
        c = self._tool_card(box, "Compression", "package-x-generic-symbolic")
        self.comp_mode = self.dropdown(["Maximum", "Balanced", "High quality", "Custom"], 1)
        self.comp_mode.set_hexpand(True)
        c.append(self.comp_mode)
        self.comp_dpi = self.spin(150, 36, 600)
        self.comp_q = self.spin(75, 10, 100)
        self.comp_conv = self.dropdown(["Keep color", "Grayscale", "Monochrome (B&W)"], 0)
        self.comp_conv.set_hexpand(True)
        grid = Gtk.Grid(column_spacing=12, row_spacing=8)
        for i, (lab_t, w) in enumerate([("Custom DPI:", self.comp_dpi),
                                        ("JPEG quality:", self.comp_q),
                                        ("Color:", self.comp_conv)]):
            lab = Gtk.Label(label=lab_t); lab.set_width_chars(14); lab.set_xalign(1)
            grid.attach(lab, 0, i, 1, 1); grid.attach(w, 1, i, 1, 1)
        c.append(grid)
        self.comp_before = Gtk.Label(label="Before: -", xalign=0)
        self.comp_after = Gtk.Label(label="After: -", xalign=0)
        c.append(self.comp_before); c.append(self.comp_after)
        comp_b = self.button("Compress active document\u2026", self._compress_run, None, "suggested-action")
        comp_b.set_halign(Gtk.Align.END)
        c.append(comp_b)
        self.spinner_row(c)
        hint = Gtk.Label(label="Uses Ghostscript image down-sampling + font subsetting when available; "
                               "the result is never larger than the input.")
        hint.set_wrap(True); hint.set_xalign(0); hint.add_css_class("caption")
        c.append(hint)

    def _compress_run(self, *_):
        tab = self.require_tab()
        if not tab or not tab.path:
            self.toast("Compress works on a saved file — Save As first")
            return
        modes = ["maximum", "balanced", "high", "custom"]
        mode = modes[self.comp_mode.get_selected()]
        conv = [None, "gray", "mono"][self.comp_conv.get_selected()]
        src = tab.path
        self.file_dialog("Compressed output", lambda out: out and self._do_compress(src, out, mode, conv),
                         save_name=Path(src).stem + "_compressed.pdf")

    def _do_compress(self, src, out, mode, conv):
        self._spinner.start()
        self.comp_before.set_text(f"Before: {_fmt_size(os.path.getsize(src))}")

        def done(r):
            self._spinner.stop()
            self.comp_after.set_text(f"After: {_fmt_size(r['after'])} ({r['saved_pct']}% saved)")
            self.store.add_history("compress", src, out, detail=f"{r['before']}->{r['after']}")
            self.toast("Compression complete")

        self.run_bg(lambda: core.compress(src, out, mode=mode,
                                          dpi=int(self.comp_dpi.get_value()),
                                          jpeg_quality=int(self.comp_q.get_value()),
                                          convert=conv), done, "Compression failed")

    # ------------------------------------------------------------ OCR panel
    def _build_ocr(self):
        box = self.page_box("OCR & Scan")
        avail = ocr_engine.available()
        langs = ocr_engine.languages() if avail else []
        c = self._tool_card(box, "Recognize text (Tesseract, fully offline)", "scanner-symbolic")
        status = Gtk.Label(label=("Tesseract ready. Languages: " + ", ".join(langs)) if avail
                           else "Tesseract is included in the app bundle; if this shows, the bundle is incomplete.",
                           xalign=0)
        status.set_wrap(True)
        c.append(status)
        self.ocr_lang = self.dropdown(langs or ["eng"], 0)
        self.ocr_lang.set_hexpand(True)
        self.ocr_dpi = self.spin(300, 150, 600)
        self.ocr_pre = self.dropdown(["auto (contrast)", "original", "threshold (B&W)"], 0)
        self.ocr_pre.set_hexpand(True)
        self.ocr_deskew = self.check("Auto orientation / deskew (OSD)", True)
        grid = Gtk.Grid(column_spacing=12, row_spacing=8)
        for i, (lab_t, w) in enumerate([("Language:", self.ocr_lang),
                                        ("DPI:", self.ocr_dpi),
                                        ("Preprocessing:", self.ocr_pre)]):
            lab = Gtk.Label(label=lab_t); lab.set_width_chars(14); lab.set_xalign(1)
            grid.attach(lab, 0, i, 1, 1); grid.attach(w, 1, i, 1, 1)
        c.append(grid)
        c.append(self.ocr_deskew)
        row = self.btn_row(self.button("Make active PDF searchable\u2026", self._ocr_run, None, "suggested-action"),
                           self.button("Extract OCR text", self._ocr_text))
        c.append(row)
        self.ocr_status = Gtk.Label(label="", xalign=0)
        self.ocr_status.set_wrap(True)
        c.append(self.ocr_status)
        self.spinner_row(c)
        self.ocr_textview = Gtk.TextView()
        self.ocr_textview.set_wrap_mode(Gtk.WrapMode.WORD)
        self.ocr_textview.add_css_class("mono-view")
        self.ocr_textview.add_css_class("tool-input")
        self.ocr_textview.set_size_request(-1, 220)
        c.append(self.ocr_textview)

    def _ocr_params(self):
        langs = ocr_engine.languages() or ["eng"]
        lang = langs[self.ocr_lang.get_selected()] if langs else "eng"
        pre = ["auto", "original", "threshold"][self.ocr_pre.get_selected()]
        return lang, int(self.ocr_dpi.get_value()), pre, self.ocr_deskew.get_active()

    def _ocr_run(self, *_):
        tab = self.require_tab()
        if not tab or not tab.path:
            self.toast("OCR works on a saved file — Save As first")
            return
        lang, dpi, pre, deskew = self._ocr_params()
        src = tab.path
        self.file_dialog("Searchable PDF output", lambda out: out and self._ocr_do(src, out, lang, dpi, pre, deskew),
                         save_name=Path(src).stem + "_searchable.pdf")

    def _ocr_do(self, src, out, lang, dpi, pre, deskew):
        self._spinner.start()
        self.ocr_status.set_text("Running OCR … (300 DPI can take a while)")

        def done(r):
            self._spinner.stop()
            self.ocr_status.set_text("Searchable PDF created (original scan preserved, invisible text layer added).")
            self.store.add_history("ocr", src, out, detail=lang)
            self.toast("OCR complete")

        self.run_bg(lambda: ocr_engine.make_searchable(src, out, lang=lang, dpi=dpi,
                                                       preprocess=pre, deskew=deskew),
                    done, "OCR failed")

    def _ocr_text(self, *_):
        tab = self.require_tab()
        if not tab or not tab.path:
            self.toast("Open a saved PDF first")
            return
        lang, dpi, pre, deskew = self._ocr_params()
        self._spinner.start()
        self.run_bg(lambda: ocr_engine.extract_text_ocr(tab.path, lang=lang, dpi=dpi),
                    lambda txt: (self._spinner.stop(),
                                 self.ocr_textview.get_buffer().set_text(txt),
                                 self.toast("OCR text extracted")), "OCR failed")

    # ------------------------------------------------------------ security panel
    def _build_security(self):
        box = self.page_box("Security")
        c = self._tool_card(box, "Password protection", "security-high-symbolic")
        self.sec_user = Gtk.Entry()
        self.sec_user.set_visibility(False)
        self.sec_user.set_placeholder_text("User password")
        self.sec_user.set_hexpand(True)
        self.sec_owner = Gtk.Entry()
        self.sec_owner.set_visibility(False)
        self.sec_owner.set_placeholder_text("Owner password (optional)")
        self.sec_owner.set_hexpand(True)
        self.sec_allow = {k: self.check(label, k in ("print", "copy")) for k, label in
                          [("print", "Allow printing"), ("copy", "Allow copying text"),
                           ("modify", "Allow editing"), ("annotate", "Allow annotations"),
                           ("fill_form", "Allow form filling")]}
        c.append(self.sec_user); c.append(self.sec_owner)
        for ch in self.sec_allow.values():
            c.append(ch)
        row = self.btn_row(
            self.button("Encrypt active document\u2026", self._sec_encrypt, None, "suggested-action"),
            self.button("Decrypt active document\u2026", self._sec_decrypt))
        c.append(row)

        c = self._tool_card(box, "Sanitize", "edit-clear-symbolic")
        row = self.btn_row(self.button("Remove metadata", self._sec_strip_meta),
                           self.button("Remove JavaScript", self._sec_strip_js))
        c.append(row)

        c = self._tool_card(box, "Redaction", "edit-clear-symbolic")
        hint = Gtk.Label(label="Permanently removes the underlying content \u2014 not just a black box over it.", xalign=0)
        hint.set_wrap(True); hint.add_css_class("caption")
        c.append(hint)
        self.sec_redact = self.entry("Sensitive terms, comma-separated")
        self.sec_redact.set_hexpand(True)
        redact_b = self.button("Redact all occurrences", self._sec_redact_run)
        redact_b.add_css_class("destructive-action")
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        row.append(self.sec_redact); row.append(redact_b)
        c.append(row)

        c = self._tool_card(box, "Validate, repair & PDF/A", "document-properties-symbolic")
        row = self.btn_row(self.button("Validate PDF", self._sec_validate),
                           self.button("Repair PDF\u2026", self._sec_repair),
                           self.button("Convert to PDF/A\u2026", self._sec_pdfa))
        c.append(row)
        self.sec_report = Gtk.TextView()
        self.sec_report.set_wrap_mode(Gtk.WrapMode.WORD)
        self.sec_report.add_css_class("mono-view")
        self.sec_report.add_css_class("tool-input")
        self.sec_report.set_size_request(-1, 130)
        c.append(self.sec_report)

        c = self._tool_card(box, "Digital signature (detached CMS via OpenSSL)", "emblem-ok-symbolic")
        self.sec_cert = Gtk.Label(label="Certificate PEM: not chosen", xalign=0)
        self.sec_key = Gtk.Label(label="Key PEM: not chosen", xalign=0)
        self.sec_cert.set_ellipsize(2); self.sec_key.set_ellipsize(2)
        c.append(self.sec_cert); c.append(self.sec_key)
        row = self.btn_row(self.button("Certificate\u2026", lambda *_: self.file_dialog(
                                       "Certificate PEM", lambda p: p and self.sec_cert.set_text("Certificate PEM: " + p))),
                           self.button("Key\u2026", lambda *_: self.file_dialog(
                                       "Key PEM", lambda p: p and self.sec_key.set_text("Key PEM: " + p))))
        c.append(row)
        row = self.btn_row(self.button("Sign active PDF \u2192 .sig", self._sec_sign, None, "suggested-action"),
                           self.button("Verify signature\u2026", self._sec_verify))
        c.append(row)

        c = self._tool_card(box, "Extract", "folder-open-symbolic")
        row = self.btn_row(
            self.button("Extract images\u2026", self._sec_extract_images),
            self.button("Extract fonts\u2026", self._sec_extract_fonts))
        c.append(row)
        row = self.btn_row(
            self.button("Extract tables (CSV)\u2026", self._sec_extract_tables),
            self.button("Bates numbering\u2026", self._sec_bates))
        c.append(row)
        self.spinner_row(c)

    def _sec_file(self, tab):
        if not tab or not tab.path:
            self.toast("This action works on a saved file — Save As first")
            return None
        return tab.path

    def _sec_encrypt(self, *_):
        tab = self.require_tab()
        src = self._sec_file(tab)
        if not src:
            return
        pw = self.sec_user.get_text()
        if not pw:
            self.toast("Enter a user password")
            return
        allow = tuple(k for k, c in self.sec_allow.items() if c.get_active())
        owner = self.sec_owner.get_text() or None
        self.file_dialog("Encrypted output", lambda out: out and self.run_bg(
            lambda: core.encrypt_file(src, out, pw, owner_password=owner, allow=allow),
            lambda _r: self.toast("Encrypted (AES-256). Keep the owner password safe."),
            "Encryption failed"), save_name=Path(src).stem + "_encrypted.pdf")

    def _sec_decrypt(self, *_):
        tab = self.require_tab()
        src = self._sec_file(tab)
        if not src:
            return
        pw = self.sec_user.get_text()
        if not pw:
            self.toast("Enter the document password above")
            return
        self.file_dialog("Decrypted output", lambda out: out and self.run_bg(
            lambda: core.decrypt_file(src, out, pw),
            lambda _r: (self.toast("Decrypted"), self.open_path(out)), "Decryption failed"),
            save_name=Path(src).stem + "_decrypted.pdf")

    def _sec_strip_meta(self, *_):
        tab = self.require_tab()
        if tab:
            self.mutate(tab, lambda: core.set_metadata(tab.doc, {k: "" for k in (tab.doc.metadata or {})}),
                        "Metadata cleared")

    def _sec_strip_js(self, *_):
        tab = self.require_tab()
        src = self._sec_file(tab)
        if not src:
            return
        self.file_dialog("Sanitized output", lambda out: out and self.run_bg(
            lambda: core.remove_javascript_file(src, out),
            lambda _r: self.toast("JavaScript/actions removed"), "Sanitize failed"),
            save_name=Path(src).stem + "_sanitized.pdf")

    def _sec_redact_run(self, *_):
        tab = self.require_tab()
        if not tab:
            return
        terms = [t.strip() for t in self.sec_redact.get_text().split(",") if t.strip()]
        if not terms:
            self.toast("Enter terms to redact")
            return
        self.mutate(tab, lambda: core.redact_search(tab.doc, terms),
                    "Redacted — underlying content permanently removed")

    def _sec_validate(self, *_):
        tab = self.require_tab()
        src = self._sec_file(tab)
        if not src:
            return
        r = core.validate(src)
        txt = ("VALID\n" if r["valid"] else "ISSUES FOUND\n") + \
              ("\n".join(r["issues"]) or "No problems detected.") + \
              f"\nPages: {r['info'].get('pages')}  Encrypted: {r['info'].get('encrypted')}"
        self.sec_report.get_buffer().set_text(txt)

    def _sec_repair(self, *_):
        tab = self.require_tab()
        src = self._sec_file(tab)
        if not src:
            return
        self.file_dialog("Repaired output", lambda out: out and self.run_bg(
            lambda: core.repair(src, out),
            lambda r: (self.toast(f"Repaired ({r['method']})"), self.open_path(out)), "Repair failed"),
            save_name=Path(src).stem + "_repaired.pdf")

    def _sec_pdfa(self, *_):
        tab = self.require_tab()
        src = self._sec_file(tab)
        if not src:
            return
        self._spinner.start()
        self.file_dialog("PDF/A output", lambda out: out and self.run_bg(
            lambda: core.pdfa_convert(src, out),
            lambda _r: (self._spinner.stop(), self.toast("PDF/A created"), self.open_path(out)),
            "PDF/A failed"), save_name=Path(src).stem + "_pdfa.pdf")

    def _sec_sign(self, *_):
        tab = self.require_tab()
        src = self._sec_file(tab)
        if not src:
            return
        cert = self.sec_cert.get_text().split(": ", 1)[-1]
        key = self.sec_key.get_text().split(": ", 1)[-1]
        if not (os.path.exists(cert) and os.path.exists(key)):
            self.toast("Choose a certificate PEM and key PEM first")
            return
        self.file_dialog("Signature output (.der)", lambda out: out and self.run_bg(
            lambda: core.sign_detached(src, out, cert, key),
            lambda _r: self.toast("Detached CMS signature created (.der)"), "Signing failed"),
            save_name=Path(src).stem + ".sig.der")

    def _sec_verify(self, *_):
        tab = self.require_tab()
        if not tab:
            return
        self.file_dialog("Signature file (.der)", lambda sig: sig and self._verify_do(tab, sig))

    def _verify_do(self, tab, sig):
        src = tab.path or ""
        if not src:
            self.toast("Open the signed PDF first")
            return
        r = core.verify_signature(sig, src)
        self.sec_report.get_buffer().set_text(
            ("SIGNATURE VALID ✓\n" if r["valid"] else "SIGNATURE INVALID\n") + r["detail"])

    def _sec_extract_images(self, *_):
        tab = self.require_tab()
        src = self._sec_file(tab)
        if not src:
            return
        self.file_dialog("Images output folder", lambda d: d and self.run_bg(
            lambda: core.extract_images(src, d),
            lambda outs: self.toast(f"Extracted {len(outs)} image(s)"), "Extract failed"), folder=True)

    def _sec_extract_fonts(self, *_):
        tab = self.require_tab()
        src = self._sec_file(tab)
        if not src:
            return
        self.file_dialog("Fonts output folder", lambda d: d and self.run_bg(
            lambda: core.extract_fonts(src, d),
            lambda outs: self.toast(f"Extracted {len(outs)} font(s)"), "Extract failed"), folder=True)

    def _sec_extract_tables(self, *_):
        tab = self.require_tab()
        src = self._sec_file(tab)
        if not src:
            return
        self.file_dialog("Tables output folder", lambda d: d and self.run_bg(
            lambda: core.extract_tables(src, d),
            lambda tabs: self.toast(f"Extracted {len(tabs)} table(s) as CSV"), "Extract failed"), folder=True)

    def _sec_bates(self, *_):
        tab = self.require_tab()
        if tab:
            self.mutate(tab, lambda: core.bates_numbering(tab.doc), "Bates numbers stamped")

    # ------------------------------------------------------------ compare panel
    def _build_compare(self):
        box = self.page_box("Compare PDF")
        c = self._tool_card(box, "Compare two documents", "view-refresh-symbolic")
        self.cmp_a = Gtk.Label(label="Document A: active document", xalign=0)
        self.cmp_b = Gtk.Label(label="Document B: not chosen", xalign=0)
        self.cmp_a.set_wrap(True); self.cmp_b.set_wrap(True)
        c.append(self.cmp_a); c.append(self.cmp_b)
        self.cmp_b_path = None
        row = self.btn_row(self.button("Pick B\u2026", self._cmp_pick_b),
                           self.button("Compare", self._cmp_run, None, "suggested-action"),
                           self.button("Save HTML report\u2026", self._cmp_report))
        c.append(row)
        self.cmp_result = Gtk.TextView()
        self.cmp_result.set_wrap_mode(Gtk.WrapMode.WORD)
        self.cmp_result.add_css_class("mono-view")
        self.cmp_result.add_css_class("tool-input")
        self.cmp_result.set_size_request(-1, 380)
        c.append(self.cmp_result)
        self._cmp_cache = None

    def _cmp_pick_b(self, *_):
        self.file_dialog("Document B", lambda p: p and setattr(self, "cmp_b_path", p) or
                         (p and self.cmp_b.set_text("Document B: " + p)), filters=["application/pdf"])

    def _cmp_run(self, *_):
        tab = self.active_tab()
        a = tab.path if tab else None
        b = getattr(self, "cmp_b_path", None)
        if not a or not b:
            self.toast("Open document A and pick document B")
            return
        self._cmp_cache = (a, b)
        self.run_bg(lambda: core.compare(a, b), self._cmp_done, "Compare failed")

    def _cmp_done(self, r):
        self._result_cache = r
        lines = [f"Pages: {r['pages_a']} → {r['pages_b']}",
                 f"Changed pages (1-based): {[p + 1 for p in r['changed_pages']] or 'none'}",
                 f"Added text lines: {len(r['added_text'])}",
                 f"Deleted text lines: {len(r['deleted_text'])}",
                 f"Modified blocks: {len(r['modified'])}",
                 f"Layout/image changes: {len(r['layout_changes'])}", ""]
        for it in r["added_text"][:80]:
            lines.append(f"[+] p{it['page'] + 1}: {it['text']}")
        for it in r["deleted_text"][:80]:
            lines.append(f"[-] p{it['page'] + 1}: {it['text']}")
        for it in r["modified"][:40]:
            lines.append(f"[~] p{it['page'] + 1}: {it['from']} → {it['to']}")
        for it in r["layout_changes"][:40]:
            lines.append(f"[layout] p{it['page'] + 1}: {it}")
        self.cmp_result.get_buffer().set_text("\n".join(lines))
        self.toast("Comparison complete")

    def _cmp_report(self, *_):
        r = getattr(self, "_result_cache", None)
        if not r:
            self.toast("Run Compare first")
            return
        a, b = self._cmp_cache
        self.file_dialog("HTML report", lambda out: out and Path(out).write_text(
            core.compare_report_html(r, a, b)) or self.toast("Report saved"),
            save_name="comparison.html")

    # ------------------------------------------------------------ batch panel
    def _build_batch(self):
        box = self.page_box("Batch Tools")
        c = self._tool_card(box, "Files", "emblem-documents-symbolic")
        self.batch_files_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        c.append(self.batch_files_box)
        self._batch_paths = []
        row = self.btn_row(self.button("Add files\u2026", self._batch_add),
                           self.button("Add active document", self._batch_add_active))
        c.append(row)

        c = self._tool_card(box, "Pipeline (applied in order to every file)", "view-grid-symbolic")
        self.batch_checks = {}
        for op, label in [("compress", "Compress (balanced)"),
                          ("to_images", "Render pages to PNG"),
                          ("to_text", "Extract text (.txt)"),
                          ("ocr", "OCR searchable PDF"),
                          ("remove_metadata", "Strip metadata")]:
            ch = self.check(label, op == "compress")
            self.batch_checks[op] = ch
            c.append(ch)
        self.batch_pattern = self.entry("Naming pattern", "{stem}_{op}.pdf")
        self.batch_pattern.set_hexpand(True)
        c.append(self.batch_pattern)
        self.batch_out_label = Gtk.Label(label="Output folder: (choose)", xalign=0)
        c.append(self.batch_out_label)
        run_b = self.button("Run batch", self._batch_run, None, "suggested-action")
        run_b.set_halign(Gtk.Align.END)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        row.append(self.button("Output folder\u2026", self._batch_outdir))
        _sp = Gtk.Box(); _sp.set_hexpand(True); row.append(_sp)
        row.append(self.button("Pause", lambda *_: self._batch_engine() and self.batch_engine.pause()))
        row.append(self.button("Resume", lambda *_: self._batch_engine() and self.batch_engine.resume()))
        row.append(run_b)
        c.append(row)

        c = self._tool_card(box, "Jobs", "view-refresh-symbolic")
        self.batch_jobs_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        c.append(self.batch_jobs_box)

        c = self._tool_card(box, "Log", "document-properties-symbolic")
        self.batch_log = Gtk.TextView()
        self.batch_log.set_wrap_mode(Gtk.WrapMode.WORD)
        self.batch_log.add_css_class("mono-view")
        self.batch_log.add_css_class("tool-input")
        self.batch_log.set_size_request(-1, 120)
        c.append(self.batch_log)

    def _batch_engine(self):
        if self.batch_engine is None:
            def upd(job):
                GLib.idle_add(lambda j=job: self._batch_refresh() or False)
            self.batch_engine = BatchEngine(
                max_workers=int(self.settings.get("max_parallel_jobs", 4)),
                on_update=upd, store=self.store)
        return self.batch_engine

    def _batch_add(self, *_):
        self.file_dialog("Files to process", lambda ps: ps and self._batch_add_paths(ps),
                         multiple=True, filters=["application/pdf"])

    def _batch_add_active(self, *_):
        tab = self.active_tab()
        if tab and tab.path:
            self._batch_add_paths([tab.path])
        else:
            self.toast("Open a saved PDF first")

    def _batch_add_paths(self, paths):
        for p in paths:
            if p not in self._batch_paths:
                self._batch_paths.append(p)
                lab = Gtk.Label(label=Path(p).name, xalign=0)
                self.batch_files_box.append(lab)

    def _batch_outdir(self, *_):
        self.file_dialog("Batch output folder", lambda d: d and setattr(self, "_batch_out", d) or
                         (d and self.batch_out_label.set_text("Output folder: " + d)), folder=True)

    def _batch_run(self, *_):
        if not self._batch_paths:
            self.toast("Add files first")
            return
        outdir = getattr(self, "_batch_out", None) or self.settings.get("default_out_dir") or str(Path.home() / "PDFStudio-batch")
        ops = [(op, {}) for op, c in self.batch_checks.items() if c.get_active()]
        if not ops:
            self.toast("Tick at least one operation")
            return
        engine = self._batch_engine()
        for p in self._batch_paths:
            engine.submit(p, ops, outdir, pattern=self.batch_pattern.get_text().strip() or "{stem}_{op}.pdf")
        self._batch_refresh()
        self.toast("Batch started")

    def _batch_refresh(self):
        for child in list(self.batch_jobs_box):
            self.batch_jobs_box.remove(child)
        engine = self.batch_engine
        if not engine:
            return False
        for job in engine.jobs.values():
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            lab = Gtk.Label(
                label=f"{Path(job.src).name}: {job.status} {job.progress:.0f}%"
                      + (f" — {job.error}" if job.error else ""), xalign=0)
            lab.set_hexpand(True)
            row.append(lab)
            if job.status in ("running", "queued", "paused"):
                cb = Gtk.Button(icon_name="process-stop-symbolic", tooltip_text="Cancel job")
                cb.set_has_frame(False)
                cb.connect("clicked", lambda _b, j=job: (j.cancel(), self._batch_refresh()))
                row.append(cb)
            if job.status == "failed":
                rb = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Retry job")
                rb.set_has_frame(False)
                rb.connect("clicked", lambda _b, j=job: (engine.retry(j.id), self._batch_refresh()))
                row.append(rb)
            self.batch_jobs_box.append(row)
        buf = self.batch_log.get_buffer()
        buf.set_text("\n".join(msg for _t, msg in engine.log[-30:]))
        return False

    # ------------------------------------------------------------ settings panel
    def _build_settings(self):
        box = self.page_box("Settings")
        c = self._tool_card(box, "Appearance", "preferences-system-symbolic")
        self.set_theme = self.dropdown(["Follow system", "Light", "Dark"],
                                       ["system", "light", "dark"].index(self.settings.get("theme", "system")))
        self.set_theme.connect("notify::selected", lambda *_: self._on_theme_dropdown())
        self.set_theme.set_hexpand(True)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        lab = Gtk.Label(label="Theme:"); lab.set_width_chars(14); lab.set_xalign(1)
        row.append(lab); row.append(self.set_theme)
        c.append(row)
        self.set_theme_status = Gtk.Label(label="", xalign=0)
        self.set_theme_status.add_css_class("caption")
        self.set_theme_status.set_wrap(True)
        c.append(self.set_theme_status)
        self._update_theme_status()

        c = self._tool_card(box, "Defaults & performance", "document-properties-symbolic")
        self.set_outdir = self.entry("Default output folder", self.settings.get("default_out_dir", ""))
        self.set_ocr_lang = self.entry("OCR language (e.g. eng, hin, eng+hin)", self.settings.get("ocr_lang", "eng"))
        self.set_jobs = self.spin(int(self.settings.get("max_parallel_jobs", 4)), 1, 16)
        self.set_render = self.spin(int(self.settings.get("render_dpi", 150)), 72, 400)
        grid = Gtk.Grid(column_spacing=12, row_spacing=8)
        for i, (lab_t, w) in enumerate([("Output folder:", self.set_outdir),
                                        ("OCR language:", self.set_ocr_lang),
                                        ("Parallel jobs:", self.set_jobs),
                                        ("Render DPI:", self.set_render)]):
            lab = Gtk.Label(label=lab_t); lab.set_width_chars(14); lab.set_xalign(1)
            w.set_hexpand(True) if isinstance(w, Gtk.Entry) else None
            grid.attach(lab, 0, i, 1, 1); grid.attach(w, 1, i, 1, 1)
        c.append(grid)
        self.set_autosave = self.check("Autosave open documents every minute", bool(self.settings.get("autosave")))
        self.set_notify = self.check("Desktop notifications", bool(self.settings.get("notifications", True)))
        c.append(self.set_autosave); c.append(self.set_notify)
        self.set_inspector = self.check("Show inspector pane (right) by default",
                                        bool(self.settings.get("inspector_visible", True)))
        c.append(self.set_inspector)
        save_b = self.button("Save settings", self._settings_save, None, "suggested-action")
        save_b.set_halign(Gtk.Align.END)
        c.append(save_b)

        c = self._tool_card(box, "About", "help-about-symbolic")
        about = Gtk.Label(label="PDF Studio 1.0 \u2014 GTK4/libadwaita \u00b7 PyMuPDF \u00b7 Ghostscript \u00b7 LibreOffice \u00b7 Tesseract.\n"
                                "Fully offline. Your documents never leave this machine.")
        about.set_wrap(True); about.set_xalign(0)
        c.append(about)

    def _apply_theme(self):
        theme = self.settings.get("theme", "system")
        sm = Adw.StyleManager.get_default()
        sm.set_color_scheme({"system": Adw.ColorScheme.DEFAULT,
                             "light": Adw.ColorScheme.FORCE_LIGHT,
                             "dark": Adw.ColorScheme.FORCE_DARK}.get(theme, Adw.ColorScheme.DEFAULT))
        self._update_theme_status()

    def _set_theme_mode(self, mode):
        self.settings.set("theme", mode)
        self._apply_theme()
        if hasattr(self, "set_theme"):
            idx = ["system", "light", "dark"].index(mode) if mode in ("system", "light", "dark") else 0
            if self.set_theme.get_selected() != idx:
                self._theme_syncing = True
                self.set_theme.set_selected(idx)
                self._theme_syncing = False

    def _on_theme_dropdown(self):
        if getattr(self, "_theme_syncing", False):
            return
        mode = ["system", "light", "dark"][self.set_theme.get_selected()]
        self._set_theme_mode(mode)

    def _update_theme_status(self):
        if not hasattr(self, "set_theme_status"):
            return
        try:
            dark = Adw.StyleManager.get_default().get_dark()
        except Exception:
            dark = False
        theme = self.settings.get("theme", "system")
        mode = "Dark" if dark else "Light"
        if theme == "system":
            txt = f"System appearance: {mode} — PDF Studio follows it automatically."
        else:
            txt = f"System appearance: {mode} (overridden to {theme})."
        self.set_theme_status.set_text(txt)

    def _settings_apply_theme(self, *_):
        theme = ["system", "light", "dark"][self.set_theme.get_selected()]
        self.settings.set("theme", theme)
        self._apply_theme()
        self.toast("Theme applied")

    def _settings_save(self, *_):
        self.settings.set("default_out_dir", self.set_outdir.get_text().strip())
        self.settings.set("ocr_lang", self.set_ocr_lang.get_text().strip() or "eng")
        self.settings.set("max_parallel_jobs", int(self.set_jobs.get_value()))
        self.settings.set("render_dpi", int(self.set_render.get_value()))
        self.settings.set("autosave", self.set_autosave.get_active())
        self.settings.set("notifications", self.set_notify.get_active())
        self.settings.set("inspector_visible", self.set_inspector.get_active())
        self.inspector_toggle.set_active(self.set_inspector.get_active())
        self.toast("Settings saved")

    # ------------------------------------------------------------ misc wiring
    def _on_nav(self, _list, row):
        if row is None:
            return
        name = getattr(row, "_page", None)
        if not name:
            return
        self.stack.set_visible_child_name(name)
        self._sync_icon_buttons(name)
        if name == "Workspace":
            tab = self.active_tab()
            self.win_title.set_subtitle(tab.title + " — PDF Studio" if tab else "Open a PDF to begin")
        else:
            self.win_title.set_subtitle(name)
        self._refresh_pane_visibility()

    def _drop_files(self):
        try:
            dt = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
            dt.connect("drop", self._on_drop_files)
            self.add_controller(dt)
        except Exception:
            pass

    def _on_drop_files(self, _t, value, _x, _y):
        try:
            files = value.get_files()
            items = list(files) if isinstance(files, (list, tuple)) else \
                [files.get_item(i) for i in range(files.get_n_items())]
            for f in items:
                p = f.get_path()
                if p and p.lower().endswith(".pdf"):
                    self.open_path(p)
            return True
        except Exception:
            return False

    def _shortcuts(self):
        try:
            sc = Gtk.ShortcutController.new()
            def cb(fn):
                return Gtk.CallbackAction.new(lambda _s, _a, fn=fn: (fn(), True)[1])
            for trigger, fn in [("<Control>o", self.on_open), ("<Control>s", self.on_save),
                                ("<Control><Shift>s", self.on_save_as), ("<Control>z", self.on_undo),
                                ("<Control>plus", lambda: self.zoom_by(1.18)),
                                ("<Control>minus", lambda: self.zoom_by(0.85)),
                                ("<Control>f", self._focus_search),
                                ("F11", self.on_fullscreen),
                                ("Page_Down", lambda: self._goto_relative(1)),
                                ("Page_Up", lambda: self._goto_relative(-1)),
                                ("<Control>w", self._close_active)]:
                sc.add_shortcut(Gtk.Shortcut.new(Gtk.ShortcutTrigger.parse_string(trigger), cb(fn)))
            self.add_controller(sc)
        except Exception:
            pass

    def _on_close_request(self, _win):
        dirty = [t for t in self.tabs.values() if getattr(t, "modified", False)]
        if not dirty:
            return False
        dlg = Adw.MessageDialog.new(
            self, "Quit with unsaved changes?",
            f"{len(dirty)} document(s) have unsaved changes.")
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("quit", "Quit without saving")
        dlg.set_response_appearance("quit", Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.set_default_response("cancel")
        dlg.connect("response", lambda d, r: r == "quit" and self.destroy())
        dlg.present()
        return True  # inhibit close until the user decides

    def _goto_relative(self, delta):
        tab = self.active_tab()
        if tab:
            self.goto_page(tab, tab.page + delta)

    def _focus_search(self):
        tab = self.active_tab()
        if tab:
            self.select_nav("Workspace")
            tab.search_entry.grab_focus()

    def _close_active(self):
        tab = self.active_tab()
        if tab:
            self.close_tab(tab)


class Application(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID,
                         flags=Gio.ApplicationFlags.HANDLES_OPEN)
        try:
            Gtk.Window.set_default_icon_name(APP_ID)
        except Exception:
            pass
        self.settings = Settings()
        self.store = Store()
        self._open_queue = []

    def do_open(self, files, *rest):
        # PyGObject may deliver (files, n_files, hint); take the list-like arg.
        candidates = [files] + list(rest)
        for cand in candidates:
            try:
                items = list(cand)
            except TypeError:
                continue
            for f in items:
                p = f.get_path() if hasattr(f, "get_path") else None
                if p:
                    self._open_queue.append(p)
            break
        self.activate()

    def do_activate(self):
        win = self.get_active_window()
        if win is None:
            win = MainWindow(self)
        win.present()
        queued, self._open_queue = self._open_queue, []
        for a in queued:
            if a.lower().endswith(".pdf") and os.path.exists(a):
                win.open_path(a)
        # fallback: plain file arguments when launched without HANDLES_OPEN handling
        for a in sys.argv[1:]:
            if a.lower().endswith(".pdf") and os.path.exists(a) and a not in queued:
                win.open_path(a)


def main():
    app = Application()
    return app.run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
