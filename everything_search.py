"""
everything_search.py

Python port of the search logic from Search-MoviesOnComputer.ps1:

  * get_search_friendly_title()  <- Get-SearchFriendlyTitle
  * search_everything()          <- Search-MovieEverything (strict, then loose)
  * find_movie_files()           <- the fallback tiers in the main loop
  * list_all_video_files()       <- every video file on the drives (for the
                                    app's "Unmatched files" tab)
  * match_confidence()           <- Get-MatchConfidence

It talks to Everything through es.exe, which asks the running Everything
app for results. Nothing here touches the database yet; the scanner will
call these functions later.
"""

import csv
import io
import os
import re
import shutil
import subprocess
from pathlib import Path

from config import CONFIG_PATH, HERE, load_config

_es_path = None  # found once by es_path(), then reused

# es.exe is a console program. Started from Bridge.exe (which has no
# console window of its own), Windows would flash a black console window
# for every search. CREATE_NO_WINDOW stops that. It only exists on Windows,
# hence getattr with 0 ("no special flags") as the fallback.
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def es_path():
    """Where es.exe is: config.json's "es_path", else es.exe on the PATH.

    The location lives in config.json (gitignored) rather than here, so
    your folder names never end up in the public repo.
    """
    global _es_path
    if _es_path:
        return _es_path
    configured = None
    if CONFIG_PATH.exists():
        configured = load_config().get("es_path")
    if configured and Path(configured).is_file():
        _es_path = configured
    elif shutil.which("es.exe"):
        _es_path = shutil.which("es.exe")
    else:
        where = f"'{configured}' doesn't exist. " if configured else ""
        raise RuntimeError(
            f"Couldn't find es.exe. {where}Set \"es_path\" in config.json to the full path "
            "of es.exe (Everything's command-line tool); see config_example.json."
        )
    return _es_path


def forget_es_path():
    """Drop the remembered es.exe location (setup just saved a new one)."""
    global _es_path
    _es_path = None


# Where es.exe usually ends up. It isn't part of Everything's installer:
# it's a separate download ("ES" command-line interface) that people tend
# to unzip into Everything's own folder. Environment variables are used
# instead of fixed paths, so this works whatever drive Windows is on.
ES_DOWNLOAD_URL = "https://www.voidtools.com/downloads/#cli"


def find_es_candidates():
    """Likely es.exe locations that exist on this computer, best first."""
    places = []
    configured = load_config().get("es_path") if CONFIG_PATH.exists() else None
    if configured:
        places.append(Path(configured))
    on_path = shutil.which("es.exe")
    if on_path:
        places.append(Path(on_path))
    for variable in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
        folder = os.environ.get(variable)
        if folder:
            places.append(Path(folder) / "Everything" / "es.exe")
    local = os.environ.get("LOCALAPPDATA")
    if local:
        places.append(Path(local) / "Programs" / "Everything" / "es.exe")
    places.append(HERE / "es.exe")  # next to the program (or Bridge.exe)
    # The voidtools download is a zip named like ES-1.1.0.30.x64.zip, and
    # unzipping it in Downloads gives Downloads\ES-1.1.0.30.x64\es.exe.
    places.extend(sorted((Path.home() / "Downloads").glob("ES*/es.exe"), reverse=True))

    found = []
    for place in places:
        if place.is_file() and place.resolve() not in [p.resolve() for p in found]:
            found.append(place)
    return found


def check_es(path):
    """Test an es.exe: returns (ok, message) for the setup window.

    `-get-everything-version` asks the running Everything app for its
    version. It only succeeds when es.exe can reach Everything, so one
    call checks both "is this es.exe?" and "is Everything running?".
    """
    path = Path(path)
    if not path.is_file():
        return False, "No file at that location."
    if path.name.lower() != "es.exe":
        return False, "That isn't es.exe (Everything's command-line tool)."
    try:
        completed = subprocess.run(
            [str(path), "-get-everything-version"],
            capture_output=True, text=True, timeout=15,
            creationflags=_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, f"es.exe couldn't be run: {error}"
    version = completed.stdout.strip()
    if completed.returncode != 0 or not version:
        return False, (
            "es.exe works, but Everything doesn't seem to be running. "
            "Start Everything (it can sit in the system tray) and test again."
        )
    return True, f"Connected to Everything {version}."

# Video file types to look for (same list as the PowerShell config).
EXTENSIONS = ["mkv", "mp4", "avi", "wmv"]

# The "part before the colon" fallback is skipped when that part is shorter
# than this many characters (after punctuation is stripped).
MIN_COLON_PART_LENGTH = 4

# Resolution tags that upgrade a match from 'basic' to 'strong'.
# \b means "word boundary", so "1080p" matches but "x1080px" would not.
RESOLUTION_PATTERN = re.compile(r"\b(480p|720p|1080p|2160p|4k)\b", re.IGNORECASE)


def get_search_friendly_title(title):
    """Collapse every run of punctuation/symbols into a single space.

    "Spider-Man: Into the Spider-Verse" -> "Spider Man Into the Spider Verse"

    Windows filenames can't contain colons, and many titles lose their
    punctuation on disk, so we compare on punctuation-free text. In Python's
    regex, \\W means "not a letter/digit/underscore" (and it understands
    accented letters), so adding "_" to the set also removes underscores.
    """
    return re.sub(r"[\W_]+", " ", title).strip()


def _run_es(words, whole_word):
    """Run one es.exe search and return a list of (path, size_bytes).

    words      : the title split into separate words (each is its own
                 argument, which avoids Windows quote-mangling problems).
    whole_word : if True, pass -w so "M" can't match "Madness.mkv".
    """
    # -csv gives machine-readable output; -size adds each file's size.
    # -cp 65001 makes es.exe write UTF-8. Without it, it writes the old DOS
    # code page, and accented names ("Amélie") came out garbled ("Am�lie").
    command = [es_path(), "-cp", "65001", "-csv", "-size"]
    if whole_word:
        command.append("-w")
    command += words
    # Everything's "ext:" filter limits results to our video types.
    command.append("ext:" + ";".join(EXTENSIONS))

    completed = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",  # never crash on an unexpected character
        creationflags=_NO_WINDOW,
    )

    # When Everything is reachable, es.exe always prints at least the CSV
    # header row. Completely empty output means something is wrong, most
    # likely that the Everything app isn't running.
    if not completed.stdout.strip():
        raise RuntimeError(
            "es.exe returned nothing. Is Everything running, and is "
            f"es_path in config.json correct? {completed.stderr.strip()}"
        )

    results = []
    for row in csv.DictReader(io.StringIO(completed.stdout)):
        path = row.get("Filename")
        size = row.get("Size")
        if path:
            results.append((path, int(size) if size else None))
    return results


def search_everything(title):
    """Strict search first (whole words), then a looser retry if empty.

    The loose retry covers filenames like "Vermilion_Souls.avi", where
    Everything's whole-word check sees one single token and so never
    matches "Vermilion" or "Souls" on their own.
    """
    words = title.split()
    if not words:
        # An empty search would match EVERY file on the PC, so refuse it.
        return []

    results = _run_es(words, whole_word=True)
    if not results:
        results = _run_es(words, whole_word=False)
    return results


def find_movie_files(title):
    """Run the full fallback ladder for one movie title.

    Returns (results, matched_title), where results is a list of
    (path, size_bytes) and matched_title is whichever version of the
    title actually found files.

    Tier 1: the title exactly as written.
    Tier 2: the punctuation-free version ("Animal Crossing: The Movie"
            fails at tier 1 because the colon breaks the search, but
            "Animal Crossing The Movie" works here).
    Tier 3: for "Title / Alternate Title" entries, each half in turn.
    Tier 4: for "Main Title: Subtitle" entries, just the part before the
            colon ("Star Wars: Episode IV" -> "Star Wars"). Very short
            leftovers are skipped; see MIN_COLON_PART_LENGTH.
    """
    results = search_everything(title)
    matched_title = title

    if not results:
        clean_title = get_search_friendly_title(title)
        if clean_title and clean_title != title:
            results = search_everything(clean_title)
            if results:
                matched_title = clean_title

    if not results and " / " in title:
        for part in title.split(" / "):
            part = part.strip()
            clean_part = get_search_friendly_title(part)
            if not clean_part:
                continue
            results = search_everything(clean_part)
            if results:
                matched_title = part
                break

    if not results and ":" in title:
        main_part = get_search_friendly_title(title.split(":", 1)[0])
        # A very short leftover ("M", "Up", "It") would match hundreds of
        # unrelated files, so only use the part before the colon when it
        # is long enough to be specific.
        if len(main_part) >= MIN_COLON_PART_LENGTH:
            results = search_everything(main_part)
            if results:
                matched_title = main_part

    return results, matched_title


def list_all_video_files():
    """Every video file Everything knows about, as (path, size_bytes).

    Same search as above but with no title words, so only the extension
    filter applies. The scanner saves this list; the app's "Unmatched
    files" tab shows the files from it that no movie has claimed.
    """
    return _run_es([], whole_word=False)


# Years either side of the Letterboxd year that still count as a year match.
# Set to 0 for exact-year matching only.
YEAR_TOLERANCE = 1

def match_confidence(path, year):
    if not year:
        return "low"
    acceptable_years = range(year - YEAR_TOLERANCE, year + YEAR_TOLERANCE + 1)
    if not any(str(y) in path for y in acceptable_years):
        return "low"
    if RESOLUTION_PATTERN.search(path):
        return "strong"
    return "basic"


if __name__ == "__main__":
    # Quick manual test. Edit the list to try other movies.
    tests = [
        ("Animal Crossing: The Movie", 2006),
        ("Paprika", 2006),
        ("Groundhog Day", 2001),
    ]
    for title, year in tests:
        files, matched = find_movie_files(title)
        print(f"\n{title} ({year}): {len(files)} file(s), matched via '{matched}'")
        for path, size in files:
            print(f"  [{match_confidence(path, year)}] {path} ({size} bytes)")