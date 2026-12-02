"""
queries.py

The data layer for the UI. It knows about the database and the filtering
rules, but nothing about windows or widgets. Keeping it separate means the
rules can be tested on their own, and a different UI could reuse them.

How a movie ends up in the results (this is the heart of the filters):

  * A local/network FILE is visible if its confidence is ticked, its place
    (drive or share) is ticked, and it isn't inside an excluded folder.
  * A movie is shown if it has at least one visible file, OR it is on a
    ticked Plex server, OR "Not found" is ticked and the movie has no
    files at all and isn't on any Plex server.
  * The search box narrows everything by title.
  * The "scope" (All / Watched / Watchlist / Confirmed / Deconfirmed) decides which films
    are even considered before any of the above applies.

Confirmed files (see links.py): a file you confirmed by hand counts as its
own confidence level, "confirmed", which sits above strong. It is shown when
the Confirmed box is ticked, whatever the scanner originally thought of it.
The Confirmed tab ignores the confidence boxes and shows only confirmed files.

Deconfirmed files work the same way in reverse: a file you marked "not this
movie" has the level "deconfirmed", shown only when that box is ticked (off
by default, so rejected matches stay out of the way) and in the Deconfirmed
tab. A movie whose only files are deconfirmed counts as "Not found". (A
deconfirmed file does appear in the Unmatched files tab, so it can be linked
to the right movie.)

Directors: the search box matches a movie's title OR its director(s), so
typing a director's name lists their films. (Directors are filled in by
directors.py.)

Unmatched files: every video file on your drives that you have NOT confirmed
for a movie, whether or not the scanner matched it to something (and whether
or not you deconfirmed it). fetch_unmatched() lists them, with the movie(s)
each one currently matches, so you can link a file to the right movie by hand
or fix a wrong match.
"""

import re
import sqlite3
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
import datetime
from pathlib import PureWindowsPath

# Display order of place kinds in the sidebar.
KIND_ORDER = {"local": 0, "network": 1, "remote": 2}

# The list scopes shown as tabs: key -> tab label.
#   all       every film in the database
#   watched   films with at least one dated log (diary entry or rating)
#   watchlist films on your Letterboxd watchlist
#   confirmed films with at least one file you confirmed by hand
#   deconfirmed films with at least one file you marked "not this movie"
#   unmatched not a list of films at all: video files no movie has claimed
SCOPES = {
    "all": "All",
    "watched": "Watched",
    "watchlist": "Watchlist",
    "confirmed": "Confirmed",
    "deconfirmed": "Deconfirmed",
    "unmatched": "Unmatched files",
}


@dataclass
class Place:
    id: int
    name: str
    kind: str  # 'local', 'network' or 'remote'


@dataclass
class FileEntry:
    path: str
    size_bytes: int | None
    confidence: str       # what the scanner thought: 'strong', 'basic' or 'low'
    place_name: str
    confirmed: bool = False    # True if you confirmed this file by hand
    deconfirmed: bool = False  # True if you marked it "not this movie"


@dataclass
class LogEntry:
    """One dated log of a film (a diary entry, or a rating date)."""
    logged_date: str | None
    watched_date: str | None
    rating: float | None
    rewatch: bool
    source: str | None  # 'diary' or 'rating'


@dataclass
class MovieEntry:
    movie_id: int
    title: str
    year: int | None
    files: list = field(default_factory=list)    # visible FileEntry objects
    servers: list = field(default_factory=list)  # visible Plex server names
    letterboxd_url: str | None = None
    logs: list = field(default_factory=list)     # LogEntry objects, oldest first
    first_logged: str | None = None              # earliest log date
    last_logged: str | None = None               # latest log date
    watchlist_added: str | None = None           # date added to the watchlist
    directors: str | None = None                 # "A, B" (see directors.py)
    manual: bool = False                         # added by hand, not from your export


@dataclass
class UnmatchedFile:
    """A video file on disk that you haven't confirmed for any movie."""
    path: str
    size_bytes: int | None
    place_name: str
    # The strongest match the scanner currently has for it: 'strong', 'basic'
    # or 'low'; 'deconfirmed' if you rejected every match; '' if no movie
    # matches it at all.
    best: str = ""
    matched_to: str = ""  # "Title (Year), Title (Year) +2 more", for display


@dataclass
class MovieChoice:
    """One movie in the "link to a movie" picker."""
    movie_id: int
    title: str
    year: int | None
    folded: str  # _search_key(title), worked out once so typing stays fast


@dataclass
class Summary:
    movies: int
    files: int
    total_bytes: int
    per_place: dict  # place name -> (file count, bytes)


# ----------------------------------------------------------------------
# Sorting (clicking a column header, like Windows Explorer)
# ----------------------------------------------------------------------
# Each sortable column has a key (saved in ui_settings.json) and a rule.
# A rule is (value function, first-click direction). The value function
# takes (item, descending, place_rank) and returns something sortable, or
# None for "blank": blanks always go last in BOTH directions, so flipping
# a column never fills the top of the list with empty rows. Ties stay in
# title order (see sort_movies).
#
# Dates are ISO text (YYYY-MM-DD), which sorts correctly as plain text.


def _largest_file(m):
    sizes = [f.size_bytes for f in m.files if f.size_bytes is not None]
    return max(sizes) if sizes else None


def _first_place(m, place_rank):
    """The movie's earliest place in the Places list order (drives, then
    shares, then Plex servers). Plex servers count, so "Plex only" films
    still have a place."""
    ranks = [place_rank.get(f.place_name, len(place_rank)) for f in m.files]
    ranks += [place_rank.get(server, len(place_rank)) for server in m.servers]
    return min(ranks) if ranks else None


MOVIE_SORTS = {
    "title": (lambda m, desc, rank: m.title.casefold(), False),
    "year": (lambda m, desc, rank: m.year, True),
    "size": (lambda m, desc, rank: _largest_file(m), True),
    "place": (lambda m, desc, rank: _first_place(m, rank), False),
    # Newest first uses each film's LATEST log; oldest first its EARLIEST
    # (and displayed_date shows the same one).
    "log_date": (lambda m, desc, rank: m.last_logged if desc else m.first_logged, True),
    # Groups a director's films together, by year. No director yet = blank.
    "director": (
        lambda m, desc, rank: (m.directors.casefold(), m.year or 0) if m.directors else None,
        False,
    ),
    # True sorts above False when descending, so the first click puts the
    # ✔ films on top. Never blank.
    "manual": (lambda m, desc, rank: m.manual, True),
    "watchlist_date": (lambda m, desc, rank: m.watchlist_added, True),
}

# The Unmatched tab is a flat list of files with its own columns.
UNMATCHED_SORTS = {
    "title": (lambda f, desc, rank: f.path.casefold(), False),   # the File column
    # Sorts by the text shown: the matched titles, or "Deconfirmed" for a
    # file you rejected every match for. Files matching nothing are blank.
    "match": (
        lambda f, desc, rank: f.matched_to.casefold()
        or ("deconfirmed" if f.best == "deconfirmed" else None),
        False,
    ),
    "size": (lambda f, desc, rank: f.size_bytes, True),
    "place": (lambda f, desc, rank: rank.get(f.place_name, len(rank)), False),
}

DEFAULT_SORT = ("title", False)


# Library > Manually Added Movies has its own flat list and columns. Each
# row is a ManualRow: the movie (links.ManualMovie) plus the status text the
# window shows for it. Same rule shape and blank handling as above.
@dataclass
class ManualRow:
    movie: object  # links.ManualMovie
    status: str


MANUAL_SORTS = {
    "title": (lambda r: r.movie.title.casefold(), False),
    "year": (lambda r: r.movie.year, True),
    "director": (
        lambda r: (r.movie.directors.casefold(), r.movie.year or 0) if r.movie.directors else None,
        False,
    ),
    # A movie with no confirmed files shows an empty cell, so it counts as
    # blank (last) rather than as 0.
    "files": (lambda r: r.movie.files or None, True),
    "status": (lambda r: r.status.casefold(), False),
    # ISO date-times sort correctly as text.
    "added": (lambda r: r.movie.added_at, True),
}
# Newest-added first: the order this list had before it was sortable.
DEFAULT_MANUAL_SORT = ("added", True)


def sort_manual_rows(rows, column, descending):
    """Sort ManualRows by a MANUAL_SORTS column (unknown column = default).
    Title order first, so ties stay alphabetical (see _sorted_blanks_last)."""
    if column not in MANUAL_SORTS:
        column, descending = DEFAULT_MANUAL_SORT
    rule, _ = MANUAL_SORTS[column]
    rows = sorted(rows, key=lambda r: r.movie.title.casefold())
    return _sorted_blanks_last(rows, rule, descending)

# The old Sort dropdown's choices, so a saved choice carries over.
OLD_SORT_NAMES = {
    "Title (A-Z)": ("title", False),
    "Title (Z-A)": ("title", True),
    "Year (newest first)": ("year", True),
    "Year (oldest first)": ("year", False),
    "Director (A-Z)": ("director", False),
    "Date logged (newest first)": ("log_date", True),
    "Date logged (oldest first)": ("log_date", False),
}


def place_ranks(conn):
    """{place name: position in the Places list}, for sorting by place."""
    return {place.name: i for i, place in enumerate(get_places(conn))}


def _sorted_blanks_last(items, value, descending):
    """Sort `items` by `value(item)`, keeping blanks (None) at the end.

    Python's sort is "stable": items that tie keep the order they already
    had, even with reverse=True. The callers sort by title first, so ties
    stay alphabetical.
    """
    filled = [item for item in items if value(item) is not None]
    blank = [item for item in items if value(item) is None]
    filled.sort(key=value, reverse=descending)
    return filled + blank


def sort_movies(movies, column, descending, place_rank):
    """Sort movies (and the files under each one) by a MOVIE_SORTS column.
    Any other column (one only the Unmatched tab has) means title A-Z."""
    if column not in MOVIE_SORTS:
        column, descending = DEFAULT_SORT
    rule, _ = MOVIE_SORTS[column]
    movies = sorted(movies, key=lambda m: m.title.casefold())
    movies = _sorted_blanks_last(movies, lambda m: rule(m, descending, place_rank), descending)
    # Size and Place also order the files inside each movie the same way.
    # (Otherwise files stay in path order.)
    if column == "size":
        for m in movies:
            m.files = _sorted_blanks_last(m.files, lambda f: f.size_bytes, descending)
    elif column == "place":
        for m in movies:
            m.files = _sorted_blanks_last(
                m.files, lambda f: place_rank.get(f.place_name, len(place_rank)), descending
            )
    return movies


def sort_unmatched(files, column, descending, place_rank):
    """Sort Unmatched-tab files by an UNMATCHED_SORTS column. Any other
    column (a movie-only one like Log Date) means path A-Z."""
    if column not in UNMATCHED_SORTS:
        column, descending = DEFAULT_SORT
    rule, _ = UNMATCHED_SORTS[column]
    files = sorted(files, key=lambda f: f.path.casefold())
    return _sorted_blanks_last(files, lambda f: rule(f, descending, place_rank), descending)


def displayed_date(movie, column, descending):
    """The date shown in the 'Log Date' column: it matches the sort, so an
    oldest-first Log Date sort shows each film's first log, otherwise its latest."""
    if column == "log_date" and not descending:
        return movie.first_logged
    return movie.last_logged


def describe_logs(movie):
    """Plain-text summary of a film's logs, used as the row tooltip."""
    lines = []
    if movie.logs:
        noun = "time" if len(movie.logs) == 1 else "times"
        lines.append(f"Logged {len(movie.logs)} {noun}:")
        for log in movie.logs:
            date = log.logged_date or "no date"
            parts = [f"rated {date}" if log.source == "rating" else date]
            if log.watched_date and log.watched_date != log.logged_date:
                parts.append(f"watched {log.watched_date}")
            if log.rating is not None:
                parts.append(f"\u2605{log.rating:g}")
            if log.rewatch:
                parts.append("rewatch")
            lines.append("  " + " \u00b7 ".join(parts))
    if movie.watchlist_added:
        lines.append(f"On watchlist since {movie.watchlist_added}")
    if movie.manual and not movie.logs and not movie.watchlist_added:
        lines.append("Added manually (not in your Letterboxd export)")
    return "\n".join(lines)


def format_size(size_bytes):
    """Turn a byte count into a short human-friendly string."""
    if size_bytes is None:
        return ""
    if size_bytes >= 1024**4:
        return f"{size_bytes / 1024**4:.2f} TB"
    if size_bytes >= 1024**3:
        return f"{size_bytes / 1024**3:.1f} GB"
    return f"{size_bytes / 1024**2:.0f} MB"


def _fold(text):
    """Simplify text for searching: no accents, no punctuation, any case.

    "Amélie" -> "amelie", "Spider-Man: Homecoming" -> "spider man homecoming".
    Searching in Python instead of SQL LIKE is what lets "amelie" find
    "Amélie" (SQLite's LIKE ignores case only for plain English letters).
    """
    decomposed = unicodedata.normalize("NFKD", text)
    without_accents = "".join(c for c in decomposed if not unicodedata.combining(c))
    return re.sub(r"[\W_]+", " ", without_accents).casefold().strip()


def _search_key(text):
    """Like _fold, but also findable without the gaps in spelled-out initials.

    "S.L.U.G.Z." folds to "s l u g z", which typing "slugz" would never find.
    So when a title has two or more single letters in a row, the key also
    contains the joined form: "s l u g z slugz". Likewise "M*A*S*H" -> "mash",
    "E.T." -> "et", "J.J. Abrams" -> "jj abrams". Titles without such runs
    are unchanged, so ordinary words never match across word boundaries.
    """
    folded = _fold(text)
    joined = []
    run = []
    for word in folded.split() + [""]:
        if len(word) == 1:
            run.append(word)
            continue
        if run:
            joined.append("".join(run) if len(run) > 1 else run[0])
            run = []
        if word:
            joined.append(word)
    joined_text = " ".join(joined)
    return folded if joined_text == folded else f"{folded} {joined_text}"


def _norm_path(path):
    """Comparison form of a path: backslashes, no trailing slash, any case."""
    return path.replace("/", "\\").rstrip("\\").casefold()


def _is_excluded(path, excluded):
    """True if the path is inside (or equal to) any excluded folder."""
    norm = _norm_path(path)
    return any(norm == folder or norm.startswith(folder + "\\") for folder in excluded)


def _identity(path, size):
    """How a file is recognised across scans: (lowercase name, size).

    Matches links.py, which stores confirmed files the same way, so a
    confirmed file is still recognised after it is moved to another folder.
    """
    return PureWindowsPath(path).name.casefold(), size


def _load_confirmed(conn):
    """Every confirmed file as a set of (movie_id, lowercase name, size)."""
    if not _table_exists(conn, "confirmed_links"):
        return set()
    return {
        (movie_id, name.casefold(), size)
        for movie_id, name, size in conn.execute(
            "SELECT movie_id, filename, size_bytes FROM confirmed_links"
        )
    }


def _load_manual_ids(conn):
    """Ids of the movies you added by hand (see links.py)."""
    if not _table_exists(conn, "manual_movies"):
        return set()
    return {row[0] for row in conn.execute("SELECT movie_id FROM manual_movies")}


def _load_deconfirmed(conn):
    """Every deconfirmed file as a set of (movie_id, lowercase name, size)."""
    if not _table_exists(conn, "deconfirmed_links"):
        return set()
    return {
        (movie_id, name.casefold(), size)
        for movie_id, name, size in conn.execute(
            "SELECT movie_id, filename, size_bytes FROM deconfirmed_links"
        )
    }


# A year or resolution tag marks where the title ends in a typical filename:
# "Blade.Runner.1982.1080p.mkv" -> "Blade Runner". The separator in front
# means a title that STARTS with a year ("2001 A Space Odyssey") is kept.
_TITLE_END = re.compile(r"[\s._(\[-]+((19|20)\d{2}|480p|720p|1080p|2160p|4k)\b", re.IGNORECASE)


def guess_title(path):
    """Best guess at the movie title from a file's name (to pre-fill a search)."""
    stem = PureWindowsPath(path).stem
    found = _TITLE_END.search(stem)
    base = stem[: found.start()] if found and found.start() > 0 else stem
    return re.sub(r"[._]+", " ", base).strip()


_YEAR_TOKEN = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")


def guess_title_year(path):
    """Best guess at (title, year) from a file's name; either can be None.

    Uses the LAST year-like number in the name, so "Blade.Runner.2049.2017.1080p"
    gives ("Blade Runner 2049", 2017) and "2001 A Space Odyssey (1968)" gives
    ("2001 A Space Odyssey", 1968). With no year, falls back to guess_title().
    """
    stem = PureWindowsPath(path).stem
    for found in reversed(list(_YEAR_TOKEN.finditer(stem))):
        base = re.sub(r"[\s._(\[-]+$", "", stem[: found.start()])
        if base:
            return re.sub(r"[._]+", " ", base).strip(), int(found.group(0))
    return guess_title(path) or None, None


def _placeholders(values):
    """'?, ?, ?' for use in an SQL IN (...) clause."""
    return ", ".join("?" for _ in values)


def get_places(conn):
    """All drives, shares and servers, ordered local -> network -> remote."""
    rows = conn.execute("SELECT id, name, kind FROM places").fetchall()
    places = [Place(*row) for row in rows]
    places.sort(key=lambda p: (KIND_ORDER.get(p.kind, 9), p.name.casefold()))
    return places


def count_movies(conn, scope="all"):
    """Number of films in a scope (see SCOPES)."""
    try:
        if scope == "watched":
            sql = "SELECT COUNT(DISTINCT movie_id) FROM watch_logs"
        elif scope == "watchlist":
            sql = "SELECT COUNT(*) FROM movies WHERE watchlist_added IS NOT NULL"
        elif scope == "confirmed":
            sql = "SELECT COUNT(DISTINCT movie_id) FROM confirmed_links"
        elif scope == "deconfirmed":
            sql = "SELECT COUNT(DISTINCT movie_id) FROM deconfirmed_links"
        else:
            sql = "SELECT COUNT(*) FROM movies"
        return conn.execute(sql).fetchone()[0]
    except sqlite3.OperationalError:
        return 0  # database not upgraded yet (re-run database.py)


def _table_exists(conn, name):
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def _load_movie_rows(conn):
    """(id, title, year, letterboxd_url, watchlist_added, directors) per film.

    Falls back to older, smaller layouts if the database hasn't been
    upgraded yet, so the app still opens (just without the newer fields).
    """
    try:
        return conn.execute(
            "SELECT id, title, year, letterboxd_url, watchlist_added, directors FROM movies"
        ).fetchall()
    except sqlite3.OperationalError:
        pass
    try:
        return [
            (*row, None)
            for row in conn.execute(
                "SELECT id, title, year, letterboxd_url, watchlist_added FROM movies"
            )
        ]
    except sqlite3.OperationalError:
        return [(i, t, y, None, None, None) for i, t, y in conn.execute("SELECT id, title, year FROM movies")]


def _load_logs(conn):
    """All dated logs grouped by film id, each film's logs oldest first."""
    logs_by_movie = defaultdict(list)
    if not _table_exists(conn, "watch_logs"):
        return logs_by_movie
    rows = conn.execute(
        "SELECT movie_id, logged_date, watched_date, rating, rewatch, source "
        "FROM watch_logs ORDER BY logged_date, watched_date"
    )
    for movie_id, logged, watched, rating, rewatch, source in rows:
        logs_by_movie[movie_id].append(LogEntry(logged, watched, rating, bool(rewatch), source))
    return logs_by_movie


def fetch_results(
    conn,
    search,
    confidences,
    local_place_ids,
    remote_place_ids,
    include_not_found,
    excluded_folders,
    sort_column="title",
    descending=False,
    scope="all",
):
    """Return the list of MovieEntry objects matching the current filters,
    sorted by `sort_column` (a MOVIE_SORTS key).

    `confidences` may include "confirmed" and "deconfirmed" (see the module
    docstring).
    """
    confirmed = _load_confirmed(conn)
    confirmed_movie_ids = {movie_id for movie_id, _, _ in confirmed}
    deconfirmed = _load_deconfirmed(conn)
    deconfirmed_movie_ids = {movie_id for movie_id, _, _ in deconfirmed}
    manual_ids = _load_manual_ids(conn)

    # The Confirmed and Deconfirmed tabs show only those files, whatever the
    # confidence boxes say.
    if scope in ("confirmed", "deconfirmed"):
        confidences = [scope]
        include_not_found = False
        remote_place_ids = []

    # 1. Every movie that matches the search text.
    needle = _fold(search)
    logs_by_movie = _load_logs(conn)
    movies = {}
    for movie_id, title, year, url, watchlist_added, directors in _load_movie_rows(conn):
        if not needle or needle in _search_key(title) or (directors and needle in _search_key(directors)):
            logs = logs_by_movie.get(movie_id, [])
            dated = [log.logged_date for log in logs if log.logged_date]
            # Log dates only. A film you haven't logged has none (it sorts
            # last); its watchlist date has its own column instead of being
            # mixed in here.
            first = dated[0] if dated else None
            last = dated[-1] if dated else None

            # Scope: which films are considered at all.
            if scope == "confirmed" and movie_id not in confirmed_movie_ids:
                continue
            if scope == "deconfirmed" and movie_id not in deconfirmed_movie_ids:
                continue
            if scope == "watched" and not logs:
                continue
            if scope == "watchlist":
                if not watchlist_added:
                    continue
                first = last = watchlist_added  # dates now mean "added to watchlist"

            movies[movie_id] = MovieEntry(
                movie_id, title, year,
                letterboxd_url=url, logs=logs, first_logged=first, last_logged=last,
                watchlist_added=watchlist_added, directors=directors,
                manual=movie_id in manual_ids,
            )

    excluded = [_norm_path(folder) for folder in excluded_folders]

    # 2. Visible files: right confidence, right place, not in an excluded
    #    folder. A confirmed (or deconfirmed) file counts as that instead of
    #    the confidence the scanner gave it.
    scanned = [c for c in confidences if c not in ("confirmed", "deconfirmed")]
    want_confirmed = "confirmed" in confidences
    want_deconfirmed = "deconfirmed" in confidences
    # The query only has to be a superset; the exact rule is applied below.
    conditions = []
    params = []
    if scanned:
        conditions.append(f"l.confidence IN ({_placeholders(scanned)})")
        params += scanned
    if want_confirmed and confirmed_movie_ids:
        conditions.append("l.movie_id IN (SELECT movie_id FROM confirmed_links)")
    if want_deconfirmed and deconfirmed_movie_ids:
        conditions.append("l.movie_id IN (SELECT movie_id FROM deconfirmed_links)")
    if conditions and local_place_ids:
        sql = (
            "SELECT l.movie_id, l.path, l.size_bytes, l.confidence, p.name "
            "FROM locations l JOIN places p ON p.id = l.place_id "
            f"WHERE ({' OR '.join(conditions)}) "
            f"AND l.place_id IN ({_placeholders(local_place_ids)}) "
            "ORDER BY l.path"
        )
        for movie_id, path, size, confidence, place_name in conn.execute(
            sql, [*params, *local_place_ids]
        ):
            if movie_id not in movies or _is_excluded(path, excluded):
                continue
            name, _ = _identity(path, size)
            is_confirmed = (movie_id, name, size) in confirmed
            is_deconfirmed = (movie_id, name, size) in deconfirmed
            if is_confirmed:
                visible = want_confirmed
            elif is_deconfirmed:
                visible = want_deconfirmed
            else:
                visible = confidence in scanned
            if visible:
                movies[movie_id].files.append(
                    FileEntry(path, size, confidence, place_name, is_confirmed, is_deconfirmed)
                )

    # 3. Plex availability on the ticked servers (if that table exists yet).
    has_remote_table = _table_exists(conn, "remote_availability")
    if has_remote_table and remote_place_ids:
        sql = (
            "SELECT r.movie_id, p.name FROM remote_availability r "
            "JOIN places p ON p.id = r.place_id "
            f"WHERE r.place_id IN ({_placeholders(remote_place_ids)}) ORDER BY p.name"
        )
        for movie_id, server_name in conn.execute(sql, list(remote_place_ids)):
            if movie_id in movies:
                movies[movie_id].servers.append(server_name)

    # 4. "Not found" = no files at all (ignoring filters) and no Plex match.
    not_found_ids = set()
    if include_not_found:
        has_files = {row[0] for row in conn.execute("SELECT DISTINCT movie_id FROM locations")}
        # A movie whose only files are ones you deconfirmed has no real files.
        for movie_id in deconfirmed_movie_ids & has_files:
            rows = conn.execute(
                "SELECT path, size_bytes FROM locations WHERE movie_id = ?", (movie_id,)
            ).fetchall()
            if all((movie_id, *_identity(path, size)) in deconfirmed for path, size in rows):
                has_files.discard(movie_id)
        on_servers = set()
        if has_remote_table:
            on_servers = {row[0] for row in conn.execute("SELECT DISTINCT movie_id FROM remote_availability")}
        not_found_ids = set(movies) - has_files - on_servers

    # 5. Keep only the movies that qualify, then sort.
    results = [
        m for m in movies.values()
        if m.files or m.servers or m.movie_id in not_found_ids
    ]
    return sort_movies(results, sort_column, descending, place_ranks(conn))


def summarize(results):
    """Totals for the info panel, computed from exactly what's on screen."""
    per_place = {}
    total_files = 0
    total_bytes = 0
    for movie in results:
        for f in movie.files:
            total_files += 1
            total_bytes += f.size_bytes or 0
            count, size = per_place.get(f.place_name, (0, 0))
            per_place[f.place_name] = (count + 1, size + (f.size_bytes or 0))
    return Summary(len(results), total_files, total_bytes, per_place)


def has_file_catalog(conn):
    """True once a scan has saved the list of every video file on disk."""
    if not _table_exists(conn, "disk_files"):
        return False
    return conn.execute("SELECT 1 FROM disk_files LIMIT 1").fetchone() is not None


def fetch_unmatched(conn, search, local_place_ids, excluded_folders,
                    sort_column="title", descending=False):
    """Video files on the ticked drives that you haven't confirmed for a movie,
    sorted by `sort_column` (an UNMATCHED_SORTS key).

    That is everything except confirmed files: files no movie matched, files
    matched at any confidence, and files you deconfirmed. Each result says
    which movie(s) it currently matches, so a wrong match can be spotted and
    re-linked. The search text narrows by path OR by the title of a movie the
    file currently matches (searching a movie's name lists the files wrongly
    attached to it).
    """
    if not has_file_catalog(conn) or not local_place_ids:
        return []

    needle = _fold(search)
    excluded = [_norm_path(folder) for folder in excluded_folders]
    confirmed_files = {(name, size) for _, name, size in _load_confirmed(conn)}
    deconfirmed = _load_deconfirmed(conn)
    titles = {
        movie_id: (f"{title} ({year})" if year else title)
        for movie_id, title, year in conn.execute("SELECT id, title, year FROM movies")
    }

    # path -> [(movie_id, confidence)] for every file the scanner matched.
    rank = {"strong": 0, "basic": 1, "low": 2}
    matches = defaultdict(list)
    for movie_id, path, size, confidence in conn.execute(
        "SELECT movie_id, path, size_bytes, confidence FROM locations"
    ):
        matches[path.casefold()].append((movie_id, confidence, size))

    sql = (
        "SELECT d.path, d.size_bytes, p.name "
        "FROM disk_files d JOIN places p ON p.id = d.place_id "
        f"WHERE d.place_id IN ({_placeholders(local_place_ids)}) "
        "ORDER BY d.path"
    )
    results = []
    for path, size, place_name in conn.execute(sql, list(local_place_ids)):
        name, _ = _identity(path, size)
        if (name, size) in confirmed_files or _is_excluded(path, excluded):
            continue

        live = []       # (rank, title) for matches you haven't rejected
        rejected = False
        for movie_id, confidence, match_size in matches.get(path.casefold(), []):
            if (movie_id, name, match_size) in deconfirmed:
                rejected = True
            else:
                live.append((rank.get(confidence, 3), titles.get(movie_id, "?"), confidence))
        live.sort()

        best = live[0][2] if live else ("deconfirmed" if rejected else "")
        shown = [title for _, title, _ in live[:3]]
        matched_to = ", ".join(shown) + (f" +{len(live) - 3} more" if len(live) > 3 else "")

        if needle:
            haystack = _fold(path) + " " + " ".join(_search_key(title) for _, title, _ in live)
            if needle not in haystack:
                continue
        results.append(UnmatchedFile(path, size, place_name, best, matched_to))
    return sort_unmatched(results, sort_column, descending, place_ranks(conn))


# ----------------------------------------------------------------------
# Bulk import: link well-named files without any network lookups
# ----------------------------------------------------------------------
# Only files of these types are considered (lowercase, with the dot).
BULK_IMPORT_EXTENSIONS = (".mkv",)

_RESOLUTION = re.compile(r"(?<![a-z0-9])(480p|576p|720p|1080p|2160p|4k)(?![a-z0-9])", re.IGNORECASE)
# TV episode markers, checked in the file name and its folder's name:
# S01E02, S01 E02, 1x02, "Season 2", "Episode 5".
_EPISODE = re.compile(
    r"(?<![a-z0-9])(s\d{1,2}\s?e\d{1,3}|\d{1,2}x\d{2}|season[\s._-]*\d+|episode[\s._-]*\d+)(?![a-z0-9])",
    re.IGNORECASE,
)
# Bonus material that sits next to films: extras, featurettes, trailers...
_EXTRAS = re.compile(
    r"(?<![a-z0-9])(extras?|featurettes?|bonus|trailers?|samples?|behind[\s._-]the[\s._-]scenes|"
    r"deleted[\s._-]scenes?|making[\s._-]of|interviews?)(?![a-z0-9])",
    re.IGNORECASE,
)


@dataclass
class ImportProposal:
    """What Bulk Import suggests doing with one well-named file."""
    path: str
    size_bytes: int | None
    place_name: str
    title: str            # read from the file name
    year: int             # read from the file name
    resolution: str       # e.g. "1080p"
    movie_id: int | None  # the library movie to link to; None = add a new movie
    movie_label: str      # "Title (Year)" it would be linked to / added as
    matched_to: str       # what the scanner currently matches it to (display only)
    sure: bool            # ticked by default in the review window
    note: str = ""        # why it isn't ticked, or anything worth a look


def _title_match_key(title):
    """A title reduced for matching a file name against the library.

    Like _fold, plus the differences file names usually have: "&" written as
    "and", and apostrophes dropped ("Oceans Eleven" = "Ocean's Eleven").
    """
    text = (title or "").replace("&", " and ").replace("'", "").replace("’", "")
    return _fold(text)


def _tidy_title(title):
    """Capitalise an all-lowercase title from a file name ("the matrix" ->
    "The Matrix"). Titles that already have capitals are left alone."""
    return " ".join(word[:1].upper() + word[1:] for word in title.split()) if title == title.lower() else title


def plan_bulk_import(conn, local_place_ids, excluded_folders, extensions=BULK_IMPORT_EXTENSIONS):
    """Suggest a movie for every unconfirmed, well-named video file.

    "Well-named" means the file name has a title, a year AND a resolution
    tag ("Heat.1995.1080p.mkv"). TV episodes are skipped. Nothing is written
    and nothing is looked up online: each file is matched against the movies
    already in your library by title and year.

      * Same title and year as one library movie: link to it (ticked).
      * Year one off, several movies with that title and year, or a library
        movie without a year: link suggested but not ticked, so you check it.
      * Not in the library: add it as a new movie (ticked, unless the scanner
        thinks the file is some other movie, in which case you check it).
      * A file you already marked "not this movie" for the obvious match is
        left out: you've made that decision already.

    Returns (proposals, skipped) where skipped counts what was left out:
    {"tv": n, "extras": n, "messy": n, "rejected": n, "other_type": n}.
    """
    unmatched = fetch_unmatched(conn, "", local_place_ids, excluded_folders)
    deconfirmed = _load_deconfirmed(conn)

    library = defaultdict(list)  # title key -> [(movie_id, title, year)]
    for movie_id, title, year in conn.execute("SELECT id, title, year FROM movies"):
        library[_title_match_key(title)].append((movie_id, title, year))

    # Movies each file currently matches at strong/basic confidence.
    current = defaultdict(set)
    for movie_id, path in conn.execute(
        "SELECT movie_id, path FROM locations WHERE confidence IN ('strong', 'basic')"
    ):
        current[path.casefold()].add(movie_id)

    def label(title, year):
        return f"{title} ({year})" if year else title

    proposals = []
    skipped = {"tv": 0, "extras": 0, "messy": 0, "rejected": 0, "other_type": 0}
    for file in unmatched:
        path = PureWindowsPath(file.path)
        if path.suffix.casefold() not in extensions:
            skipped["other_type"] += 1
            continue
        if _EPISODE.search(path.stem) or _EPISODE.search(path.parent.name):
            skipped["tv"] += 1
            continue
        if _EXTRAS.search(path.stem) or _EXTRAS.search(path.parent.name):
            skipped["extras"] += 1
            continue
        title, year = guess_title_year(file.path)
        resolution = _RESOLUTION.search(path.stem)
        # Release-group tags in front ("[snahp.it]Wind River") aren't title.
        title = re.sub(r"^(\s*\[[^\]]*\])+\s*", "", title or "").strip()
        if (not (title and year and resolution) or "[" in title
                or year > datetime.date.today().year + 1):  # 2052 came from a hash, not a year
            skipped["messy"] += 1
            continue

        name = path.name.casefold()
        same_title = library.get(_title_match_key(title), [])
        candidates = [m for m in same_title if (m[0], name, file.size_bytes) not in deconfirmed]
        if same_title and not candidates:
            skipped["rejected"] += 1
            continue

        exact = [m for m in candidates if m[2] == year]
        near = [m for m in candidates if m[2] is not None and abs(m[2] - year) == 1]
        undated = [m for m in candidates if m[2] is None]
        # Movies the scanner matches it to that you haven't rejected.
        live = {m for m in current.get(file.path.casefold(), set())
                if (m, name, file.size_bytes) not in deconfirmed}
        common = dict(
            path=file.path, size_bytes=file.size_bytes, place_name=file.place_name,
            title=title, year=year, resolution=resolution.group(1),
            matched_to=file.matched_to,
        )

        if len(exact) == 1:
            movie_id, movie_title, movie_year = exact[0]
            proposals.append(ImportProposal(
                **common, movie_id=movie_id, movie_label=label(movie_title, movie_year), sure=True,
            ))
        elif exact or near or undated:
            movie_id, movie_title, movie_year = (exact or near or undated)[0]
            if exact:
                note = "Several movies in your library have this title and year"
            elif near:
                note = "The year is one off from the movie in your library"
            else:
                note = "The movie in your library has no year"
            proposals.append(ImportProposal(
                **common, movie_id=movie_id, movie_label=label(movie_title, movie_year),
                sure=False, note=note,
            ))
        else:
            # A library title from the same year that STARTS with this one:
            # "Birdman" vs "Birdman or (The Unexpected Virtue of Ignorance)".
            key = _title_match_key(title)
            longer = [m for k, movies in library.items() if k.startswith(key + " ")
                      for m in movies if m[2] == year
                      and (m[0], name, file.size_bytes) not in deconfirmed]
            if len(longer) == 1:
                movie_id, movie_title, movie_year = longer[0]
                proposals.append(ImportProposal(
                    **common, movie_id=movie_id, movie_label=label(movie_title, movie_year),
                    sure=False, note="Your library has a longer title starting with this one",
                ))
                continue
            new_title = _tidy_title(title)
            common["title"] = new_title  # the title the new movie will get
            if live:
                note = f"The scanner thinks this is {file.matched_to}"
            elif "�" in new_title:
                note = "The file name has unreadable characters; fix the title after importing"
            else:
                note = ""
            proposals.append(ImportProposal(
                **common, movie_id=None, movie_label=label(new_title, year), sure=not note, note=note,
            ))

    # The same new title with different years ("Our Hero Balthazar" 2025 and
    # 2026) would become two movies; leave those for you to check.
    years_by_title = defaultdict(set)
    for p in proposals:
        if p.movie_id is None:
            years_by_title[_title_match_key(p.title)].add(p.year)
    for p in proposals:
        if p.movie_id is None and p.sure and len(years_by_title[_title_match_key(p.title)]) > 1:
            p.sure = False
            p.note = "Other files have this title with a different year"
    return proposals, skipped


def load_movie_choices(conn):
    """Every movie, ready for the "link to a movie" picker (sorted by title)."""
    choices = [
        MovieChoice(movie_id, title, year, _search_key(title))
        for movie_id, title, year in conn.execute("SELECT id, title, year FROM movies")
    ]
    choices.sort(key=lambda c: (c.title.casefold(), c.year or 0))
    return choices


def filter_choices(choices, text, limit=None):
    """Movies whose title contains every word typed (any order, no accents).

    Titles that START with the first word typed come first. If no title
    contains every word (the box is often pre-filled from a messy filename,
    "Foreign Amelie 2001"), it falls back to titles containing SOME of the
    words, best match first, ignoring words under 3 letters. All matches
    are returned unless `limit` is given.
    """
    words = _fold(text).split()
    matches = [c for c in choices if all(word in c.folded for word in words)]
    if matches:
        if words:
            matches.sort(key=lambda c: not c.folded.startswith(words[0]))  # stable
        return matches[:limit] if limit else matches

    useful = [word for word in words if len(word) >= 3]
    scored = [(sum(word in c.folded for word in useful), c) for c in choices]
    scored = [(score, c) for score, c in scored if score]
    scored.sort(key=lambda pair: -pair[0])  # stable: ties stay alphabetical
    ranked = [c for _, c in scored]
    return ranked[:limit] if limit else ranked