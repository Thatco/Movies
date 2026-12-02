"""
movie_list_export.py

Turns a Letterboxd export into MovieList.json: ONE entry per film, carrying
everything the database needs, including EVERY dated log of that film
(rewatches included).

Files read from the export folder (the folder holding ratings.csv):
  ratings.csv        one row per rated film
  diary.csv          one row per diary entry, so a rewatched film has several
  orphaned/diary.csv diary entries for films Letterboxd has no page for (no
                     Letterboxd URI). Older exports here used a renamed copy,
                     OrphanedDiary.csv, which is still read if present.
  watchlist.csv      films on your watchlist
Any file except ratings.csv may be missing; it is skipped with a message.

A "film" is identified by (title, year), the same rule the database uses, so
two different films that share a title but not a year (Halloween 1978 and
2018) stay separate.

Each JSON entry looks like:
  {
    "Title": "The Cabin in the Woods", "Year": "2011",
    "LetterboxdURI": "https://boxd.it/bhQR5",   (empty for orphaned entries)
    "Rating": 4.0,                              (null if never rated)
    "WatchlistDate": null,                      (date added to watchlist)
    "Sources": ["ratings", "diary"],
    "Logs": [ {"LoggedDate": "2016-09-16", "WatchedDate": "2016-09-16",
               "Rating": 4.0, "Rewatch": true, "Source": "diary"} ]
  }
"Title" and "Year" keep their old names, so Search-MoviesOnComputer.ps1
still reads this file unchanged.

Dates: "LoggedDate" is when you logged the film on Letterboxd; "WatchedDate"
is when you say you watched it. A rated film with no diary entry gets a
single log made from its rating date (Source "rating") so it still has a date.
"""

import csv
import json
import shutil
import sys
import zipfile
from pathlib import Path

# Each Letterboxd export lives in its own folder inside EXPORTS_FOLDER
# (data/letterboxd-exports, see config.py). The app's File > Import
# Letterboxd Data puts it there (import_export below); on the command line
# the newest one is picked automatically.
from config import EXPORTS_FOLDER, MOVIE_LIST_PATH as OUTPUT_PATH


def newest_export():
    """The newest export folder in EXPORTS_FOLDER (by its ratings.csv), or None."""
    found = sorted(EXPORTS_FOLDER.glob("*/ratings.csv"), key=lambda p: p.stat().st_mtime)
    return found[-1].parent if found else None


class BadExportError(Exception):
    """The chosen file or folder isn't a usable Letterboxd export.

    Raised instead of sys.exit() so the app (which runs this on a background
    thread) can show the message; on the command line main() turns it into
    a plain exit message.
    """


def _free_folder(name):
    """A folder path in EXPORTS_FOLDER that doesn't exist yet: name, name (2)..."""
    target = EXPORTS_FOLDER / name
    number = 2
    while target.exists():
        target = EXPORTS_FOLDER / f"{name} ({number})"
        number += 1
    return target


def check_export(source) -> None:
    """Quick look (nothing is unpacked or copied): raise BadExportError if
    `source` can't be a Letterboxd export. The setup window uses this so a
    wrong file is caught as soon as it's chosen, not at the very end."""
    source = Path(source)
    if source.suffix.lower() == ".zip":
        try:
            with zipfile.ZipFile(source) as archive:
                if not any(Path(n).name == "ratings.csv" for n in archive.namelist()):
                    raise BadExportError(f"{source.name} has no ratings.csv in it.")
        except zipfile.BadZipFile:
            raise BadExportError(f"{source.name} isn't a readable zip file.") from None
        return
    folder = source.parent if source.name.lower() == "ratings.csv" else source
    if not (folder / "ratings.csv").is_file():
        raise BadExportError(f"No ratings.csv found in {folder}.")


def import_export(source) -> Path:
    """Put a Letterboxd export into EXPORTS_FOLDER and return its folder.

    `source` can be:
      * the .zip exactly as Letterboxd sends it (unzipped into a new folder
        named after the zip), or
      * an unzipped export: its folder or the ratings.csv inside it (copied
        in, unless it's already inside EXPORTS_FOLDER).
    Older exports are left where they are, so nothing is ever overwritten.
    """
    source = Path(source)
    EXPORTS_FOLDER.mkdir(parents=True, exist_ok=True)

    if source.suffix.lower() == ".zip":
        target = _free_folder(source.stem)
        try:
            with zipfile.ZipFile(source) as archive:
                # Check before unzipping, so a wrong zip leaves nothing behind.
                names = archive.namelist()
                if not any(Path(n).name == "ratings.csv" for n in names):
                    raise BadExportError(f"{source.name} has no ratings.csv in it.")
                # extractall refuses to write outside `target` (it strips
                # "..\" and drive letters from the names inside the zip).
                archive.extractall(target)
        except zipfile.BadZipFile:
            raise BadExportError(f"{source.name} isn't a readable zip file.") from None
        # Normally ratings.csv sits at the top of the zip; if it was zipped
        # inside a folder instead, use that folder.
        if not (target / "ratings.csv").exists():
            target = next(target.rglob("ratings.csv")).parent
        return target

    folder = source.parent if source.name.lower() == "ratings.csv" else source
    if not (folder / "ratings.csv").is_file():
        raise BadExportError(f"No ratings.csv found in {folder}.")
    if folder.resolve().is_relative_to(EXPORTS_FOLDER.resolve()):
        return folder  # already in place
    target = _free_folder(folder.name)
    # Plain copy (not copy2): the copies get today's date, so newest_export()
    # (which goes by date) treats the one you just imported as the newest.
    shutil.copytree(folder, target, copy_function=shutil.copy)
    return target


def read_rows(csv_path: Path) -> list[dict]:
    """Read a Letterboxd-format CSV into a list of row dicts.

    Rows with no Name are dropped. utf-8-sig quietly handles the invisible
    marker (BOM) some programs put at the start of a CSV file.
    """
    with csv_path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames is None or "Name" not in reader.fieldnames:
            raise BadExportError(
                f"Couldn't find a 'Name' column in {csv_path.name}. "
                f"Columns found: {reader.fieldnames}"
            )
        return [row for row in reader if clean(row.get("Name"))]


def clean(value) -> str:
    """Strip whitespace; treat a missing value as an empty string."""
    return (value or "").strip()


def parse_rating(text: str):
    """'3.5' -> 3.5, '' (unrated) -> None."""
    try:
        return float(text)
    except ValueError:
        return None


def get_film(films: dict, row: dict) -> dict:
    """Find this row's film in `films`, creating it the first time it's seen.

    Also remembers the Letterboxd URI if this row has one and we don't yet.
    """
    title, year = clean(row["Name"]), clean(row.get("Year"))
    key = (title, year)
    if key not in films:
        films[key] = {
            "Title": title,
            "Year": year,
            "LetterboxdURI": "",
            "Rating": None,
            "WatchlistDate": None,
            "Sources": [],
            "Logs": [],
            "_RatingDate": None,  # internal; removed before saving
        }
    film = films[key]
    uri = clean(row.get("Letterboxd URI"))
    if uri and not film["LetterboxdURI"]:
        film["LetterboxdURI"] = uri
    return film


def add_source(film: dict, label: str) -> None:
    if label not in film["Sources"]:
        film["Sources"].append(label)


def add_ratings(films: dict, rows: list[dict]) -> None:
    for row in rows:
        film = get_film(films, row)
        film["Rating"] = parse_rating(clean(row.get("Rating")))
        film["_RatingDate"] = clean(row.get("Date")) or None
        add_source(film, "ratings")


def add_diary(films: dict, rows: list[dict], label: str) -> None:
    """Every diary row becomes one log, so a rewatched film collects several."""
    for row in rows:
        film = get_film(films, row)
        log = {
            "LoggedDate": clean(row.get("Date")) or None,
            "WatchedDate": clean(row.get("Watched Date")) or None,
            "Rating": parse_rating(clean(row.get("Rating"))),
            "Rewatch": clean(row.get("Rewatch")).lower() == "yes",
            "Source": "diary",
        }
        # The same entry can appear in several diary files (diary.csv and an
        # orphaned copy); an identical log is only kept once.
        if log not in film["Logs"]:
            film["Logs"].append(log)
        add_source(film, label)


def add_watchlist(films: dict, rows: list[dict]) -> None:
    for row in rows:
        film = get_film(films, row)
        film["WatchlistDate"] = clean(row.get("Date")) or None
        add_source(film, "watchlist")


def finish_film(film: dict) -> dict:
    """Tidy one film once every file has been read."""
    rating_date = film.pop("_RatingDate")

    # A rated film with no diary entries still gets one dated log.
    if not film["Logs"] and rating_date:
        film["Logs"].append({
            "LoggedDate": rating_date,
            "WatchedDate": None,
            "Rating": film["Rating"],
            "Rewatch": False,
            "Source": "rating",
        })

    # Oldest log first. ISO dates (YYYY-MM-DD) sort correctly as plain text.
    film["Logs"].sort(key=lambda log: (log["LoggedDate"] or "", log["WatchedDate"] or ""))

    # Never rated in ratings.csv? Fall back to the newest rating in the diary.
    if film["Rating"] is None:
        for log in reversed(film["Logs"]):
            if log["Rating"] is not None:
                film["Rating"] = log["Rating"]
                break
    return film


def read_optional(folder: Path, name: str, log=print):
    """Rows of an optional CSV in the export folder, or None if absent."""
    path = folder / name
    if not path.exists():
        log(f"No {name} found next to ratings.csv - skipping it.")
        return None
    return read_rows(path)


def build_movie_list(folder: Path, log=print) -> list[dict]:
    """Read one export folder and return the film entries (see the top).

    `log` receives the progress messages: print on the command line; the
    app passes its own function instead.
    """
    films: dict = {}
    add_ratings(films, read_rows(folder / "ratings.csv"))
    rated_only_count = len(films)

    rows = read_optional(folder, "diary.csv", log)
    if rows is not None:
        add_diary(films, rows, "diary")

    # Orphaned diary entries (films with no Letterboxd page). Letterboxd's
    # export puts them in orphaned/diary.csv; older exports here had a copy
    # renamed to OrphanedDiary.csv. Every one found is read, and a log that
    # appears in several is kept once (see add_diary).
    orphan_files = [folder / "orphaned" / "diary.csv",
                    folder / "OrphanedDiary.csv",
                    folder / "orphaned" / "OrphanedDiary.csv"]
    found_orphans = [path for path in orphan_files if path.exists()]
    for path in found_orphans:
        orphan_rows = read_rows(path)
        add_diary(films, orphan_rows, "orphaned diary")
        log(f"Read {len(orphan_rows)} orphaned diary entries from {path.relative_to(folder)}")
    if not found_orphans:
        log("No orphaned diary entries found (orphaned/diary.csv) - skipping them.")
    diary_only_count = len(films) - rated_only_count  # films absent from ratings.csv

    rows = read_optional(folder, "watchlist.csv", log)
    if rows is not None:
        add_watchlist(films, rows)

    entries = [finish_film(film) for film in films.values()]

    total_logs = sum(len(f["Logs"]) for f in entries)
    rewatched = sum(1 for f in entries if len(f["Logs"]) > 1)
    no_uri = sum(1 for f in entries if not f["LetterboxdURI"])
    log(f"{len(entries)} films in the export")
    log(f"  {total_logs} dated logs; {rewatched} films have more than one log (rewatches)")
    log(f"  {diary_only_count} films appear only in a diary file (not in ratings.csv)")
    log(f"  {no_uri} films have no Letterboxd link")
    return entries


def write_movie_list(entries: list[dict], path: Path = OUTPUT_PATH) -> None:
    """Save the entries as MovieList.json (database.py reads it next)."""
    path.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> None:
    """Command line: build MovieList.json from the newest export."""
    folder = newest_export()
    if folder is None:
        sys.exit(
            f"No Letterboxd export found in {EXPORTS_FOLDER}. Unzip one into its own "
            "folder there, or use File > Import Letterboxd Data in the app."
        )
    print(f"Using the newest export: {folder.name}")
    try:
        write_movie_list(build_movie_list(folder))
    except BadExportError as error:
        sys.exit(str(error))
    print(f"Wrote {OUTPUT_PATH}")


if __name__ == "__main__":
    main()