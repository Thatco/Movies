"""
sync.py

Keeps your hand-made decisions the same on several computers, through a
folder that a file-syncing program (Dropbox, OneDrive, Syncthing...) copies
between them. Bridge never talks to those programs; it only reads and
writes plain files in the folder, and they do the copying.

What is shared, and what isn't:
  shared   confirmed / deconfirmed files, manually added movies (with their
           Letterboxd link), directors (so Get Directors reads each film's
           page on one computer only), and Letterboxd exports.
  local    everything a scan finds (drives, paths, Plex), config.json, the
           window layout. Each computer has its own drives, so those differ.

The sync folder:
    bridge-sync.json            marks the folder and its format version
    decisions/<computer>.jsonl  one file per computer, one decision per line
    letterboxd-exports/<name>/  exports imported on any computer

Why one file per computer: a sync program copies whole files. If two
computers changed the SAME file before syncing, you'd get a "conflicted
copy" and one side's work would be lost. Here each computer only ever adds
lines to its own file and only reads the others, so that can't happen. A
file that's still half-copied just means "not caught up yet": only complete
lines are read, and the rest is picked up next time.

How a sync works (sync_now):
  1. Compare this computer's decisions with what it last synced (the
     `sync_baseline` table) and add a line for each change to its own file.
  2. Read the new lines in every computer's file (each file's read position
     is remembered in `sync_offsets`).
  3. For each film-and-file (or manual movie), the NEWEST decision wins,
     wherever it was made. Older ones are ignored.
  4. Apply the winners here, through the same links.py functions the
     window uses.
A decision about a film this computer doesn't have yet (its Letterboxd
export isn't loaded here yet) waits in `sync_pending` and is tried again on
every sync.

Films are named by title and year, not by movies.id. The id is only a row
number, different on each computer; title + year is the library's own
"one row per film" rule (see database.py), and every computer that loads
the same export gets the same titles and years. (The stored Letterboxd link
would seem a better name, but an export's short boxd.it link can change
between exports, and a manual movie gets its link later, through Look up.)

Each line looks like:
  {"at": "2026-12-05 14:02:11", "by": "DESKTOP",
   "key": ["file", "Heat", 1995, "heat (1995).mkv", 9876543210],
   "value": "confirmed", "name": "Heat (1995).mkv"}
  value: "confirmed", "deconfirmed" or null (neither) for a file;
         {"url": ..., "directors": ...} or null (removed) for a manual movie;
         the directors text for ["directors", title, year]. Directors are
         never shared as null: missing only means "not looked up here yet".
Times are UTC, written like SQLite's datetime('now'), so they sort as text.
"""

import json
import os
import re
import shutil
import socket
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import config
import links

# Bump when the lines gain something an older Bridge would misread, so the
# older one stops with "update Bridge" instead. 2 = directors added.
FORMAT = 2
MARKER_NAME = "bridge-sync.json"
DECISIONS_DIR = "decisions"
EXPORTS_DIR = "letterboxd-exports"

# Back up movies.db before applying this many decisions from other
# computers at once (and always before the first sync with a folder).
BACKUP_THRESHOLD = 25

SCHEMA = """
-- What this computer last synced, per decision: its value and when / where
-- it was made. Rows whose value is 'null' are kept on purpose: they record
-- that something was REMOVED, so an older "add" can't bring it back.
CREATE TABLE IF NOT EXISTS sync_baseline (
    key   TEXT PRIMARY KEY,   -- JSON list, e.g. ["file", "Heat", 1995, "heat.mkv", 123]
    value TEXT NOT NULL,      -- JSON
    at    TEXT NOT NULL,      -- UTC time the decision was made
    by    TEXT NOT NULL       -- the computer that made it
);
-- How far each computer's decisions file has been read (in bytes).
CREATE TABLE IF NOT EXISTS sync_offsets (
    file   TEXT PRIMARY KEY,
    offset INTEGER NOT NULL
);
-- Decisions about films this computer doesn't have yet.
CREATE TABLE IF NOT EXISTS sync_pending (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    at    TEXT NOT NULL,
    by    TEXT NOT NULL,
    name  TEXT
);
-- Small notes, e.g. which folder the baseline belongs to.
CREATE TABLE IF NOT EXISTS sync_meta (
    name  TEXT PRIMARY KEY,
    value TEXT
);
"""


class SyncError(Exception):
    """The sync folder can't be used (missing, or from a newer Bridge)."""


# ----------------------------------------------------------------------
# Settings (stored in this computer's config.json)
# ----------------------------------------------------------------------
@dataclass
class SyncSettings:
    enabled: bool
    folder: Path | None
    machine: str


def default_machine_name():
    """This computer's Windows name, e.g. 'DESKTOP-4F2K'."""
    return socket.gethostname() or "computer"


def safe_name(name):
    """A computer name usable as a file name (no \\ / : * ? etc.)."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "-", (name or "").strip()).strip(" .-")
    return cleaned or "computer"


def load_settings(cfg=None):
    """Sync settings from config.json (sync is off unless switched on)."""
    cfg = config.load_config() if cfg is None else cfg
    folder = cfg.get("sync_folder") or None
    return SyncSettings(
        enabled=bool(cfg.get("sync_enabled")) and bool(folder),
        folder=Path(folder) if folder else None,
        machine=safe_name(cfg.get("machine_name") or default_machine_name()),
    )


# ----------------------------------------------------------------------
# The folder
# ----------------------------------------------------------------------
def prepare_folder(folder):
    """Check the sync folder and create its layout if it's new.

    Raises SyncError if the folder is missing (e.g. Dropbox isn't running
    or the drive isn't connected) or was set up by a newer Bridge.
    """
    folder = Path(folder)
    if not folder.is_dir():
        raise SyncError(f"The sync folder isn't there: {folder}")
    marker = folder / MARKER_NAME
    if marker.exists():
        try:
            found = json.loads(marker.read_text(encoding="utf-8")).get("format", 1)
        except (OSError, ValueError):
            found = 1  # unreadable (maybe mid-copy): assume the first format
        if found > FORMAT:
            raise SyncError(
                "This sync folder was set up by a newer version of Bridge. "
                "Update Bridge on this computer to use it."
            )
        if found < FORMAT:
            # Older lines are still read fine; marking the folder as the new
            # format makes older copies of Bridge ask to be updated.
            marker.write_text(json.dumps({"app": "Bridge", "format": FORMAT}, indent=2),
                              encoding="utf-8")
    else:
        marker.write_text(json.dumps({"app": "Bridge", "format": FORMAT}, indent=2), encoding="utf-8")
    (folder / DECISIONS_DIR).mkdir(exist_ok=True)
    (folder / EXPORTS_DIR).mkdir(exist_ok=True)


def ensure_tables(conn):
    """Create the sync tables if missing (additive, like links.ensure_tables)."""
    conn.executescript(SCHEMA)


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _key_text(key):
    return json.dumps(key, ensure_ascii=False)


# ----------------------------------------------------------------------
# This computer's decisions, as {key text: (value, time made)}
# ----------------------------------------------------------------------
def read_state(conn):
    """Every shared decision in movies.db right now.

    Returns {key text: (value, time it was made or None, original filename)}.
    """
    state = {}
    # Deconfirmed first, so a (shouldn't-happen) file in both tables ends
    # up as confirmed, matching what the window shows.
    for table, value, time_column in (("deconfirmed_links", "deconfirmed", "deconfirmed_at"),
                                      ("confirmed_links", "confirmed", "confirmed_at")):
        for title, year, filename, size, made in conn.execute(
            f"SELECT m.title, m.year, d.filename, d.size_bytes, d.{time_column} "
            f"FROM {table} d JOIN movies m ON m.id = d.movie_id"
        ):
            key = _key_text(["file", title, year, filename.casefold(), size])
            state[key] = (value, made, filename)
    for title, year, url, directors, added in conn.execute(
        "SELECT m.title, m.year, mm.letterboxd_url, m.directors, mm.added_at "
        "FROM manual_movies mm JOIN movies m ON m.id = mm.movie_id"
    ):
        key = _key_text(["manual", title, year])
        state[key] = ({"url": url, "directors": directors}, added, None)
    # Directors found by Get Directors (or typed in for a manual movie), so
    # each film's Letterboxd page only has to be read on one computer.
    for title, year, directors, checked in conn.execute(
        "SELECT title, year, directors, directors_checked FROM movies "
        "WHERE directors IS NOT NULL AND directors != ''"
    ):
        state[_key_text(["directors", title, year])] = (directors, checked, None)
    return state


def _is_directors(key):
    return key.startswith('["directors"')


# ----------------------------------------------------------------------
# Reading the other computers' files
# ----------------------------------------------------------------------
@dataclass
class Event:
    key: str
    value: object
    at: str
    by: str
    name: str | None = None

    def order(self):
        # Newest wins; on an exact tie the computer name decides, so every
        # computer picks the same winner.
        return (self.at, self.by)


def _read_new_lines(path, offset):
    """New complete lines in `path` after byte `offset`: (events, new offset).

    A partial last line (still being copied in) is left for next time. A
    file shorter than the saved offset was replaced, so it's read again
    from the start (re-reading is harmless: old decisions lose to newer ones).
    """
    size = path.stat().st_size
    if size < offset:
        offset = 0
    with open(path, "rb") as f:
        f.seek(offset)
        data = f.read()
    end = data.rfind(b"\n") + 1  # 0 when there's no complete line yet
    events = []
    for raw in data[:end].splitlines():
        try:
            item = json.loads(raw.decode("utf-8"))
            events.append(Event(_key_text(item["key"]), item.get("value"),
                                item["at"], item["by"], item.get("name")))
        except (ValueError, KeyError, TypeError):
            continue  # a damaged line: skip it rather than stop syncing
    return events, offset + end


# ----------------------------------------------------------------------
# Applying decisions from other computers
# ----------------------------------------------------------------------
def _movie_ids(conn):
    return {(title, year): movie_id
            for movie_id, title, year in conn.execute("SELECT id, title, year FROM movies")}


def _apply(conn, events):
    """Make movies.db match `events`. Returns the events that must wait
    (their film isn't in this library yet)."""
    ids = _movie_ids(conn)
    waiting = []

    # Manual movies first: removals, then additions, so the files below
    # can find the movies they belong to.
    manual = [e for e in events if json.loads(e.key)[0] == "manual"]
    for event in sorted(manual, key=lambda e: e.value is not None):
        _kind, title, year = json.loads(event.key)
        movie_id = ids.get((title, year))
        if event.value is None:
            is_manual = movie_id is not None and conn.execute(
                "SELECT 1 FROM manual_movies WHERE movie_id = ?", (movie_id,)).fetchone()
            if is_manual:
                links.remove_manual_movie(conn, movie_id)
            continue
        url, directors = event.value.get("url"), event.value.get("directors")
        if movie_id is None:
            movie_id, _created = links.add_manual_movie(conn, title, year, url, directors)
            ids[(title, year)] = movie_id
            continue
        # Already here: make sure it's marked as manual, then copy the link
        # and directors across. The Letterboxd export's own link is kept.
        conn.execute("INSERT OR IGNORE INTO manual_movies (movie_id, letterboxd_url, slug) "
                     "VALUES (?, ?, ?)", (movie_id, url, links.film_slug(url)))
        conn.execute("UPDATE manual_movies SET letterboxd_url = ?, slug = ? WHERE movie_id = ?",
                     (url, links.film_slug(url), movie_id))
        if not links._in_letterboxd_list(conn, movie_id):
            conn.execute("UPDATE movies SET letterboxd_url = ? WHERE id = ?", (url, movie_id))
        if directors:
            conn.execute("UPDATE movies SET directors = ?, directors_checked = datetime('now') "
                         "WHERE id = ? AND IFNULL(directors, '') != ?", (directors, movie_id, directors))

    # Files. A path on THIS computer is used when the file is here (found by
    # name and size, like everywhere else); otherwise just its name, since
    # the decision is about the file, not where another computer keeps it.
    here = {}
    for path, size in conn.execute("SELECT path, size_bytes FROM disk_files"):
        here.setdefault((links.filename_of(path).casefold(), size), path)
    # Directors: copied in, marked as checked so Get Directors skips the film.
    for event in events:
        key = json.loads(event.key)
        if key[0] != "directors":
            continue
        movie_id = ids.get((key[1], key[2]))
        if movie_id is None:
            waiting.append(event)
            continue
        conn.execute("UPDATE movies SET directors = ?, directors_checked = ? WHERE id = ?",
                     (event.value, event.at, movie_id))

    confirm, deconfirm, neither = [], [], []
    for event in events:
        key = json.loads(event.key)
        if key[0] != "file":
            continue
        _kind, title, year, name_cf, size = key
        movie_id = ids.get((title, year))
        if movie_id is None:
            waiting.append(event)
            continue
        item = (movie_id, here.get((name_cf, size), event.name or name_cf), size)
        {"confirmed": confirm, "deconfirmed": deconfirm}.get(event.value, neither).append(item)
    links.unconfirm_files(conn, neither)
    links.undeconfirm_files(conn, neither)
    links.deconfirm_files(conn, deconfirm)
    if confirm:
        links.confirm_files(conn, confirm)
    return waiting


# ----------------------------------------------------------------------
# The sync itself
# ----------------------------------------------------------------------
@dataclass
class SyncResult:
    published: int = 0      # changes made here, written to the sync folder
    applied: int = 0        # changes from other computers, applied here
    waiting: int = 0        # decisions for films not in this library yet
    first_time: bool = False
    backup: Path | None = None


def sync_now(db_path, folder, machine, backup=None, now=None):
    """Swap decisions with the other computers through `folder`.

    `backup(reason)` is called before a big change (the first sync with a
    folder, or BACKUP_THRESHOLD+ changes at once); pass
    database.backup_database. `now` is for tests. Returns a SyncResult.
    """
    folder = Path(folder)
    prepare_folder(folder)
    now = now or _now()
    own_file = folder / DECISIONS_DIR / f"{machine}.jsonl"
    result = SyncResult()

    def action(conn):
        ensure_tables(conn)
        conn.commit()  # the tables above, before the real work starts

        # --- 1. What changed here since the last sync -----------------
        meta = dict(conn.execute("SELECT name, value FROM sync_meta"))
        result.first_time = meta.get("folder") != str(folder)
        if result.first_time:
            baseline, pending, offsets = {}, {}, {}
        else:
            baseline = {k: (json.loads(v), at, by)
                        for k, v, at, by in conn.execute("SELECT key, value, at, by FROM sync_baseline")}
            pending = {k: Event(k, json.loads(v), at, by, name)
                       for k, v, at, by, name in conn.execute(
                           "SELECT key, value, at, by, name FROM sync_pending")}
            offsets = dict(conn.execute("SELECT file, offset FROM sync_offsets"))

        state = read_state(conn)
        ours = []
        for key in state.keys() | baseline.keys():
            value, made, name = state.get(key, (None, None, None))
            before = baseline.get(key)
            if before is not None and before[0] == value:
                continue
            if value is None and (before is None or _is_directors(key)):
                # Nothing to say; and for directors, "none here" only means
                # "not looked up here yet", which must never wipe them elsewhere.
                continue
            # The time the decision was really made, when movies.db knows it
            # and it's after the last synced one; otherwise "now".
            at = made if made and (before is None or made > before[1]) else now
            ours.append(Event(key, value, at, machine, name))
        for event in ours:
            baseline[event.key] = (event.value, event.at, event.by)

        # --- 2. What the other computers decided ----------------------
        latest = dict(pending)
        new_offsets = {}
        for path in sorted((folder / DECISIONS_DIR).glob("*.jsonl")):
            events, new_offsets[path.name] = _read_new_lines(path, offsets.get(path.name, 0))
            for event in events:
                if event.key not in latest or event.order() > latest[event.key].order():
                    latest[event.key] = event

        # --- 3. Newest wins ------------------------------------------
        to_apply = []
        for key, event in latest.items():
            if event.value is None and _is_directors(key):
                continue  # never shared on purpose, see step 1
            before = baseline.get(key)
            if before is not None and event.order() <= (before[1], before[2]):
                continue  # this computer already has a newer (or the same) decision
            if state.get(key, (None,))[0] != event.value:
                to_apply.append(event)  # recorded in the baseline once applied
            else:
                baseline[key] = (event.value, event.at, event.by)  # already the same here

        # A safety copy before anything is written, while movies.db still
        # holds only committed data (nothing above has written yet).
        if backup and (result.first_time or len(to_apply) >= BACKUP_THRESHOLD):
            result.backup = backup("before-sync")

        # --- 4. Write: our new lines, then apply theirs ----------------
        if ours:
            with open(own_file, "a", encoding="utf-8", newline="\n") as f:
                for e in ours:
                    line = {"at": e.at, "by": e.by, "key": json.loads(e.key), "value": e.value}
                    if e.name:
                        line["name"] = e.name
                    f.write(json.dumps(line, ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())  # on disk before movies.db says it's synced
        waiting = _apply(conn, to_apply)
        waiting_keys = {e.key for e in waiting}
        for event in to_apply:
            if event.key not in waiting_keys:
                baseline[event.key] = (event.value, event.at, event.by)

        # Anything else that changed while applying (e.g. removing a manual
        # movie also removes its file decisions) followed from the other
        # computer's decision, which that computer has already shared.
        # Record it here without writing it out again.
        stamp = max((e.at for e in to_apply), default=now)
        after = read_state(conn)
        for key in after.keys() | baseline.keys():
            value = after.get(key, (None,))[0]
            before = baseline.get(key)
            if (before is None and value is not None) or (before is not None and before[0] != value):
                baseline[key] = (value, stamp, machine)

        # --- 5. Remember where we are --------------------------------
        conn.execute("DELETE FROM sync_baseline")
        conn.executemany("INSERT INTO sync_baseline (key, value, at, by) VALUES (?, ?, ?, ?)",
                         [(k, json.dumps(v, ensure_ascii=False), at, by)
                          for k, (v, at, by) in baseline.items()])
        conn.execute("DELETE FROM sync_pending")
        conn.executemany("INSERT INTO sync_pending (key, value, at, by, name) VALUES (?, ?, ?, ?, ?)",
                         [(e.key, json.dumps(e.value, ensure_ascii=False), e.at, e.by, e.name)
                          for e in waiting])
        conn.execute("DELETE FROM sync_offsets")
        conn.executemany("INSERT INTO sync_offsets (file, offset) VALUES (?, ?)", new_offsets.items())
        conn.execute("INSERT OR REPLACE INTO sync_meta (name, value) VALUES ('folder', ?)", (str(folder),))
        conn.execute("INSERT OR REPLACE INTO sync_meta (name, value) VALUES ('last_sync', ?)", (now,))

        result.published = len(ours)
        result.applied = len(to_apply) - len(waiting)
        result.waiting = len(waiting)

    links.run_write(db_path, action)
    return result


def last_sync_time(db_path):
    """When this computer last synced (UTC text), or None."""
    import sqlite3
    try:
        conn = sqlite3.connect(Path(db_path).as_uri() + "?mode=ro", uri=True)
        try:
            row = conn.execute("SELECT value FROM sync_meta WHERE name = 'last_sync'").fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None  # no sync tables yet: never synced
    return row[0] if row else None


def list_computers(folder):
    """Every computer syncing through `folder`: {name: last change (local datetime)}.

    Read from each decisions file's modified time, so it's the time that
    file last arrived here, which is close enough for "last seen".
    """
    found = {}
    for path in sorted((Path(folder) / DECISIONS_DIR).glob("*.jsonl")):
        found[path.stem] = datetime.fromtimestamp(path.stat().st_mtime)
    return found


# ----------------------------------------------------------------------
# Letterboxd exports
# ----------------------------------------------------------------------
# Letterboxd names its zip like letterboxd-name-2026-12-05-14-02-utc, so the
# export's date is in its folder name. Comparing those (rather than file
# dates, which sync programs don't always keep) tells which one is newer.
_EXPORT_DATE = re.compile(r"(\d{4}-\d{2}-\d{2}-\d{2}-\d{2})")


def export_date(folder):
    """The date in an export folder's name, or its ratings.csv's file date."""
    found = _EXPORT_DATE.search(Path(folder).name)
    if found:
        return found.group(1)
    stamp = (Path(folder) / "ratings.csv").stat().st_mtime
    return datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%d-%H-%M")


def share_export(export_folder, sync_folder):
    """Copy an imported export into the sync folder (once). Returns the copy."""
    target = Path(sync_folder) / EXPORTS_DIR / Path(export_folder).name
    if not target.exists():
        # Copied under a temporary name and then renamed, so another
        # computer never sees a half-copied export as a finished one.
        partial = target.with_name(target.name + ".partial")
        shutil.rmtree(partial, ignore_errors=True)
        shutil.copytree(export_folder, partial, copy_function=shutil.copy)
        os.replace(partial, target)
    return target


def incoming_export(sync_folder, local_exports):
    """A shared export that's newer than every export here, or None.

    Only newer ones are offered: loading an older export would roll your
    Letterboxd logs back to that date.
    """
    local = [p.parent for p in Path(local_exports).glob("*/ratings.csv")]
    local_names = {p.name for p in local}
    newest_here = max((export_date(p) for p in local), default="")
    shared = [p.parent for p in (Path(sync_folder) / EXPORTS_DIR).glob("*/ratings.csv")
              if not p.parent.name.endswith(".partial")]
    candidates = [p for p in shared
                  if p.name not in local_names and export_date(p) > newest_here]
    return max(candidates, key=export_date, default=None)