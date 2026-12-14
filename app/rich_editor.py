"""A Word-style WYSIWYG editor: what you see while typing is what you get,
no separate preview pane. Bold/italic/headings/lists/links/images/alignment/
line-and-paragraph-spacing/superscript/subscript/strikethrough are all
applied live to the text, exactly like a normal word processor.

Persistence format (round 21 rewrite)
--------------------------------------
Through round 20, content was stored as plain CommonMark Markdown (via Qt's
built-in QTextEdit.toMarkdown() / setMarkdown()). That turned out to be the
root cause of a whole family of reported formatting-loss bugs: CommonMark
simply has no syntax for paragraph alignment, line height, paragraph
spacing-before/after, superscript, subscript, or text color, and Qt's own
Markdown writer collapses some blank-paragraph and margin structure that
has no Markdown equivalent either — none of that is a bug in any one
feature, it's a structural ceiling on the format itself. Every symptom
reported (spacing not surviving reload, blank lines disappearing,
no way to keep alignment/line-spacing after reopening an entry) traces back
to this one thing.

As of round 21, the canonical representation is Qt's own rich-text HTML
(QTextEdit.toHtml() / setHtml()) instead. This is Qt's native serialization
of its QTextDocument model — the same engine writes it and reads it back —
so it round-trips every block/character format this editor's toolbar can
apply, including blank paragraphs (verified directly: Qt's HTML writer
marks a truly empty paragraph with its own `-qt-paragraph-type:empty`
style hint specifically so its reader can tell "empty paragraph" apart from
"no paragraph here at all", which is exactly the distinction CommonMark
couldn't make). See RichEditor.load()/save() below for how this coexists
with rows saved before this change, and database.py's module docstring for
the storage side of this.

Photos are inserted inline, at the cursor, the same way Word or Google Docs
does it: pick a file, it drops into the text at that point, and you keep
typing around it. The actual image files live on disk under the app's
attachments folder; only a relative path is stored in the saved content
(as an image resource reference — Markdown `![](path)` syntax in a
pre-round-21 "markdown"-format row, an `<img src="path">` tag in a
round-21+ "html"-format row), and this editor resolves that path back to a
real file whenever the document is displayed, regardless of which of the
two (see loadResource). Large photos are automatically downscaled for the
inline view — the original file on disk is never modified, so
double-clicking an image still shows it at full resolution.
"""
from __future__ import annotations

import re

import shutil
import traceback
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QEvent, QPoint, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QAction, QActionGroup, QColor, QDesktopServices, QFont, QImage, QKeySequence, QPainter,
    QPalette, QPixmap, QShortcut, QTextBlockFormat, QTextCharFormat, QTextCursor, QTextDocument,
    QTextDocumentFragment, QTextFormat, QTextList, QTextListFormat
)
from PySide6.QtWidgets import (
    QApplication, QColorDialog, QComboBox, QDialog, QDoubleSpinBox, QFileDialog, QFontComboBox,
    QFrame, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QMainWindow, QMenu, QMessageBox, QPushButton,
    QSpinBox, QTextEdit, QToolBar, QToolButton, QVBoxLayout, QWidget
)

from . import commands, date_links, rich_paste
from .paths import get_attachments_dir
from .saving import document_has_content
from .ui_util import font_scaled, make_shrinkable_combo


@contextmanager
def edit_block(cursor: QTextCursor):
    """One undo step, always closed (4C2/AM-27): an edit block left open
    by an error makes the editor stop reporting edits."""
    cursor.beginEditBlock()
    try:
        yield cursor
    finally:
        cursor.endEditBlock()

# Spec Part 18. "free" means no repositioning code runs at all — the default,
# and the behaviour Part 15 asked for. The others place the active line at a
# fraction of the viewport height.
WRITING_POSITION_FREE = "free"
WRITING_POSITIONS = {
    WRITING_POSITION_FREE: None,
    "top": 1 / 3,
    "center": 1 / 2,
    "bottom": 2 / 3,
}
WRITING_POSITION_LABELS = [
    ("Free / Manual (recommended)", WRITING_POSITION_FREE),
    ("Top third", "top"),
    ("Center", "center"),
    ("Bottom third", "bottom"),
]
# Keys that count as "editing" for the purposes of repositioning. Navigation
# keys are deliberately absent: scrolling because someone pressed an arrow
# would be fighting a deliberate movement.
_EDIT_KEYS = {Qt.Key_Backspace, Qt.Key_Delete, Qt.Key_Return, Qt.Key_Enter, Qt.Key_Tab}

MAX_INLINE_IMAGE_WIDTH = 640
IMAGE_FILTER = "Images (*.png *.jpg *.jpeg *.gif *.bmp *.webp)"

# Zoom is a temporary, view-only magnification of the writing text — it
# never touches the writing font SIZE setting (that's a separate, saved
# preference) and never reaches the document; see RichTextEditor's "view
# zoom" below. Each step is ZOOM_PERCENT_PER_STEP percent.
ZOOM_STEP_MIN = -5
ZOOM_STEP_MAX = 15
ZOOM_PERCENT_PER_STEP = 10

# How far one Indent/Outdent toolbar click moves a paragraph's left+right
# margins, in points — the same amount append_note() uses for an inserted
# block, so clicking Outdent a couple of times on one removes exactly the
# indentation it arrived with.
INDENT_STEP = 24


class ImageViewerDialog(QDialog):
    """Full-resolution view of a photo, opened by double-clicking it inline."""

    def __init__(self, path: Path, parent=None):
        super().__init__(parent)
        self.setWindowTitle(path.name)
        pixmap = QPixmap(str(path))
        screen_size = self.screen().availableSize() if self.screen() else QSize(1000, 800)
        max_w, max_h = int(screen_size.width() * 0.85), int(screen_size.height() * 0.85)
        if pixmap.width() > max_w or pixmap.height() > max_h:
            pixmap = pixmap.scaled(max_w, max_h, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        label = QLabel()
        label.setPixmap(pixmap)
        layout = QVBoxLayout(self)
        layout.addWidget(label)


class RichTextEditor(QTextEdit):
    """The editing surface itself. Handles resource loading (inline images),
    link click-through, and image double-click-to-view. The toolbar lives in
    the wrapping RichEditor widget below, which is what other code should
    normally use.
    """

    dateLinkActivated = Signal(str)  # ISO date of a clicked journal://date/ link
    zoomChanged = Signal(int)        # new zoom percentage, whenever it changes

    def __init__(self, parent=None):
        super().__init__(parent)
        # Pasting goes through insertFromMimeData below (rich paste, 4C2b),
        # not through Qt's own rich-text insertion.
        self.setAcceptRichText(False)
        self.setMouseTracking(True)
        self._current_relative_dir = ""  # "YYYY/MM" of the date/project currently being edited
        # Grey text shown while the document holds no characters (§13, 4C2b-D7);
        # painted over the viewport, never part of the document.
        self.empty_state_text = ""
        # Set by RichEditor(link_dates=True): written dates navigate on click
        # even before the next save/load has turned them into stored links.
        self.recognise_dates = False
        # The real, saved writing-font size (points) — deliberately tracked
        # separately from self.font(), which reflects whatever zoom is
        # currently applied on top of this. Anything that bakes an explicit
        # per-character font size into new text (below) must read THIS, not
        # self.font(), or a zoomed-in size would get permanently stuck into
        # that text even after zooming back out.
        self._base_point_size: float = 13.0
        self._zoom_steps: int = 0
        # Spec Part 18, optional: where the active writing line should sit.
        # "free" is the default and means exactly what round 21 established —
        # no repositioning code runs at all. The other values are a small
        # opt-in nudge, deliberately implemented as ~20 lines rather than a
        # subsystem ("do not create excessive infrastructure solely for this
        # setting").
        self._writing_position: str = WRITING_POSITION_FREE
        # View zoom draws the document's layout as if on a screen of higher
        # (or lower) DPI (4C2a-D1): this image is that paint device while the
        # zoom is not 100%, made for the screen DPI recorded beside it.
        self._zoom_device: Optional[QImage] = None
        self._zoom_device_dpi: tuple = ()
        self._zoom_refresh_pending = False
        # Scroll-past-end space, as extra scrollbar range (4C2a-D2): the
        # amount, the maximum Qt itself last set, and a re-entry guard.
        self._scroll_pad = 0
        self._qt_scroll_max = self.verticalScrollBar().maximum()
        self._extending_scroll = False
        self.verticalScrollBar().rangeChanged.connect(self._extend_scroll_range)
        self._update_bottom_padding()

    def set_storage_subdir(self, relative_dir: str):
        """Where new photos inserted from now on should be filed, e.g. '2026/09'."""
        self._current_relative_dir = relative_dir

    # ----------------------------------------------------------------- font
    def set_base_font(self, family: str, size: int):
        """Sets the real, saved writing font — as opposed to zoom, a
        magnification of the whole layout, which is left as it is (bug 6,
        4C2a-D3)."""
        self._base_point_size = float(size)
        self.setFont(QFont(family, size))

    def adopt_document_font(self, family: str, size: float):
        """Makes `family`/`size` the writing font of the document about to be
        loaded — its own stored font (4C1a-D1), or the new-document font.

        It runs just before setHtml()/setMarkdown() replace the document.
        The font must equal the stored <body> font before the HTML is read,
        or Qt writes the stored font onto every character as explicit
        formatting (bugs 29 and 35). Zoom is not involved: it lives in the
        layout's paint device, not in fonts (4C2a-D1)."""
        self._base_point_size = float(size)
        font = QFont(family)
        font.setPointSizeF(float(size))
        self.setFont(font)
        # The document's own default font too: setFont() does not reach it
        # when the widget's font is unchanged. Sizes Qt derives from it while
        # loading (a legacy Markdown heading's, 4C1b-D1) come from it.
        self.document().setDefaultFont(font)

    def base_font(self) -> QFont:
        """The real writing font at its SAVED size, with any active zoom
        factored out. Anything that bakes an explicit font into stored text
        (Clear Formatting, for one) must use this rather than self.font(),
        or a temporarily zoomed-in size would be written permanently into
        the document and survive zooming back out."""
        font = QFont(self.font())
        font.setPointSizeF(self._base_point_size)
        return font

    # ----------------------------------------------------------------- zoom
    # ---- view zoom ------------------------------------------------------
    #
    # Zoom is a VIEW property: it changes how big the document looks, never
    # what it stores, its undo history or its modified flag (FP-3).
    #
    # It works on the document's LAYOUT, not on the document: the layout is
    # given a paint device whose DPI is the screen's times the zoom factor,
    # so Qt lays out and draws every point size, margin and image that much
    # larger, as it would for a higher-resolution screen (4C2a-D1). Nothing
    # in the document changes. Earlier versions rewrote every character's
    # point size instead: each zoom change was an undoable edit (bug 42), a
    # size chosen while zoomed was lost on save, and the loop that restored
    # the sizes on save could crash (bug 48).
    def zoom_in(self):
        self.set_zoom_steps(self._zoom_steps + 1)

    def zoom_out(self):
        self.set_zoom_steps(self._zoom_steps - 1)

    def reset_zoom(self):
        self.set_zoom_steps(0)

    def set_zoom_steps(self, steps: int):
        """The single authoritative zoom entry point. Ctrl+wheel and the
        Zoom % control both come through here, so the two can never disagree
        about the current level."""
        steps = max(ZOOM_STEP_MIN, min(ZOOM_STEP_MAX, int(steps)))
        if steps == self._zoom_steps:
            return
        self._zoom_steps = steps
        self._apply_zoom()
        self.zoomChanged.emit(self.zoom_percent())

    def _screen_dpi(self) -> tuple:
        """The logical DPI the viewport is drawn at: what a 100% layout uses."""
        viewport = self.viewport()
        return float(viewport.logicalDpiX()), float(viewport.logicalDpiY())

    def _apply_zoom(self):
        """Points the layout at the paint device for the current zoom: the
        viewport itself at 100%, otherwise an image whose DPI is the screen's
        times the factor. Only the layout is told to lay out again; the
        document's text and formats are untouched."""
        layout = self.document().documentLayout()
        if self._zoom_steps == 0:
            self._zoom_device = None
            self._zoom_device_dpi = ()
            layout.setPaintDevice(self.viewport())
        else:
            factor = self.zoom_percent() / 100.0
            dpi_x, dpi_y = self._screen_dpi()
            device = QImage(1, 1, QImage.Format_ARGB32)
            device.setDotsPerMeterX(round(dpi_x * factor / 0.0254))
            device.setDotsPerMeterY(round(dpi_y * factor / 0.0254))
            self._zoom_device = device
            self._zoom_device_dpi = (dpi_x, dpi_y)
            layout.setPaintDevice(device)
        doc = self.document()
        doc.markContentsDirty(0, doc.characterCount())
        self.viewport().update()

    def paintEvent(self, event):
        # The window moved to another screen, or its screen's logical DPI
        # changed (4C2/AM-2): a zoomed layout is made again for the new DPI,
        # just after this paint. Checked here, where every such change ends
        # up, rather than through screen signals: connecting this widget's
        # own method to its window's screenChanged at show time made Qt apply
        # the stylesheet's font over the document's own font (measured in
        # 4C2a Step C). At 100% the viewport is the paint device and follows
        # by itself.
        if (self._zoom_steps and not self._zoom_refresh_pending
                and self._zoom_device_dpi != self._screen_dpi()):
            self._zoom_refresh_pending = True
            QTimer.singleShot(0, self, self._refresh_zoom_for_screen)
        super().paintEvent(event)
        if self.empty_state_text and self._holds_no_characters():
            self._paint_empty_state()

    def _holds_no_characters(self) -> bool:
        """When the empty-state text shows (4C2b-D7, 4C2/AM-24): while the
        document's text, apart from paragraph breaks, is empty — no letter,
        space, tab, image or any other character. So it shows on a new
        entry, on a blank page stored by an older version, and after only
        Enter has been pressed; one typed character of any kind hides it."""
        return not self.document().toPlainText().replace("\n", "").replace("\u2029", "")

    def _paint_empty_state(self):
        """The §13 text, drawn the way Qt draws a placeholder: in the
        placeholder colour Qt derives from the theme's text colour, inside the
        document margin, at the widget's own font — on the viewport, so it is
        never zoomed and never in the document."""
        painter = QPainter(self.viewport())
        painter.setPen(self.palette().color(QPalette.PlaceholderText))
        painter.setFont(self.font())
        margin = int(self.document().documentMargin())
        painter.drawText(self.viewport().rect().adjusted(margin, margin, -margin, -margin),
                         Qt.AlignTop | Qt.TextWordWrap, self.empty_state_text)
        painter.end()

    def _refresh_zoom_for_screen(self):
        self._zoom_refresh_pending = False
        if self._zoom_steps and self._zoom_device_dpi != self._screen_dpi():
            self._apply_zoom()

    def base_point_size(self) -> float:
        """The document's own default font size: what a stored document
        carries as its document default."""
        return self._base_point_size

    def zoom_percent(self) -> int:
        return 100 + self._zoom_steps * ZOOM_PERCENT_PER_STEP

    def wheelEvent(self, event):
        if event.modifiers() & Qt.ControlModifier:
            if event.angleDelta().y() > 0:
                self.zoom_in()
            else:
                self.zoom_out()
            event.accept()
            return
        super().wheelEvent(event)

    # ------------------------------------------------- bottom padding / typewriter scrolling
    #
    # By default, a QTextEdit can only ever scroll until the last line of
    # text is at the very bottom edge of the viewport — so the line you're
    # actively writing ends up pinned to the bottom edge of the screen the
    # moment the entry overflows one screenful, which is a cramped place to
    # stare at while writing. Two things fix that together: padding BELOW
    # the actual text (a blank margin added to the document itself, so
    # there's somewhere to scroll the last line UP to) and, while actively
    # typing, nudging the scroll position so the current line sits at the
    # vertical center of the viewport rather than wherever Qt's default
    # "just keep the cursor minimally visible" behavior would leave it.
    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_bottom_padding()

    def set_writing_position(self, position: str):
        """One of WRITING_POSITIONS. Anything unrecognized falls back to
        "free", so a hand-edited or future setting value can never leave the
        editor in a state that fights the user."""
        self._writing_position = (
            position if position in WRITING_POSITIONS else WRITING_POSITION_FREE
        )
        # The amount of scroll-past-end space depends on this setting — see
        # _update_bottom_padding().
        self._update_bottom_padding()

    def _apply_writing_position(self, event):
        """Nudges the view so the caret sits near the configured fraction of
        the viewport while typing.

        Only runs for typing and editing keys, never for navigation
        (arrows, Home/End, PageUp/Down) — deliberately scrolling somewhere
        because someone pressed Down would be fighting them, and manual
        scrolling must take priority (Part 17). It also only ever scrolls
        when the caret is actually off the target by more than a line, so
        ordinary typing within the comfortable band doesn't twitch the view
        on every keystroke.
        """
        if not (event.text() or event.key() in _EDIT_KEYS):
            return
        fraction = WRITING_POSITIONS.get(self._writing_position)
        if fraction is None:
            return
        viewport_height = self.viewport().height()
        if viewport_height <= 0:
            return
        target_y = viewport_height * fraction
        cursor_y = self.cursorRect().center().y()
        delta = cursor_y - target_y
        # A dead band of roughly one line: without it, every keystroke would
        # re-scroll by a pixel or two and the page would feel unsteady.
        if abs(delta) <= max(12, self.cursorRect().height()):
            return
        scrollbar = self.verticalScrollBar()
        scrollbar.setValue(scrollbar.value() + int(delta))

    def _update_bottom_padding(self):
        """Keeps room to scroll past the last line, roughly half the
        viewport's height, so the last line can always be scrolled up to
        the middle of the screen. Re-applied on every resize (the right
        amount depends on the current viewport height)."""
        # Half a viewport is enough for "free" and for keeping the last line
        # off the bottom edge. But a writing position that asks for the
        # active line HIGHER than the middle needs more space beneath it than
        # that: to sit the final line at one third of the viewport, two
        # thirds of a viewport has to exist below it. Without this, the
        # nudge in _apply_writing_position() simply runs out of scroll range
        # at the end of a document and the caret settles lower than asked —
        # a real interaction between scroll-past-end and writing position,
        # found by measuring where the caret actually landed.
        fraction = WRITING_POSITIONS.get(self._writing_position)
        needed = 0.5 if fraction is None else max(0.5, 1.0 - fraction)
        pad = max(0, int(self.viewport().height() * needed))
        if pad != self._scroll_pad:
            self._scroll_pad = pad
            self._set_scroll_range()

    def _extend_scroll_range(self, _minimum: int, maximum: int):
        """Qt has just set the scrollbar's range from the document's height:
        remember its maximum and add the scroll-past-end space. Qt bounds the
        scrollbar's value only after emitting this signal, against the
        extended range, so writing at the end never makes the view jump."""
        if self._extending_scroll:
            return
        self._qt_scroll_max = maximum
        self._set_scroll_range()

    def _set_scroll_range(self):
        """The scroll-past-end space is extra scrollbar range, outside the
        document (4C2a-D2). It used to be the root frame's bottom margin,
        and changing that margin on every resize or font change was an
        undoable edit (bug 38)."""
        bar = self.verticalScrollBar()
        self._extending_scroll = True
        try:
            bar.setRange(bar.minimum(), max(bar.minimum(), self._qt_scroll_max + self._scroll_pad))
        finally:
            self._extending_scroll = False

    def bottom_padding(self) -> float:
        """The scroll-past-end space, in pixels."""
        return self._scroll_pad

    # Round 21: this editor no longer forces the caret to any particular
    # vertical position while typing. Through round 20, _keep_cursor_centered()
    # (removed here) actively re-scrolled the view to pin the cursor's line to
    # the exact vertical middle of the viewport on every keystroke — a
    # "typewriter scrolling" effect that was explicitly asked for removal:
    # writing above or below the middle should stay exactly where you put it,
    # and a deliberate manual scroll should never get fought and snapped back.
    #
    # What replaces it is simply Qt's own default behavior for QTextEdit,
    # which was always running underneath the old forced-centering on top of
    # it: QTextCursor::ensureVisible()-style "soft following" — ordinary
    # typing/editing scrolls the view the MINIMUM amount needed to keep the
    # caret inside the visible viewport, and does nothing at all if the
    # caret is already visible. There is deliberately no custom code for
    # this anymore; removing the override is the fix. The blank space below
    # the last line to scroll into (so a long entry doesn't pin the current
    # line to the bottom edge) is a separate, independent mechanism —
    # _update_bottom_padding() below — and is unaffected by this change.

    # ---------------------------------------------------------------- find
    #
    # Ctrl+F opens a small find bar (built in RichEditor, not here) that
    # calls into this editor purely through QTextDocument.find() / setting
    # the text cursor + an ExtraSelection highlight — never anything that
    # inserts, removes, or reformats a single character of the document
    # itself, so searching can never modify the text (a hard requirement).
    def find_all_ranges(self, term: str, case_sensitive: bool = False) -> list[tuple[int, int]]:
        """Returns every non-overlapping (start, end) character position
        where `term` occurs, without moving the cursor or touching the
        document — used by RichEditor's find bar both to highlight every
        match and to report a match count."""
        if not term:
            return []
        doc = self.document()
        flags = QTextDocument.FindCaseSensitively if case_sensitive else QTextDocument.FindFlags()
        ranges = []
        cursor = QTextCursor(doc)
        while True:
            cursor = doc.find(term, cursor, flags)
            if cursor.isNull():
                break
            ranges.append((cursor.selectionStart(), cursor.selectionEnd()))
        return ranges

    # ------------------------------------------------------------ resources
    def loadResource(self, resource_type, name: QUrl):
        if resource_type == QTextDocument.ImageResource:
            relative = name.toString()
            file_path = get_attachments_dir() / relative
            image = QImage(str(file_path))
            if image.isNull():
                return image
            if image.width() > MAX_INLINE_IMAGE_WIDTH:
                image = image.scaledToWidth(MAX_INLINE_IMAGE_WIDTH, Qt.SmoothTransformation)
            return image
        return super().loadResource(resource_type, name)

    def _resolve_image_path(self, relative: str) -> Path:
        return get_attachments_dir() / relative

    @staticmethod
    def _normal_block_format() -> QTextBlockFormat:
        fmt = QTextBlockFormat()
        fmt.setHeadingLevel(0)
        return fmt

    def _reset_to_normal_style(self, cursor: QTextCursor):
        """Make the block the cursor is in plain body text again — used
        after Enter following a heading, and after programmatic inserts
        (photos), so headings don't 'leak' into whatever comes next, the
        way Word resets style after a heading paragraph."""
        cursor.setBlockFormat(self._normal_block_format())
        normal_char = QTextCharFormat()
        normal_char.setFontWeight(QFont.Normal)
        normal_char.setFontPointSize(self._base_point_size or 13)
        cursor.setCharFormat(normal_char)
        self.setCurrentCharFormat(normal_char)

    def keyPressEvent(self, event):
        cursor_before = self.textCursor()
        was_heading = cursor_before.blockFormat().headingLevel() > 0
        super().keyPressEvent(event)
        if was_heading and event.key() in (Qt.Key_Return, Qt.Key_Enter):
            self._reset_to_normal_style(self.textCursor())
        # Default is "free": no forced repositioning at all, just Qt's own
        # keep-the-caret-visible behaviour (round 21, spec Part 15/17). The
        # other writing positions are strictly opt-in — see
        # _apply_writing_position().
        if self._writing_position != WRITING_POSITION_FREE:
            self._apply_writing_position(event)

    # ---------------------------------------------------------- image insert
    def photo_folder(self) -> tuple:
        """(relative subdir, absolute folder) where photos added to this
        document are filed: by Insert Photo and by paste (4C2b-D4)."""
        subdir = self._current_relative_dir or "misc"
        return subdir, get_attachments_dir() / subdir

    def insert_photo(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "Insert Photo(s)", "", IMAGE_FILTER)
        if not paths:
            return
        subdir, dest_dir = self.photo_folder()
        dest_dir.mkdir(parents=True, exist_ok=True)
        cursor = self.textCursor()
        if not cursor.atBlockStart():
            cursor.insertBlock()
            self._reset_to_normal_style(cursor)
        for src in paths:
            src_path = Path(src)
            new_name = f"{uuid.uuid4().hex}{src_path.suffix.lower()}"
            dest_path = dest_dir / new_name
            try:
                shutil.copy2(src_path, dest_path)
            except OSError as e:
                QMessageBox.warning(self, "Couldn't add photo", f"{src_path.name}: {e}")
                continue
            relative_name = f"{subdir}/{new_name}"
            cursor.insertImage(relative_name)
            cursor.insertBlock()
            self._reset_to_normal_style(cursor)
        self.setTextCursor(cursor)
        self.setFocus()

    # --------------------------------------------------------------- paste
    # Ctrl+V, Edit → Paste and drag-and-drop all end here (4C2b-D1). The
    # source order is HTML, then an image alone, then plain text (D2); see
    # app/rich_paste.py for how HTML is mapped.
    def createMimeDataFromSelection(self):
        """Copy (and drag): Qt's own data, with the document's font named in
        the HTML, so a paste elsewhere shows the text in the font it had
        here (4C2b-D3)."""
        mime = super().createMimeDataFromSelection()
        if mime is None or not mime.hasHtml():
            return mime
        selection = self.textCursor()
        if False and (selection.hasSelection()   # AM-29 unfinished: disabled, see the handoff
                and self.document().findBlock(selection.selectionStart()).position()
                == selection.selectionStart()):
            # A selection from a paragraph's start carries that paragraph's
            # format (4C2/AM-29). Qt's own copy does not: it puts its
            # <!--StartFragment--> marker inside the first paragraph (Qt's HTML
            # reader then drops that paragraph's format), leaves the format
            # out, or adds an empty paragraph before a list item. So the copy
            # is written as a whole document of just the selection.
            mime.setHtml(self._selection_as_document().toHtml())
        else:
            mime.setHtml(rich_paste.with_document_font(mime.html(), self.document().defaultFont()))
        return mime

    def _selection_as_document(self) -> QTextDocument:
        """A copy of this document cut down to the selection, its first
        paragraph in that paragraph's own format and list."""
        source = self.document()
        start, end = self.textCursor().selectionStart(), self.textCursor().selectionEnd()
        first_format = source.findBlock(start).blockFormat()   # its list included (same object index)
        copy = source.clone(self)
        copy.setDefaultFont(source.defaultFont())
        cursor = QTextCursor(copy)
        cursor.setPosition(end)
        cursor.movePosition(QTextCursor.End, QTextCursor.KeepAnchor)
        cursor.removeSelectedText()
        if start:
            cursor.setPosition(0)
            cursor.setPosition(start, QTextCursor.KeepAnchor)
            cursor.removeSelectedText()
        QTextCursor(copy.begin()).setBlockFormat(first_format)
        return copy

    def canInsertFromMimeData(self, source) -> bool:
        return source.hasHtml() or source.hasImage() or source.hasText()

    def insertFromMimeData(self, source):
        if self.isReadOnly():
            return
        try:
            self._insert_mime(source)
        except Exception:                       # noqa: BLE001 — any error in a paste (4C2/AM-31)
            # Reading the pasted data failed before anything was inserted
            # (errors inside the insertion are handled in _insert_document):
            # the document is unchanged; say so and stay usable.
            traceback.print_exc()
            self._report_paste_failed()

    def _insert_mime(self, source):
        if source.hasHtml():
            images = rich_paste.ImageStore(self.photo_folder)
            pasted = rich_paste.document_from_html(source.html(), self.document().defaultFont(), images)
            self._insert_document(pasted)
        elif source.hasImage():
            image = source.imageData()
            if isinstance(image, QPixmap):
                image = image.toImage()
            relative = (rich_paste.ImageStore(self.photo_folder).save_image(image)
                        if isinstance(image, QImage) and not image.isNull() else None)
            if relative is not None:
                cursor = self.textCursor()
                with edit_block(cursor):
                    cursor.insertImage(relative)
                self.setTextCursor(cursor)
        elif source.hasText():
            self.insert_plain_text(source.text())
        self.ensureCursorVisible()

    def _insert_document(self, pasted: QTextDocument):
        """Inserts a pasted document at the caret as one undo step.

        Paragraph merge rule (4C2b-D1): the first and last pasted paragraphs
        merge into the paragraph pasted into and take its format, list
        membership included; whole pasted paragraphs keep their own. Qt's
        insertFragment gives the pasted-into paragraph's tail the format of
        the last pasted paragraph (a heading, a list item), so both ends are
        put back.

        Into an EMPTY paragraph there is nothing to merge with (4C2/AM-19):
        the first and last pasted paragraphs keep their own format and list,
        as every pasted paragraph does. Qt is not consistent there (it may
        apply the first paragraph's format or not, and adds an empty
        paragraph before a paste that starts with a list item), so both ends
        are set from the pasted document itself."""
        if pasted.isEmpty():
            return
        document = self.document()
        cursor = self.textCursor()
        undo_steps = document.availableUndoSteps()
        failed = False
        cursor.beginEditBlock()
        try:
            self._insert_document_in_block(cursor, pasted)
        except Exception:                       # noqa: BLE001 — reported below
            failed = True
            traceback.print_exc()
        finally:
            # Always closed (4C2/AM-27): an edit block left open makes the
            # editor stop reporting edits, and nothing typed is saved.
            cursor.endEditBlock()
        if failed:
            # The document exactly as before: the partial paste is undone
            # once, and cannot be redone.
            if document.availableUndoSteps() > undo_steps:
                document.undo()
            document.clearUndoRedoStacks(QTextDocument.RedoStack)
            self._report_paste_failed()
            return
        self.setTextCursor(cursor)

    def _insert_document_in_block(self, cursor: QTextCursor, pasted: QTextDocument):
        if cursor.hasSelection():
            cursor.removeSelectedText()
        # An empty paragraph that is not a list item (4C2/AM-30): an empty
        # list item keeps its list, so the merge rule applies there.
        target_empty = cursor.block().length() == 1 and cursor.block().textList() is None
        target_format = cursor.blockFormat()
        target_list = cursor.block().textList()
        first_block = cursor.blockNumber()
        cursor.insertFragment(QTextDocumentFragment(pasted))
        last_block = cursor.blockNumber()
        document = self.document()
        if target_empty:
            if (last_block - first_block + 1 == pasted.blockCount() + 1
                    and document.findBlockByNumber(first_block).length() == 1
                    and pasted.begin().length() > 1):
                extra = QTextCursor(document.findBlockByNumber(first_block))
                extra.movePosition(QTextCursor.NextBlock, QTextCursor.KeepAnchor)
                extra.removeSelectedText()
                last_block -= 1
            ends = {first_block: pasted.begin(), last_block: pasted.lastBlock()}
            for number, source in ends.items():
                self._give_block_format(number, source.blockFormat(),
                                        self._target_list_for(first_block, source, pasted))
        else:
            for number in {first_block, last_block}:
                self._give_block_format(number, target_format, target_list)

    def _report_paste_failed(self):
        window = self.window()
        if isinstance(window, QMainWindow) and window.statusBar() is not None:
            window.statusBar().showMessage("Paste failed", 8000)

    def _give_block_format(self, number: int, fmt: QTextBlockFormat, text_list):
        """Paragraph `number` takes `fmt` and belongs to `text_list` (a list
        of this document, a QTextListFormat for a new list, or None).

        The list is taken out of the format first (4C2/AM-27): a block that
        already belongs to `text_list` stays in it — never removed and added
        back, because removing the only item of a list makes Qt delete that
        list, and the list object would then be gone."""
        block = self.document().findBlockByNumber(number)
        current = block.textList()
        fmt = QTextBlockFormat(fmt)
        fmt.clearProperty(QTextFormat.ObjectIndex)
        cursor = QTextCursor(block)
        if (isinstance(text_list, QTextList) and current is not None
                and current.formatIndex() == text_list.formatIndex()):
            fmt.setObjectIndex(current.objectIndex())
            cursor.setBlockFormat(fmt)
            return
        if current is not None:
            current.remove(block)
        cursor.setBlockFormat(fmt)
        if isinstance(text_list, QTextListFormat):
            cursor.createList(text_list)
        elif text_list is not None:
            text_list.add(cursor.block())

    def _target_list_for(self, first_block: int, source, pasted: QTextDocument):
        """For an end paragraph of a paste into an empty paragraph: the list
        of this document it belongs to — the one its pasted neighbours from
        the same pasted list landed in — or the pasted list's format, for a
        new list; None outside a list."""
        source_list = source.textList()
        if source_list is None:
            return None
        other = pasted.begin()
        number = first_block
        while other.isValid():
            if other != source and other.textList() is not None \
                    and other.textList().formatIndex() == source_list.formatIndex():
                landed = self.document().findBlockByNumber(number).textList()
                if landed is not None:
                    return landed
            other = other.next()
            number += 1
        fmt = QTextListFormat()
        fmt.setStyle(source_list.format().style())
        fmt.setIndent(source_list.format().indent())
        return fmt

    def insert_plain_text(self, text: str):
        """The clipboard's text, in the caret's character format, as one
        undo step: the plain-text paste (4C2b-D2) and Paste as Plain Text
        (Ctrl+Shift+V, 4C2b-D6)."""
        if self.isReadOnly() or not text:
            return
        cursor = self.textCursor()
        with edit_block(cursor):
            cursor.insertText(text.replace("\r\n", "\n").replace("\r", "\n"))
        self.setTextCursor(cursor)
        self.ensureCursorVisible()

    def paste_plain(self):
        self.insert_plain_text(QApplication.clipboard().text())

    # ------------------------------------------------------------- linking
    def insert_link(self):
        cursor = self.textCursor()
        selected_text = cursor.selectedText()
        url, ok = QInputDialog.getText(self, "Insert Link", "URL:")
        if not ok or not url.strip():
            return
        url = url.strip()
        if not selected_text:
            text, ok2 = QInputDialog.getText(self, "Insert Link", "Link text:", text=url)
            if not ok2:
                return
            selected_text = text or url

        fmt = QTextCharFormat()
        fmt.setAnchor(True)
        fmt.setAnchorHref(url)
        fmt.setForeground(QColor("#3f8ede"))
        fmt.setFontUnderline(True)
        cursor.insertText(selected_text, fmt)

    def _anchor_at(self, pos: QPoint) -> str:
        cursor = self.cursorForPosition(pos)
        return cursor.charFormat().anchorHref()

    def mouseMoveEvent(self, event):
        anchor = self._anchor_at(event.pos()) or self._unlinked_date_at(event.pos())
        self.viewport().setCursor(Qt.PointingHandCursor if anchor else Qt.IBeamCursor)
        super().mouseMoveEvent(event)

    def _link_at(self, pos: QPoint) -> str:
        """The link under `pos`: a stored link, or a date typed since this
        entry was loaded, which is not a link in the live document (see
        "internal date links" below) but navigates exactly as one does."""
        anchor = self._anchor_at(pos)
        if not anchor:
            typed_date = self._unlinked_date_at(pos)
            if typed_date:
                anchor = date_links.link_href(typed_date)
        return anchor

    def mousePressEvent(self, event):
        # Where the press was and which link it was on: a release follows a
        # link only when it ends this same press as a click (bug 40).
        press_anchor = self._link_at(event.pos()) if event.button() == Qt.LeftButton else None
        super().mousePressEvent(event)
        # The selection as the press left it: a press inside a selection
        # keeps it (Qt's drag-and-drop of the selected text), any other
        # press clears it.
        cursor = self.textCursor()
        self._press = (None if press_anchor is None else
                       (event.pos(), press_anchor, cursor.selectionStart(), cursor.selectionEnd()))

    def _is_link_click(self, event, anchor: str) -> bool:
        """A click on `anchor`, not the end of a drag: the press was on the
        same link, the mouse moved less than the platform's drag distance,
        and the gesture selected nothing (bug 40, 4B-D7). A drag-selection
        that ends on a link only selects."""
        press = getattr(self, "_press", None)
        self._press = None
        if press is None or event.button() != Qt.LeftButton:
            return False
        press_pos, press_anchor, start, end = press
        moved = (event.pos() - press_pos).manhattanLength()
        cursor = self.textCursor()
        return (press_anchor == anchor and moved < QApplication.startDragDistance()
                and (cursor.selectionStart(), cursor.selectionEnd()) == (start, end))

    def mouseReleaseEvent(self, event):
        anchor = self._link_at(event.pos())
        if anchor and not self._is_link_click(event, anchor):
            anchor = ""
        if anchor:
            internal_date = date_links.parse_link(anchor)
            if internal_date:
                # Internal date links navigate on a PLAIN click, per the
                # spec's "clicking one should…". External links keep
                # requiring Ctrl+click (below) because opening a browser is
                # a bigger interruption to land on by accident, and because
                # that's the convention this editor already had. The
                # trade-off is that clicking directly on a date link moves
                # the caret nowhere — to edit the date text itself, place
                # the caret just beside it and use the arrow keys.
                self.dateLinkActivated.emit(internal_date)
                return
            if event.modifiers() & Qt.ControlModifier:
                QDesktopServices.openUrl(QUrl(anchor))
                return
        super().mouseReleaseEvent(event)

    # ------------------------------------------------- internal date links
    # Dates are linked only in the copy that is saved (link_dates_in, called
    # by RichEditor.save on export_document's clone), never in the live
    # document: linking there was an edit of its own, so after Ctrl+S one
    # Ctrl+Z undid the linking instead of the user's typing (bug 8, 4C1a-D3).
    # A date typed since the entry was loaded is therefore plain text on
    # screen until the next load; a plain click on it still navigates,
    # recognised here at click time.
    def _unlinked_date_at(self, pos: QPoint) -> str:
        """The ISO date of a written date under `pos` that is not (yet) a
        link in this document, or '' — only in editors that link dates."""
        if not self.recognise_dates:
            return ""
        cursor = self.cursorForPosition(pos)
        block = cursor.block()
        offset = cursor.position() - block.position()
        for start, end, iso in date_links.find_dates(block.text()):
            if start <= offset < end or (offset == end and offset > start):
                return iso
        return ""

    def mouseDoubleClickEvent(self, event):
        cursor = self.cursorForPosition(event.pos())
        char_format = cursor.charFormat()
        if char_format.isImageFormat():
            relative = char_format.toImageFormat().name()
            path = self._resolve_image_path(relative)
            if path.exists():
                dlg = ImageViewerDialog(path, self)
                dlg.exec()
                return
        super().mouseDoubleClickEvent(event)



# Qt's serialization of a non-default root frame: the whole body inside one
# table marked `-qt-table-type: root`. Every entry saved between round 22 and
# the fix in export_document() below was stored like this. Reading it back
# with setHtml() adds one empty paragraph whenever the first paragraph is
# empty, so load() unwraps it first. Only this exact Qt-generated shape —
# directly after <body>, closed directly before </body> — is touched; the
# paragraphs inside are passed to Qt unchanged.
_ROOT_FRAME_OPEN_RE = re.compile(
    r"(<body[^>]*>\s*)<table[^>]*-qt-table-type:\s*root[^>]*>\s*<tr>\s*<td[^>]*>", re.S)
_ROOT_FRAME_CLOSE_RE = re.compile(r"</td>\s*</tr>\s*</table>(\s*</body>)", re.S)


def unwrap_root_frame(html: str) -> str:
    """Stored HTML without Qt's root-frame table wrapper (see above).

    The wrapper only ever carries the root frame's margins — the document
    margin, plus, in rows saved between rounds 21 and 22, the leaked
    scroll-past-end padding — neither of which is the user's formatting.
    """
    if not html or "-qt-table-type" not in html:
        return html
    opening = _ROOT_FRAME_OPEN_RE.search(html)
    closings = list(_ROOT_FRAME_CLOSE_RE.finditer(html))
    if opening is None or not closings:
        return html
    closing = closings[-1]
    if closing.start() < opening.end():
        return html
    return (html[:opening.start()] + opening.group(1)
            + html[opening.end():closing.start()] + closing.group(1)
            + html[closing.end():])


def link_dates_in(doc: "QTextDocument") -> bool:
    """Applies journal://date/ links to every recognizable written date in
    `doc` that isn't already linked. Returns True if it changed anything.

    Called by RichEditor.save() on the copy that is stored (export_document's
    clone), never on the live document — see RichTextEditor's "internal date
    links" (bug 8). Idempotent: a range whose anchorHref already matches is
    skipped, so a document whose dates are all linked is left untouched.
    """
    pending: list[tuple[int, int, str]] = []
    block = doc.begin()
    while block.isValid():
        text = block.text()
        if text.strip():
            block_start = block.position()
            for start, end, iso in date_links.find_dates(text):
                probe = QTextCursor(doc)
                probe.setPosition(block_start + start)
                probe.setPosition(block_start + end, QTextCursor.KeepAnchor)
                if probe.charFormat().anchorHref() == date_links.link_href(iso):
                    continue
                pending.append((block_start + start, block_start + end, iso))
        block = block.next()
    if not pending:
        return False

    fmt = QTextCharFormat()
    fmt.setAnchor(True)
    fmt.setForeground(QColor("#3f8ede"))
    fmt.setFontUnderline(True)
    cursor = QTextCursor(doc)
    with edit_block(cursor):
        for start, end, iso in pending:
            fmt.setAnchorHref(date_links.link_href(iso))
            cursor.setPosition(start)
            cursor.setPosition(end, QTextCursor.KeepAnchor)
            cursor.mergeCharFormat(fmt)
    return True


def _settle_heading_sizes(doc: "QTextDocument", keep_size: bool):
    """Removes the size bump (QTextFormat.FontSizeAdjustment) Qt puts on the
    text of headings it reads back. With keep_size the bumped size is first
    written onto the text as an explicit point size, so it looks the same and
    survives the upgrade to HTML (legacy Markdown rows); without it the text
    keeps the size stored with it (HTML rows, bug 37). Headings only."""
    block = doc.begin()
    while block.isValid():
        if block.blockFormat().headingLevel() > 0:
            it = block.begin()
            while not it.atEnd():
                fragment = it.fragment()
                fmt = fragment.charFormat()
                if fragment.isValid() and fmt.hasProperty(QTextFormat.FontSizeAdjustment):
                    if keep_size:
                        fmt.setFontPointSize(fmt.font().pointSizeF())
                    fmt.clearProperty(QTextFormat.FontSizeAdjustment)
                    span = QTextCursor(doc)
                    span.setPosition(fragment.position())
                    span.setPosition(fragment.position() + fragment.length(), QTextCursor.KeepAnchor)
                    span.setCharFormat(fmt)
                it += 1
        block = block.next()


_FONT_PROPERTIES = (QTextFormat.FontFamilies, QTextFormat.FontFamily, QTextFormat.FontPointSize)


def _clear_font_formats(doc: "QTextDocument"):
    """Removes font family and size from every paragraph and character
    format of a BLANK document (4C1a-F1/AM-1), so what is typed into it
    inherits the document's default font. Never called on written text."""
    cursor = QTextCursor(doc)
    block = doc.begin()
    while block.isValid():
        block_format = block.charFormat()
        for prop in _FONT_PROPERTIES:
            block_format.clearProperty(prop)
        cursor.setPosition(block.position())
        cursor.setBlockCharFormat(block_format)
        it = block.begin()
        while not it.atEnd():
            fragment = it.fragment()
            if fragment.isValid():
                fmt = fragment.charFormat()
                for prop in _FONT_PROPERTIES:
                    fmt.clearProperty(prop)
                span = QTextCursor(doc)
                span.setPosition(fragment.position())
                span.setPosition(fragment.position() + fragment.length(), QTextCursor.KeepAnchor)
                span.setCharFormat(fmt)
            it += 1
        block = block.next()


# The document's own writing font, as Qt stores it in <body style="…">:
# font-family:'Georgia'; font-size:13pt (4C1a-D1).
_BODY_FONT_RE = re.compile(
    r"<body\b[^>]*\bstyle=\"[^\"]*font-family:'([^']*)';\s*font-size:(\d+(?:\.\d+)?)pt")


def stored_document_font(content: str):
    """(family, point size) of the writing font stored with a document, or
    None when it has none (legacy Markdown rows, empty documents)."""
    match = _BODY_FONT_RE.search(content or "")
    if not match:
        return None
    return match.group(1), float(match.group(2))


def export_document(text_edit) -> "QTextDocument":
    """A copy of the editor's document, normalized for storage.

    Saving used to do this in place: drop the view zoom, zero the
    scroll-past-end padding, serialize, then put both back. It produced the
    right bytes, but every save mutated the live document — which pushed
    entries onto the UNDO STACK and set the document's modified flag. The
    visible consequences were bad and were the same single cause:

      * Ctrl+S then Ctrl+Z undid the save's own invisible formatting churn
        instead of the user's last edit — with zoom active, six presses
        didn't get back to the text (measured, not assumed);
      * the document reported itself modified immediately after being
        saved, so "are there unsaved changes?" could never be answered.

    Cloning makes save a genuinely read-only operation: the normalization
    happens on a throwaway copy, and the live document — the user's undo
    history, their caret, their modified flag — is never touched.

    Zoom and the scroll-past-end space no longer touch the document at
    all (4C2a-D1, D2); the root frame's margin is still put back to the
    default here as a safeguard, so no view state can reach stored bytes.
    """
    document = text_edit.document().clone(text_edit)

    # The scroll-past-end padding lived on the root frame's bottom margin
    # until 4C2a. Keep the margin at the document's own default — NOT 0. Any root
    # frame format that differs from the default makes Qt wrap the whole
    # body in a `-qt-table-type: root` table when serializing, and Qt's own
    # HTML reader turns that wrapper back into one extra empty paragraph
    # whenever the document's first paragraph is empty. Setting 0 here was
    # therefore the source of the "ghost lines": an empty entry gained a
    # blank line on every save/reload, and so did any entry that began with
    # a blank line (measured 2026-09-23). With the default restored, Qt
    # writes a plain body and the round trip is exact.
    root_frame = document.rootFrame()
    frame_format = root_frame.frameFormat()
    default_margin = document.documentMargin()
    if frame_format.bottomMargin() != default_margin:
        frame_format.setBottomMargin(default_margin)
        root_frame.setFrameFormat(frame_format)

    default_font = QFont(document.defaultFont())
    default_font.setPointSizeF(max(1.0, text_edit.base_point_size()))
    document.setDefaultFont(default_font)

    return document


class RichEditor(QWidget):
    """RichTextEditor plus its formatting toolbar. This is the widget the
    rest of the app should embed — it exposes the same small API the old
    Markdown editor did (set_markdown / markdown / set_font / textChanged)
    so it drops in without ceremony.
    """
    textChanged = Signal()
    # Emitted when the user activates a journal://date/YYYY-MM-DD link. The
    # editor deliberately does NOT navigate itself — it has no idea what the
    # selected date is or who owns it. It reports the click and lets the
    # window that embeds it move the canonical SelectedDate.
    dateLinkActivated = Signal(str)

    def __init__(self, parent=None, read_only: bool = False, compact: bool = False,
                 link_dates: bool = False):
        """`compact` builds a deliberately reduced toolbar: the character
        basics plus lists, and nothing else. It exists for Reader's Notes,
        which is meant to be a lightweight companion area — duplicating the
        journal's full word-processor toolbar there would both crowd a narrow
        panel and imply the notes are a second journal, which they aren't.
        The underlying document, persistence and Ctrl+F are identical either
        way, so notes written in compact mode are still ordinary rich text."""
        super().__init__(parent)

        self.compact = compact
        self.link_dates = link_dates
        self.text_edit = RichTextEditor()
        self.text_edit.setReadOnly(read_only)
        self.text_edit.recognise_dates = link_dates and not read_only
        self.text_edit.dateLinkActivated.connect(self.dateLinkActivated.emit)
        # The font a new, empty document starts in (4C1a-D1): the writing-font
        # setting once set_font() has been called, otherwise the font this
        # editor was built with (the Reader's Notes editors never receive the
        # setting and keep the application font, 4C1a-D2).
        self._new_document_font = (self.text_edit.font().family(),
                                   self.text_edit.base_point_size())
        # The font of the document now in the editor (its stored font, or the
        # new-document font it started in) — what set_font() keeps it in.
        self._document_font = self._new_document_font

        self._find_ranges: list[tuple[int, int]] = []
        self._find_current_index = -1
        # This editor's command actions and the zoom buttons, whose keys and
        # tooltips follow the assigned hotkeys (4B-D5).
        self.command_actions: dict[str, QAction] = {}
        self._zoom_buttons: list[tuple[QAction, str]] = []
        self._find_shortcut: Optional[QShortcut] = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self.toolbar: Optional[QToolBar] = None          # row 1 (character formatting)
        self.paragraph_toolbar: Optional[QToolBar] = None  # row 2 (paragraph formatting)
        if not read_only:
            if compact:
                # Reader's Notes keeps a single short row — a second row of
                # paragraph controls would be exactly the duplication of the
                # journal's full toolbar the spec says to avoid there.
                self.toolbar = self._build_font_toolbar()
                layout.addWidget(self.toolbar)
            else:
                self.toolbar, self.paragraph_toolbar = self._build_toolbars()
                layout.addWidget(self.toolbar)
                layout.addWidget(self.paragraph_toolbar)

        # Find works even in a read-only preview (it never edits text), so
        # the bar is built unconditionally. In the main window, Find is the
        # window's one Edit → Find command (Ctrl+F), which opens the bar of
        # the editor in use (4A-D5). A read-only preview lives in a dialog
        # with no menu bar, so it keeps its own Ctrl+F, calling the same
        # show_find_bar.
        self.find_bar = self._build_find_bar()
        layout.addWidget(self.find_bar)
        layout.addWidget(self.text_edit)

        if read_only:
            self._find_shortcut = QShortcut(self.text_edit)
            self._find_shortcut.setContext(Qt.WidgetWithChildrenShortcut)
            self._find_shortcut.activated.connect(self.show_find_bar)
        elif compact:
            # Reader's Notes has no alignment buttons but has the alignment
            # keys (bug 12): the same commands, as actions of this editor
            # with no toolbar button.
            self.alignment_actions = {
                command_id: self._command_action(None, command_id, label,
                                                 lambda _c=False, f=flag: self._set_alignment(f))
                for command_id, label, flag in (
                    ("align_left", "Align Left", Qt.AlignLeft),
                    ("align_center", "Align Center", Qt.AlignHCenter),
                    ("align_right", "Align Right", Qt.AlignRight),
                    ("align_justify", "Justify", Qt.AlignJustify))}
        self._refresh_command_keys()
        # A method of this widget, so Qt drops the connection with it.
        commands.notifier.changed.connect(self._refresh_command_keys)

        self.text_edit.textChanged.connect(self.textChanged.emit)
        self.text_edit.cursorPositionChanged.connect(self._sync_toolbar_state)
        self.text_edit.zoomChanged.connect(self._on_editor_zoom_changed)

    # ------------------------------------------------------------- toolbar
    #
    # A real QToolBar rather than a plain row of buttons — on purpose. This
    # editor's toolbar has grown over several rounds (font controls,
    # headings, bold/italic/underline, lists, quote, link, photo, and now
    # text color + indent/outdent below), and a QHBoxLayout of fixed-size
    # widgets can only ever get as narrow as the sum of all of their
    # minimum widths — which, in the three-pane Daily Journal layout,
    # silently became a floor on how far the splitter could shrink the
    # writing pane, well before anything actually looked cramped. A
    # QToolBar's minimum width is just enough for its "»" overflow button —
    # everything that doesn't fit collapses into that overflow menu instead
    # of forcing the whole bar (and the pane around it) to stay wide, so
    # the pane can now be resized as narrow as any other pane.
    def _build_toolbars(self) -> tuple:
        """Two logical rows instead of one long one (spec Part 7).

        Row 1 is character formatting, row 2 is paragraph/document
        formatting — the split follows what the controls actually do, which
        is also the split the user thinks in. Two rows is what makes the
        numeric spacing fields fit at their true size: cramming them into a
        single row was why they were being clipped, and widening the whole
        pane to compensate was explicitly ruled out.

        Both rows are still real QToolBars, so each keeps the overflow ("»")
        behaviour that lets the writing pane be dragged narrow — the reason
        this became a QToolBar in the first place.
        """
        row1 = self._build_font_toolbar()
        row2 = self._build_paragraph_toolbar()
        return row1, row2

    def _build_font_toolbar(self) -> QToolBar:
        bar = QToolBar()
        bar.setFloatable(False)
        bar.setMovable(False)
        bar.setToolButtonStyle(Qt.ToolButtonTextOnly)  # every action here is a text/emoji
        # label, not an icon — keeps buttons compact instead of reserving icon space

        # ---- Font group: everything that formats CHARACTERS (round 21
        # groups the toolbar conceptually into Font vs. Paragraph, without
        # adding visible section chrome that would make one already-long
        # toolbar row taller/busier — the grouping is in the ordering and
        # in this comment, not in extra widgets).
        #
        # Writing font (family + size) lives right here, next to Bold/
        # Italic/etc. — and works exactly like Bold/Italic too: select some
        # text and change either one to restyle just that selection (one
        # word at size 20, the rest at whatever they already were); with
        # nothing selected, it sets what you're about to type next. There's
        # also a separate "Default writing font" in Settings — that's the
        # starting size/family for brand-new entries and for any text you
        # haven't customized individually; it never overrides a selection
        # you've already resized here.
        # Elides instead of clipping, and its cap follows the application
        # font: a flat 150px cap fit "DejaVu Serif" at 10pt and showed
        # "ejaVu Serif" at 18pt, with the text scrolled sideways inside the
        # box rather than truncated — which reads as a broken control, not
        # as a narrow one. refresh_control_sizes() re-applies the cap when
        # the application font changes.
        self.family_combo = make_shrinkable_combo(QFontComboBox(), visible_chars=8)
        self.family_combo.setMaximumWidth(font_scaled(150))
        self.family_combo.setToolTip("Font (select text to change just that text)")
        self.family_combo.currentFontChanged.connect(self._on_family_control_changed)
        bar.addWidget(self.family_combo)

        self.size_spin = QSpinBox()
        self.size_spin.setRange(8, 72)
        self.size_spin.setToolTip("Font size (select text to change just that text)")
        self.size_spin.valueChanged.connect(self._on_size_control_changed)
        bar.addWidget(self.size_spin)

        self.heading_combo = QComboBox()
        self.heading_combo.addItems(["Normal", "Heading 1", "Heading 2", "Heading 3"])
        self.heading_combo.currentIndexChanged.connect(self._apply_heading)
        bar.addWidget(self.heading_combo)

        bar.addSeparator()

        self.bold_btn = self._command_action(bar, "bold", "B", self._toggle_bold, checkable=True)
        self.italic_btn = self._command_action(bar, "italic", "I", self._toggle_italic, checkable=True)
        self.underline_btn = self._command_action(bar, "underline", "U", self._toggle_underline,
                                                  checkable=True)
        self.strike_btn = self._command_action(bar, "strikethrough", "S̶", self._toggle_strikethrough,
                                               checkable=True)
        self.super_btn = self._command_action(bar, "superscript", "x²", self._toggle_superscript,
                                              checkable=True)
        self.sub_btn = self._command_action(bar, "subscript", "x₂", self._toggle_subscript,
                                            checkable=True)

        if self.compact:
            # Reader's Notes stops here: bold/italic/underline/strike/super/
            # sub and lists — enough to write a readable definition
            # list, without a second copy of the journal's paragraph
            # machinery. Everything omitted still ROUND-TRIPS correctly if it
            # arrives by paste or from another editor; it just isn't offered
            # as a control here.
            bar.addSeparator()
            self._command_action(bar, "bullet_list", "•", self._toggle_bullet_list)
            self._command_action(bar, "numbered_list", "1.", self._toggle_numbered_list)
            return bar

        bar.addSeparator()

        self._command_action(bar, "text_color", "🎨", self._pick_text_color,
                             menu=self._build_color_menu())
        self._command_action(bar, "highlight", "🖍", self._pick_highlight_color,
                             menu=self._build_highlight_menu())
        self._command_action(bar, "clear_formatting", "✧", self._clear_formatting)

        # No Find button: Find is Edit → Find (Ctrl+F) and needs no
        # permanent toolbar space (Master Spec §51.2, 4A-D5).
        bar.addSeparator()
        self._build_zoom_controls(bar)
        return bar

    def _build_paragraph_toolbar(self) -> QToolBar:
        bar = QToolBar()
        bar.setFloatable(False)
        bar.setMovable(False)
        bar.setToolButtonStyle(Qt.ToolButtonTextOnly)

        # ---- Paragraph group: everything that formats whole paragraphs
        # (alignment, line spacing, spacing before/after, indent, lists,
        # quote) — applied via _each_selected_block() to every paragraph
        # the selection touches, the same pattern indent/outdent already
        # established.
        # Order (Master Spec §14.1, 4C2b-D8): line spacing and paragraph
        # spacing, then alignment, then indent, lists and quote, then insert.
        self.line_spacing_combo = QComboBox()
        self.line_spacing_combo.setToolTip("Line spacing (applies to the whole paragraph)")
        for label, _pct in self.LINE_SPACING_PRESETS:
            self.line_spacing_combo.addItem(label)
        self.line_spacing_combo.currentIndexChanged.connect(self._on_line_spacing_changed)
        bar.addWidget(self.line_spacing_combo)

        self.space_before_spin = self._build_spacing_spin(
            "Space before paragraph", self._on_space_before_changed)
        bar.addWidget(QLabel("¶↑"))
        bar.addWidget(self.space_before_spin)

        self.space_after_spin = self._build_spacing_spin(
            "Space after paragraph", self._on_space_after_changed)
        bar.addWidget(QLabel("¶↓"))
        bar.addWidget(self.space_after_spin)

        bar.addSeparator()

        self.align_left_btn = self._command_action(bar, "align_left", "⟸",
                                                   lambda: self._set_alignment(Qt.AlignLeft), checkable=True)
        self.align_center_btn = self._command_action(bar, "align_center", "⟺",
                                                     lambda: self._set_alignment(Qt.AlignHCenter), checkable=True)
        self.align_right_btn = self._command_action(bar, "align_right", "⟹",
                                                    lambda: self._set_alignment(Qt.AlignRight), checkable=True)
        self.align_justify_btn = self._command_action(bar, "align_justify", "☰",
                                                      lambda: self._set_alignment(Qt.AlignJustify), checkable=True)
        self._alignment_group = QActionGroup(self)
        self._alignment_group.setExclusive(True)
        for btn in (self.align_left_btn, self.align_center_btn, self.align_right_btn, self.align_justify_btn):
            self._alignment_group.addAction(btn)

        bar.addSeparator()

        self._command_action(bar, "indent", "→|", self._indent)
        self._command_action(bar, "outdent", "|←", self._outdent)
        self._command_action(bar, "bullet_list", "•", self._toggle_bullet_list)
        self._command_action(bar, "numbered_list", "1.", self._toggle_numbered_list)
        self._command_action(bar, "quote", "❝", self._toggle_quote)

        bar.addSeparator()

        # ---- Insert group
        self._command_action(bar, "insert_link", "🔗", self.text_edit.insert_link)
        self._command_action(bar, "insert_photo", "🖼", self.text_edit.insert_photo)

        # The shortcuts are carried by the toolbar actions themselves
        # (_command_action); the zoom keys belong to the window's View
        # commands, which act on the editor in use (4A-D3, 4A-D6).
        return bar

    def _tool_action(self, bar: QToolBar, label, tooltip, handler, checkable=False, menu=None) -> QAction:
        action = QAction(label, bar)
        action.setToolTip(tooltip)
        action.setCheckable(checkable)
        action.triggered.connect(handler)
        bar.addAction(action)
        if menu is not None:
            # A small "▾"-style popup (right-click, or the widget Qt builds
            # for the action) offering related choices beyond the single
            # click action — used for Text color's "Remove color" option.
            tb = bar.widgetForAction(action)
            if isinstance(tb, QToolButton):
                tb.setMenu(menu)
                tb.setPopupMode(QToolButton.MenuButtonPopup)
        return action

    def _command_action(self, bar: Optional[QToolBar], command_id: str, label, handler,
                        checkable=False, menu=None) -> QAction:
        """A toolbar button that is also its command's shortcut — one QAction
        for both routes (Master Spec §51.3, 4A-D3). Its tooltip and key come
        from the command table (app/commands.py) and follow the assigned
        hotkeys (_refresh_command_keys, 4B-D5). The action is added to this
        editor as well as to the toolbar, so the key works wherever the focus
        is inside this editor (and only there: two editors on screen at once,
        such as the journal and its Reader's Notes, never compete for it).
        With no toolbar (`bar` None) it is a key without a button."""
        if bar is None:
            action = QAction(label, self)
            action.setCheckable(checkable)
            action.triggered.connect(handler)
        else:
            action = self._tool_action(bar, label, commands.tooltip(command_id), handler,
                                       checkable, menu)
        action.setShortcutContext(Qt.WidgetWithChildrenShortcut)
        self.addAction(action)
        self.command_actions[command_id] = action
        return action

    def _refresh_command_keys(self):
        """Puts the assigned keys on this editor's actions and in its
        tooltips (at build, and whenever the hotkeys change, 4B-D5)."""
        for command_id, action in self.command_actions.items():
            action.setShortcuts(commands.registered_sequences(command_id))
            action.setToolTip(commands.tooltip(command_id))
        for action, command_id in self._zoom_buttons:
            action.setToolTip(commands.tooltip(command_id))
        if self._find_shortcut is not None:
            self._find_shortcut.setKeys(commands.registered_sequences("find"))

    SPACING_MAX_PT = 72.0

    def _build_spacing_spin(self, tooltip: str, on_change) -> QDoubleSpinBox:
        """A paragraph-spacing field sized to its own widest legal value.

        The previous version capped these at 70px while the widest value
        ("72.00 pt") needs 78px, so the text was clipped — the reported
        symptom. Rather than guessing a bigger number, the width is measured:
        the box is asked for its own sizeHint with the maximum value loaded,
        and that becomes its minimum. One decimal instead of two, because
        paragraph spacing is never specified to a hundredth of a point and
        the extra digit was pure width.
        """
        # Whole pixels (4C1b, bugs 33 and Q5): Qt's paragraph margins are
        # pixels, stored as `margin-…:12px`, and Qt reads a fractional value
        # back rounded, so a fraction could not survive a reload.
        spin = QDoubleSpinBox()
        spin.setRange(0, self.SPACING_MAX_PT)
        spin.setDecimals(0)
        spin.setSingleStep(2)
        spin.setSuffix(" px")
        spin.setToolTip(tooltip)
        spin.setKeyboardTracking(False)  # don't apply half-typed values
        spin.setValue(self.SPACING_MAX_PT)
        spin.setMinimumWidth(spin.sizeHint().width())
        spin.setValue(0)
        spin.valueChanged.connect(on_change)
        return spin

    def _build_zoom_controls(self, bar: QToolBar):
        """Zoom is a temporary, view-only magnification of the writing text —
        separate from the writing font size, and never saved with the entry.

        The percentage is a real editable control rather than a label, and it
        shares one state with Ctrl+wheel: the editor owns the zoom level and
        emits zoomChanged, this box reflects it, and typing into this box
        drives the editor. Signals are blocked on the programmatic path so
        the two cannot ping-pong."""
        # These buttons zoom this editor through the same functions as the
        # View menu's Zoom commands; their tooltips show those commands' keys.
        self._zoom_buttons.append(
            (self._tool_action(bar, "−", commands.tooltip("zoom_out"), self._zoom_out), "zoom_out"))

        self.zoom_spin = QSpinBox()
        self.zoom_spin.setRange(100 + ZOOM_STEP_MIN * ZOOM_PERCENT_PER_STEP,
                                 100 + ZOOM_STEP_MAX * ZOOM_PERCENT_PER_STEP)
        self.zoom_spin.setSingleStep(ZOOM_PERCENT_PER_STEP)
        self.zoom_spin.setSuffix("%")
        self.zoom_spin.setKeyboardTracking(False)
        self.zoom_spin.setToolTip(
            "View zoom — magnifies the text on screen only. It never changes "
            "the font sizes stored in your entry. Ctrl+scroll does the same thing."
        )
        self.zoom_spin.setValue(100 + ZOOM_STEP_MAX * ZOOM_PERCENT_PER_STEP)
        self.zoom_spin.setMinimumWidth(self.zoom_spin.sizeHint().width())
        self.zoom_spin.setValue(100)
        self.zoom_spin.valueChanged.connect(self._on_zoom_spin_changed)
        bar.addWidget(self.zoom_spin)

        self._zoom_buttons.append(
            (self._tool_action(bar, "+", commands.tooltip("zoom_in"), self._zoom_in), "zoom_in"))
        self._zoom_buttons.append(
            (self._tool_action(bar, "⟲", commands.tooltip("zoom_reset"), self._zoom_reset),
             "zoom_reset"))

    def _on_zoom_spin_changed(self, percent: int):
        steps = round((percent - 100) / ZOOM_PERCENT_PER_STEP)
        self.text_edit.set_zoom_steps(steps)

    def _on_editor_zoom_changed(self, percent: int):
        """The editor changed zoom (Ctrl+wheel, a shortcut, or a reset) —
        reflect it without driving the editor back."""
        if not hasattr(self, "zoom_spin"):
            return
        blocked = self.zoom_spin.blockSignals(True)
        self.zoom_spin.setValue(percent)
        self.zoom_spin.blockSignals(blocked)

    def _build_color_menu(self) -> QMenu:
        menu = QMenu(self)
        menu.addAction("Choose Color…", self._pick_text_color)
        menu.addAction("Remove Color (match surrounding text)", self._clear_text_color)
        return menu

    HIGHLIGHT_PRESETS = [
        ("Yellow", "#ffe066"),
        ("Green", "#c3f0ca"),
        ("Blue", "#cfe4ff"),
        ("Pink", "#ffd6e7"),
        ("Orange", "#ffd8a8"),
    ]

    def _build_highlight_menu(self) -> QMenu:
        """Preset swatches plus a full picker. Presets exist because
        highlighting is overwhelmingly a "mark this passage" action where any
        of a handful of pale colors will do, and making the common case one
        click rather than a modal color dialog is the difference between the
        control being used and being ignored."""
        menu = QMenu(self)
        for label, hex_value in self.HIGHLIGHT_PRESETS:
            menu.addAction(label, lambda checked=False, c=hex_value: self._apply_highlight(QColor(c)))
        menu.addSeparator()
        menu.addAction("Choose Color…", self._pick_highlight_color)
        menu.addAction("Remove Highlight", self._clear_highlight)
        return menu

    # -------------------------------------------------------------- state
    def _sync_toolbar_state(self):
        # A read-only editor (version and recovery previews) has no toolbar
        # to keep in step — moving the cursor in one raised AttributeError.
        if not hasattr(self, "bold_btn"):
            return
        fmt = self.text_edit.textCursor().charFormat()
        self.bold_btn.blockSignals(True)
        self.bold_btn.setChecked(fmt.fontWeight() >= QFont.Bold)
        self.bold_btn.blockSignals(False)
        self.italic_btn.blockSignals(True)
        self.italic_btn.setChecked(fmt.fontItalic())
        self.italic_btn.blockSignals(False)
        self.underline_btn.blockSignals(True)
        self.underline_btn.setChecked(fmt.fontUnderline())
        self.underline_btn.blockSignals(False)
        if hasattr(self, "strike_btn"):
            self.strike_btn.blockSignals(True)
            self.strike_btn.setChecked(fmt.fontStrikeOut())
            self.strike_btn.blockSignals(False)
            self.super_btn.blockSignals(True)
            self.super_btn.setChecked(fmt.verticalAlignment() == QTextCharFormat.AlignSuperScript)
            self.super_btn.blockSignals(False)
            self.sub_btn.blockSignals(True)
            self.sub_btn.setChecked(fmt.verticalAlignment() == QTextCharFormat.AlignSubScript)
            self.sub_btn.blockSignals(False)

        block_fmt = self.text_edit.textCursor().blockFormat()
        level = block_fmt.headingLevel()
        self.heading_combo.blockSignals(True)
        self.heading_combo.setCurrentIndex(level if 0 <= level <= 3 else 0)
        self.heading_combo.blockSignals(False)

        if hasattr(self, "align_left_btn"):
            alignment = block_fmt.alignment()
            # Qt.AlignLeft is 0 (no bits set) under the hood, which is also
            # what an alignment mask that only carries vertical flags looks
            # like — masking to just the horizontal bits before comparing
            # is what makes "no explicit alignment yet" reliably read as
            # "Left" instead of matching nothing.
            horizontal = alignment & Qt.AlignHorizontal_Mask
            for btn, flag in (
                (self.align_left_btn, Qt.AlignLeft), (self.align_center_btn, Qt.AlignHCenter),
                (self.align_right_btn, Qt.AlignRight), (self.align_justify_btn, Qt.AlignJustify),
            ):
                btn.blockSignals(True)
                btn.setChecked(horizontal == flag)
                btn.blockSignals(False)

            line_height = block_fmt.lineHeight()
            closest_index = min(
                range(len(self.LINE_SPACING_PRESETS)),
                key=lambda i: abs(self.LINE_SPACING_PRESETS[i][1] - line_height),
            ) if line_height > 0 else 0
            self.line_spacing_combo.blockSignals(True)
            self.line_spacing_combo.setCurrentIndex(closest_index)
            self.line_spacing_combo.blockSignals(False)

            self.space_before_spin.blockSignals(True)
            self.space_before_spin.setValue(block_fmt.topMargin())
            self.space_before_spin.blockSignals(False)
            self.space_after_spin.blockSignals(True)
            self.space_after_spin.setValue(block_fmt.bottomMargin())
            self.space_after_spin.blockSignals(False)

        if hasattr(self, "family_combo"):
            # A selection with no explicit override (fontPointSize()==0, or
            # empty fontFamilies()) falls back to the document's base/
            # default font, not to 0 or a blank combo — matching what's
            # actually rendered at the cursor.
            size = fmt.fontPointSize()
            if size <= 0:
                size = self.text_edit._base_point_size
            self.size_spin.blockSignals(True)
            self.size_spin.setValue(int(round(size)))
            self.size_spin.blockSignals(False)

            families = fmt.fontFamilies()
            family = families[0] if families else self.text_edit.font().family()
            self.family_combo.blockSignals(True)
            self.family_combo.setCurrentFont(QFont(family))
            self.family_combo.blockSignals(False)

    # ------------------------------------------------------- writing font
    def _on_family_control_changed(self, qfont: QFont):
        """Applies to the current selection only (like Bold/Italic) — or to
        whatever's typed next if nothing is selected. Does NOT change the
        saved default font; that's set_font()/Settings' doing."""
        fmt = QTextCharFormat()
        fmt.setFontFamilies([qfont.family()])
        self.text_edit.mergeCurrentCharFormat(fmt)

    def _on_size_control_changed(self, size: int):
        """Applies to the current selection only (like Bold/Italic) — or to
        whatever's typed next if nothing is selected. Does NOT change the
        saved default font; that's set_font()/Settings' doing."""
        fmt = QTextCharFormat()
        fmt.setFontPointSize(size)
        self.text_edit.mergeCurrentCharFormat(fmt)

    # -------------------------------------------------------------- zoom
    # Zoom is owned by the editor (see RichTextEditor.set_zoom_steps). These
    # just ask it to change; the displayed percentage updates from its
    # zoomChanged signal, so Ctrl+wheel, the buttons, the View menu (and its
    # keys) and the percentage box can never disagree about the current level.
    def _zoom_in(self):
        self.text_edit.zoom_in()

    def _zoom_out(self):
        self.text_edit.zoom_out()

    def _zoom_reset(self):
        self.text_edit.reset_zoom()

    def _update_zoom_label(self):
        self._on_editor_zoom_changed(self.text_edit.zoom_percent())

    # ----------------------------------------------------------- toggling
    def _toggle_bold(self):
        is_bold = self.text_edit.textCursor().charFormat().fontWeight() >= QFont.Bold
        fmt = QTextCharFormat()
        fmt.setFontWeight(QFont.Normal if is_bold else QFont.Bold)
        self.text_edit.mergeCurrentCharFormat(fmt)

    def _toggle_italic(self):
        is_italic = self.text_edit.textCursor().charFormat().fontItalic()
        fmt = QTextCharFormat()
        fmt.setFontItalic(not is_italic)
        self.text_edit.mergeCurrentCharFormat(fmt)

    def _toggle_underline(self):
        is_underline = self.text_edit.textCursor().charFormat().fontUnderline()
        fmt = QTextCharFormat()
        fmt.setFontUnderline(not is_underline)
        self.text_edit.mergeCurrentCharFormat(fmt)

    def _toggle_strikethrough(self):
        is_struck = self.text_edit.textCursor().charFormat().fontStrikeOut()
        fmt = QTextCharFormat()
        fmt.setFontStrikeOut(not is_struck)
        self.text_edit.mergeCurrentCharFormat(fmt)

    def _toggle_superscript(self):
        """Superscript and subscript are mutually exclusive by construction
        — QTextCharFormat.verticalAlignment() is a single-valued property,
        not two independent flags — so turning one on always implicitly
        turns the other off; there's no separate bookkeeping needed for
        that here, only for the toolbar buttons' own checked state (see
        _sync_toolbar_state)."""
        current = self.text_edit.textCursor().charFormat().verticalAlignment()
        fmt = QTextCharFormat()
        fmt.setVerticalAlignment(
            QTextCharFormat.AlignNormal if current == QTextCharFormat.AlignSuperScript
            else QTextCharFormat.AlignSuperScript
        )
        self.text_edit.mergeCurrentCharFormat(fmt)

    def _toggle_subscript(self):
        current = self.text_edit.textCursor().charFormat().verticalAlignment()
        fmt = QTextCharFormat()
        fmt.setVerticalAlignment(
            QTextCharFormat.AlignNormal if current == QTextCharFormat.AlignSubScript
            else QTextCharFormat.AlignSubScript
        )
        self.text_edit.mergeCurrentCharFormat(fmt)

    def _apply_heading(self, index: int):
        cursor = self.text_edit.textCursor()
        with edit_block(cursor):
            block_fmt = QTextBlockFormat()
            block_fmt.setHeadingLevel(index)
            cursor.mergeBlockFormat(block_fmt)

            # headingLevel alone drives Markdown export correctly, but doesn't
            # reliably restyle already-typed text in every Qt version — set the
            # visible size/weight for this block directly too, so toggling a
            # heading looks right immediately, not just after a save/reload.
            sizes = {0: None, 1: 20, 2: 16, 3: 13}
            line_cursor = QTextCursor(cursor)
            line_cursor.select(QTextCursor.LineUnderCursor)
            char_fmt = QTextCharFormat()
            char_fmt.setFontWeight(QFont.Normal if index == 0 else QFont.Bold)
            if sizes[index] is not None:
                char_fmt.setFontPointSize(sizes[index])
            else:
                char_fmt.setFontPointSize(self.text_edit._base_point_size or 13)
            line_cursor.mergeCharFormat(char_fmt)
        self.text_edit.setTextCursor(cursor)

    def _toggle_bullet_list(self):
        cursor = self.text_edit.textCursor()
        current_list = cursor.currentList()
        if current_list and current_list.format().style() == QTextListFormat.ListDisc:
            self._remove_list(cursor)
        else:
            cursor.createList(QTextListFormat.ListDisc)

    def _toggle_numbered_list(self):
        cursor = self.text_edit.textCursor()
        current_list = cursor.currentList()
        if current_list and current_list.format().style() == QTextListFormat.ListDecimal:
            self._remove_list(cursor)
        else:
            cursor.createList(QTextListFormat.ListDecimal)

    def _remove_list(self, cursor: QTextCursor):
        block_fmt = cursor.blockFormat()
        block_fmt.setIndent(0)
        cursor.setBlockFormat(block_fmt)
        current_list = cursor.currentList()
        if current_list:
            current_list.remove(cursor.block())

    def _toggle_quote(self):
        cursor = self.text_edit.textCursor()
        block_fmt = cursor.blockFormat()
        is_quote = block_fmt.leftMargin() > 0
        block_fmt.setLeftMargin(0 if is_quote else 24)
        block_fmt.setRightMargin(0 if is_quote else 24)
        cursor.mergeBlockFormat(block_fmt)

    # ------------------------------------------------------------- color
    def _pick_text_color(self):
        """Colors the current selection (or, with nothing selected, what's
        about to be typed next) — the same selection-scoped mechanism as
        Bold/Italic. Also reachable via the color button's dropdown
        ("Choose Color…"), alongside "Remove Color" below — useful for
        toning down or removing the coloured label on an inserted block,
        or any other coloured text, without having to retype it."""
        cursor = self.text_edit.textCursor()
        current = cursor.charFormat().foreground().color()
        if not current.isValid():
            current = self.text_edit.palette().color(self.text_edit.foregroundRole())
        chosen = QColorDialog.getColor(current, self, "Text Color")
        if not chosen.isValid():
            return
        fmt = QTextCharFormat()
        fmt.setForeground(chosen)
        self.text_edit.mergeCurrentCharFormat(fmt)

    def _clear_text_color(self):
        """Resets the selection's text color back to whatever plain text
        around it uses — there's no real Qt notion of "no color set" to
        revert to once a color has been explicitly applied, so this
        explicitly reapplies the editor's normal text color instead, which
        has the same visible effect."""
        fmt = QTextCharFormat()
        fmt.setForeground(self.text_edit.palette().color(self.text_edit.foregroundRole()))
        self.text_edit.mergeCurrentCharFormat(fmt)

    def _apply_highlight(self, color: QColor):
        """Highlight is the character format's BACKGROUND brush — Qt's own
        native mechanism for it, which is why it round-trips through
        toHtml()/setHtml() as an ordinary background-color style and survives
        export to the static HTML archive unchanged (verified directly)."""
        fmt = QTextCharFormat()
        fmt.setBackground(color)
        self.text_edit.mergeCurrentCharFormat(fmt)

    def _pick_highlight_color(self):
        cursor = self.text_edit.textCursor()
        current = cursor.charFormat().background().color()
        if not current.isValid():
            current = QColor(self.HIGHLIGHT_PRESETS[0][1])
        chosen = QColorDialog.getColor(current, self, "Highlight Color")
        if chosen.isValid():
            self._apply_highlight(chosen)

    def _clear_highlight(self):
        """Clears the background back to transparent.

        `setBackground(Qt.transparent)` rather than an empty QBrush: merging
        a format whose background property was never SET leaves the existing
        background untouched (merge only applies properties that are present),
        so an empty format would silently do nothing here."""
        fmt = QTextCharFormat()
        fmt.setBackground(QColor(Qt.transparent))
        self.text_edit.mergeCurrentCharFormat(fmt)

    def _clear_formatting(self):
        """Strips character formatting from the selection, keeping the text.

        Deliberately character-level only: paragraph properties (alignment,
        line spacing, spacing before/after, indentation, list membership)
        are left alone, because "clear formatting" in every word processor
        means "make this text look like plain body text", not "un-indent my
        list and re-left-align the paragraph I just centered". Those have
        their own controls.

        Applied by REPLACING the char format rather than merging one — a
        merge can only set properties, never unset them, so merging could
        never remove an existing bold/color/highlight. The replacement
        deliberately carries the editor's current default font family and
        size so cleared text matches surrounding body text rather than
        dropping to whatever Qt's built-in default happens to be.
        """
        cursor = self.text_edit.textCursor()
        fmt = QTextCharFormat()
        fmt.setFont(self.text_edit.base_font())
        fmt.setForeground(self.text_edit.palette().color(self.text_edit.foregroundRole()))
        fmt.setBackground(QColor(Qt.transparent))
        if cursor.hasSelection():
            cursor.setCharFormat(fmt)
        else:
            self.text_edit.setCurrentCharFormat(fmt)
        self._sync_toolbar_state()

    # ------------------------------------------------------------ indent
    def _each_selected_block(self, cursor: QTextCursor):
        """Yields a fresh QTextCursor positioned on each block (paragraph)
        the current selection touches — just the one block the cursor sits
        in if nothing's selected — so Indent/Outdent can affect every
        paragraph in a multi-paragraph selection, not only the first one,
        the way a word processor's indent buttons do."""
        if not cursor.hasSelection():
            yield QTextCursor(cursor)
            return
        doc = self.text_edit.document()
        start, end = cursor.selectionStart(), cursor.selectionEnd()
        block = doc.findBlock(start)
        while block.isValid() and block.position() < end:
            yield QTextCursor(block)
            block = block.next()

    def _adjust_indent(self, delta: int):
        cursor = self.text_edit.textCursor()
        with edit_block(cursor):
            for block_cursor in self._each_selected_block(cursor):
                fmt = block_cursor.blockFormat()
                fmt.setLeftMargin(max(0, fmt.leftMargin() + delta))
                fmt.setRightMargin(max(0, fmt.rightMargin() + delta))
                block_cursor.setBlockFormat(fmt)

    def _indent(self):
        self._adjust_indent(INDENT_STEP)

    def _outdent(self):
        self._adjust_indent(-INDENT_STEP)

    # --------------------------------------------------------- paragraph fmt
    #
    # Alignment, line spacing, and spacing-before/after are all paragraph-
    # (QTextBlockFormat-) level properties, applied to every paragraph the
    # current selection touches via _each_selected_block() — exactly the
    # same pattern _adjust_indent() above already established. All three
    # round-trip losslessly through toHtml()/setHtml() (see rich_editor.py's
    # module docstring) — none of this was expressible in the old Markdown
    # persistence format at all, which is why none of it existed before
    # round 21.
    def _set_alignment(self, alignment: Qt.AlignmentFlag):
        cursor = self.text_edit.textCursor()
        with edit_block(cursor):
            for block_cursor in self._each_selected_block(cursor):
                fmt = block_cursor.blockFormat()
                fmt.setAlignment(alignment)
                block_cursor.setBlockFormat(fmt)
        self._sync_toolbar_state()

    # (label, line-height-as-percent-of-single-spacing) — QTextBlockFormat's
    # ProportionalHeight type takes exactly this: 100 == single spacing.
    LINE_SPACING_PRESETS = [
        ("Single", 100.0),
        ("1.15", 115.0),
        ("1.5", 150.0),
        ("Double", 200.0),
    ]

    def _on_line_spacing_changed(self, index: int):
        if index < 0:
            return
        _label, percent = self.LINE_SPACING_PRESETS[index]
        cursor = self.text_edit.textCursor()
        with edit_block(cursor):
            for block_cursor in self._each_selected_block(cursor):
                fmt = block_cursor.blockFormat()
                fmt.setLineHeight(percent, QTextBlockFormat.ProportionalHeight.value)
                block_cursor.setBlockFormat(fmt)

    def _on_space_before_changed(self, value: float):
        cursor = self.text_edit.textCursor()
        with edit_block(cursor):
            for block_cursor in self._each_selected_block(cursor):
                fmt = block_cursor.blockFormat()
                fmt.setTopMargin(value)
                block_cursor.setBlockFormat(fmt)

    def _on_space_after_changed(self, value: float):
        cursor = self.text_edit.textCursor()
        with edit_block(cursor):
            for block_cursor in self._each_selected_block(cursor):
                fmt = block_cursor.blockFormat()
                fmt.setBottomMargin(value)
                block_cursor.setBlockFormat(fmt)

    # ------------------------------------------------------------- find bar
    #
    # Ctrl+F. Deliberately never touches the document's content — every
    # operation here is either a read (RichTextEditor.find_all_ranges()) or
    # moving/highlighting via QTextCursor selections and setExtraSelections
    # (a purely visual overlay, not a document edit) — so searching can
    # never modify what's saved, by construction, not just by care.
    def _build_find_bar(self) -> QFrame:
        frame = QFrame()
        frame.setFrameShape(QFrame.NoFrame)
        row = QHBoxLayout(frame)
        row.setContentsMargins(4, 2, 4, 2)

        self.find_input = QLineEdit()
        self.find_input.setPlaceholderText("Find in this entry…")
        self.find_input.textChanged.connect(self._on_find_text_changed)
        self.find_input.installEventFilter(self)

        self.find_match_label = QLabel("")
        self.find_match_label.setMinimumWidth(70)

        prev_btn = QPushButton("↑ Prev")
        prev_btn.setToolTip("Previous match (Shift+Enter)")
        prev_btn.clicked.connect(lambda: self._jump_to_match(-1))
        next_btn = QPushButton("↓ Next")
        next_btn.setToolTip("Next match (Enter)")
        next_btn.clicked.connect(lambda: self._jump_to_match(1))
        close_btn = QPushButton("✕")
        close_btn.setToolTip("Close (Esc)")
        close_btn.setFixedWidth(28)
        close_btn.clicked.connect(self.hide_find_bar)

        row.addWidget(QLabel("Find:"))
        row.addWidget(self.find_input, stretch=1)
        row.addWidget(self.find_match_label)
        row.addWidget(prev_btn)
        row.addWidget(next_btn)
        row.addWidget(close_btn)
        frame.setVisible(False)
        return frame

    def show_find_bar(self):
        self.find_bar.setVisible(True)
        self.find_input.setFocus()
        self.find_input.selectAll()
        if self.find_input.text():
            self._on_find_text_changed(self.find_input.text())

    def hide_find_bar(self):
        self.find_bar.setVisible(False)
        self._find_ranges = []
        self.text_edit.setExtraSelections([])
        self.text_edit.setFocus()

    def _on_find_text_changed(self, term: str):
        self._find_ranges = self.text_edit.find_all_ranges(term, case_sensitive=False)
        self._find_current_index = -1
        if not term:
            self.find_match_label.setText("")
            self.text_edit.setExtraSelections([])
            return
        if not self._find_ranges:
            self.find_match_label.setText("No matches")
            self.text_edit.setExtraSelections([])
            return
        # Jump to whichever match is at/after the current cursor position,
        # wrapping to the first match if the cursor is past all of them —
        # so typing a search term jumps straight to the nearest hit instead
        # of always restarting from the top of the document.
        pos = self.text_edit.textCursor().position()
        start_index = next(
            (i for i, (s, _e) in enumerate(self._find_ranges) if s >= pos), 0
        )
        self._select_match(start_index)

    def _jump_to_match(self, direction: int):
        if not self._find_ranges:
            return
        index = self._find_current_index + direction
        index %= len(self._find_ranges)
        self._select_match(index)

    def _select_match(self, index: int):
        self._find_current_index = index
        start, end = self._find_ranges[index]
        cursor = QTextCursor(self.text_edit.document())
        cursor.setPosition(start)
        cursor.setPosition(end, QTextCursor.KeepAnchor)
        self.text_edit.setTextCursor(cursor)
        self.text_edit.ensureCursorVisible()
        self.find_match_label.setText(f"{index + 1} of {len(self._find_ranges)}")
        self._highlight_all_matches(current_index=index)

    def _highlight_all_matches(self, current_index: int):
        selections = []
        for i, (start, end) in enumerate(self._find_ranges):
            cursor = QTextCursor(self.text_edit.document())
            cursor.setPosition(start)
            cursor.setPosition(end, QTextCursor.KeepAnchor)
            selection = QTextEdit.ExtraSelection()
            selection.cursor = cursor
            selection.format.setBackground(
                QColor("#ffb347") if i == current_index else QColor("#fff3b0")
            )
            selections.append(selection)
        self.text_edit.setExtraSelections(selections)

    def eventFilter(self, obj, event):
        if obj is getattr(self, "find_input", None) and event.type() == QEvent.KeyPress:
            if event.key() in (Qt.Key_Return, Qt.Key_Enter):
                self._jump_to_match(-1 if event.modifiers() & Qt.ShiftModifier else 1)
                return True
            if event.key() == Qt.Key_Escape:
                self.hide_find_bar()
                return True
        return super().eventFilter(obj, event)

    # -------------------------------------------------------------- content
    def set_storage_subdir(self, relative_dir: str):
        self.text_edit.set_storage_subdir(relative_dir)

    def load(self, content: str, fmt: str = "html"):  # noqa: D401
        """Loads previously-saved content into the editor. `fmt` is
        whatever database.py's body_format/content_format column said for
        this row: "html" (the round-21+ canonical representation — see this
        module's docstring) or "markdown" (any row saved before round 21,
        loaded through the old, still-fully-supported toMarkdown()/
        setMarkdown() path so nothing written before this change is ever
        misread). Every SAVE from here on always writes "html" (see
        save() below) — a "markdown" row transparently upgrades to "html"
        the next time it's saved, it's never rewritten just by opening it."""
        self.text_edit.blockSignals(True)
        # Each document keeps the writing font stored with it (4C1a-D1): the
        # editor takes that font BEFORE the HTML is read, so Qt has nothing
        # to write onto the characters as explicit formatting, and an
        # unedited save gives back the same bytes whatever the setting is now.
        # A document without a stored font (empty, legacy Markdown) starts in
        # the new-document font.
        own_font = stored_document_font(content) if fmt != "markdown" else None
        self._document_font = own_font or self._new_document_font
        self.text_edit.adopt_document_font(*self._document_font)
        if fmt == "markdown":
            self.text_edit.setMarkdown(content or "")
        else:
            self.text_edit.setHtml(unwrap_root_frame(content or ""))
        # Headings: Qt adds its own size bump to heading text it reads back
        # (+3 / +2 / +1 for H1–H3). From HTML that bump is spurious — the
        # size the user applied is already stored — so it is removed, and the
        # heading shows and re-saves exactly as written (bug 37). From a
        # legacy Markdown row it is the heading's only size, so it is made
        # explicit and the upgrade on save keeps it (4C1b-D1). Done here,
        # before the document is marked unmodified and its undo history
        # cleared (4C1b/AM-7).
        _settle_heading_sizes(self.text_edit.document(), keep_size=(fmt == "markdown"))
        # A stored document that is blank under the shared written/blank rule
        # (an emptied page that still records an old font) is a new, empty
        # document: it takes the current setting, as §14.9 says. A written one,
        # including an image-only one, keeps its stored font (4C1a/AM-13).
        # Nothing was written in it, so there is no text the font could be
        # baked into.
        if own_font is not None and not document_has_content(
                self.text_edit.toHtml(), self.text_edit.toPlainText()):
            self._document_font = self._new_document_font
            self.text_edit.adopt_document_font(*self._document_font)
            # Its empty paragraphs still carry the old font in their own
            # formats (written there when the page was saved): clear it, so
            # typed text inherits the document's font. No explicit font is set.
            _clear_font_formats(self.text_edit.document())
        # A fresh cursor: the editor's old cursor keeps the insertion format
        # of the PREVIOUS document's caret across setHtml(), so text typed
        # into a new document was stored in that document's font as explicit
        # spans (4C1a-F1/AM-1, §14.9). A fresh cursor has no insertion format
        # of its own; Qt takes it from the text at the caret — none in an
        # empty document (typed text inherits the document's own font), the
        # bold or heading text at the start of a written paragraph.
        self.text_edit.setTextCursor(QTextCursor(self.text_edit.document()))
        self.text_edit.blockSignals(False)
        # The zoom (the layout's paint device) and the scroll-past-end space
        # (scrollbar range) live outside the document, so a load keeps both.
        # A freshly loaded document is, by definition, exactly what is
        # stored: it starts clean, with nothing to undo (the heading and
        # blank-document settling above are not the user's edits).
        self.text_edit.document().clearUndoRedoStacks()
        self.text_edit.document().setModified(False)
        # setHtml() emits modificationChanged(True) and then clears the flag
        # without emitting False (measured in 4C2a Step C), so whatever shows
        # "unsaved" from that signal would stay on. Until 4C2a the padding's
        # frame-format change after every load happened to emit the False;
        # now the load says so itself.
        self.text_edit.document().modificationChanged.emit(False)
        # The font and size boxes show the loaded document's own font at once,
        # not the previous document's until the caret moves (4C1a-F1, F1-D3).
        self._sync_toolbar_state()

    def save(self) -> tuple[str, str]:
        """Returns (html, plain_text) for persistence — see database.py's
        body_format/body_text (or content_format/content_text) columns.
        The caller always saves html together with format="html": every
        save upgrades whatever was loaded (even a legacy "markdown" row) to
        the lossless native representation from here on, per load()'s
        docstring above. plain_text is the derived view that search and
        the entry-exists test read instead of html — see database.py's
        module docstring for why raw HTML must never leak into those.

        The on-screen zoom never reaches what is saved: it lives in the
        layout's paint device, not in the document (4C2a-D1), and saving
        never touches the live document or the view."""
        # Serialized from a CLONE — see export_document() for why. The live
        # document, its undo history and its modified flag are untouched by
        # saving, which is what makes Ctrl+Z after Ctrl+S undo the user's
        # edit rather than the save's own housekeeping.
        document = export_document(self.text_edit)
        try:
            # Newly written dates become internal links in the stored copy
            # only, never in the live document (bug 8, 4C1a-D3); on screen a
            # typed date navigates on click anyway (RichTextEditor). Gated
            # on link_dates because a Writing Project that happens to mention
            # a date shouldn't gain a link that jumps the Daily Journal
            # somewhere else.
            if self.link_dates:
                link_dates_in(document)
            html = document.toHtml()
            plain = document.toPlainText()
        finally:
            document.deleteLater()
        return html, plain

    def is_dirty(self) -> bool:
        """Whether this document has edits that aren't saved yet.

        Qt's own per-document modified flag, not a second flag kept in
        parallel — it is set by every real edit and by nothing else, now
        that saving works on a clone and zoom lives outside the document
        (see export_document()). One flag, set by the editor, cleared by
        the one save path.
        """
        return self.text_edit.document().isModified()

    def mark_clean(self):
        """Called by the save path once the content is safely persisted."""
        self.text_edit.document().setModified(False)

    def plain_text(self) -> str:
        """A lightweight plain-text read of the current content, without
        save()'s clone."""
        return self.text_edit.toPlainText()

    def set_writing_position(self, position: str):
        self.text_edit.set_writing_position(position)

    def refresh_control_sizes(self):
        """Re-measures the numeric controls after an application font change.

        Their minimum widths are derived from the widest value they can
        display, which depends on the current font — so a width measured once
        at construction is wrong the moment the application font size
        changes, and the values start clipping again. Called from the
        window's settings-applied path."""
        if getattr(self, "family_combo", None) is not None:
            self.family_combo.setMaximumWidth(font_scaled(150))
        for spin, biggest in (
            (getattr(self, "space_before_spin", None), self.SPACING_MAX_PT),
            (getattr(self, "space_after_spin", None), self.SPACING_MAX_PT),
            (getattr(self, "zoom_spin", None), None),
        ):
            if spin is None:
                continue
            current = spin.value()
            blocked = spin.blockSignals(True)
            spin.setValue(biggest if biggest is not None else spin.maximum())
            spin.setMinimumWidth(spin.sizeHint().width())
            spin.setValue(current)
            spin.blockSignals(blocked)

    def set_font(self, family: str, size: int):
        """Sets the DEFAULT writing font — the font brand-new, empty
        documents start in; a document with content keeps the font stored
        with it (see load()) — as opposed to zoom (view-only) or the toolbar's own family/size
        controls (which restyle a selection, like Bold/Italic, and never
        touch this default). Safe to call whether or not this editor has a
        toolbar (read-only preview editors don't build one).

        Applying a SETTING is not an edit. Qt marks the document modified
        for any format change, so without this, opening Settings and
        changing the font would leave every open document "unsaved" and
        prompt on the way out — the user would be asked to save writing
        they never touched. Same rule as zoom: the modified flag means the
        user changed the content, and nothing else may set it."""
        was_modified = self.text_edit.document().isModified()
        # The setting is the font NEW documents start in (4C1a-D1, Master Spec
        # §14.9 decided 2026-10-02). An empty, unwritten document open now
        # takes it at once; a document with content keeps its own stored
        # font. Zoom is left alone (bug 6, 4C2a-D3).
        self._new_document_font = (family, float(size))
        document = self.text_edit.document()
        if document_has_content(document.toHtml(), document.toPlainText()):
            # Re-assert the document's own font, not the setting: the
            # settings path has just applied the application font and the
            # stylesheet, which override this widget's font (FP-5), and the
            # document's font must not follow them.
            self.text_edit.adopt_document_font(*self._document_font)
        else:
            self.text_edit.set_base_font(family, size)
            self._document_font = (family, float(size))
        self.text_edit.document().setModified(was_modified)
        if hasattr(self, "family_combo"):
            # Re-derive the toolbar's displayed family/size from the
            # cursor's actual current format rather than force-setting it —
            # if the cursor happens to sit on text someone already resized
            # individually, the toolbar should keep showing THAT, not the
            # new default.
            self._sync_toolbar_state()
            self._update_zoom_label()

    def follow_application_font(self, family: str, size: float):
        """For editors that never receive the writing-font setting (Reader's
        Notes, 4C1a-D2): a new, empty document starts in the application
        font; a document with content keeps its own stored font. Called after
        every settings change, because the application font and stylesheet
        override this widget's font (FP-5). Keeps the modified flag; zoom is
        not affected (it lives in the layout, 4C2a-D1)."""
        document = self.text_edit.document()
        was_modified = document.isModified()
        self._new_document_font = (family, float(size))
        if not document_has_content(document.toHtml(), document.toPlainText()):
            self._document_font = self._new_document_font
        self.text_edit.adopt_document_font(*self._document_font)
        document.setModified(was_modified)

    def append_note(self, label: str, text: str):
        """Appends a visually distinct block at the end of the document —
        an indented, italic passage under a small bold label.

        Nothing in the app calls this now; the removed AI feature did. It is
        kept because entries written while that feature existed contain
        blocks in exactly this shape, and the Indent/Outdent and colour
        controls are specified against it (see INDENT_STEP) — the tests pin
        that those blocks can still be un-indented and recoloured in one
        click, which is what a user with such an entry would actually do."""
        cursor = self.text_edit.textCursor()
        cursor.movePosition(QTextCursor.End)
        if not cursor.atBlockStart():
            cursor.insertBlock()
        self.text_edit._reset_to_normal_style(cursor)

        label_fmt = QTextCharFormat()
        label_fmt.setFontWeight(QFont.Bold)
        label_fmt.setForeground(QColor("#3f8ede"))
        cursor.insertText(label, label_fmt)
        cursor.insertBlock()

        quote_fmt = QTextBlockFormat()
        quote_fmt.setLeftMargin(24)
        quote_fmt.setRightMargin(24)
        cursor.setBlockFormat(quote_fmt)
        note_fmt = QTextCharFormat()
        note_fmt.setFontItalic(True)
        cursor.insertText(text, note_fmt)
        cursor.insertBlock()
        self.text_edit._reset_to_normal_style(cursor)

        self.text_edit.setTextCursor(cursor)

    def setEnabled(self, enabled: bool):
        super().setEnabled(enabled)
