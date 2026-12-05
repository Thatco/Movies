"""
app.py

Bridge's main window (PySide6 / Qt): your Letterboxd films, bridged to
the files on your drives. Layout, following your sketch:

    +------------------------------------------------------+
    | Search box                                   Expand  |
    +----------------------+-------------------------------+
    | Filters (collapsible)| Movie / file tree             |
    |   Confidence         |   Movie                       |
    |   Drives             |     D:\\path\\movie.mkv         |
    |   Network shares     |   ...                         |
    |   Plex servers       |                               |
    |   Folders to exclude |                               |
    | Info (totals)        |                               |
    +----------------------+-------------------------------+
    | Status bar                                           |
    +------------------------------------------------------+

All filtering rules live in queries.py; this file only builds widgets,
reads their state, and shows the results. The database is opened
read-only for browsing. The only things the UI ever writes are your
confirmations and deconfirmations (Confirm menu, toolbar, Space / Backspace
keys, right-click), and those go through links.py on a short-lived separate
connection. (The director lookup, directors.py, writes on its own connection
too, only while "Get Directors" is running.)

Tabs above the list: All / Watched / Watchlist / Confirmed / Deconfirmed /
Unmatched files (every video file you haven't confirmed yet, matched or not).

File > Import Letterboxd Data loads a new Letterboxd export (the .zip as
downloaded), backing up movies.db first, then offers to search the drives
for just the films that are new.

Click a column header to sort by it; click again to reverse (like Windows
Explorer). The sort rules themselves are in queries.py (MOVIE_SORTS).

Movies that aren't in your Letterboxd export can be added by pasting their
Letterboxd link into the "Link to a movie" box (see AddMovieDialog). They are
listed under Library > Manually Added Movies, which also shows (and lets you
merge) any that duplicate a film now in your Letterboxd list.

Keys (with file rows selected in the list):
    Space      confirm / remove confirmation   (Unmatched tab: link to a movie)
    Backspace  deconfirm ("not this movie") / restore
    L          link the file to a different movie (any tab)
    F          Auto-Find on Letterboxd & Link (looks the file up from its name)
    R          Refresh Search Results: search the drives again for just the
               selected movie(s), e.g. right after adding a file (any row
               under a movie counts as that movie)

On a fresh install (no config.json or no movies.db) the setup window
(setup_wizard.py) opens first; File > Setup reopens it.

File > Sync Settings switches on syncing your decisions (confirmations,
manually added movies, Letterboxd exports) with your other computers through
a shared folder such as Dropbox's; see sync.py. When it's on, Bridge syncs at
startup, a few seconds after each change, every couple of minutes, and on
closing. File > Sync Now does it straight away.

Run with:  python app.py
Requires:  python -m pip install PySide6
"""

import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from urllib.parse import quote_plus

from PySide6.QtCore import (
    QByteArray,
    QEvent,
    QRect,
    QSize,
    Qt,
    QThread,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QDesktopServices,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QIcon,
    QKeySequence,
    QPainter,
    QPen,
    QPixmap,
    QShortcut,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QProxyStyle,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QStyle,
    QStyleFactory,
    QTabBar,
    QToolBar,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

import directors
import links
import queries
import config
import everything_search
import scanner
import setup_wizard
import sync
from settings import load_settings, save_settings
from tasks import TaskWorker

from config import DB_PATH

# Delay (milliseconds) after the last change before the list is refreshed,
# so typing quickly in the search box doesn't re-run the query per letter.
REFRESH_DELAY_MS = 200

# Delay (milliseconds) after the last change before settings are written to
# disk. Saving a moment after changes (not only on exit) means a crash or
# power cut can't lose your settings.
SAVE_DELAY_MS = 1000

CONFIDENCE_ICONS = {"strong": "✅", "basic": "🟡", "low": "⚠️"}
CONFIRMED_LABEL = "✔ Confirmed"
DECONFIRMED_LABEL = "🚫 Deconfirmed"

# Tabs that don't use the Confidence checkboxes.
SCOPES_WITHOUT_CONFIDENCE = ("confirmed", "deconfirmed", "unmatched")

# The translucent green box around confirmed file rows (red, green, blue,
# alpha out of 255). Low alpha keeps the text readable on light and dark themes.
CONFIRMED_FILL = QColor(46, 160, 67, 38)
CONFIRMED_BORDER = QColor(46, 160, 67, 170)

# Column titles in their fixed (logical) order. The Director column is last
# here but is moved to sit after Year on screen (see _build_ui); you can drag
# columns into any order and the order is remembered.
COLUMN_COUNT = 9
DIRECTOR_COLUMN = 6
# Added after Director so the older column numbers didn't change. They're
# only shown on the tabs in SCOPES_WITH_EXTRA_COLUMNS (see _fill_tree).
MANUAL_COLUMN = 7
WATCHLIST_COLUMN = 8
SCOPES_WITH_EXTRA_COLUMNS = ("all", "confirmed")
MANUAL_MARK = "✔"

# Which sort (a queries.MOVIE_SORTS / UNMATCHED_SORTS key) each column's
# header click picks. Columns left out can't be sorted: Match mixes several
# confidence levels per movie, so there's no single value to sort it by.
MOVIE_SORT_COLUMNS = {
    0: "title", 1: "year", 3: "size", 4: "place", 5: "log_date",
    DIRECTOR_COLUMN: "director", MANUAL_COLUMN: "manual", WATCHLIST_COLUMN: "watchlist_date",
}
# On the Unmatched tab column 2 is "Matched to", which is plain text.
UNMATCHED_SORT_COLUMNS = {0: "title", 2: "match", 3: "size", 4: "place"}

# Zoom: the whole UI font is scaled between these limits, in these steps.
ZOOM_STEP = 0.1
ZOOM_MIN = 0.6
ZOOM_MAX = 3.0

# "Rescan Drives" asks "are you sure?" only when the last scan took longer
# than this many seconds (or has never been timed). A quick scan makes a
# misclick harmless, so it just runs.
CONFIRM_RESCAN_IF_SLOWER_THAN = 15

# Sync timing (milliseconds): how long after your last change the decisions
# are synced, and how often the shared folder is checked while Bridge is open.
SYNC_DELAY_MS = 3000
SYNC_EVERY_MS = 2 * 60 * 1000

# Where each movie row keeps its movie id (for "Refresh Search Results").
# Qt.UserRole + 1 to + 4 are already taken (see _fill_tree and FileTree).
MOVIE_ID_ROLE = Qt.UserRole + 5

# Size of the toolbar icons at 100% zoom, in pixels.
TOOLBAR_ICON_SIZE = 28

# Menu bar items (File, Library, ...): space around the text, in pixels,
# like the classic Windows menu bar (Notepad, Paint). Qt's Windows 11 style
# makes them much taller and wider than other Windows programs.
MENU_BAR_ITEM_PADDING_X = 7
MENU_BAR_ITEM_PADDING_Y = 3

# The search box text is this many times bigger than the normal UI text.
SEARCH_FONT_SCALE = 1.5


class CompactMenuBarStyle(QProxyStyle):
    """The normal style, except menu bar items are sized like classic Windows.

    A proxy style passes everything to the real style (so menus still look
    and highlight natively) and only overrides what we ask: here, the size
    of each menu bar item. That's gentler than a stylesheet, which would
    replace the native drawing of the whole menu bar.
    """

    def sizeFromContents(self, contents_type, option, size, widget=None):
        if contents_type == QStyle.CT_MenuBarItem and option is not None and option.text:
            metrics = option.fontMetrics
            # "&File": the & only marks the Alt+F underline, it isn't drawn.
            text_width = metrics.horizontalAdvance(option.text.replace("&", ""))
            return QSize(text_width + 2 * MENU_BAR_ITEM_PADDING_X,
                         metrics.height() + 2 * MENU_BAR_ITEM_PADDING_Y)
        return super().sizeFromContents(contents_type, option, size, widget)


def page_with_magnifier_icon(style):
    """Windows' blank-page icon with a magnifying glass on it (for Auto-Find).

    Built from the same page picture "Link to Movie" uses, so the two
    buttons line up and match at every zoom. (Qt's own "contents view"
    picture has empty space around it, so it looked smaller and sat higher
    than the Windows icons next to it.) One picture per size, so the glass
    stays crisp from 16 px up to the largest zoom.
    """
    page = style.standardIcon(QStyle.SP_FileIcon)
    icon = QIcon()
    for size in (16, 20, 24, 32, 40, 48, 64, 96, 128, 256):
        # devicePixelRatio 1.0: exactly size x size pixels, whatever the screen.
        pixmap = page.pixmap(QSize(size, size), 1.0)
        if pixmap.isNull():
            pixmap = QPixmap(size, size)
            pixmap.fill(Qt.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.Antialiasing)
        # The handle first, so the lens's rim covers its end.
        handle = QPen(QColor("#4A4A4A"), max(2.0, size * 0.11))
        handle.setCapStyle(Qt.RoundCap)
        painter.setPen(handle)
        painter.drawLine(int(size * 0.62), int(size * 0.66), int(size * 0.86), int(size * 0.90))
        # The lens: light blue glass inside a blue rim.
        rim = QPen(QColor("#1A6FD1"), max(1.5, size * 0.075))
        painter.setPen(rim)
        painter.setBrush(QColor(190, 222, 255, 220))
        radius = size * 0.2
        painter.drawEllipse(QRect(int(size * 0.5 - radius), int(size * 0.52 - radius),
                                  int(radius * 2), int(radius * 2)))
        painter.end()
        icon.addPixmap(pixmap)
    return icon


class CollapsibleSection(QWidget):
    """A titled section that expands/collapses and holds checkboxes.

    Emits `changed` whenever any checkbox in it changes, so the main window
    knows to refresh the results.
    """

    changed = Signal()

    def __init__(self, title, expanded=True, select_buttons=True):
        super().__init__()

        self.base_title = title

        # Header row: arrow + title on the left, All / None on the right.
        self.toggle_button = QToolButton()
        self.toggle_button.setText(title)
        self.expanded = expanded
        self.toggle_button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        # Flat and bold. Deliberately NOT done with a stylesheet: any
        # stylesheet stops the widget following zoom changes, whereas
        # setBold() changes only the weight and still inherits the size.
        # (The button isn't "checkable" either, since a checked button is
        # drawn as pressed-in; we track expanded/collapsed ourselves.)
        self.toggle_button.setAutoRaise(True)
        header_font = self.toggle_button.font()
        header_font.setBold(True)
        self.toggle_button.setFont(header_font)
        self.toggle_button.clicked.connect(self._on_clicked)

        header = QHBoxLayout()
        header.addWidget(self.toggle_button)
        header.addStretch()
        if select_buttons:
            for label, state in (("All", True), ("None", False)):
                button = QToolButton()
                button.setText(label)
                button.setAutoRaise(True)
                button.clicked.connect(lambda _=False, s=state: self.set_all(s))
                header.addWidget(button)

        # Body: the checkboxes (or any other widgets) live here.
        # Created with `self` as its parent: a widget with NO parent is a
        # separate window, so showing it before it joined the layout used
        # to flash an empty window (just the title-bar buttons) in the
        # middle of the screen at startup, once per open section.
        self.content = QWidget(self)
        self.content_layout = QVBoxLayout(self.content)
        self.content_layout.setContentsMargins(18, 0, 0, 4)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addLayout(header)
        layout.addWidget(self.content)
        self.content.setVisible(expanded)

        self.checkboxes = []   # list of (QCheckBox, data) pairs
        self.box_by_key = {}   # stable name -> QCheckBox, used for saving
        self._update_arrow()

    def _on_clicked(self):
        self.expanded = not self.expanded
        self.content.setVisible(self.expanded)
        self._update_arrow()

    def _update_arrow(self):
        arrow = Qt.DownArrow if self.expanded else Qt.RightArrow
        self.toggle_button.setArrowType(arrow)

    def add_checkbox(self, text, checked, data=None, key=None):
        """Add a checkbox carrying `data` (e.g. a place id) with it.

        `key` is a stable name used for saving (a place's NAME, never its
        id, because ids change when the database is rebuilt).
        """
        box = QCheckBox(text)
        box.setChecked(checked)
        box.toggled.connect(self._on_box_toggled)
        self.content_layout.addWidget(box)
        self.checkboxes.append((box, data))
        self.box_by_key[key if key is not None else text] = box
        self._update_title()
        return box

    def _on_box_toggled(self, _checked):
        self._update_title()
        self.changed.emit()

    def _update_title(self):
        """Show "Title (ticked/total)" so a collapsed section still tells
        you how it's filtering."""
        total = len(self.checkboxes)
        if total:
            ticked = len(self.checked_data())
            self.toggle_button.setText(f"{self.base_title} ({ticked}/{total})")

    def add_widget(self, widget):
        """Add any non-checkbox widget to the body."""
        self.content_layout.addWidget(widget)

    def checked_data(self):
        """The `data` of every ticked checkbox."""
        return [data for box, data in self.checkboxes if box.isChecked()]

    def get_state(self):
        """Expanded/collapsed plus every checkbox, as a saveable dict."""
        return {
            "expanded": self.expanded,
            "checked": {key: box.isChecked() for key, box in self.box_by_key.items()},
        }

    def apply_state(self, state):
        """Restore a dict from get_state(). Boxes missing from the saved
        data (a brand-new drive, say) keep their default."""
        self.expanded = bool(state.get("expanded", self.expanded))
        self.content.setVisible(self.expanded)
        self._update_arrow()
        for key, value in state.get("checked", {}).items():
            box = self.box_by_key.get(key)
            if box is not None:
                box.blockSignals(True)   # don't trigger a refresh per box
                box.setChecked(bool(value))
                box.blockSignals(False)
        self._update_title()

    def set_all(self, state):
        """Tick or untick every checkbox, refreshing only once at the end."""
        for box, _ in self.checkboxes:
            box.blockSignals(True)
            box.setChecked(state)
            box.blockSignals(False)
        self._update_title()
        self.changed.emit()


class LinkMovieDialog(QDialog):
    """Pick which movie a file belongs to, with a type-ahead search.

    Type any words of the title (any order, accents ignored); Up/Down move
    through the matches while the cursor stays in the search box, and Enter
    accepts. With the box empty, every movie in your list is shown.
    selected_movie() then gives (movie_id, title, year).

    Paste a Letterboxd link instead (letterboxd.com/film/... or boxd.it/...)
    to add a movie that isn't in your list: the list then offers a single
    "add from link" entry and selected_link() gives the pasted address.
    """

    def __init__(self, parent, file_label, choices, initial_text, note=""):
        super().__init__(parent)
        self.setWindowTitle("Link to a movie")
        self.choices = choices

        label = QLabel(file_label)
        label.setTextFormat(Qt.PlainText)  # file names can contain < and &
        label.setWordWrap(True)

        note_label = QLabel(note)
        note_label.setTextFormat(Qt.PlainText)
        note_label.setWordWrap(True)
        note_label.setVisible(bool(note))
        self.count_label = QLabel()

        self.search = QLineEdit(initial_text)
        self.search.setPlaceholderText("Type part of the title, or paste a Letterboxd link...")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._refilter)
        self.search.installEventFilter(self)

        self.list = QListWidget()
        self.list.itemDoubleClicked.connect(lambda _item: self.accept())

        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Ok).setText("Link")
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(label)
        layout.addWidget(note_label)
        layout.addWidget(self.search)
        layout.addWidget(self.count_label)
        layout.addWidget(self.list, stretch=1)
        layout.addWidget(self.buttons)
        self.resize(520, 520)

        self._refilter()
        self.search.setFocus()
        self.search.selectAll()

    def _refilter(self):
        self.list.clear()
        text = self.search.text()
        if links.looks_like_letterboxd_link(text):
            item = QListWidgetItem("➕  Add this film from its Letterboxd link")
            item.setData(Qt.UserRole, ("link", text.strip()))
            self.list.addItem(item)
            self.list.setCurrentRow(0)
            self.count_label.setText("For a film that isn't in your Letterboxd list.")
            self.buttons.button(QDialogButtonBox.Ok).setEnabled(True)
            return
        for choice in queries.filter_choices(self.choices, text):
            text = f"{choice.title} ({choice.year})" if choice.year else choice.title
            item = QListWidgetItem(text)
            item.setData(Qt.UserRole, (choice.movie_id, choice.title, choice.year))
            self.list.addItem(item)
        if self.list.count():
            self.list.setCurrentRow(0)
        self.count_label.setText(f"{self.list.count()} of {len(self.choices)} movies")
        self.buttons.button(QDialogButtonBox.Ok).setEnabled(self.list.count() > 0)

    def eventFilter(self, obj, event):
        """Let the arrow keys drive the list while typing in the search box."""
        if (obj is self.search and event.type() == QEvent.KeyPress
                and event.key() in (Qt.Key_Down, Qt.Key_Up, Qt.Key_PageDown, Qt.Key_PageUp)):
            QApplication.sendEvent(self.list, event)
            return True
        return super().eventFilter(obj, event)

    def selected_movie(self):
        """(movie_id, title, year) of the chosen movie, or None (also when
        the "add from link" entry is chosen)."""
        item = self.list.currentItem()
        data = item.data(Qt.UserRole) if item else None
        return None if data is None or data[0] == "link" else data

    def selected_link(self):
        """The pasted Letterboxd link if the "add from link" entry is chosen."""
        item = self.list.currentItem()
        data = item.data(Qt.UserRole) if item else None
        return data[1] if data and data[0] == "link" else None


class AddMovieDialog(QDialog):
    """Confirm (and correct) the details of a movie about to be added.

    Used when you paste a Letterboxd link and by Auto-Find on Letterboxd.
    Pre-filled from the Letterboxd page; if nothing could be read, the boxes
    hold whatever is known (for Auto-Find, the title and year guessed from
    the file name). Every box is editable. The Link box can be changed to the
    right film's address and "Look up" re-reads the details from it.
    values() gives (title, year or None, directors, link).

    Optional extras:
      file_label  the file being linked, shown at the top
      position    (number, total) when stepping through several files
      lookup      function(link) -> FilmInfo (may raise) behind "Look up"
      message     replaces the default instruction text
      allow_skip  adds a Skip button (check `skipped` afterwards); Cancel
                  then reads "Stop" and ends the whole run
      window_title / ok_text  let the same form serve as "Edit movie"
    """

    def __init__(self, parent, url, info, error=None, file_label="", position=None,
                 lookup=None, message=None, allow_skip=False,
                 window_title="Add a movie from Letterboxd", ok_text="Add movie"):
        super().__init__(parent)
        title_text = window_title
        if position:
            title_text += f" ({position[0]} of {position[1]})"
        self.setWindowTitle(title_text)
        self.lookup = lookup
        self.skipped = False

        self.title_edit = QLineEdit(info.title or "" if info else "")
        self.year_edit = QLineEdit(str(info.year) if info and info.year else "")
        self.year_edit.setMaxLength(4)
        self.year_edit.setPlaceholderText("e.g. 1986")
        self.directors_edit = QLineEdit(", ".join(info.directors) if info else "")
        self.link_edit = QLineEdit(info.url if info and info.url else url)
        self.link_edit.setPlaceholderText("letterboxd.com/film/... or boxd.it/...")
        self.link_edit.installEventFilter(self)  # Enter here means "Look up"

        if message:
            text = message
        elif error:
            text = f"Couldn't read the page ({error}). Fill in the details yourself:"
        elif info and not (info.title and info.year):
            text = "Some details couldn't be read from the page. Please check them:"
        else:
            text = "Check the details, then add the movie:"
        self.intro = QLabel(text)
        self.intro.setWordWrap(True)

        link_row = QHBoxLayout()
        link_row.addWidget(self.link_edit, stretch=1)
        self.lookup_button = QPushButton("Look up")
        self.lookup_button.setToolTip("Read the title, year and director(s) from this link")
        self.lookup_button.setAutoDefault(False)
        self.lookup_button.setVisible(lookup is not None)
        self.lookup_button.clicked.connect(self._look_up)
        link_row.addWidget(self.lookup_button)

        form = QFormLayout()
        form.addRow("Title", self.title_edit)
        form.addRow("Year", self.year_edit)
        form.addRow("Director(s)", self.directors_edit)
        form.addRow("Link", link_row)

        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Ok).setText(ok_text)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        self.skip_button = None
        if allow_skip:
            self.buttons.button(QDialogButtonBox.Cancel).setText("Stop")
            self.skip_button = self.buttons.addButton("Skip", QDialogButtonBox.ActionRole)
            self.skip_button.clicked.connect(self._skip)

        layout = QVBoxLayout(self)
        if file_label:
            file_line = QLabel(file_label)
            file_line.setTextFormat(Qt.PlainText)  # file names can contain < and &
            file_line.setWordWrap(True)
            layout.addWidget(file_line)
        layout.addWidget(self.intro)
        layout.addLayout(form)
        layout.addWidget(self.buttons)
        self.resize(540, 260)
        self.title_edit.setFocus()
        self.title_edit.selectAll()

    def eventFilter(self, obj, event):
        if (obj is self.link_edit and event.type() == QEvent.KeyPress
                and event.key() in (Qt.Key_Return, Qt.Key_Enter) and self.lookup):
            self._look_up()
            return True
        return super().eventFilter(obj, event)

    def _look_up(self):
        """Re-read the details from whatever is in the Link box."""
        if not self.lookup:
            return
        link = self.link_edit.text().strip()
        if not links.looks_like_letterboxd_link(link):
            self.intro.setText("Paste a letterboxd.com or boxd.it link first, then press Look up.")
            return
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            info = self.lookup(link)
        except (directors.DirectorFetchError, OSError, ValueError) as problem:
            self.intro.setText(f"Couldn't read that link ({problem}). Check it, or fill in the details yourself:")
            return
        finally:
            QApplication.restoreOverrideCursor()
        self.title_edit.setText(info.title or self.title_edit.text())
        self.year_edit.setText(str(info.year) if info.year else self.year_edit.text())
        self.directors_edit.setText(", ".join(info.directors))
        self.link_edit.setText(info.url or link)
        self.intro.setText("Looked up from the link. Check the details, then add the movie:")

    def _skip(self):
        self.skipped = True
        self.reject()

    def accept(self):
        year = self.year_edit.text().strip()
        if not self.title_edit.text().strip():
            QMessageBox.warning(self, self.windowTitle(), "Please enter the movie's title.")
        elif year and not (year.isdigit() and 1870 <= int(year) <= 2200):
            QMessageBox.warning(self, self.windowTitle(), "The year should be four digits, like 1986 (or empty).")
        else:
            super().accept()

    def values(self):
        year = self.year_edit.text().strip()
        return (
            self.title_edit.text().strip(),
            int(year) if year else None,
            self.directors_edit.text().strip(),
            self.link_edit.text().strip(),
        )


# Manually Added Movies: which sort (a queries.MANUAL_SORTS key) each
# column's header click picks. Every column is sortable there.
MANUAL_SORT_COLUMNS = {0: "title", 1: "year", 2: "director", 3: "files", 4: "status", 5: "added"}


def local_date(utc_text):
    """'2026-12-02 04:30:00' (UTC, as SQLite stores it) -> your local date.

    Shown as a local date because a movie added on an evening in, say, New
    York is already "tomorrow" in UTC. Returns (date, full local time).
    """
    if not utc_text:
        return "", ""
    try:
        moment = datetime.fromisoformat(utc_text).replace(tzinfo=timezone.utc).astimezone()
    except ValueError:
        return utc_text, utc_text  # not the format we expect: show it as is
    return moment.strftime("%Y-%m-%d"), moment.strftime("%Y-%m-%d %H:%M")


class ManualMoviesDialog(QDialog):
    """The Manually Added Movies list, with merge review.

    Top: every movie you added by hand and where it stands. Bottom: every
    potential merge, including ones you earlier said No to, each of which
    you can merge now. The window does the actual changes (so the main list
    refreshes); this dialog just reloads itself afterwards.
    """

    def __init__(self, window):
        super().__init__(window)
        self.window_ = window
        self.setWindowTitle("Manually Added Movies")
        self._widths_set = False

        self.movies = QTreeWidget()
        self.movies.setHeaderLabels(["Title", "Year", "Director", "Files", "Status", "Added"])
        self.movies.setRootIsDecorated(False)
        # Click a header to sort, again to reverse, like the main list. Qt's
        # own sorting stays off (it compares the shown text, so "10" files
        # would land before "9"); queries.sort_manual_rows sorts real values.
        header = self.movies.header()
        header.setSectionsClickable(True)
        header.setSortIndicatorShown(True)
        header.sectionClicked.connect(self._on_header_clicked)
        self.movies.setSelectionMode(QTreeWidget.ExtendedSelection)
        self.movies.header().setSectionResizeMode(QHeaderView.Interactive)
        self.movies.setContextMenuPolicy(Qt.CustomContextMenu)
        self.movies.customContextMenuRequested.connect(self._show_movie_menu)
        self.movies.itemSelectionChanged.connect(self._update_edit_button)
        self.edit_button = QPushButton("Edit...")
        self.edit_button.clicked.connect(self._edit_selected)
        self.remove_button = QPushButton("Remove selected")
        self.remove_button.setToolTip(
            "Removes it from this list. If it isn't in your Letterboxd list yet, "
            "the movie and its file links are deleted too (files on disk are never touched)."
        )
        self.remove_button.clicked.connect(self._remove_selected)

        self.merges = QListWidget()
        self.merges.setSelectionMode(QListWidget.ExtendedSelection)
        self.merge_button = QPushButton("Merge selected")
        self.merge_all_button = QPushButton("Merge all")
        self.merge_button.clicked.connect(lambda: self._merge(selected_only=True))
        self.merge_all_button.clicked.connect(lambda: self._merge(selected_only=False))
        close = QPushButton("Close")
        close.clicked.connect(self.accept)

        top_buttons = QHBoxLayout()
        top_buttons.addWidget(self.edit_button)
        top_buttons.addWidget(self.remove_button)
        top_buttons.addStretch(1)
        merge_buttons = QHBoxLayout()
        merge_buttons.addWidget(self.merge_button)
        merge_buttons.addWidget(self.merge_all_button)
        merge_buttons.addStretch(1)
        merge_buttons.addWidget(close)

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("<b>Movies you added by hand</b>"))
        layout.addWidget(self.movies, stretch=2)
        layout.addLayout(top_buttons)
        layout.addWidget(QLabel(
            "<b>Possible merges</b> &mdash; a manual movie that looks like a film "
            "now in your Letterboxd list (manual &rarr; Letterboxd)"
        ))
        layout.addWidget(self.merges, stretch=1)
        layout.addLayout(merge_buttons)
        self.resize(800, 560)
        self.reload()

    def reload(self):
        conn = self.window_.conn
        manual = links.list_manual_movies(conn)
        candidates = links.find_merge_candidates(conn, include_declined=True)
        duplicate_of = {c.manual_id: c for c in candidates}

        self.rows = []
        for movie in manual:
            if movie.in_list:
                status = "Now in your Letterboxd list"
            elif movie.movie_id in duplicate_of:
                other = duplicate_of[movie.movie_id]
                status = f"Possible duplicate of {other.target_title} ({other.target_year or '?'})"
            else:
                status = "Added manually"
            self.rows.append(queries.ManualRow(movie, status))
        self._fill_movies()
        if not self._widths_set:  # only once, so a reload keeps your widths
            for column, width in enumerate((220, 50, 140, 45, 200, 85)):
                self.movies.setColumnWidth(column, width)
            self._widths_set = True

        self.merges.clear()
        for c in candidates:
            text = (
                f"{c.manual_title} ({c.manual_year or '?'})  \u2192  "
                f"{c.target_title} ({c.target_year or '?'})"
            )
            if c.declined:
                text += "   (you said No earlier)"
            item = QListWidgetItem(text)
            item.setData(Qt.UserRole, (c.manual_id, c.target_id))
            self.merges.addItem(item)
        has_merges = self.merges.count() > 0
        self.merge_button.setEnabled(has_merges)
        self.merge_all_button.setEnabled(has_merges)
        self.remove_button.setEnabled(bool(manual))
        self._update_edit_button()

    def _fill_movies(self):
        """Show self.rows in the window's current sort order, keeping the
        same movies selected (so sorting never loses your selection)."""
        selected = {item.data(0, Qt.UserRole) for item in self.movies.selectedItems()}
        column, descending = self.window_.manual_sort
        self.movies.clear()
        for row in queries.sort_manual_rows(self.rows, column, descending):
            movie = row.movie
            added, added_full = local_date(movie.added_at)
            item = QTreeWidgetItem([
                movie.title, str(movie.year or ""), movie.directors or "",
                str(movie.files) if movie.files else "", row.status, added,
            ])
            item.setToolTip(5, f"Added {added_full}" if added_full else "")
            item.setData(0, Qt.UserRole, movie.movie_id)
            item.setData(0, Qt.UserRole + 1, movie)  # full details, for Edit
            self.movies.addTopLevelItem(item)
            if movie.movie_id in selected:
                item.setSelected(True)
        self._show_sort_arrow()

    def _on_header_clicked(self, column):
        """First click: the column's natural direction (A-Z, newest, most
        files...). Clicking the same column again reverses it."""
        key = MANUAL_SORT_COLUMNS[column]
        current, descending = self.window_.manual_sort
        if key == current:
            descending = not descending
        else:
            descending = queries.MANUAL_SORTS[key][1]
        self.window_.manual_sort = (key, descending)
        self.window_.schedule_save()  # remembered in ui_settings.json
        self._fill_movies()

    def _show_sort_arrow(self):
        """Put the arrow on the sorted column (Qt moves it on every click by
        itself, so it's set again after each sort)."""
        key, descending = self.window_.manual_sort
        column = next((c for c, k in MANUAL_SORT_COLUMNS.items() if k == key), 5)
        header = self.movies.header()
        header.blockSignals(True)  # setting the arrow isn't a click
        header.setSortIndicator(column, Qt.DescendingOrder if descending else Qt.AscendingOrder)
        header.blockSignals(False)

    def _editable_selection(self):
        """The selected movie's details if exactly one editable movie is
        selected, else (None, reason it can't be edited)."""
        items = self.movies.selectedItems()
        if len(items) != 1:
            return None, "Select one movie to edit."
        movie = items[0].data(0, Qt.UserRole + 1)
        if movie.in_list:
            # Your Letterboxd export now owns its title and year; editing
            # them here would just create a duplicate on the next import.
            return None, "This movie is now in your Letterboxd list, so its details come from there."
        return movie, ""

    def _update_edit_button(self):
        movie, reason = self._editable_selection()
        self.edit_button.setEnabled(movie is not None)
        self.edit_button.setToolTip("Change the title, year, director(s) or link" if movie else reason)

    def _edit_selected(self):
        movie, _reason = self._editable_selection()
        if movie and self.window_.edit_manual(movie):
            self.reload()

    def _show_movie_menu(self, position):
        item = self.movies.itemAt(position)
        if item is None:
            return
        if not item.isSelected():
            self.movies.setCurrentItem(item)  # right-click outside the selection picks just that row
        menu = QMenu(self)
        edit_action = menu.addAction("Edit...")
        movie, reason = self._editable_selection()
        edit_action.setEnabled(movie is not None)
        edit_action.setToolTip(reason)
        remove_action = menu.addAction("Remove")
        chosen = menu.exec(self.movies.viewport().mapToGlobal(position))
        if chosen == edit_action:
            self._edit_selected()
        elif chosen == remove_action:
            self._remove_selected()

    def _merge(self, selected_only):
        items = self.merges.selectedItems() if selected_only else [
            self.merges.item(i) for i in range(self.merges.count())
        ]
        pairs = list(dict.fromkeys(item.data(Qt.UserRole) for item in items))
        if pairs:
            self.window_.merge_pairs(pairs)
            self.reload()

    def _remove_selected(self):
        ids = [item.data(0, Qt.UserRole) for item in self.movies.selectedItems()]
        if ids:
            self.window_.remove_manual(ids)
            self.reload()


class BulkImportDialog(QDialog):
    """Review what Bulk Import suggests before anything is saved.

    Rows are grouped: files to link to a movie already in your library, files
    that become new movies, and doubtful ones to check first (unticked).
    Untick anything that looks wrong; group rows tick/untick a whole group.
    chosen() gives the ticked ImportProposal objects.
    """

    COLUMNS = ["File", "Title (from file)", "Year", "Res", "→ Movie", "Scanner's match", "Note"]

    def __init__(self, parent, proposals, skipped):
        super().__init__(parent)
        self.setWindowTitle("Bulk Import Well-Named Files")

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(self.COLUMNS)
        self.tree.header().setSectionResizeMode(QHeaderView.Interactive)
        self.tree.setUniformRowHeights(True)  # keeps a long list quick

        groups = [
            ("Link to a movie already in your library",
             [p for p in proposals if p.sure and p.movie_id is not None]),
            ("Add as a new movie (title and year from the file name)",
             [p for p in proposals if p.sure and p.movie_id is None]),
            ("Check these first (not ticked)", [p for p in proposals if not p.sure]),
        ]
        self.tree.blockSignals(True)
        for heading, members in groups:
            if not members:
                continue
            group = QTreeWidgetItem([f"{heading}  ({len(members)})"])
            group.setFlags(group.flags() | Qt.ItemIsUserCheckable | Qt.ItemIsAutoTristate)
            group.setFirstColumnSpanned(True)
            font = group.font(0)
            font.setBold(True)
            group.setFont(0, font)
            self.tree.addTopLevelItem(group)
            for p in members:
                row = QTreeWidgetItem([
                    PureWindowsPath(p.path).name, p.title, str(p.year), p.resolution,
                    p.movie_label + ("  (new)" if p.movie_id is None else ""),
                    p.matched_to, p.note,
                ])
                row.setToolTip(0, p.path)
                row.setFlags(row.flags() | Qt.ItemIsUserCheckable)
                row.setCheckState(0, Qt.Checked if p.sure else Qt.Unchecked)
                row.setData(0, Qt.UserRole, p)
                group.addChild(row)
            group.setExpanded(True)
        self.tree.blockSignals(False)
        for column, width in enumerate((300, 200, 50, 55, 220, 200, 260)):
            self.tree.setColumnWidth(column, width)
        self.tree.itemChanged.connect(self._update_summary)

        skipped_text = (
            f"Left out: {skipped['tv']} TV episodes, {skipped['extras']} extras/featurettes/samples, "
            f"{skipped['messy']} files without a clear "
            f"title + year + resolution, {skipped['rejected']} you already marked \"not this movie\". "
            "Only drives and shares ticked in the sidebar are included, minus excluded folders."
        )
        intro = QLabel(
            "Nothing has been saved yet. Untick anything that looks wrong, then Import. "
            "No Letterboxd requests are made here."
        )
        intro.setWordWrap(True)
        skipped_label = QLabel(skipped_text)
        skipped_label.setWordWrap(True)
        skipped_label.setStyleSheet("color: gray;")
        self.summary = QLabel()

        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Ok).setText("Import selected")
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(intro)
        layout.addWidget(self.tree, stretch=1)
        layout.addWidget(skipped_label)
        bottom = QHBoxLayout()
        bottom.addWidget(self.summary, stretch=1)
        bottom.addWidget(self.buttons)
        layout.addLayout(bottom)
        self.resize(1200, 700)
        self._update_summary()

    def chosen(self):
        """Every ticked proposal."""
        picked = []
        for g in range(self.tree.topLevelItemCount()):
            group = self.tree.topLevelItem(g)
            for i in range(group.childCount()):
                row = group.child(i)
                if row.checkState(0) == Qt.Checked:
                    picked.append(row.data(0, Qt.UserRole))
        return picked

    def _update_summary(self, *_args):
        picked = self.chosen()
        links_ = sum(1 for p in picked if p.movie_id is not None)
        new_movies = len({(p.title.casefold(), p.year) for p in picked if p.movie_id is None})
        new_files = len(picked) - links_
        self.summary.setText(
            f"Selected: {links_} files to link to existing movies, "
            f"{new_files} files as {new_movies} new movies."
        )
        self.buttons.button(QDialogButtonBox.Ok).setEnabled(bool(picked))


class FileTree(QTreeWidget):
    """The results tree, plus an optional green box around confirmed files.

    Rows whose first cell carries CONFIRMED_ROLE data get a translucent
    green rounded box across the full row, drawn on top of the normal row
    so it still shows when the row is selected. Turn it off by setting
    `highlight_confirmed = False` (the View menu does this).
    """

    CONFIRMED_ROLE = Qt.UserRole + 4

    def __init__(self):
        super().__init__()
        self.highlight_confirmed = True

    def drawRow(self, painter, option, index):
        super().drawRow(painter, option, index)
        if not self.highlight_confirmed:
            return
        item = self.itemFromIndex(index)
        if item is None or not item.data(0, self.CONFIRMED_ROLE):
            return
        # Span every column, and follow horizontal scrolling.
        box = QRect(
            -self.horizontalOffset(), option.rect.top(),
            self.header().length(), option.rect.height(),
        ).adjusted(1, 1, -2, -1)
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QPen(CONFIRMED_BORDER, 1.2))
        painter.setBrush(CONFIRMED_FILL)
        painter.drawRoundedRect(box, 3, 3)
        painter.restore()


class SyncDialog(QDialog):
    """File > Sync Settings: switch sync on or off, pick the shared folder,
    and name this computer. See sync.py for how syncing works.

    Only config.json is changed here; the window runs the actual sync after
    the dialog closes (see MainWindow.sync_settings).
    """

    def __init__(self, window):
        super().__init__(window)
        self.setWindowTitle("Sync Settings")
        current = sync.load_settings()
        cfg = config.load_config()

        self.enabled_box = QCheckBox("Sync with other computers through a shared folder")
        self.enabled_box.setChecked(current.enabled)
        self.folder_box = QLineEdit(cfg.get("sync_folder", ""))
        self.folder_box.setPlaceholderText(r"e.g. ...\Dropbox\Bridge Sync")
        browse = QPushButton("Browse...")
        browse.clicked.connect(self._browse)
        folder_row = QHBoxLayout()
        folder_row.addWidget(self.folder_box, 1)
        folder_row.addWidget(browse)
        self.machine_box = QLineEdit(current.machine)
        self.machine_box.setToolTip(
            "How this computer is named in the sync folder. Each computer needs its own name."
        )

        form = QFormLayout()
        form.addRow("Shared folder:", folder_row)
        form.addRow("This computer:", self.machine_box)

        explain = QLabel(
            "Use a folder that Dropbox, OneDrive or a similar program keeps in step "
            "between your computers. Bridge only reads and writes files there; that "
            "program does the copying.<br><br>"
            "<b>Shared:</b> confirmed and deconfirmed files, manually added movies, "
            "directors, Letterboxd exports.<br>"
            "<b>Kept on this computer:</b> drives and scan results, Plex, Everything, "
            "window layout."
        )
        explain.setWordWrap(True)

        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self._show_status()

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(self.enabled_box)
        layout.addLayout(form)
        layout.addWidget(explain)
        layout.addWidget(self.status)
        layout.addStretch(1)
        layout.addWidget(buttons)

        self.enabled_box.toggled.connect(self._update_enabled)
        self._update_enabled()
        self.resize(560, 0)

    def _update_enabled(self):
        on = self.enabled_box.isChecked()
        for widget in (self.folder_box, self.machine_box):
            widget.setEnabled(on)

    def _browse(self):
        chosen = QFileDialog.getExistingDirectory(
            self, "Choose the shared sync folder", self.folder_box.text() or str(Path.home())
        )
        if chosen:
            self.folder_box.setText(str(Path(chosen)))

    def _show_status(self):
        """Last sync, and which computers already use the folder."""
        lines = []
        last = sync.last_sync_time(DB_PATH)
        lines.append(f"<b>Last synced:</b> {local_date(last)[1] if last else 'never'}")
        folder = Path(self.folder_box.text()) if self.folder_box.text() else None
        if folder and (folder / sync.DECISIONS_DIR).is_dir():
            computers = sync.list_computers(folder)
            if computers:
                me = sync.safe_name(self.machine_box.text())
                listed = ", ".join(
                    f"{name}{' (this one)' if name == me else ''}: {when:%Y-%m-%d %H:%M}"
                    for name, when in computers.items()
                )
                lines.append(f"<b>Computers in this folder:</b> {listed}")
        self.status.setText("<br>".join(lines))

    def accept(self):
        folder = self.folder_box.text().strip().strip('"')
        if self.enabled_box.isChecked():
            if not folder or not Path(folder).is_dir():
                QMessageBox.warning(self, "Sync Settings", "Choose a folder that exists.")
                return
            if Path(folder).resolve().is_relative_to(config.HERE.resolve()):
                # Bridge's own folder (or data/) would sync movies.db itself,
                # which is exactly what this design avoids.
                QMessageBox.warning(
                    self, "Sync Settings",
                    "Choose a folder outside Bridge's own folder.",
                )
                return
        config.save_config({
            "sync_enabled": self.enabled_box.isChecked(),
            "sync_folder": folder,
            "machine_name": sync.safe_name(self.machine_box.text()),
        })
        super().accept()


class MainWindow(QMainWindow):
    def __init__(self, conn):
        super().__init__()
        self.conn = conn
        self.setWindowTitle("Bridge")

        # Refresh is debounced through this timer (see REFRESH_DELAY_MS).
        self.refresh_timer = QTimer(self)
        self.refresh_timer.setSingleShot(True)
        self.refresh_timer.setInterval(REFRESH_DELAY_MS)
        self.refresh_timer.timeout.connect(self.refresh)

        # 100% zoom = whatever font the system gave the application.
        self.base_font = QApplication.font()
        if self.base_font.pointSizeF() <= 0:
            self.base_font.setPointSizeF(9.0)
        self.zoom_factor = 1.0

        # Settings are saved shortly after the last change (see SAVE_DELAY_MS).
        # `_ready` stays False during startup so that restoring the saved
        # state doesn't immediately trigger a pointless save.
        self._ready = False
        self._status_text = ""        # the normal status bar message
        self._thread = None           # background task, if one is running
        self._worker = None
        self._task_notes = []
        self.last_scan_seconds = None  # how long the last rescan took
        self.results = []              # the movies currently listed (for auto-confirm)
        self.manual_sort = queries.DEFAULT_MANUAL_SORT  # Manually Added Movies' sort
        self._header_restored = False  # True if saved column widths were loaded
        self.save_timer = QTimer(self)
        self.save_timer.setSingleShot(True)
        self.save_timer.setInterval(SAVE_DELAY_MS)
        self.save_timer.timeout.connect(self.save_now)

        self._build_ui()
        self._build_toolbar()
        self._build_view_menu()
        # An application-wide event filter lets Ctrl + mouse wheel zoom
        # no matter which widget the mouse is over (see eventFilter below).
        QApplication.instance().installEventFilter(self)

        self._apply_settings(load_settings())
        self.set_zoom(self.zoom_factor)  # applies fonts at the restored zoom
        self.refresh()                   # first fill of the results tree
        if not self._header_restored:
            # No saved column widths yet: size them to fit once the window is
            # on screen (so the width of the list is known).
            QTimer.singleShot(0, self.fit_columns)
        self._ready = True

        # Sync (when switched on, see sync.py): once at startup, a few
        # seconds after each change you make (SYNC_DELAY_MS, so a burst of
        # confirmations becomes one sync), and every SYNC_EVERY_MS to pick up
        # what the other computers did while this one stays open.
        self.sync_timer = QTimer(self)
        self.sync_timer.setSingleShot(True)
        self.sync_timer.setInterval(SYNC_DELAY_MS)
        self.sync_timer.timeout.connect(lambda: self.run_sync(auto=True))
        self.sync_heartbeat = QTimer(self)
        self.sync_heartbeat.setInterval(SYNC_EVERY_MS)
        self.sync_heartbeat.timeout.connect(lambda: self.run_sync(auto=True))
        self.sync_heartbeat.start()
        self._offered_exports = set()  # shared exports already offered this session
        self._closing = False          # True during closeEvent's last sync
        self._update_sync_label()
        QTimer.singleShot(200, lambda: self.run_sync(auto=True))

        # Once the window is up, offer to merge any manually added movies that
        # now appear in the Letterboxd list (e.g. after re-running database.py).
        QTimer.singleShot(400, self.check_merges)

    # ------------------------------------------------------------------
    # Building the window
    # ------------------------------------------------------------------
    def _build_ui(self):
        # --- Top row: search, sort, expand/collapse ---
        self.search_box = QLineEdit()
        self.search_box.setPlaceholderText("Search movies...")
        self.search_box.setClearButtonEnabled(True)
        self.search_box.textChanged.connect(self.schedule_refresh)
        # Wide but capped, so it stays tidy on a fullscreen window. The
        # font size and height are set in set_zoom() so they follow zoom.
        self.search_box.setMinimumWidth(450)
        self.search_box.setMaximumWidth(950)
        self.search_box.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        # The current sort: a column key from queries.MOVIE_SORTS and its
        # direction. Changed by clicking a column header (_on_header_clicked).
        self.sort_column, self.sort_descending = queries.DEFAULT_SORT

        expand_button = QPushButton("Expand all")
        collapse_button = QPushButton("Collapse all")

        # Equal stretches on both sides keep the search box centered.
        top_row = QHBoxLayout()
        top_row.addStretch(1)
        top_row.addWidget(self.search_box, stretch=4)
        top_row.addStretch(1)

        # Expand/collapse sit just above the results list.
        # Scope tabs (All / Watched / Watchlist) on the left of the same row.
        self.scope_keys = list(queries.SCOPES)
        self.scope_bar = QTabBar()
        self.scope_bar.setDrawBase(False)
        self.scope_bar.setExpanding(False)
        for key in self.scope_keys:
            self.scope_bar.addTab(queries.SCOPES[key])
        self.scope_bar.currentChanged.connect(self.schedule_refresh)

        controls_row = QHBoxLayout()
        controls_row.addWidget(self.scope_bar)
        controls_row.addStretch()
        controls_row.addWidget(expand_button)
        controls_row.addWidget(collapse_button)

        right_panel = QWidget()
        right_layout = QVBoxLayout(right_panel)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.addLayout(controls_row)

        # --- Results tree (right side) ---
        self.tree = FileTree()
        self.tree.setHeaderLabels(
            ["Movie / File", "Year", "Match", "Size", "Place", "Log Date", "Director",
             "Manual", "Watchlist Date"]
        )
        self.tree.setAlternatingRowColors(True)
        self.tree.setUniformRowHeights(True)
        # Every column can be dragged to resize (double-click a divider to fit
        # that column to its contents) and dragged to reorder. Widths and
        # order are remembered between runs.
        header = self.tree.header()
        header.setSectionsMovable(True)
        header.setMinimumSectionSize(40)
        header.moveSection(DIRECTOR_COLUMN, 2)  # Director sits after Year
        self._setup_header_modes()
        header.sectionResized.connect(self.schedule_save)
        header.sectionMoved.connect(self.schedule_save)
        # Clicking a header sorts by that column (see _on_header_clicked).
        # The tree's own sorting stays OFF: it would compare the text on
        # screen ("999 MB" above "1.2 GB") and shuffle the file rows.
        header.sectionClicked.connect(self._on_header_clicked)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._show_context_menu)
        # Shift/Ctrl-click several rows to confirm (or link) them together.
        self.tree.setSelectionMode(QTreeWidget.ExtendedSelection)
        # Enter / double-click on a row in the Unmatched files tab opens the
        # "link to a movie" picker.
        self.tree.itemActivated.connect(self._on_item_activated)
        # Space confirms / un-confirms the selected file rows. It is tied to
        # the tree itself (not the whole window) so typing a space in the
        # search box still works.
        self.confirm_shortcut = QShortcut(QKeySequence(Qt.Key_Space), self.tree)
        self.confirm_shortcut.setContext(Qt.WidgetShortcut)
        self.confirm_shortcut.activated.connect(self.toggle_confirm_selected)
        # Backspace deconfirms ("this file is not this movie") or restores.
        self.deconfirm_shortcut = QShortcut(QKeySequence(Qt.Key_Backspace), self.tree)
        self.deconfirm_shortcut.setContext(Qt.WidgetShortcut)
        self.deconfirm_shortcut.activated.connect(self.toggle_deconfirm_selected)
        # L: link the selected file(s) to a different movie, in any tab.
        self.link_shortcut = QShortcut(QKeySequence(Qt.Key_L), self.tree)
        self.link_shortcut.setContext(Qt.WidgetShortcut)
        self.link_shortcut.activated.connect(self._link_selected_files)
        # F: find the selected file(s) on Letterboxd automatically, then link.
        self.autofind_shortcut = QShortcut(QKeySequence(Qt.Key_F), self.tree)
        self.autofind_shortcut.setContext(Qt.WidgetShortcut)
        self.autofind_shortcut.activated.connect(self.auto_find_and_link)
        # R: search again for the selected movie(s), e.g. after adding a file.
        self.refresh_shortcut = QShortcut(QKeySequence(Qt.Key_R), self.tree)
        self.refresh_shortcut.setContext(Qt.WidgetShortcut)
        self.refresh_shortcut.activated.connect(self.refresh_selected_movies)
        expand_button.clicked.connect(self.tree.expandAll)
        collapse_button.clicked.connect(self.tree.collapseAll)

        # --- Sidebar (left side): filters on top, info panel below ---
        sidebar = QWidget()
        sidebar_layout = QVBoxLayout(sidebar)
        sidebar_layout.setContentsMargins(0, 0, 0, 0)

        filter_area = QWidget()
        self.filter_layout = QVBoxLayout(filter_area)
        self._build_filter_sections()
        self.filter_layout.addStretch()

        self.filter_scroll = QScrollArea()
        self.filter_scroll.setWidgetResizable(True)
        self.filter_scroll.setWidget(filter_area)
        self.filter_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        sidebar_layout.addWidget(self.filter_scroll, stretch=1)

        # Info (totals) is pinned under the filters, outside their scroll
        # area. Collapsing it leaves just its "▶ Info" header in the bottom
        # left, and the filters above stretch into the freed space.
        self.info_section = CollapsibleSection("Info", expanded=True, select_buttons=False)
        self.info_label = QLabel()
        self.info_label.setWordWrap(True)
        self.info_label.setTextFormat(Qt.RichText)
        self.info_section.add_widget(self.info_label)
        sidebar_layout.addWidget(self.info_section)

        # --- Put it all together ---
        self.splitter = splitter = QSplitter(Qt.Horizontal)
        right_layout.addWidget(self.tree)
        splitter.addWidget(sidebar)
        splitter.addWidget(right_panel)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([280, 900])
        splitter.splitterMoved.connect(self.schedule_save)

        central = QWidget()
        central_layout = QVBoxLayout(central)
        central_layout.addLayout(top_row)
        central_layout.addWidget(splitter, stretch=1)
        self.setCentralWidget(central)

    def _build_filter_sections(self):
        """Create the collapsible filter sections from the database."""
        # Confidence (fixed choices). Defaults match your preference:
        # trusted matches on, noisy low matches and "not found" off.
        self.confidence_section = CollapsibleSection("Confidence", expanded=True)
        self.confidence_section.add_checkbox("✔ Confirmed", True, "confirmed", key="confirmed")
        self.confidence_section.add_checkbox("✅ Strong", True, "strong", key="strong")
        self.confidence_section.add_checkbox("🟡 Basic", True, "basic", key="basic")
        self.confidence_section.add_checkbox("⚠️ Low", False, "low", key="low")
        self.confidence_section.add_checkbox("🚫 Deconfirmed", False, "deconfirmed", key="deconfirmed")
        self.confidence_section.add_checkbox("❌ Not found", False, "not_found", key="not_found")
        self.confidence_section.changed.connect(self.schedule_refresh)
        self.confidence_section.toggle_button.clicked.connect(self.schedule_save)
        self.filter_layout.addWidget(self.confidence_section)

        # Places come from the data: one checkbox per drive, share or server.
        places = queries.get_places(self.conn)
        section_specs = [
            ("local", "Drives", True, True),            # (kind, title, expanded, ticked)
            ("network", "Network shares", True, True),
            ("remote", "Plex servers", False, False),   # off by default
        ]
        self.place_sections = {}
        for kind, title, expanded, ticked in section_specs:
            kind_places = [p for p in places if p.kind == kind]
            if not kind_places:
                continue  # no such places in the database yet
            section = CollapsibleSection(title, expanded=expanded)
            for place in kind_places:
                section.add_checkbox(place.name, ticked, place.id, key=place.name)
            section.changed.connect(self.schedule_refresh)
            section.toggle_button.clicked.connect(self.schedule_save)
            self.filter_layout.addWidget(section)
            self.place_sections[kind] = section

        # Folders to exclude: a list plus Add / Remove buttons.
        self.exclude_section = CollapsibleSection(
            "Folders to exclude", expanded=False, select_buttons=False
        )
        self.exclude_list = QListWidget()
        self.exclude_list.setMaximumHeight(110)
        self.exclude_list.setSelectionMode(QListWidget.ExtendedSelection)
        add_button = QPushButton("Add folder...")
        remove_button = QPushButton("Remove selected")
        add_button.clicked.connect(self._add_excluded_folder)
        remove_button.clicked.connect(self._remove_excluded_folders)
        button_row = QHBoxLayout()
        button_row.addWidget(add_button)
        button_row.addWidget(remove_button)
        self.exclude_section.toggle_button.clicked.connect(self.schedule_save)
        self.exclude_section.add_widget(self.exclude_list)
        self.exclude_section.content_layout.addLayout(button_row)
        self.filter_layout.addWidget(self.exclude_section)

    # ------------------------------------------------------------------
    # Reading the controls and refreshing the results
    # ------------------------------------------------------------------
    def schedule_refresh(self, *_):
        """(Re)start the short timer; the refresh happens when it fires."""
        self.refresh_timer.start()
        self.schedule_save()

    # ------------------------------------------------------------------
    # Saved settings
    # ------------------------------------------------------------------
    def schedule_save(self, *_):
        """(Re)start the save timer; the file is written when it fires."""
        if self._ready:
            self.save_timer.start()

    def _collect_settings(self):
        """Gather everything worth remembering from the widgets."""
        sections = {"confidence": self.confidence_section.get_state(),
                    "exclude": self.exclude_section.get_state(),
                    "info": self.info_section.get_state()}
        for kind, section in self.place_sections.items():
            sections[kind] = section.get_state()
        return {
            "zoom": self.zoom_factor,
            # Window position/size/maximized, packed as text for the JSON file.
            "geometry": bytes(self.saveGeometry().toBase64()).decode("ascii"),
            "splitter": self.splitter.sizes(),
            "sort": {"column": self.sort_column, "descending": self.sort_descending},
            "manual_sort": {"column": self.manual_sort[0], "descending": self.manual_sort[1]},
            "scope": self.scope_key(),
            # Column widths and order, packed as text for the JSON file.
            "header": bytes(self.tree.header().saveState().toBase64()).decode("ascii"),
            "highlight_confirmed": self.highlight_action.isChecked(),
            "last_scan_seconds": self.last_scan_seconds,
            "excluded_folders": self._excluded_folders(),
            "sections": sections,
        }

    def save_now(self):
        save_settings(self._collect_settings())

    def _apply_settings(self, saved):
        """Put saved values back into the widgets (anything missing or
        invalid is simply skipped, leaving the default in place)."""
        zoom = saved.get("zoom")
        if isinstance(zoom, (int, float)):
            self.zoom_factor = max(ZOOM_MIN, min(ZOOM_MAX, float(zoom)))

        geometry = saved.get("geometry")
        if isinstance(geometry, str):
            self.restoreGeometry(QByteArray.fromBase64(geometry.encode("ascii")))

        sizes = saved.get("splitter")
        if isinstance(sizes, list) and len(sizes) == 2 and all(isinstance(n, int) for n in sizes):
            self.splitter.setSizes(sizes)

        sort = saved.get("sort")
        if isinstance(sort, str):  # saved by the old Sort dropdown
            sort = queries.OLD_SORT_NAMES.get(sort)
        elif isinstance(sort, dict):
            sort = (sort.get("column"), sort.get("descending"))
        known = (*queries.MOVIE_SORTS, *queries.UNMATCHED_SORTS)
        if sort and sort[0] in known and isinstance(sort[1], bool):
            self.sort_column, self.sort_descending = sort

        manual_sort = saved.get("manual_sort")
        if (isinstance(manual_sort, dict) and manual_sort.get("column") in queries.MANUAL_SORTS
                and isinstance(manual_sort.get("descending"), bool)):
            self.manual_sort = (manual_sort["column"], manual_sort["descending"])

        scope = saved.get("scope")
        if scope in self.scope_keys:
            self.scope_bar.blockSignals(True)
            self.scope_bar.setCurrentIndex(self.scope_keys.index(scope))
            self.scope_bar.blockSignals(False)

        seconds = saved.get("last_scan_seconds")
        if isinstance(seconds, (int, float)):
            self.last_scan_seconds = float(seconds)

        header_state = saved.get("header")
        if isinstance(header_state, str):
            restored = self.tree.header().restoreState(
                QByteArray.fromBase64(header_state.encode("ascii"))
            )
            self._header_restored = bool(restored)
            self._setup_header_modes()  # restoring can change the resize modes

        highlight = saved.get("highlight_confirmed")
        if isinstance(highlight, bool):
            self.highlight_action.setChecked(highlight)

        self._apply_filter_state(saved)

    def _apply_filter_state(self, saved):
        """Restore the sidebar's checkboxes, section states and exclusions."""
        for folder in saved.get("excluded_folders", []):
            if isinstance(folder, str):
                self.exclude_list.addItem(folder)

        sections = saved.get("sections", {})
        all_sections = {"confidence": self.confidence_section,
                        "exclude": self.exclude_section, "info": self.info_section,
                        **self.place_sections}
        for name, section in all_sections.items():
            if isinstance(sections.get(name), dict):
                section.apply_state(sections[name])

    def _rebuild_filter_sections(self):
        """Rebuild the sidebar from the database (after a scan may have
        added new drives or servers), keeping every choice you'd made."""
        saved = self._collect_settings()
        while self.filter_layout.count():
            item = self.filter_layout.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        self._build_filter_sections()
        self.filter_layout.addStretch()
        self._apply_filter_state(saved)

    def closeEvent(self, event):
        """Stop any running task, then save one last time."""
        if self._thread is not None:
            self._worker.cancel_event.set()
            self._thread.quit()
            self._thread.wait(15000)  # give it a moment to wind down
        # A last sync, so changes from the last few seconds reach the sync
        # folder before this computer is switched off. (Skipped if a task
        # was still running: run_sync waits for tasks, and the next start
        # syncs anyway.)
        self._closing = True
        self.sync_timer.stop()
        self.sync_heartbeat.stop()
        self.run_sync(auto=True)
        self.save_now()
        super().closeEvent(event)

    def _checked_place_ids(self, kinds):
        ids = []
        for kind in kinds:
            if kind in self.place_sections:
                ids += self.place_sections[kind].checked_data()
        return ids

    def _excluded_folders(self):
        return [self.exclude_list.item(i).text() for i in range(self.exclude_list.count())]

    def _setup_header_modes(self):
        """Make every column manually resizable (and not stretching), and
        the headers clickable for sorting with the ▲/▼ arrow showing.

        Called again after the saved column layout is restored, because
        that saved layout also records these switches. A layout saved
        before header sorting existed would otherwise turn clicking off.
        """
        header = self.tree.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.setSectionsClickable(True)
        header.setSortIndicatorShown(True)

    def _column_minimums(self):
        """The least width each column should have, whatever is listed right now.

        Columns no longer resize themselves as the list changes, so "fit to
        contents" must also leave room for text that isn't on screen yet
        (a "Deconfirmed" label, a long director name, a 4-digit year).
        """
        metrics = QFontMetrics(self.tree.font())

        def wide(text):
            return metrics.horizontalAdvance(text) + 28  # cell padding + icon room

        labels = (CONFIRMED_LABEL, DECONFIRMED_LABEL, "❌ Not found", "☁ Plex only", "⚠️ Low")
        return {
            1: wide("0000"),
            2: max(wide(text) for text in labels),
            3: wide("999.9 GB"),
            4: wide("D:"),
            5: wide("0000-00-00"),
            DIRECTOR_COLUMN: wide("Christopher Nolan"),
            MANUAL_COLUMN: wide("Manual"),
            WATCHLIST_COLUMN: wide("Watchlist Date"),
        }

    def _fit_column(self, column):
        """Fit one column to its contents (at least its minimum; Director is
        capped so one long list of names can't swallow the window)."""
        self.tree.resizeColumnToContents(column)
        header = self.tree.header()
        minimum = self._column_minimums().get(column, 0)
        width = max(header.sectionSize(column), minimum)
        if column == DIRECTOR_COLUMN:
            width = min(width, minimum * 2)
        header.resizeSection(column, width)

    def fit_columns(self):
        """Size the columns to their contents; the first column gets the rest."""
        header = self.tree.header()
        for column in range(1, header.count()):
            self._fit_column(column)
        others = sum(header.sectionSize(column) for column in range(1, header.count()))
        header.resizeSection(0, max(300, self.tree.viewport().width() - others))
        self.schedule_save()

    def refresh(self):
        """Run the query for the current filters and redraw everything."""
        scope = self.scope_key()
        # The Confirmed and Unmatched tabs ignore the Confidence boxes.
        self.confidence_section.setEnabled(scope not in SCOPES_WITHOUT_CONFIDENCE)
        self._show_sort_arrow()
        # Manual / Watchlist Date only appear on the All and Confirmed tabs.
        # (Watchlist already shows that date in its date column, and Unmatched
        # lists files, not movies.)
        hide_extras = scope not in SCOPES_WITH_EXTRA_COLUMNS
        header = self.tree.header()
        for column in (MANUAL_COLUMN, WATCHLIST_COLUMN):
            header.setSectionHidden(column, hide_extras)

        if scope == "unmatched":
            self.results = []
            files = queries.fetch_unmatched(
                self.conn,
                search=self.search_box.text(),
                local_place_ids=self._checked_place_ids(["local", "network"]),
                excluded_folders=self._excluded_folders(),
                # A movie-only sort (Year, Log Date...) falls back to path order.
                sort_column=self.sort_column,
                descending=self.sort_descending,
            )
            self._fill_unmatched_tree(files)
            self._update_info_unmatched(files)
            return

        confidence_choices = self.confidence_section.checked_data()
        results = queries.fetch_results(
            self.conn,
            search=self.search_box.text(),
            confidences=[c for c in confidence_choices if c != "not_found"],
            local_place_ids=self._checked_place_ids(["local", "network"]),
            remote_place_ids=self._checked_place_ids(["remote"]),
            include_not_found="not_found" in confidence_choices,
            excluded_folders=self._excluded_folders(),
            sort_column=self.sort_column,
            descending=self.sort_descending,
            scope=scope,
        )
        self.results = results
        self._fill_tree(results)
        self._update_info(results)

    def _sort_columns(self):
        """{column number: sort key} for the current tab's header clicks."""
        return UNMATCHED_SORT_COLUMNS if self.scope_key() == "unmatched" else MOVIE_SORT_COLUMNS

    def _on_header_clicked(self, column):
        """Sort by the clicked column, like Windows Explorer: the first click
        goes in that column's natural direction (A-Z, newest, biggest...),
        and clicking the same column again reverses it."""
        key = self._sort_columns().get(column)
        if key is None:          # Match: not sortable
            self._show_sort_arrow()  # Qt moved the arrow by itself; put it back
            return
        if key == self.sort_column:
            self.sort_descending = not self.sort_descending
        else:
            rules = queries.UNMATCHED_SORTS if self.scope_key() == "unmatched" else queries.MOVIE_SORTS
            self.sort_column = key
            self.sort_descending = rules[key][1]
        self.refresh()
        self.schedule_save()

    def _show_sort_arrow(self):
        """Put the header's ▲/▼ on the column that's actually sorted.

        Qt flips the arrow on any clicked header by itself, so this is
        called after every click and refresh to keep it truthful. A sort the
        current tab can't do (e.g. Log Date on Unmatched) shows on the first
        column, which is what that tab falls back to.
        """
        columns = self._sort_columns()
        column = next((c for c, key in columns.items() if key == self.sort_column), None)
        descending = self.sort_descending
        if column is None:
            column, descending = 0, False
        order = Qt.DescendingOrder if descending else Qt.AscendingOrder
        header = self.tree.header()
        header.blockSignals(True)  # setting the arrow isn't a click
        header.setSortIndicator(column, order)
        header.blockSignals(False)

    def _all_tree_items(self):
        """Every row in the tree in on-screen order (movies, then their files)."""
        items = []
        for index in range(self.tree.topLevelItemCount()):
            top = self.tree.topLevelItem(index)
            items.append(top)
            items.extend(top.child(i) for i in range(top.childCount()))
        return items

    def refresh_keep_position(self):
        """Refresh, then put the scroll position and selected row back.

        A plain refresh() rebuilds the tree and jumps to the top. After
        confirming something that would be annoying when you're working
        down a long list, so this restores where you were. If the selected
        row disappeared (a confirmed file leaving the list because the
        Confirmed box is unticked), the row now in its place is selected,
        which is the next one down.
        """
        scrollbar = self.tree.verticalScrollBar()
        scroll = scrollbar.value()
        items = self._all_tree_items()
        current = self.tree.currentItem()
        position = items.index(current) if current in items else None

        self.refresh()

        items = self._all_tree_items()
        if position is not None and items:
            self.tree.setCurrentItem(items[min(position, len(items) - 1)])
        scrollbar.setValue(scroll)

    def _fill_tree(self, results):
        # Turning off repainting while we add thousands of rows is much faster.
        self.tree.setUpdatesEnabled(False)
        self.tree.clear()
        bold = QFont(self.tree.font())
        bold.setBold(True)
        # Column titles (the Unmatched tab uses different ones). In the
        # Watchlist scope the date column holds the date added to the
        # watchlist, so it's titled to match the All tab's column of that name.
        date_title = "Watchlist Date" if self.scope_key() == "watchlist" else "Log Date"
        titles = ("Movie / File", "Year", "Match", "Size", "Place", date_title, "Director",
                  "Manual", "Watchlist Date")
        for column, title in enumerate(titles):
            self.tree.headerItem().setText(column, title)

        for movie in results:
            logged = queries.displayed_date(movie, self.sort_column, self.sort_descending) or ""
            top = QTreeWidgetItem([
                movie.title, str(movie.year or ""), "", "", "", logged, movie.directors or "",
                MANUAL_MARK if movie.manual else "", movie.watchlist_added or "",
            ])
            top.setFont(0, bold)
            if movie.directors:
                top.setToolTip(DIRECTOR_COLUMN, movie.directors)
            if movie.manual:
                top.setTextAlignment(MANUAL_COLUMN, Qt.AlignCenter)
                top.setToolTip(MANUAL_COLUMN, "Added by hand (not in your Letterboxd export)")
            # Stash (title, year, Letterboxd link) for the right-click menu.
            top.setData(0, Qt.UserRole + 1, (movie.title, movie.year, movie.letterboxd_url))
            top.setData(0, MOVIE_ID_ROLE, movie.movie_id)
            # Hovering a movie lists every dated log (rewatches included).
            tooltip = queries.describe_logs(movie)
            if tooltip:
                top.setToolTip(0, tooltip)
                top.setToolTip(5, tooltip)
            self.tree.addTopLevelItem(top)

            if not movie.files and not movie.servers:
                top.setText(2, "❌ Not found")
            elif not movie.files:
                top.setText(2, "☁ Plex only")
            elif any(f.confirmed for f in movie.files):
                top.setText(2, CONFIRMED_LABEL)
            elif all(f.deconfirmed for f in movie.files):
                top.setText(2, DECONFIRMED_LABEL)

            for f in movie.files:
                if f.confirmed:
                    label = CONFIRMED_LABEL
                elif f.deconfirmed:
                    label = DECONFIRMED_LABEL
                else:
                    label = f"{CONFIDENCE_ICONS[f.confidence]} {f.confidence.capitalize()}"
                child = QTreeWidgetItem(top, [
                    f.path, "", label,
                    queries.format_size(f.size_bytes), f.place_name,
                ])
                child.setToolTip(0, f.path)  # the full path, however narrow the column
                # Stash the path on the row so the right-click menu can use it,
                # and (movie, path, size, confirmed, deconfirmed) for the
                # Space / Backspace keys.
                child.setData(0, Qt.UserRole, f.path)
                child.setData(0, Qt.UserRole + 2, (
                    movie.movie_id, f.path, f.size_bytes, f.confirmed, f.deconfirmed,
                ))
                if f.confirmed:
                    child.setData(0, FileTree.CONFIRMED_ROLE, True)  # gets the green box
            for server in movie.servers:
                QTreeWidgetItem(top, [f"Available on {server}", "", "☁ Plex", "", server])

        self.tree.expandAll()
        self.tree.setUpdatesEnabled(True)

    def _update_info(self, results):
        summary = queries.summarize(results)
        scope = self.scope_key()
        total = queries.count_movies(self.conn, scope)
        scope_noun = {
            "all": "movies",
            "watched": "watched movies",
            "watchlist": "watchlist movies",
            "confirmed": "confirmed movies",
            "deconfirmed": "movies with deconfirmed files",
        }[scope]
        confirmed_total = queries.count_movies(self.conn, "confirmed")
        deconfirmed_total = queries.count_movies(self.conn, "deconfirmed")
        lines = [
            f"<b>{summary.movies}</b> of {total} {scope_noun} shown",
            f"✔ <b>{confirmed_total}</b> confirmed",
        ]
        if deconfirmed_total:
            lines.append(f"🚫 <b>{deconfirmed_total}</b> with deconfirmed files")
        lines += [
            f"<b>{summary.files}</b> {'file' if summary.files == 1 else 'files'} &middot; "
            f"<b>{queries.format_size(summary.total_bytes) or '0 MB'}</b>",
        ]
        if summary.per_place:
            lines.append("<br><i>Per drive / share:</i>")
            ordered = sorted(summary.per_place.items(), key=lambda kv: -kv[1][1])
            for name, (count, size) in ordered:
                noun = "file" if count == 1 else "files"
                lines.append(f"{name} &mdash; {count} {noun}, {queries.format_size(size) or '0 MB'}")
        self.info_label.setText("<br>".join(lines))
        self._set_status(f"Showing {summary.movies} of {total} {scope_noun} ({summary.files} files)")

    def _fill_unmatched_tree(self, files):
        """The Unmatched files tab: one flat row per video file not yet confirmed.

        The "Matched to" column shows the movie(s) the scanner currently
        matches the file to, so a wrong match (or a deconfirmed file) is easy
        to spot and re-link.
        """
        icons = {"strong": "✅", "basic": "🟡", "low": "⚠️", "deconfirmed": "🚫"}
        self.tree.setUpdatesEnabled(False)
        self.tree.clear()
        for column, title in enumerate(("File", "", "Matched to", "Size", "Place", "", "", "", "")):
            self.tree.headerItem().setText(column, title)
        for f in files:
            if f.matched_to:
                matched = f"{icons[f.best]} {f.matched_to}"
            elif f.best == "deconfirmed":
                matched = f"{icons['deconfirmed']} Deconfirmed"
            else:
                matched = ""
            item = QTreeWidgetItem(
                [f.path, "", matched, queries.format_size(f.size_bytes), f.place_name, ""]
            )
            item.setToolTip(0, f.path)
            if matched:
                item.setToolTip(2, matched)
            item.setData(0, Qt.UserRole, f.path)                      # right-click menu
            item.setData(0, Qt.UserRole + 3, (f.path, f.size_bytes))  # linking it
            self.tree.addTopLevelItem(item)
        self.tree.setUpdatesEnabled(True)

    def _update_info_unmatched(self, files):
        if not queries.has_file_catalog(self.conn):
            self.info_label.setText(
                "No file list yet. Run <b>Rescan Drives</b> once to build it."
            )
            self._set_status("Unmatched files: rescan your drives to build the file list")
            return
        total_bytes = sum(f.size_bytes or 0 for f in files)
        per_place = {}
        for f in files:
            count, size = per_place.get(f.place_name, (0, 0))
            per_place[f.place_name] = (count + 1, size + (f.size_bytes or 0))
        no_match = sum(1 for f in files if not f.best)
        rejected = sum(1 for f in files if f.best == "deconfirmed")
        matched = len(files) - no_match - rejected
        noun = "file" if len(files) == 1 else "files"
        lines = [
            f"<b>{len(files)}</b> unconfirmed {noun}",
            f"{matched} matched, {no_match} with no match, {rejected} deconfirmed",
            f"<b>{queries.format_size(total_bytes) or '0 MB'}</b>",
            "<i>Select a file and press Space (or double-click) to link it to a movie. "
            "Searching a movie's name lists the files currently matched to it.</i>",
        ]
        if per_place:
            lines.append("<br><i>Per drive / share:</i>")
            for name, (count, size) in sorted(per_place.items(), key=lambda kv: -kv[1][1]):
                lines.append(f"{name} &mdash; {count}, {queries.format_size(size) or '0 MB'}")
        self.info_label.setText("<br>".join(lines))
        self._set_status(f"{len(files)} unconfirmed {noun}")

    def scope_key(self):
        """The key of the selected tab: 'all', 'watched', 'watchlist', 'confirmed' or 'unmatched'."""
        return self.scope_keys[self.scope_bar.currentIndex()]

    def _set_status(self, text):
        """The normal status bar message (what's being shown)."""
        self._status_text = text
        self.statusBar().showMessage(text)

    def _flash_status(self, text, milliseconds=8000):
        """Show a message for a few seconds, then go back to the normal one."""
        self.statusBar().showMessage(text)
        QTimer.singleShot(milliseconds, lambda: self.statusBar().showMessage(self._status_text))

    # ------------------------------------------------------------------
    # Toolbar and long-running tasks (rescan / refresh)
    # ------------------------------------------------------------------
    def _build_toolbar(self):
        """Dolphin-style buttons: an icon with its name underneath.

        Only the everyday buttons are on the toolbar. One-off jobs (Get
        Directors, Confirm Strong / Basic) live in the Library and Confirm
        menus instead, so the toolbar stays short.
        """
        self.toolbar = QToolBar("Library")
        self.toolbar.setMovable(False)
        self.toolbar.setToolButtonStyle(Qt.ToolButtonTextUnderIcon)
        self.toolbar.setIconSize(QSize(TOOLBAR_ICON_SIZE, TOOLBAR_ICON_SIZE))
        style = self.style()  # built-in icons, so they match the platform

        self.rescan_action = QAction(style.standardIcon(QStyle.SP_DriveHDIcon), "Rescan Drives", self)
        self.rescan_action.setToolTip("Search your drives for every movie in the list")
        self.rescan_action.triggered.connect(self.rescan_drives)

        self.plex_action = QAction(style.standardIcon(QStyle.SP_DriveNetIcon), "Refresh Plex", self)
        self.plex_action.setToolTip("Check your friends' Plex servers for your movies")
        self.plex_action.triggered.connect(self.refresh_plex)

        # Menu-only actions have no icon: a tick beside a menu item reads as
        # "this option is switched on", which these aren't.
        self.directors_action = QAction("Get &Directors", self)
        self.directors_action.setToolTip(
            "Look up each movie's director(s) on Letterboxd (resumes where it left off)"
        )
        self.directors_action.triggered.connect(self.fetch_directors)

        # Auto-confirm (each one asks "are you sure?" first).
        self.confirm_strong_action = QAction("Confirm All &Strong Matches...", self)
        self.confirm_strong_action.setToolTip(
            "Confirm every Strong match that has exactly one candidate file"
        )
        self.confirm_strong_action.triggered.connect(lambda: self.auto_confirm("strong"))

        self.confirm_basic_action = QAction("Confirm All &Basic Matches...", self)
        self.confirm_basic_action.setToolTip(
            "Confirm every Basic match that has exactly one candidate file"
        )
        self.confirm_basic_action.triggered.connect(lambda: self.auto_confirm("basic"))

        self.toolbar.addAction(self.rescan_action)
        self.toolbar.addAction(self.plex_action)
        self.toolbar.addSeparator()
        self.link_action = QAction(
            style.standardIcon(QStyle.SP_FileLinkIcon), "Link to Movie", self
        )
        self.link_action.setToolTip(
            "Link the selected file(s) to a different movie (L). Works in every tab."
        )
        self.link_action.triggered.connect(self._link_selected_files)

        self.autofind_action = QAction(page_with_magnifier_icon(style), "Auto-Find", self)
        self.autofind_action.setToolTip(
            "Auto-Find on Letterboxd & Link (F): look up the selected file(s) on "
            "Letterboxd from their file names, check the match, and link them"
        )
        self.autofind_action.triggered.connect(self.auto_find_and_link)

        self.toolbar.addAction(self.link_action)
        self.toolbar.addAction(self.autofind_action)
        self.addToolBar(Qt.TopToolBarArea, self.toolbar)

        # Menu bar items sized like other Windows programs (see
        # CompactMenuBarStyle). The proxy is built on a fresh copy of the
        # current style, because a proxy takes ownership of its base style
        # and the application's own style must not be handed over.
        self._menu_bar_style = CompactMenuBarStyle(QStyleFactory.create(self.style().name()))
        self.menuBar().setStyle(self._menu_bar_style)

        # File menu first, so it sits leftmost like in other programs.
        file_menu = self.menuBar().addMenu("&File")
        self.import_action = QAction("&Import Letterboxd Data...", self)
        self.import_action.setToolTip(
            "Load a Letterboxd export (the .zip as downloaded, or its ratings.csv)"
        )
        # lambda: `triggered` sends a `checked` flag that would otherwise land
        # in import_letterboxd's `chosen` argument.
        self.import_action.triggered.connect(lambda: self.import_letterboxd())
        file_menu.addAction(self.import_action)
        file_menu.addSeparator()
        self.sync_now_action = QAction("S&ync Now", self)
        self.sync_now_action.setToolTip(
            "Swap confirmations and manually added movies with your other computers now"
        )
        self.sync_now_action.triggered.connect(lambda: self.run_sync(auto=False))
        file_menu.addAction(self.sync_now_action)
        self.sync_settings_action = QAction("Sync Se&ttings...", self)
        self.sync_settings_action.setToolTip("Switch sync on or off and choose the shared folder")
        self.sync_settings_action.triggered.connect(self.sync_settings)
        file_menu.addAction(self.sync_settings_action)
        file_menu.addSeparator()
        self.setup_action = QAction("&Setup...", self)
        self.setup_action.setToolTip("Everything, Letterboxd and Plex settings (sign in to Plex)")
        self.setup_action.triggered.connect(self.open_setup)
        file_menu.addAction(self.setup_action)

        # The same actions in a menu, for keyboard and screen-reader users.
        library_menu = self.menuBar().addMenu("&Library")
        library_menu.addAction(self.rescan_action)
        library_menu.addAction(self.plex_action)
        library_menu.addAction(self.directors_action)
        # Menu only (no toolbar button): it acts on the selection, like the
        # right-click item. "(R)" is the key, which works in the list itself.
        self.refresh_selected_action = QAction("Refresh &Search Results for Selected (R)", self)
        self.refresh_selected_action.setToolTip(
            "Search your drives again for just the selected movie(s)"
        )
        # lambda: `triggered` sends a `checked` flag that would otherwise
        # land in refresh_selected_movies' movie_ids argument.
        self.refresh_selected_action.triggered.connect(lambda: self.refresh_selected_movies())
        library_menu.addAction(self.refresh_selected_action)
        library_menu.addSeparator()
        manual_action = QAction("&Manually Added Movies...", self)
        manual_action.triggered.connect(self.show_manual_movies)
        library_menu.addAction(manual_action)
        library_menu.addSeparator()
        bulk_action = QAction("&Bulk Import Well-Named Files...", self)
        bulk_action.setToolTip("Link unconfirmed files named like Title.Year.1080p.mkv, with no online lookups")
        bulk_action.triggered.connect(self.bulk_import)
        library_menu.addAction(bulk_action)
        self.find_links_action = QAction("&Find Letterboxd Links for Added Movies...", self)
        self.find_links_action.triggered.connect(self.find_manual_links)
        library_menu.addAction(self.find_links_action)

        # No shortcut is attached to these menu items: a window-wide Space
        # would steal spaces typed in the search box (and Backspace would
        # steal deletes). The keys are wired to the list itself instead
        # (see _build_ui).
        confirm_menu = self.menuBar().addMenu("&Confirm")
        toggle_action = QAction("Confirm / Remove Confirmation on Selected (Space)", self)
        toggle_action.triggered.connect(self.toggle_confirm_selected)
        confirm_menu.addAction(toggle_action)
        deconfirm_action = QAction("Deconfirm / Restore Selected (Backspace)", self)
        deconfirm_action.triggered.connect(self.toggle_deconfirm_selected)
        confirm_menu.addAction(deconfirm_action)
        link_menu_action = QAction("Link to Different Movie... (L)", self)
        link_menu_action.triggered.connect(self._link_selected_files)
        confirm_menu.addAction(link_menu_action)
        autofind_menu_action = QAction("Auto-Find on Letterboxd && Link... (F)", self)
        autofind_menu_action.triggered.connect(self.auto_find_and_link)
        confirm_menu.addAction(autofind_menu_action)
        confirm_menu.addSeparator()
        confirm_menu.addAction(self.confirm_strong_action)
        confirm_menu.addAction(self.confirm_basic_action)

        # Sync state on the right of the status bar ("Synced 14:32"); hidden
        # while sync is off.
        self.sync_label = QLabel()
        self.statusBar().addPermanentWidget(self.sync_label)

        # Progress widgets on the right of the status bar, hidden until needed.
        self.task_label = QLabel()
        self.task_progress = QProgressBar()
        self.task_progress.setMaximumWidth(220)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.clicked.connect(self._cancel_task)
        for widget in (self.task_label, self.task_progress, self.cancel_button):
            self.statusBar().addPermanentWidget(widget)
            widget.hide()

    def _confirm_rescan(self):
        """Ask 'are you sure?' unless the last scan was quick."""
        last = self.last_scan_seconds
        if last is not None and last < CONFIRM_RESCAN_IF_SLOWER_THAN:
            return True
        detail = (f"The last scan took about {last:.0f} seconds."
                  if last else "This can take a minute or more.")
        answer = QMessageBox.question(
            self, "Rescan drives",
            f"Rescan all drives for your movies?\n\n{detail}",
            QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel,
        )
        return answer == QMessageBox.Yes

    def rescan_drives(self):
        if self._thread is not None or not self._confirm_rescan():
            return
        self._start_task(
            "Rescanning drives",
            lambda progress, note, cancel: scanner.run_scan(progress=progress, cancel_event=cancel),
            self._rescan_done,
        )

    def refresh_plex(self):
        if self._thread is not None:
            return

        def task(progress, note, cancel):
            # Imported here so the app still opens if the Plex pieces
            # (the `requests` package, config.json) aren't set up yet.
            import remote_scanner
            return remote_scanner.run_remote_refresh(progress=progress, log=note, interactive=False)

        self._start_task("Refreshing Plex", task, self._plex_done)

    def fetch_directors(self):
        """Look up directors on Letterboxd for every movie that lacks them."""
        if self._thread is not None:
            return
        try:
            pending = directors.count_pending(DB_PATH)
        except sqlite3.Error as error:
            QMessageBox.warning(self, "Get Directors", f"Couldn't read the database:\n\n{error}")
            return
        if pending == 0:
            QMessageBox.information(
                self, "Get Directors",
                "Every movie with a Letterboxd link already has its directors.",
            )
            return
        minutes = max(1, round(pending * (directors.REQUEST_DELAY + 0.5) / 60))
        answer = QMessageBox.question(
            self, "Get Directors",
            f"Look up directors for {pending} movies on Letterboxd?\n\n"
            f"One page per second, so about {minutes} minute{'s' if minutes != 1 else ''}. "
            "You can keep using the program, and you can cancel any time: "
            "what's fetched is saved, and the next run carries on from there.",
            QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel,
        )
        if answer != QMessageBox.Yes:
            return
        self._start_task(
            "Getting directors",
            lambda progress, note, cancel: directors.fetch_directors(
                DB_PATH, progress=progress, cancel_event=cancel
            ),
            self._directors_done,
        )

    def bulk_import(self):
        """Library > Bulk Import: link well-named files, after a review."""
        if self._thread is not None:
            self._flash_status("Wait for the current task to finish first.")
            return
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            proposals, skipped = queries.plan_bulk_import(
                self.conn, self._checked_place_ids(["local", "network"]), self._excluded_folders()
            )
        finally:
            QApplication.restoreOverrideCursor()
        if not proposals:
            QMessageBox.information(
                self, "Bulk Import",
                "No unconfirmed, well-named files were found (named like Title.Year.1080p.mkv).",
            )
            return
        dialog = BulkImportDialog(self, proposals, skipped)
        if dialog.exec() != QDialog.Accepted:
            return
        items = [(p.path, p.size_bytes, p.movie_id, p.title, p.year) for p in dialog.chosen()]
        if not items:
            return
        ok, result = self._write_links(lambda conn: links.apply_bulk_import(conn, items))
        if not ok:
            return
        linked, added = result
        self.refresh_keep_position()
        self._flash_status(f"Bulk Import: linked {linked} files; added {added} new movies.")
        if added:
            self.find_manual_links(just_added=added)

    def find_manual_links(self, just_added=None):
        """Slowly find Letterboxd pages for manually added movies without one."""
        if self._thread is not None:
            return
        try:
            pending = directors.count_links_pending(DB_PATH)
        except sqlite3.Error as error:
            QMessageBox.warning(self, "Find Letterboxd Links", f"Couldn't read the database:\n\n{error}")
            return
        if pending == 0:
            if just_added is None:
                QMessageBox.information(
                    self, "Find Letterboxd Links",
                    "Every manually added movie already has a link or has been tried.",
                )
            return
        # About two pages per movie (the film's address with the year, then without).
        minutes = max(1, round(pending * 2 * directors.LINK_FINDER_DELAY / 60))
        lead = f"Added {just_added} new movies.\n\n" if just_added else ""
        answer = QMessageBox.question(
            self, "Find Letterboxd Links",
            f"{lead}Find Letterboxd pages for {pending} added movies now?\n\n"
            f"It goes slowly on purpose (at most one request every "
            f"{directors.LINK_FINDER_DELAY:g} seconds), so up to about {minutes} minutes. "
            "You can keep using the program and cancel any time: what's found is saved, "
            "and the next run carries on from there (Library menu).",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        self._start_task(
            "Finding Letterboxd links",
            lambda progress, note, cancel: directors.find_manual_links(
                DB_PATH, progress=progress, cancel_event=cancel
            ),
            self._links_found_done,
        )

    def _links_found_done(self, summary):
        self.refresh_keep_position()
        found = summary["found"]
        text = f"Found Letterboxd links for {found} movies"
        if summary["not_found"]:
            text += f"; {summary['not_found']} not found (add those by hand with Edit or Look up)"
        if summary["error"]:
            QMessageBox.warning(
                self, "Find Letterboxd Links",
                f"{summary['error']}\n\n{text}. Still to do: {summary['remaining']}.",
            )
        elif summary["cancelled"]:
            self._flash_status(f"Stopped. {text}. {summary['remaining']} still to do.")
        else:
            self._flash_status(text + ".")
        # Letterboxd's exact title may now match a film in your export.
        self.check_merges()

    def _directors_done(self, summary):
        self.refresh_keep_position()
        self._fit_column(DIRECTOR_COLUMN)  # the column was empty until now
        fetched = summary["fetched"]
        noun = "movie" if fetched == 1 else "movies"
        if summary["error"]:
            QMessageBox.warning(
                self, "Get Directors",
                f"{summary['error']}\n\nDirectors saved this time: {fetched}. "
                f"Still to do: {summary['remaining']}.",
            )
        elif summary["cancelled"]:
            self._flash_status(
                f"Stopped. Directors saved for {fetched} {noun}; {summary['remaining']} still to do."
            )
        else:
            text = f"Directors saved for {fetched} {noun}."
            if summary["missing"]:
                text += f" {summary['missing']} pages named no director (they'll be retried next time)."
            self._flash_status(text)

    def _rescan_done(self, seconds):
        self.last_scan_seconds = seconds
        self._after_data_change()
        self._flash_status(f"Rescan finished in {seconds:.0f} seconds.")
        self.check_merges()

    def _selected_movie_ids(self):
        """Movie ids behind the selection: a movie row, or a file / Plex row
        under one (which counts as its movie). No duplicates, list order."""
        ids = []
        for item in self.tree.selectedItems():
            movie_row = item if item.parent() is None else item.parent()
            movie_id = movie_row.data(0, MOVIE_ID_ROLE)
            if movie_id is not None:
                ids.append(movie_id)
        return list(dict.fromkeys(ids))

    def refresh_selected_movies(self, movie_ids=None):
        """R / right-click: search Everything again for just these movies.

        Much quicker than Rescan Drives when you've just added a file. No
        "are you sure?": it only ever adds what's on disk and keeps every
        confirmation, so a misclick does no harm.
        """
        if self._thread is not None:
            self._flash_status("Wait for the current task to finish first.")
            return
        if movie_ids is None:
            movie_ids = self._selected_movie_ids()
        if not movie_ids:
            self._flash_status(
                "Select one or more movies first (the Unmatched files tab has no movies)."
            )
            return
        self._start_task(
            "Refreshing search results",
            lambda progress, note, cancel: scanner.refresh_movies(
                movie_ids, progress=progress, cancel_event=cancel
            ),
            self._refresh_selected_done,
        )

    def _refresh_selected_done(self, summary):
        # The sidebar is rebuilt too: a new file may be on a drive it hasn't seen.
        self._rebuild_filter_sections()
        self.refresh_keep_position()
        movies = summary["movies"]
        noun = "movie" if movies == 1 else "movies"
        new = summary["new_files"]
        new_text = "no new files" if new == 0 else f"{new} new file{'s' if new != 1 else ''}"
        self._flash_status(
            f"Refreshed {movies} {noun}: {summary['files']} file(s) in total, {new_text}."
        )
        # After an import this is the merge check the import had to skip.
        # It only asks about merges you haven't already said No to.
        self.check_merges()

    def import_letterboxd(self, chosen=None):
        """File > Import Letterboxd Data: pick an export and load it.

        Replaces the old routine of unzipping by hand and running
        movie_list_export.py then database.py. The steps run in the
        background: back up movies.db, put the export in
        data/letterboxd-exports/, build MovieList.json, load it.

        `chosen` skips the file picker (used for an export that another
        computer shared through the sync folder). With sync on, the export
        is also copied into the sync folder for your other computers.
        """
        if self._thread is not None:
            self._flash_status("Wait for the current task to finish first.")
            return
        if chosen is None:
            chosen, _filter = QFileDialog.getOpenFileName(
                self, "Import Letterboxd Data", str(Path.home() / "Downloads"),
                "Letterboxd export (*.zip ratings.csv);;All files (*)",
            )
        if not chosen:
            return
        sync_settings = sync.load_settings()

        def task(progress, note, _cancel):
            # Imported here, like the Plex code: only needed for this task.
            import database
            import movie_list_export

            lines = []  # the export's summary, shown when it's done
            progress(0, 4, "Backing up the database")
            backup = database.backup_database("before-import")
            progress(1, 4, "Unpacking the export")
            folder = movie_list_export.import_export(chosen)
            progress(2, 4, "Reading the export")
            entries = movie_list_export.build_movie_list(folder, log=lines.append)
            movie_list_export.write_movie_list(entries)
            progress(3, 4, "Loading films into the database")
            summary = database.load_movie_list()
            summary.update(folder=folder, backup=backup, lines=lines)
            if sync_settings.enabled:
                try:
                    sync.share_export(folder, sync_settings.folder)
                except OSError as error:
                    note(f"The export was loaded, but couldn't be copied to the sync folder:\n{error}")
            return summary

        self._start_task("Importing Letterboxd data", task, self._import_done)

    def _import_done(self, summary):
        self._after_data_change()
        new_ids = summary["new_ids"]
        backup = summary["backup"]
        text = (
            f"Imported {summary['folder'].name}.\n\n"
            f"{summary['movies']} films and {summary['logs']} dated logs in the library, "
            f"{len(new_ids)} of them new.\n\n" + "\n".join(summary["lines"])
        )
        if backup:
            text += f"\n\nThe database was backed up first, to data/backups/{backup.name}."
        if not new_ids:
            QMessageBox.information(self, "Import Letterboxd Data", text)
        else:
            # Name a few of the new films so you can see what arrived.
            marks = ", ".join("?" * len(new_ids))
            titles = [
                f"  • {title} ({year or '?'})"
                for title, year in self.conn.execute(
                    f"SELECT title, year FROM movies WHERE id IN ({marks}) ORDER BY title LIMIT 10",
                    new_ids,
                )
            ]
            if len(new_ids) > len(titles):
                titles.append(f"  ...and {len(new_ids) - len(titles)} more")
            noun = "film" if len(new_ids) == 1 else "films"
            answer = QMessageBox.question(
                self, "Import Letterboxd Data",
                f"{text}\n\nNew {noun}:\n" + "\n".join(titles)
                + f"\n\nSearch your drives for the {len(new_ids)} new {noun} now?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes,
            )
            if answer == QMessageBox.Yes:
                self.refresh_selected_movies(new_ids)
        # A manually added movie may now be in the Letterboxd list too.
        # Not while the drive search is running: the merge writes to the
        # database, so it waits for that search to finish.
        if self._thread is None:
            self.check_merges()

    def _plex_done(self, summary):
        self._after_data_change()
        self._flash_status(
            f"Plex refresh finished: {summary['matches']} matches on {summary['servers']} servers."
        )
        # A friend's server with several movie libraries: ask which one
        # (remembered), then offer to check again with the answer.
        choices = summary.get("library_choices")
        if choices and setup_wizard.ask_library_choices(self, choices):
            answer = QMessageBox.question(
                self, "Refresh Plex", "Check the Plex servers again with that library?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes,
            )
            if answer == QMessageBox.Yes:
                self.refresh_plex()

    def open_setup(self):
        """File > Setup: the setup window, with the current settings filled in."""
        if self._thread is not None:
            self._flash_status("Wait for the current task to finish first.")
            return
        wizard = setup_wizard.SetupWizard(self, first_run=False)
        if wizard.exec():
            everything_search.forget_es_path()  # es.exe may have moved
            self._after_data_change()
            self.check_merges()

    # ------------------------------------------------------------------
    # Sync (see sync.py)
    # ------------------------------------------------------------------
    def sync_settings(self):
        """File > Sync Settings: change them, then sync straight away."""
        if self._thread is not None:
            self._flash_status("Wait for the current task to finish first.")
            return
        if SyncDialog(self).exec():
            self._update_sync_label()
            if sync.load_settings().enabled:
                self.run_sync(auto=False)

    def schedule_sync(self):
        """Sync a few seconds from now (restarts the wait if already waiting)."""
        if sync.load_settings().enabled:
            self.sync_timer.start()

    def run_sync(self, auto=False):
        """Swap decisions with the other computers through the sync folder.

        `auto` is True for the automatic syncs: those never pop up a message;
        a problem (e.g. Dropbox's folder not there) shows in the status bar.
        File > Sync Now (auto=False) explains what happened.
        """
        settings = sync.load_settings()
        if not settings.enabled:
            self._update_sync_label()
            if not auto:
                self.sync_settings()  # nothing to sync with yet: offer to set it up
            return
        if self._thread is not None:
            # A scan or lookup may be writing to movies.db right now; sync
            # when it's done instead (see _on_task_finished).
            if not auto:
                self._flash_status("Sync will run when the current task finishes.")
            return

        import database  # for its backup function
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            result = sync.sync_now(DB_PATH, settings.folder, settings.machine,
                                   backup=database.backup_database)
        except (sync.SyncError, sqlite3.Error, OSError) as error:
            QApplication.restoreOverrideCursor()
            self.sync_label.setText("Sync: problem")
            self.sync_label.setToolTip(str(error))
            self.sync_label.show()
            if not auto:
                QMessageBox.warning(self, "Sync", f"Couldn't sync:\n\n{error}")
            return
        QApplication.restoreOverrideCursor()
        self._update_sync_label(result)

        if result.first_time:
            self._share_newest_export(settings)
        if result.applied:
            self.refresh_keep_position()
            noun = "change" if result.applied == 1 else "changes"
            self._flash_status(f"Synced: {result.applied} {noun} from your other computers.")
        elif not auto:
            self._flash_status("Synced: already up to date." if not result.published
                               else f"Synced: shared {result.published} change(s).")
        if result.first_time and not auto:
            text = (f"Shared {result.published} decisions from this computer and applied "
                    f"{result.applied} from others.")
            if result.waiting:
                text += (f"\n\n{result.waiting} are for films not in this library yet; they're "
                         "applied once the same Letterboxd export is loaded here.")
            if result.backup:
                text += f"\n\nmovies.db was backed up first, to data/backups/{result.backup.name}."
            QMessageBox.information(self, "Sync", text)
        self._offer_shared_export(settings)

    def _update_sync_label(self, result=None):
        """The status bar's "Synced 14:32" (hidden while sync is off)."""
        settings = sync.load_settings()
        if not settings.enabled:
            self.sync_label.hide()
            return
        last = sync.last_sync_time(DB_PATH)
        if last:
            day, moment = local_date(last)
            # Just the time when it was today, otherwise the date too.
            today = datetime.now().strftime("%Y-%m-%d")
            self.sync_label.setText(f"Synced {moment[11:] if day == today else moment}")
        else:
            self.sync_label.setText("Not synced yet")
        tip = f"Syncing through {settings.folder} as {settings.machine}"
        if result is not None and result.waiting:
            tip += (f"\n{result.waiting} decision(s) wait for films that aren't in this "
                    "library yet (load the newest Letterboxd export)")
        self.sync_label.setToolTip(tip)
        self.sync_label.show()

    def _share_newest_export(self, settings):
        """First sync with a folder: share this computer's newest export, so a
        computer that joins later can load it straight from the sync folder."""
        import movie_list_export
        newest = movie_list_export.newest_export()
        if newest is None:
            return
        try:
            sync.share_export(newest, settings.folder)
        except OSError as error:
            self._flash_status(f"Couldn't copy the Letterboxd export to the sync folder: {error}")

    def _offer_shared_export(self, settings):
        """Another computer shared a newer Letterboxd export: offer to load it."""
        if self._closing:
            return
        try:
            shared = sync.incoming_export(settings.folder, config.EXPORTS_FOLDER)
        except OSError:
            return
        if shared is None or shared.name in self._offered_exports:
            return
        self._offered_exports.add(shared.name)  # ask once per session
        answer = QMessageBox.question(
            self, "Sync",
            f"A newer Letterboxd export was shared from another computer:\n\n{shared.name}\n\n"
            "Load it now? (movies.db is backed up first, as with File > Import.)",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes,
        )
        if answer == QMessageBox.Yes:
            self.import_letterboxd(chosen=str(shared))

    def _after_data_change(self):
        """New data is in the database: rebuild the sidebar and the list."""
        self._rebuild_filter_sections()
        self.refresh()
        self.schedule_save()

    def _start_task(self, label, task, on_success):
        """Run `task` on a background thread and show its progress."""
        self._task_text = label
        self._on_success = on_success
        self._task_notes = []

        self._thread = QThread(self)
        self._worker = TaskWorker(task)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.progress.connect(self._on_task_progress)
        self._worker.note.connect(self._on_task_note)
        self._worker.finished.connect(self._on_task_finished)

        self._set_task_ui(running=True)
        self._thread.start()

    def _set_task_ui(self, running):
        self.rescan_action.setEnabled(not running)
        self.plex_action.setEnabled(not running)
        self.directors_action.setEnabled(not running)
        self.find_links_action.setEnabled(not running)
        self.refresh_selected_action.setEnabled(not running)
        self.import_action.setEnabled(not running)
        self.setup_action.setEnabled(not running)
        self.sync_now_action.setEnabled(not running)
        self.sync_settings_action.setEnabled(not running)
        self.task_label.setText(f"{self._task_text}..." if running else "")
        self.task_progress.setRange(0, 0)  # "busy" animation until real numbers arrive
        for widget in (self.task_label, self.task_progress, self.cancel_button):
            widget.setVisible(running)
        self.cancel_button.setEnabled(running)

    def _on_task_progress(self, done, total, message):
        self.task_progress.setRange(0, max(total, 1))
        self.task_progress.setValue(done)
        self.task_label.setText(f"{message}: {done} of {total}")

    def _on_task_note(self, text):
        self._task_notes.append(text)

    def _cancel_task(self):
        if self._worker is not None:
            self._worker.cancel_event.set()
            self.cancel_button.setEnabled(False)
            self.task_label.setText("Cancelling...")

    def _on_task_finished(self, result, error):
        # Let the thread finish cleanly before dropping our references.
        self._thread.quit()
        self._thread.wait()
        self._thread.deleteLater()
        self._worker.deleteLater()
        self._thread = None
        self._worker = None
        self._set_task_ui(running=False)

        if error is None:
            self._on_success(result)
        elif isinstance(error, scanner.ScanCancelled):
            self._flash_status("Cancelled. Nothing was changed.")
        else:
            QMessageBox.warning(self, self._task_text, f"{self._task_text} failed:\n\n{error}")

        if self._task_notes:
            QMessageBox.information(self, self._task_text, "\n".join(self._task_notes))
        # Tasks can change shared decisions too (an import, Find Letterboxd
        # Links), and an automatic sync skipped while the task ran is due.
        self.schedule_sync()

    # ------------------------------------------------------------------
    # Confirming files and linking unmatched ones
    # ------------------------------------------------------------------
    def _write_links(self, action):
        """Run a database change through links.py. Returns (ok, result).

        Every decision you make goes through here, so this is also where a
        sync gets scheduled (a few seconds later, see schedule_sync).
        """
        try:
            result = links.run_write(DB_PATH, action)
            self.schedule_sync()
            return True, result
        except sqlite3.Error as error:
            QMessageBox.warning(
                self, "Couldn't save",
                f"The change wasn't saved:\n\n{error}\n\n"
                "If a rescan is saving right now, wait a moment and try again.",
            )
            return False, None

    def _selected_file_rows(self):
        """Selected file rows as (movie_id, path, size, confirmed, deconfirmed).

        A selected movie row counts as its file when it has exactly one;
        a movie with several files makes you pick the one you mean.
        """
        rows = []
        for item in self.tree.selectedItems():
            info = item.data(0, Qt.UserRole + 2)
            if info:
                rows.append(info)
            elif item.data(0, Qt.UserRole + 1):  # a movie row
                children = [item.child(i).data(0, Qt.UserRole + 2) for i in range(item.childCount())]
                children = [c for c in children if c]
                if len(children) == 1:
                    rows.append(children[0])
        return list(dict.fromkeys(rows))  # no duplicates, same order

    def toggle_confirm_selected(self):
        """Space: confirm the selected files, or un-confirm them if they all
        already are. In the Unmatched files tab it opens the link picker."""
        if self.scope_key() == "unmatched":
            self._link_selected_files()
            return
        rows = self._selected_file_rows()
        if not rows:
            self._flash_status(
                "Select a file row first (for a movie with several files, pick the one you mean)."
            )
            return
        self._toggle_confirm(rows)

    def _toggle_confirm(self, rows):
        """Un-confirm `rows` if they all already are; otherwise confirm the
        ones that aren't. Shared by Space and the right-click menu."""
        if all(row[3] for row in rows):
            self._set_confirmed(rows, confirm=False)
        else:
            self._set_confirmed([row for row in rows if not row[3]], confirm=True)

    def toggle_deconfirm_selected(self):
        """Backspace: mark the selected files "not this movie", or restore them
        if they all already are. (A confirmed file is un-confirmed first.)"""
        if self.scope_key() == "unmatched":
            self._flash_status(
                "Backspace works on a movie's files. Here, press Space to link the file to a movie."
            )
            return
        rows = self._selected_file_rows()
        if not rows:
            self._flash_status(
                "Select a file row first (for a movie with several files, pick the one you mean)."
            )
            return
        self._toggle_deconfirm(rows)

    def _toggle_deconfirm(self, rows):
        """Restore `rows` if they are all deconfirmed; otherwise deconfirm the
        ones that aren't. Shared by Backspace and the right-click menu."""
        if all(row[4] for row in rows):
            self._set_deconfirmed(rows, deconfirm=False)
        else:
            self._set_deconfirmed([row for row in rows if not row[4]], deconfirm=True)

    def _set_confirmed(self, rows, confirm):
        """Confirm or un-confirm `rows` (tuples from _selected_file_rows)."""
        items = [(row[0], row[1], row[2]) for row in rows]
        action = links.confirm_files if confirm else links.unconfirm_files
        ok, count = self._write_links(lambda conn: action(conn, items))
        if not ok:
            return
        noun = "file" if count == 1 else "files"
        verb = "Confirmed" if confirm else "Removed confirmation from"
        self.refresh_keep_position()
        self._flash_status(f"{verb} {count} {noun}.")

    def _set_deconfirmed(self, rows, deconfirm):
        """Deconfirm or restore `rows` (tuples from _selected_file_rows)."""
        items = [(row[0], row[1], row[2]) for row in rows]
        action = links.deconfirm_files if deconfirm else links.undeconfirm_files
        ok, count = self._write_links(lambda conn: action(conn, items))
        if not ok:
            return
        noun = "file" if count == 1 else "files"
        self.refresh_keep_position()
        if deconfirm:
            self._flash_status(f"Deconfirmed {count} {noun}.")
        else:
            self._flash_status(f"Restored {count} {noun} (no longer deconfirmed).")

    def _on_item_activated(self, item, _column):
        """Enter / double-click: in the Unmatched files tab, link that file."""
        if self.scope_key() == "unmatched":
            self._link_selected_files()

    def _files_for_linking(self):
        """The selected file(s) as (path, size, current_movie_id) plus a note
        for the picker and a hint to show if nothing is selected.

        In the Unmatched files tab the selected rows are plain files
        (current_movie_id None). In any other tab they are file rows under a
        movie, and linking means "this isn't that movie, it's a different
        one", so the file is marked "not this movie" for the movie it was
        listed under.
        """
        if self.scope_key() == "unmatched":
            infos = [item.data(0, Qt.UserRole + 3) for item in self.tree.selectedItems()]
            files = [(info[0], info[1], None) for info in infos if info]
            note = 'Any other Strong or Basic match for this file will be marked "not this movie".'
            hint = "Select an unmatched file first."
        else:
            rows = self._selected_file_rows()
            files = [(row[1], row[2], row[0]) for row in rows]
            by_id = {movie.movie_id: movie for movie in self.results}
            listed_under = []
            for movie_id in dict.fromkeys(row[0] for row in rows):
                movie = by_id.get(movie_id)
                if movie:
                    listed_under.append(f"{movie.title} ({movie.year})" if movie.year else movie.title)
            note = (
                f"Currently listed under: {', '.join(listed_under)}. It will be marked "
                '"not this movie" there.'
            ) if listed_under else ""
            hint = "Select a file row first (for a movie with several files, pick the one you mean)."
        return files, note, hint

    def _link_selected_files(self):
        """Ask which movie the selected file(s) belong to, then link them.

        Several files can be linked to the same movie in one go (a movie
        split over two files, or a movie plus its other-language copy).
        """
        files, note, hint = self._files_for_linking()
        if not files:
            self._flash_status(hint)
            return

        first_path = files[0][0]
        if len(files) == 1:
            file_label = first_path
        else:
            file_label = f"{len(files)} files, starting with:\n{first_path}"
        dialog = LinkMovieDialog(
            self, file_label, queries.load_movie_choices(self.conn),
            queries.guess_title(first_path), note,
        )
        if dialog.exec() != QDialog.Accepted:
            return
        pasted_link = dialog.selected_link()
        chosen = self._add_movie_from_link(pasted_link) if pasted_link else dialog.selected_movie()
        if chosen is None:
            return
        movie_id, title, year = chosen

        ok, _ = self._write_links(lambda conn: links.link_files(conn, movie_id, files))
        if not ok:
            return
        self.refresh_keep_position()
        noun = "file" if len(files) == 1 else "files"
        label = f"{title} ({year})" if year else title
        self._flash_status(f"Linked {len(files)} {noun} to {label}.")

    def _lookup_link(self, link):
        """FilmInfo for a pasted Letterboxd link (used by the Look up button)."""
        return directors.lookup_film(
            link, fetch=lambda address: directors.fetch_page_with_url(address, timeout=10)
        )

    def auto_find_and_link(self):
        """Find each selected file's movie on Letterboxd, then link it.

        For every selected file: guess the title and year from the file name,
        search Letterboxd, and show the best match in the Add dialog with
        every box editable (change anything that's wrong, or paste the right
        film's link and press Look up). Add links the file; Skip moves on;
        Stop ends the run. If the film is already in your list, the file is
        simply linked to it, and otherwise the film is added to your
        manually added movies.
        """
        files, _note, hint = self._files_for_linking()
        if not files:
            self._flash_status(hint)
            return
        if len(files) > 5:
            answer = QMessageBox.question(
                self, "Auto-Find on Letterboxd",
                f"Look up {len(files)} files on Letterboxd one by one?\n\n"
                "Each match is shown for you to check before anything is linked. "
                "Skip a file to move on, or Stop to end.",
                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel,
            )
            if answer != QMessageBox.Yes:
                return

        linked = skipped = 0
        for number, (path, size, current_id) in enumerate(files, start=1):
            title, year = queries.guess_title_year(path)
            guess = directors.FilmInfo(title or "", year, [], "")
            info, message = None, None
            QApplication.setOverrideCursor(Qt.WaitCursor)
            try:
                info = directors.find_film(
                    title, year,
                    fetch=lambda address: directors.fetch_page_with_url(address, timeout=10),
                )
            except (directors.DirectorFetchError, OSError, ValueError) as problem:
                message = (
                    f"Couldn't reach Letterboxd ({problem}). Filled in from the file name; "
                    "fix the details, or paste the film's link and press Look up:"
                )
            finally:
                QApplication.restoreOverrideCursor()

            if info is None and message is None:
                message = (
                    "Couldn't find it on Letterboxd. Filled in from the file name; fix the "
                    "details, or paste the film's link and press Look up:"
                )
            elif info is not None and not directors.is_confident_match(info, title, year):
                message = "Closest match on Letterboxd, but it may be the wrong film. Check it, or fix it below:"
            elif info is not None:
                message = "Found on Letterboxd. Check the details, then add the movie:"

            dialog = AddMovieDialog(
                self, "", info or guess, file_label=path, position=(number, len(files)),
                lookup=self._lookup_link, message=message, allow_skip=True,
            )
            result = dialog.exec()
            if dialog.skipped:
                skipped += 1
                continue
            if result != QDialog.Accepted:
                break

            add_title, add_year, add_directors, add_link = dialog.values()

            def add_and_link(conn, path=path, size=size, current_id=current_id,
                             add_title=add_title, add_year=add_year,
                             add_directors=add_directors, add_link=add_link):
                movie_id, _created = links.add_manual_movie(
                    conn, add_title, add_year, add_link, add_directors
                )
                links.link_files(conn, movie_id, [(path, size, current_id)])
            ok, _ = self._write_links(add_and_link)
            if not ok:
                break
            linked += 1

        if linked or skipped:
            self.refresh_keep_position()
        parts = [f"Linked {linked} {'file' if linked == 1 else 'files'} using Letterboxd."]
        if skipped:
            parts.append(f"Skipped {skipped}.")
        self._flash_status(" ".join(parts))

    def _add_movie_from_link(self, url):
        """Add a movie that isn't in the Letterboxd list, from a pasted link.

        Reads the page for the title, year and directors, lets you check or
        correct them, then adds the movie (or finds it if it's already
        there). Returns (movie_id, title, year), or None if cancelled/failed.
        """
        info, error = None, None
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            info = directors.lookup_film(
                url, fetch=lambda address: directors.fetch_page_with_url(address, timeout=10)
            )
        except (directors.DirectorFetchError, OSError, ValueError) as problem:
            error = str(problem)
        finally:
            QApplication.restoreOverrideCursor()

        dialog = AddMovieDialog(self, url, info, error)
        if dialog.exec() != QDialog.Accepted:
            return None
        title, year, director_names, final_url = dialog.values()

        ok, result = self._write_links(
            lambda conn: links.add_manual_movie(conn, title, year, final_url, director_names)
        )
        if not ok:
            return None
        movie_id, created = result
        label = f"{title} ({year})" if year else title
        if created:
            self._flash_status(f"Added {label} to your manually added movies.")
        else:
            self._flash_status(f"{label} is already in your list; linking to that one.")
        return movie_id, title, year

    def show_manual_movies(self):
        """Library > Manually Added Movies: the list, plus merge review."""
        ManualMoviesDialog(self).exec()

    def edit_manual(self, movie):
        """Edit a manually added movie (a links.ManualMovie). Returns True if saved.

        Uses the same form as adding one, pre-filled, with Look up available
        to re-read the details from a corrected link.
        """
        info = directors.FilmInfo(
            movie.title, movie.year,
            [name.strip() for name in (movie.directors or "").split(",") if name.strip()],
            movie.url or "",
        )
        dialog = AddMovieDialog(
            self, movie.url or "", info, lookup=self._lookup_link,
            message="Correct the details, then save:",
            window_title="Edit movie", ok_text="Save",
        )
        while dialog.exec() == QDialog.Accepted:
            title, year, director_names, url = dialog.values()
            try:
                ok, _ = self._write_links(
                    lambda conn: links.update_manual_movie(
                        conn, movie.movie_id, title, year, url, director_names
                    )
                )
            except ValueError as clash:
                # Another movie already has that title and year: say so and
                # leave the form open so it can be fixed.
                QMessageBox.warning(
                    dialog, "Edit movie",
                    f"{clash}\n\nIf they're the same film, use Merge instead.",
                )
                continue
            if not ok:
                return False
            self.refresh_keep_position()
            self._flash_status(f"Saved changes to {f'{title} ({year})' if year else title}.")
            return True
        return False

    def merge_pairs(self, pairs):
        """Merge each (manual_id, target_id): the manual movie folds into the other."""
        def action(conn):
            for manual_id, target_id in pairs:
                links.merge_movies(conn, manual_id, target_id)
        ok, _ = self._write_links(action)
        if ok:
            self.refresh_keep_position()
            noun = "movie" if len(pairs) == 1 else "movies"
            self._flash_status(f"Merged {len(pairs)} manually added {noun}.")

    def remove_manual(self, movie_ids):
        """Remove manually added movies (asks first if that would unlink files)."""
        manual = {m.movie_id: m for m in links.list_manual_movies(self.conn)}
        doomed = [manual[i] for i in movie_ids if i in manual and not manual[i].in_list]
        linked_files = sum(m.files for m in doomed)
        if doomed:
            names = ", ".join(m.title for m in doomed[:3]) + ("..." if len(doomed) > 3 else "")
            text = f"Delete {names} from your library?"
            if linked_files:
                text += f"\n\nThis also unlinks {linked_files} confirmed file(s). Files on disk are not touched."
            answer = QMessageBox.question(
                self, "Remove movies", text, QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel
            )
            if answer != QMessageBox.Yes:
                return
        def action(conn):
            for movie_id in movie_ids:
                links.remove_manual_movie(conn, movie_id)
        ok, _ = self._write_links(action)
        if ok:
            self.refresh_keep_position()
            self._flash_status("Removed from the manually added list.")

    def check_merges(self):
        """Offer to merge manual movies that now appear in the Letterboxd list.

        Runs at startup and after a rescan. Saying No is remembered (it
        won't ask again), and Library > Manually Added Movies still lists
        every possible merge for later.
        """
        try:
            found = links.find_merge_candidates(self.conn, include_declined=False)
        except sqlite3.Error:
            return
        pairs = {}
        for candidate in found:               # one target per manual movie
            pairs.setdefault(candidate.manual_id, candidate)
        if not pairs:
            return
        chosen = list(pairs.values())
        names = "\n".join(
            f"  \u2022 {c.manual_title} ({c.manual_year or '?'})" for c in chosen
        )
        many = len(chosen) > 1
        answer = QMessageBox.question(
            self, "Merge manually added movies?",
            f"The following manually added {'movies are' if many else 'movie is'} now in your "
            f"Letterboxd list:\n\n{names}\n\n"
            f"Merge {'these entries' if many else 'this entry'}? The files and confirmations "
            "move to the Letterboxd entry. You can review every possible merge later under "
            "Library \u203a Manually Added Movies.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes,
        )
        if answer == QMessageBox.Yes:
            self.merge_pairs([(c.manual_id, c.target_id) for c in chosen])
        else:
            ok, _ = self._write_links(
                lambda conn: links.decline_merges(conn, [c.manual_id for c in chosen])
            )
            if ok:
                self._flash_status(
                    "Not merged. Library \u203a Manually Added Movies lists every possible merge."
                )

    def auto_confirm(self, level):
        """Confirm every unambiguous Strong (or Basic) match in the current list."""
        if self.scope_key() in SCOPES_WITHOUT_CONFIDENCE:
            QMessageBox.information(
                self, "Auto-confirm",
                "Switch to the All, Watched or Watchlist tab first. Auto-confirm "
                "works on the movies listed there.",
            )
            return

        name = level.capitalize()
        plan = links.plan_auto_confirm(self.conn, self.results, level)
        skipped = []
        if plan.skipped_several:
            skipped.append(f"{plan.skipped_several} with several {name} files")
        if plan.skipped_shared:
            skipped.append(f"{plan.skipped_shared} whose file also matches another movie")
        if plan.skipped_done:
            skipped.append(f"{plan.skipped_done} that already have a confirmed file")
        skipped_text = ("Left for you to review: " + ", ".join(skipped) + ".") if skipped else ""

        if not plan.items:
            QMessageBox.information(
                self, "Auto-confirm",
                f"Nothing to auto-confirm: no {name} matches in the current list are "
                f"unambiguous.\n\n{skipped_text}".rstrip(),
            )
            return

        noun = "match" if len(plan.items) == 1 else "matches"
        text = (
            f"Confirm {len(plan.items)} {name} {noun}?\n\n"
            f"Only movies with exactly one {name} file in the current list are "
            "included, so what you see is what gets confirmed."
        )
        if skipped_text:
            text += f"\n\n{skipped_text}"
        answer = QMessageBox.question(
            self, f"Confirm all {name}", text, QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel
        )
        if answer != QMessageBox.Yes:
            return

        ok, count = self._write_links(lambda conn: links.confirm_files(conn, plan.items))
        if ok:
            self.refresh_keep_position()
            self._flash_status(f"Confirmed {count} {name} {'match' if count == 1 else 'matches'}.")

    # ------------------------------------------------------------------
    # Folder exclusions
    # ------------------------------------------------------------------
    def _add_excluded_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "Choose a folder to exclude")
        if folder and folder not in self._excluded_folders():
            self.exclude_list.addItem(folder)
            self.schedule_refresh()

    def _remove_excluded_folders(self):
        for item in self.exclude_list.selectedItems():
            self.exclude_list.takeItem(self.exclude_list.row(item))
        self.schedule_refresh()

    # ------------------------------------------------------------------
    # Right-click menu on a file row
    # ------------------------------------------------------------------
    def _show_context_menu(self, position):
        item = self.tree.itemAt(position)
        if item is None:
            return
        file_path = item.data(0, Qt.UserRole)       # set on file rows
        movie = item.data(0, Qt.UserRole + 1)       # (title, year) on movie rows

        menu = QMenu(self)
        if movie:
            title, year, letterboxd_link = movie
            # Inside a multi-row selection: the whole selection; else this movie.
            refresh_ids = self._selected_movie_ids() if item.isSelected() else []
            if not refresh_ids:
                refresh_ids = [item.data(0, MOVIE_ID_ROLE)]
            count = len(refresh_ids)
            refresh = menu.addAction(
                "Refresh search results (R)" if count == 1
                else f"Refresh search results for {count} movies (R)"
            )
            refresh.setEnabled(self._thread is None)  # not while a task runs
            menu.addSeparator()
            copy_title = menu.addAction("Copy title")
            duckduckgo = menu.addAction("Search DuckDuckGo")
            letterboxd = menu.addAction("Find on Letterboxd")
            chosen = menu.exec(self.tree.viewport().mapToGlobal(position))
            if chosen == refresh:
                self.refresh_selected_movies(refresh_ids)
            elif chosen == copy_title:
                QGuiApplication.clipboard().setText(title)
            elif chosen == duckduckgo:
                QDesktopServices.openUrl(QUrl(duckduckgo_url(title, year)))
            elif chosen == letterboxd:
                # The exact film page when we have its Letterboxd link,
                # otherwise the best-effort search.
                QDesktopServices.openUrl(QUrl(letterboxd_link or letterboxd_url(title, year)))
        elif file_path:
            # (movie_id, path, size, confirmed, deconfirmed) on movie file rows
            confirm_info = item.data(0, Qt.UserRole + 2)
            unmatched_info = item.data(0, Qt.UserRole + 3)  # (path, size), Unmatched tab only
            confirm_action = deconfirm_action = link_action = None
            # Right-clicking inside a multi-row selection acts on the whole
            # selection (like Space/Backspace); right-clicking outside it acts
            # on just the clicked file.
            target_rows = []
            if confirm_info:
                target_rows = self._selected_file_rows() if item.isSelected() else []
                if confirm_info not in target_rows:
                    target_rows = [confirm_info]
                count = len(target_rows)
                files = "this file" if count == 1 else f"{count} files"
                confirm_action = menu.addAction(
                    f"Remove confirmation from {files}" if all(r[3] for r in target_rows)
                    else f"Confirm {files}"
                )
                deconfirm_action = menu.addAction(
                    f"Restore {files} (remove deconfirmation)" if all(r[4] for r in target_rows)
                    else f"Deconfirm {files} (not this movie)"
                )
            autofind_action = None
            if unmatched_info:
                link_action = menu.addAction("Link to movie...")
                autofind_action = menu.addAction("Auto-find on Letterboxd && link...")
            elif confirm_info:
                link_action = menu.addAction("Link to different movie...")
                autofind_action = menu.addAction("Auto-find on Letterboxd && link...")
            if confirm_action or link_action:
                menu.addSeparator()
            reveal_action = menu.addAction("Open containing folder")
            copy_action = menu.addAction("Copy path")
            open_action = menu.addAction("Open file")
            chosen = menu.exec(self.tree.viewport().mapToGlobal(position))
            if chosen is None:
                return
            if chosen == confirm_action:
                self._toggle_confirm(target_rows)
            elif chosen == deconfirm_action:
                self._toggle_deconfirm(target_rows)
            elif chosen == link_action or chosen == autofind_action:
                if not item.isSelected():
                    self.tree.setCurrentItem(item)
                if chosen == link_action:
                    self._link_selected_files()
                else:
                    self.auto_find_and_link()
            elif chosen == reveal_action:
                reveal_in_file_manager(file_path)
            elif chosen == copy_action:
                QGuiApplication.clipboard().setText(file_path)
            elif chosen == open_action:
                QDesktopServices.openUrl(QUrl.fromLocalFile(file_path))
        # Plex rows have nothing to act on, so no menu appears for them.

    # ------------------------------------------------------------------
    # Zoom (View menu, Ctrl + / Ctrl - / Ctrl 0, Ctrl + mouse wheel)
    # ------------------------------------------------------------------
    def _build_view_menu(self):
        view_menu = self.menuBar().addMenu("&View")

        zoom_in = QAction("Zoom &In", self)
        # Ctrl++ needs Shift on many keyboards, so Ctrl+= works as well.
        zoom_in.setShortcuts([QKeySequence(QKeySequence.ZoomIn), QKeySequence("Ctrl+=")])
        zoom_in.triggered.connect(self.zoom_in)

        zoom_out = QAction("Zoom &Out", self)
        zoom_out.setShortcut(QKeySequence(QKeySequence.ZoomOut))
        zoom_out.triggered.connect(self.zoom_out)

        zoom_reset = QAction("&Reset Zoom", self)
        zoom_reset.setShortcut(QKeySequence("Ctrl+0"))
        zoom_reset.triggered.connect(lambda: self.set_zoom(1.0))

        for action in (zoom_in, zoom_out, zoom_reset):
            view_menu.addAction(action)

        view_menu.addSeparator()
        # A translucent green box around each confirmed file in the list.
        self.highlight_action = QAction("Highlight &confirmed files", self)
        self.highlight_action.setCheckable(True)
        self.highlight_action.setChecked(True)
        self.highlight_action.toggled.connect(self._set_highlight_confirmed)
        view_menu.addAction(self.highlight_action)

        fit_action = QAction("&Fit columns to contents", self)
        fit_action.triggered.connect(self.fit_columns)
        view_menu.addAction(fit_action)

    def _set_highlight_confirmed(self, checked):
        self.tree.highlight_confirmed = checked
        self.tree.viewport().update()
        self.schedule_save()

    def zoom_in(self):
        self.set_zoom(self.zoom_factor + ZOOM_STEP)

    def zoom_out(self):
        self.set_zoom(self.zoom_factor - ZOOM_STEP)

    def set_zoom(self, factor):
        """Scale every font in the program to `factor` x the normal size."""
        previous_zoom = self.zoom_factor
        self.zoom_factor = round(max(ZOOM_MIN, min(ZOOM_MAX, factor)), 2)

        font = QFont(self.base_font)
        font.setPointSizeF(self.base_font.pointSizeF() * self.zoom_factor)
        QApplication.setFont(font)  # updates every widget without its own font
        # ...except menus: the menu bar and every dropdown and right-click
        # menu keep the normal Windows size at any zoom, like other programs.
        # (Set after the line above, which clears per-class fonts.)
        QApplication.setFont(self.base_font, "QMenuBar")
        QApplication.setFont(self.base_font, "QMenu")

        # The search box has its own, larger font, so it's resized by hand.
        search_font = QFont(font)
        search_font.setPointSizeF(font.pointSizeF() * SEARCH_FONT_SCALE)
        self.search_box.setFont(search_font)
        self.search_box.setFixedHeight(int(QFontMetrics(search_font).height() * 1.8))

        # Toolbar icons grow with the text.
        icon_size = int(TOOLBAR_ICON_SIZE * self.zoom_factor)
        self.toolbar.setIconSize(QSize(icon_size, icon_size))

        # Keep the sidebar wide enough for the larger text.
        self.filter_scroll.setMinimumWidth(int(270 * self.zoom_factor))

        # Columns keep the widths you gave them, so scale them with the text.
        ratio = self.zoom_factor / previous_zoom if previous_zoom else 1.0
        if abs(ratio - 1.0) > 0.001:
            header = self.tree.header()
            for column in range(header.count()):
                header.resizeSection(column, int(header.sectionSize(column) * ratio))

        # Movie rows have their own (bold) font, so resize it by hand. The
        # tree itself is NOT rebuilt, so your expanded/collapsed rows and
        # scroll position stay exactly as they were.
        if self.scope_key() != "unmatched":  # there, top-level rows are files
            bold = QFont(self.tree.font())
            bold.setBold(True)
            for index in range(self.tree.topLevelItemCount()):
                self.tree.topLevelItem(index).setFont(0, bold)

        self.schedule_save()

    def eventFilter(self, obj, event):
        """Turn Ctrl + mouse wheel into zoom, wherever the mouse is."""
        if event.type() == QEvent.Wheel and event.modifiers() & Qt.ControlModifier:
            if event.angleDelta().y() > 0:
                self.zoom_in()
            elif event.angleDelta().y() < 0:
                self.zoom_out()
            return True  # we handled it; don't also scroll the list
        return super().eventFilter(obj, event)


def duckduckgo_url(title, year):
    """A plain DuckDuckGo search for the movie."""
    query = f"{title} {year or ''} film".strip()
    return f"https://duckduckgo.com/?q={quote_plus(query)}"


def letterboxd_url(title, year):
    """Try to land directly on the movie's Letterboxd page.

    Letterboxd's own search page is awkward, so this uses DuckDuckGo's
    "!ducky" shortcut, which jumps straight to the first search result,
    restricted to Letterboxd film pages. It's a best effort: an unusual
    title can land on the wrong film. (Storing each movie's Letterboxd
    link from your export would make this exact; that's a later upgrade.)
    """
    query = f'!ducky site:letterboxd.com/film "{title}" {year or ""}'.strip()
    return f"https://duckduckgo.com/?q={quote_plus(query)}"


def reveal_in_file_manager(path):
    """Show the file's folder, highlighting the file where possible."""
    if sys.platform == "win32":
        # Explorer wants /select,"full path" as ONE string with the path in
        # quotes, so we pass a string rather than a list.
        subprocess.Popen(f'explorer /select,"{path}"')
    else:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(path).parent)))


def main():
    if sys.platform == "win32":
        # Run from source, the program is really python.exe, so Windows
        # groups the window under Python's taskbar icon. Giving the process
        # its own "AppUserModelID" makes the taskbar show Bridge's icon
        # instead. (Bridge.exe gets its icon from the .exe file anyway.)
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Bridge")

    app = QApplication(sys.argv)
    app.setApplicationName("Bridge")  # the program's name, as Windows and Qt see it
    # One call sets the icon of every window (main window, setup, dialogs).
    app.setWindowIcon(QIcon(str(config.ICON_PATH)))

    # A fresh install (no config.json) or no library yet: the setup window
    # comes first. Cancelling it simply quits; nothing was saved.
    if config.needs_setup():
        wizard = setup_wizard.SetupWizard(first_run=True)
        if not wizard.exec() or not DB_PATH.exists():
            sys.exit(0)

    # Create the confirmation tables if an older movies.db doesn't have
    # them yet (nothing else is touched), then open the connection the UI
    # browses with. It is read-only; confirmations are saved through
    # links.py on separate, short-lived connections.
    links.ensure_database(DB_PATH)
    conn = sqlite3.connect(DB_PATH.as_uri() + "?mode=ro", uri=True)

    window = MainWindow(conn)
    window.resize(1250, 800)
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()