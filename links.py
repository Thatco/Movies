"""
links.py

Your manual decisions: "this file IS this movie" (a *confirmed* link).

Why a separate file: scanner.py wipes and rebuilds the `locations` table on
every scan, so anything you decide by hand has to live somewhere a scan
never touches. That is the `confirmed_links` table here. (It lives in
movies.db, so don't delete movies.db without a backup: it now holds work
you did by hand.)

Tables created here (safe to run repeatedly):
  confirmed_links  one row per confirmed file: which movie, the file's NAME
                   and SIZE (so it is still recognised if you move it to
                   another folder or drive), and the last path it was seen at.
  disk_files       every video file Everything found on the last scan, whether
                   or not any movie claimed it. The app's "Unmatched files"
                   tab is built from this.

  deconfirmed_links  the opposite decision: "this file is NOT this movie" (a
                   featurette, a TV episode, something unrelated that the
                   search happened to match). Same shape as confirmed_links.
                   A file is either confirmed or deconfirmed for a movie, never
                   both: setting one clears the other.

A file is identified by (filename, size), not by its full path. That means
the same file copied to two drives counts as confirmed in both places.

  manual_movies    movies you added yourself from a Letterboxd link, because
                   they aren't in your Letterboxd export. They are ordinary
                   rows in `movies` (so files, confirmations and the filters
                   all work on them); this table just remembers that you added
                   them, so they can be listed, removed, or merged into the
                   real entry once you log the film on Letterboxd.

This file also adds two columns to `movies` for the director lookup
(directors.py): `directors` and `directors_checked`.

Merging: if you add a film by hand and later log it on Letterboxd, the next
database.py run usually fixes it by itself. A manual movie has the same
(title, year) as the exported one, so the export fills in the existing row
and nothing is duplicated. When the title or year differs slightly, the two
rows stay separate; find_merge_candidates() spots them and merge_movies()
folds the manual one into the Letterboxd one, carrying its files and
confirmations across.

Everything that WRITES for the UI goes through this file, so app.py can keep
its main database connection read-only.
"""

import re
import sqlite3
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import PureWindowsPath

from everything_search import match_confidence

SCHEMA = """
CREATE TABLE IF NOT EXISTS confirmed_links (
    id           INTEGER PRIMARY KEY,
    movie_id     INTEGER NOT NULL REFERENCES movies(id),
    filename     TEXT NOT NULL,
    size_bytes   INTEGER,
    path         TEXT,                                  -- last path it was seen at
    confirmed_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- One confirmation per (movie, filename, size). NOCASE because Windows
-- filenames ignore case; IFNULL because SQLite treats every NULL as
-- different from every other NULL (the same trick database.py uses).
CREATE UNIQUE INDEX IF NOT EXISTS idx_confirmed_identity
    ON confirmed_links (movie_id, filename COLLATE NOCASE, IFNULL(size_bytes, -1));

-- Same shape and same identity rule as confirmed_links.
CREATE TABLE IF NOT EXISTS deconfirmed_links (
    id              INTEGER PRIMARY KEY,
    movie_id        INTEGER NOT NULL REFERENCES movies(id),
    filename        TEXT NOT NULL,
    size_bytes      INTEGER,
    path            TEXT,
    deconfirmed_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_deconfirmed_identity
    ON deconfirmed_links (movie_id, filename COLLATE NOCASE, IFNULL(size_bytes, -1));

CREATE TABLE IF NOT EXISTS manual_movies (
    movie_id       INTEGER PRIMARY KEY REFERENCES movies(id),
    letterboxd_url TEXT,
    slug           TEXT,                       -- the film's name in its Letterboxd URL
    added_at       TEXT NOT NULL DEFAULT (datetime('now')),
    merge_declined INTEGER NOT NULL DEFAULT 0  -- 1 = you said No to merging it
);

CREATE TABLE IF NOT EXISTS disk_files (
    path       TEXT PRIMARY KEY,
    place_id   INTEGER NOT NULL REFERENCES places(id),
    size_bytes INTEGER
);
"""

# Confidence levels that auto-confirm is allowed to work on.
AUTO_CONFIRM_LEVELS = ("strong", "basic")

# Columns added to `movies` after the first version of the database (the
# same migration idea as database.py's ensure_columns). directors_checked
# records that a movie's Letterboxd page was read successfully, so the
# lookup can be stopped and resumed without repeating itself.
MOVIE_COLUMNS = {"directors": "TEXT", "directors_checked": "TEXT"}

# Columns added to `manual_movies` later. link_checked records that the
# Letterboxd link finder (directors.find_manual_links) has tried this movie,
# found or not, so a stopped run resumes without asking Letterboxd again.
MANUAL_COLUMNS = {"link_checked": "TEXT"}


def ensure_tables(conn):
    """Create the tables above, and the extra columns, if missing."""
    conn.executescript(SCHEMA)
    for table, columns in (("movies", MOVIE_COLUMNS), ("manual_movies", MANUAL_COLUMNS)):
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        for name, column_type in columns.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {column_type}")


def ensure_database(db_path):
    """Open movies.db just long enough to make sure the tables exist."""
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        ensure_tables(conn)
        conn.commit()
    finally:
        conn.close()


def run_write(db_path, action):
    """Run `action(conn)` on a short-lived write connection and save it.

    Everything the action does is saved together, or not at all. The
    connection waits up to 30 seconds if a scan is saving at that moment.
    Returns whatever `action` returns.
    """
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        ensure_tables(conn)
        result = action(conn)
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def filename_of(path):
    """The file's own name, e.g. 'Heat (1995) 1080p.mkv'."""
    return PureWindowsPath(path).name


def _delete_decision(conn, table, movie_id, path, size):
    """Delete one file's row from confirmed_links or deconfirmed_links."""
    cursor = conn.execute(
        f"DELETE FROM {table} "
        "WHERE movie_id = ? AND filename = ? COLLATE NOCASE "
        "AND IFNULL(size_bytes, -1) = IFNULL(?, -1)",
        (movie_id, filename_of(path), size),
    )
    return cursor.rowcount


def confirm_files(conn, items):
    """Confirm files. `items` is a list of (movie_id, path, size_bytes).

    Returns how many were newly confirmed (already-confirmed ones are skipped).
    Confirming a file you had deconfirmed simply replaces that decision.
    """
    added = 0
    for movie_id, path, size in items:
        _delete_decision(conn, "deconfirmed_links", movie_id, path, size)
        cursor = conn.execute(
            "INSERT OR IGNORE INTO confirmed_links (movie_id, filename, size_bytes, path) "
            "VALUES (?, ?, ?, ?)",
            (movie_id, filename_of(path), size, path),
        )
        added += cursor.rowcount
    # A file linked from the Unmatched tab has no `locations` row for its
    # movie yet (no search ever found it for that movie), so add one.
    restore_confirmed_locations(conn)
    return added


def unconfirm_files(conn, items):
    """Remove confirmations. `items` is a list of (movie_id, path, size_bytes).

    The file simply goes back to whatever confidence the scan gave it.
    Returns how many confirmations were removed.
    """
    removed = 0
    for movie_id, path, size in items:
        removed += _delete_decision(conn, "confirmed_links", movie_id, path, size)
    return removed


def deconfirm_files(conn, items):
    """Mark files as "not this movie". `items` is (movie_id, path, size_bytes).

    Any confirmation of the same file is removed. The file stays in the
    database (a rescan will find it again) but is hidden unless the
    Deconfirmed box is ticked, and it no longer counts as a match for that
    movie. Returns how many were newly deconfirmed.
    """
    added = 0
    for movie_id, path, size in items:
        _delete_decision(conn, "confirmed_links", movie_id, path, size)
        cursor = conn.execute(
            "INSERT OR IGNORE INTO deconfirmed_links (movie_id, filename, size_bytes, path) "
            "VALUES (?, ?, ?, ?)",
            (movie_id, filename_of(path), size, path),
        )
        added += cursor.rowcount
    return added


def _strong_basic_rivals(conn):
    """(lowercase name, size) -> ids of movies the file matches at strong/basic."""
    rivals_by_file = defaultdict(set)
    for other_id, path, size in conn.execute(
        "SELECT movie_id, path, size_bytes FROM locations WHERE confidence IN ('strong', 'basic')"
    ):
        rivals_by_file[(filename_of(path).casefold(), size)].add(other_id)
    return rivals_by_file


def link_files(conn, movie_id, files, rivals_by_file=None):
    """Link files to `movie_id`, fixing wrong matches along the way.

    `files` is a list of (path, size_bytes, current_movie_id), where
    current_movie_id is the movie the file was listed under (or None, as in
    the Unmatched files tab). Each file is confirmed for `movie_id`, and
    marked "not this movie" for every OTHER movie it currently matches at
    strong or basic confidence plus the one it was listed under, so the
    wrong match doesn't linger. Returns how many files were newly confirmed.

    rivals_by_file can be passed in (from _strong_basic_rivals) when linking
    many movies in one go, so the matches are read once instead of per call.
    """
    if rivals_by_file is None:
        rivals_by_file = _strong_basic_rivals(conn)

    rejected = []
    confirmed = []
    for path, size, current_id in files:
        rivals = set(rivals_by_file.get((filename_of(path).casefold(), size), ()))
        if current_id is not None:
            rivals.add(current_id)
        rivals.discard(movie_id)
        rejected += [(rival, path, size) for rival in sorted(rivals)]
        confirmed.append((movie_id, path, size))

    deconfirm_files(conn, rejected)
    return confirm_files(conn, confirmed)


def undeconfirm_files(conn, items):
    """Take back a deconfirmation: the file returns to its scanned confidence.

    Returns how many deconfirmations were removed.
    """
    removed = 0
    for movie_id, path, size in items:
        removed += _delete_decision(conn, "deconfirmed_links", movie_id, path, size)
    return removed


# What a character that couldn't be read turned into. Before es.exe was
# asked for UTF-8 (2026-11-29), accented letters came back as this, so
# "Amélie" was saved as "Am�lie".
GARBLED = "�"


def repair_garbled_filenames(conn):
    """Fix confirmed/deconfirmed files saved with unreadable characters.

    Each saved name containing GARBLED is matched against the (now correctly
    read) files on disk with the SAME size, treating each GARBLED as exactly
    one unknown character. When exactly one file name fits, the saved name
    and path are corrected, so the decision keeps working. Runs during a
    scan's save step, after disk_files is rebuilt. Returns how many were fixed.
    """
    pending = conn.execute(
        "SELECT 1 FROM confirmed_links WHERE instr(filename, ?) > 0 "
        "UNION ALL SELECT 1 FROM deconfirmed_links WHERE instr(filename, ?) > 0 LIMIT 1",
        (GARBLED, GARBLED),
    ).fetchone()
    if not pending:
        return 0

    names_by_size = defaultdict(dict)  # size -> {filename: a path it's at}
    for path, size in conn.execute("SELECT path, size_bytes FROM disk_files"):
        name = filename_of(path)
        if GARBLED not in name:
            names_by_size[size].setdefault(name, path)

    fixed = 0
    for table in ("confirmed_links", "deconfirmed_links"):
        rows = conn.execute(
            f"SELECT id, filename, size_bytes FROM {table} WHERE instr(filename, ?) > 0", (GARBLED,)
        ).fetchall()
        for row_id, filename, size in rows:
            pattern = re.compile(
                "".join("." if ch == GARBLED else re.escape(ch) for ch in filename), re.IGNORECASE
            )
            fits = [(name, path) for name, path in names_by_size.get(size, {}).items()
                    if pattern.fullmatch(name)]
            if len(fits) != 1:
                continue  # gone, or ambiguous: leave it alone
            name, path = fits[0]
            # OR IGNORE + DELETE: if a correctly named copy of this decision
            # already exists, the garbled duplicate is simply dropped.
            conn.execute(f"UPDATE OR IGNORE {table} SET filename = ?, path = ? WHERE id = ?",
                         (name, path, row_id))
            conn.execute(f"DELETE FROM {table} WHERE id = ? AND instr(filename, ?) > 0",
                         (row_id, GARBLED))
            fixed += 1
    return fixed


def restore_confirmed_locations(conn):
    """Make sure every confirmed file has a `locations` row for its movie.

    Finds each confirmed file again among the files on disk (by name and
    size, wherever it now lives) and adds a `locations` row if that movie
    doesn't already have one for it. This is what makes a confirmation
    survive a rescan, a moved file, or a title the scanner could never
    search for. Returns how many rows were added.
    """
    confirmed = conn.execute(
        "SELECT c.movie_id, c.filename, c.size_bytes, m.year "
        "FROM confirmed_links c JOIN movies m ON m.id = c.movie_id"
    ).fetchall()
    if not confirmed:
        return 0

    on_disk = defaultdict(list)  # (lowercase filename, size) -> [(path, place_id)]
    for path, place_id, size in conn.execute("SELECT path, place_id, size_bytes FROM disk_files"):
        on_disk[(filename_of(path).casefold(), size)].append((path, place_id))

    existing = {
        (movie_id, path.casefold())
        for movie_id, path in conn.execute("SELECT movie_id, path FROM locations")
    }

    added = 0
    for movie_id, filename, size, year in confirmed:
        for path, place_id in on_disk.get((filename.casefold(), size), []):
            if (movie_id, path.casefold()) in existing:
                continue
            conn.execute(
                "INSERT INTO locations (movie_id, place_id, path, size_bytes, confidence) "
                "VALUES (?, ?, ?, ?, ?)",
                (movie_id, place_id, path, size, match_confidence(path, year)),
            )
            existing.add((movie_id, path.casefold()))
            added += 1
    return added


@dataclass
class AutoConfirmPlan:
    """What an auto-confirm would do, worked out before anything is saved."""
    items: list = field(default_factory=list)  # (movie_id, path, size_bytes) to confirm
    skipped_several: int = 0  # movie has more than one candidate at this level
    skipped_shared: int = 0   # the file is also a strong/basic candidate for another movie
    skipped_done: int = 0     # movie already has a confirmed file


def plan_auto_confirm(conn, results, level):
    """Work out which files "Confirm all Strong/Basic" would confirm.

    `results` is the list of MovieEntry objects currently on screen. A movie
    is confirmed automatically only when it is unambiguous:
      * it has exactly one (neither confirmed nor deconfirmed) file at
        `level` in the current list,
      * it has no confirmed file yet, and
      * that file isn't also a strong/basic candidate for a different movie
        (the classic case is a sequel whose title shares a first half with
        the original).
    Anything else is counted and left for you to review by hand.
    """
    already = {row[0] for row in conn.execute("SELECT DISTINCT movie_id FROM confirmed_links")}

    # Which movies each strong/basic file is a candidate for, not counting
    # pairs you have deconfirmed (a file you rejected for one movie no longer
    # makes it ambiguous for another).
    rejected = {
        (movie_id, name.casefold(), size)
        for movie_id, name, size in conn.execute(
            "SELECT movie_id, filename, size_bytes FROM deconfirmed_links"
        )
    }
    claimants = defaultdict(set)
    for movie_id, path, size in conn.execute(
        "SELECT movie_id, path, size_bytes FROM locations WHERE confidence IN ('strong', 'basic')"
    ):
        if (movie_id, filename_of(path).casefold(), size) not in rejected:
            claimants[path.casefold()].add(movie_id)
    shared = {path for path, movie_ids in claimants.items() if len(movie_ids) > 1}

    plan = AutoConfirmPlan()
    for movie in results:
        candidates = [
            f for f in movie.files
            if f.confidence == level and not f.confirmed and not f.deconfirmed
        ]
        if not candidates:
            continue
        if movie.movie_id in already:
            plan.skipped_done += 1
        elif len(candidates) > 1:
            plan.skipped_several += 1
        elif candidates[0].path.casefold() in shared:
            plan.skipped_shared += 1
        else:
            plan.items.append((movie.movie_id, candidates[0].path, candidates[0].size_bytes))
    return plan


# ----------------------------------------------------------------------
# Manually added movies
# ----------------------------------------------------------------------
_FILM_SLUG = re.compile(r"letterboxd\.com/(?:[^/?#]+/)?film/([^/?#]+)", re.IGNORECASE)
_LETTERBOXD_LINK = re.compile(r"^\s*(?:https?://)?(?:www\.)?(?:letterboxd\.com/|boxd\.it/)\S+\s*$", re.IGNORECASE)


def film_slug(url):
    """The film's name in a Letterboxd URL ('heat-1995'), or None.

    Works for letterboxd.com/film/heat-1995/ and for diary-entry links like
    letterboxd.com/someone/film/heat-1995/1/. Short boxd.it links don't
    contain it; directors.lookup_film() follows them to the full address.
    """
    found = _FILM_SLUG.search(url or "")
    return found.group(1).lower() if found else None


def looks_like_letterboxd_link(text):
    """True if `text` is (only) a letterboxd.com or boxd.it link."""
    return bool(_LETTERBOXD_LINK.match(text or ""))


def title_key(title):
    """A title with case, accents and punctuation removed, for spotting duplicates.

    Apostrophes are dropped and "&" counts as "and", because file names and
    Letterboxd often differ there ("Oceans Eleven" = "Ocean's Eleven").
    """
    text = (title or "").replace("&", " and ").replace("'", "").replace("’", "")
    plain = "".join(
        c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c)
    )
    return re.sub(r"[\W_]+", " ", plain).casefold().strip()


def _in_letterboxd_list(conn, movie_id):
    """True if the movie has come from your Letterboxd export (logs, watchlist or a source)."""
    row = conn.execute(
        "SELECT (SELECT COUNT(*) FROM watch_logs WHERE movie_id = m.id) > 0 "
        "OR m.watchlist_added IS NOT NULL OR m.source IS NOT NULL FROM movies m WHERE m.id = ?",
        (movie_id,),
    ).fetchone()
    return bool(row and row[0])


def add_manual_movie(conn, title, year, url, directors=None):
    """Add a movie that isn't in your Letterboxd export.

    Returns (movie_id, created). `created` is False when the movie was
    already in your list (same title and year, or the same Letterboxd
    film), in which case nothing new is added and you just get its id.
    """
    year = year or None
    existing = conn.execute(
        "SELECT id FROM movies WHERE title = ? AND IFNULL(year, 0) = IFNULL(?, 0)", (title, year)
    ).fetchone()
    if existing:
        return existing[0], False

    slug = film_slug(url)
    if slug:
        same_film = conn.execute(
            "SELECT movie_id FROM manual_movies WHERE slug = ?", (slug,)
        ).fetchone()
        if same_film:
            return same_film[0], False

    cursor = conn.execute(
        "INSERT INTO movies (title, year, letterboxd_url, directors, directors_checked) "
        "VALUES (?, ?, ?, ?, ?)",
        (title, year, url or None, directors or None,
         conn.execute("SELECT datetime('now')").fetchone()[0] if directors else None),
    )
    conn.execute(
        "INSERT INTO manual_movies (movie_id, letterboxd_url, slug) VALUES (?, ?, ?)",
        (cursor.lastrowid, url or None, slug),
    )
    return cursor.lastrowid, True


def apply_bulk_import(conn, items):
    """Save the rows you approved in the Bulk Import window.

    `items` is a list of (path, size_bytes, movie_id, title, year). A
    movie_id links the file to that library movie; None adds the title and
    year as a new manually added movie first (once, however many files share
    it: a 1080p and a 2160p copy end up under one movie). Runs inside one
    run_write call, so it all saves together or not at all.

    Returns (files_linked, movies_added).
    """
    rivals = _strong_basic_rivals(conn)
    added_by_key = {}  # (title key, year) -> movie id, for new movies
    movies_added = 0
    files_by_movie = defaultdict(list)
    for path, size, movie_id, title, year in items:
        if movie_id is None:
            key = (title_key(title), year)
            if key not in added_by_key:
                added_by_key[key], created = add_manual_movie(conn, title, year, None)
                movies_added += created
            movie_id = added_by_key[key]
        files_by_movie[movie_id].append((path, size, None))

    files_linked = 0
    for movie_id, files in files_by_movie.items():
        files_linked += link_files(conn, movie_id, files, rivals_by_file=rivals)
    return files_linked, movies_added


def update_manual_movie(conn, movie_id, title, year, url, directors=None):
    """Correct a manually added movie's title, year, link or directors.

    Raises ValueError if another movie already has that title and year
    (they'd be duplicates: merge them instead). If the edit changes what the
    movie is (title, year or Letterboxd film), an earlier "No" to merging is
    forgotten, so a merge that now fits gets offered again.
    """
    year = year or None
    clash = conn.execute(
        "SELECT title, year FROM movies WHERE title = ? AND IFNULL(year, 0) = IFNULL(?, 0) AND id != ?",
        (title, year, movie_id),
    ).fetchone()
    if clash:
        label = f"{clash[0]} ({clash[1]})" if clash[1] else clash[0]
        raise ValueError(f"{label} is already in your library.")

    old = conn.execute(
        "SELECT m.title, m.year, mm.slug FROM movies m "
        "JOIN manual_movies mm ON mm.movie_id = m.id WHERE m.id = ?",
        (movie_id,),
    ).fetchone()
    slug = film_slug(url)
    conn.execute(
        "UPDATE movies SET title = ?, year = ?, letterboxd_url = ?, directors = ?, "
        "directors_checked = CASE WHEN ? IS NULL THEN NULL ELSE datetime('now') END "
        "WHERE id = ?",
        (title, year, url or None, directors or None, directors or None, movie_id),
    )
    changed_identity = old is not None and (old[0], old[1], old[2]) != (title, year, slug)
    conn.execute(
        "UPDATE manual_movies SET letterboxd_url = ?, slug = ?, "
        "merge_declined = CASE WHEN ? THEN 0 ELSE merge_declined END WHERE movie_id = ?",
        (url or None, slug, changed_identity, movie_id),
    )


@dataclass
class ManualMovie:
    movie_id: int
    title: str
    year: int | None
    directors: str | None
    url: str | None
    in_list: bool    # True once your Letterboxd export has filled it in
    files: int       # confirmed files attached to it
    added_at: str | None = None  # when you added it, UTC "YYYY-MM-DD HH:MM:SS"


def list_manual_movies(conn):
    """Every manually added movie, newest first."""
    rows = conn.execute(
        "SELECT m.id, m.title, m.year, m.directors, mm.letterboxd_url, mm.added_at "
        "FROM manual_movies mm JOIN movies m ON m.id = mm.movie_id "
        "ORDER BY mm.added_at DESC, m.title"
    ).fetchall()
    result = []
    for movie_id, title, year, directors, url, added_at in rows:
        files = conn.execute(
            "SELECT COUNT(*) FROM confirmed_links WHERE movie_id = ?", (movie_id,)
        ).fetchone()[0]
        result.append(ManualMovie(
            movie_id, title, year, directors, url, _in_letterboxd_list(conn, movie_id), files,
            added_at,
        ))
    return result


@dataclass
class MergeCandidate:
    manual_id: int
    manual_title: str
    manual_year: int | None
    target_id: int
    target_title: str
    target_year: int | None
    declined: bool  # you already answered No to merging this one


def find_merge_candidates(conn, include_declined=True):
    """Manual movies that look like a film now in your Letterboxd list.

    A candidate is a Letterboxd-list movie (one with logs, a watchlist date
    or a source) whose title matches (ignoring case, accents and
    punctuation) and whose year is within one year of the manual movie's,
    or the same Letterboxd film (slug). Manual movies that your export has
    already filled in are not candidates: they were merged automatically.
    """
    manual = conn.execute(
        "SELECT m.id, m.title, m.year, mm.slug, mm.merge_declined "
        "FROM manual_movies mm JOIN movies m ON m.id = mm.movie_id"
    ).fetchall()
    listed = conn.execute(
        "SELECT m.id, m.title, m.year, m.letterboxd_url FROM movies m "
        "WHERE m.id NOT IN (SELECT movie_id FROM manual_movies) "
        "AND (m.watchlist_added IS NOT NULL OR m.source IS NOT NULL "
        "     OR EXISTS (SELECT 1 FROM watch_logs w WHERE w.movie_id = m.id))"
    ).fetchall()

    candidates = []
    for movie_id, title, year, slug, declined in manual:
        if _in_letterboxd_list(conn, movie_id):
            continue  # already filled in by the export
        if declined and not include_declined:
            continue
        key = title_key(title)
        for other_id, other_title, other_year, other_url in listed:
            same_title = title_key(other_title) == key and (
                year is None or other_year is None or abs(year - other_year) <= 1
            )
            same_film = bool(slug) and film_slug(other_url) == slug
            if same_title or same_film:
                candidates.append(MergeCandidate(
                    movie_id, title, year, other_id, other_title, other_year, bool(declined)
                ))
    return candidates


def decline_merges(conn, manual_ids):
    """Remember that you said No to merging these manual movies."""
    for movie_id in manual_ids:
        conn.execute("UPDATE manual_movies SET merge_declined = 1 WHERE movie_id = ?", (movie_id,))


def _table_exists(conn, name):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def merge_movies(conn, manual_id, target_id):
    """Fold a manual movie into the Letterboxd-list movie it duplicates.

    The manual movie's files, confirmations and deconfirmations move to
    `target_id`, its directors are copied over if the target has none, and
    the manual movie is deleted. Nothing on disk is touched.
    """
    if manual_id == target_id:
        return
    for table in ("confirmed_links", "deconfirmed_links"):
        # OR IGNORE: if the target already has the same file decision, keep it.
        conn.execute(f"UPDATE OR IGNORE {table} SET movie_id = ? WHERE movie_id = ?", (target_id, manual_id))
        conn.execute(f"DELETE FROM {table} WHERE movie_id = ?", (manual_id,))
    # A file can't be both confirmed and deconfirmed for one movie.
    conn.execute(
        "DELETE FROM deconfirmed_links WHERE movie_id = ? AND EXISTS ("
        "  SELECT 1 FROM confirmed_links c WHERE c.movie_id = deconfirmed_links.movie_id "
        "  AND c.filename = deconfirmed_links.filename COLLATE NOCASE "
        "  AND IFNULL(c.size_bytes, -1) = IFNULL(deconfirmed_links.size_bytes, -1))",
        (target_id,),
    )
    conn.execute("UPDATE locations SET movie_id = ? WHERE movie_id = ?", (target_id, manual_id))
    if _table_exists(conn, "remote_availability"):
        conn.execute(
            "UPDATE OR IGNORE remote_availability SET movie_id = ? WHERE movie_id = ?",
            (target_id, manual_id),
        )
        conn.execute("DELETE FROM remote_availability WHERE movie_id = ?", (manual_id,))
    conn.execute(
        "UPDATE movies SET directors = (SELECT directors FROM movies WHERE id = ?), "
        "directors_checked = (SELECT directors_checked FROM movies WHERE id = ?) "
        "WHERE id = ? AND directors IS NULL",
        (manual_id, manual_id, target_id),
    )
    conn.execute("DELETE FROM manual_movies WHERE movie_id = ?", (manual_id,))
    conn.execute("DELETE FROM watch_logs WHERE movie_id = ?", (manual_id,))
    conn.execute("DELETE FROM movies WHERE id = ?", (manual_id,))


def remove_manual_movie(conn, movie_id):
    """Take a movie off the manually-added list.

    If your Letterboxd export has already filled it in, it's a normal movie
    now, so only the "added manually" note is removed. Otherwise the movie
    itself is deleted along with its file links (files on disk are never
    touched). Returns how many confirmed files were unlinked.
    """
    if _in_letterboxd_list(conn, movie_id):
        conn.execute("DELETE FROM manual_movies WHERE movie_id = ?", (movie_id,))
        return 0
    files = conn.execute(
        "SELECT COUNT(*) FROM confirmed_links WHERE movie_id = ?", (movie_id,)
    ).fetchone()[0]
    for table in ("confirmed_links", "deconfirmed_links", "locations", "manual_movies"):
        conn.execute(f"DELETE FROM {table} WHERE movie_id = ?", (movie_id,))
    if _table_exists(conn, "remote_availability"):
        conn.execute("DELETE FROM remote_availability WHERE movie_id = ?", (movie_id,))
    conn.execute("DELETE FROM movies WHERE id = ?", (movie_id,))
    return files