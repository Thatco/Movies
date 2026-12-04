"""
config.py

Two jobs:

1. Where everything lives. Every file the app reads or writes is defined
   once here, so moving a folder means changing one line, not hunting
   through every module. All of it sits in data/, which is gitignored
   (it holds your file paths, your Letterboxd history and hand-made work).

2. Loading and saving config.json: your settings, including secrets such
   as the Plex token, so it stays OUT of git (it's in .gitignore). The
   setup window (File > Setup) writes it; the checked-in template is
   config_example.json.
"""

import json
import os
import sys
from datetime import datetime
from pathlib import Path

# The program's folder: config.json and data/ live here.
# Running from source (python app.py) that's the folder this file is in.
# Running as Bridge.exe, PyInstaller sets sys.frozen and puts this file in
# a hidden _internal folder, so use the folder Bridge.exe itself is in;
# that keeps your data next to the program, where you can see and copy it.
if getattr(sys, "frozen", False):
    HERE = Path(sys.executable).parent
else:
    HERE = Path(__file__).parent
CONFIG_PATH = HERE / "config.json"

# Files that ship with the program (the icon). These are committed to git,
# unlike data/. In Bridge.exe, build.py copies assets/ into the hidden
# _internal folder, which PyInstaller reports as sys._MEIPASS.
ASSETS_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).parent)) / "assets"
ICON_PATH = ASSETS_DIR / "bridge.ico"

DATA_DIR = HERE / "data"
DB_PATH = DATA_DIR / "movies.db"                  # the library: holds hand-made work, back it up
BACKUPS_DIR = DATA_DIR / "backups"                # copies of movies.db and config.json
MOVIE_LIST_PATH = DATA_DIR / "MovieList.json"     # movie_list_export.py -> database.py
UI_SETTINGS_PATH = DATA_DIR / "ui_settings.json"  # the window's saved layout (settings.py)
EXPORTS_FOLDER = DATA_DIR / "letterboxd-exports"  # unzip each Letterboxd export in here
REMOTE_CACHE_DIR = DATA_DIR / "remote_cache"      # last good Plex lists (plex_remote.py)

# A fresh copy of the project has no data/ yet; create it so the first
# database.py run (or the app saving its settings) has somewhere to write.
DATA_DIR.mkdir(exist_ok=True)


def load_config():
    """Read config.json and return its contents as a dict.

    A missing config.json gives an empty dict rather than an error: on a
    fresh install the setup window runs first and creates it. Code that
    needs a particular setting checks for it and explains what's missing.
    """
    if not CONFIG_PATH.exists():
        return {}
    # utf-8-sig tolerates a leading BOM (invisible marker) that some
    # Windows editors add to the start of the file.
    with open(CONFIG_PATH, encoding="utf-8-sig") as f:
        return json.load(f)


def save_config(changes):
    """Update config.json with `changes` (a dict) and return the new config.

    Only the keys in `changes` are touched; every other key already in the
    file is kept, including ones this version of the app doesn't know
    about. The old file is copied to data/backups/ first, because it holds
    things that are a nuisance to get back (like the Plex token).

    The new file is written next to the old one and then swapped in, so a
    crash halfway through can't leave a half-written config.json.
    """
    config = load_config()
    if CONFIG_PATH.exists():
        BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        backup = BACKUPS_DIR / f"config-{stamp}.json"
        number = 2
        while backup.exists():  # never overwrite an earlier backup
            backup = BACKUPS_DIR / f"config-{stamp}-{number}.json"
            number += 1
        backup.write_bytes(CONFIG_PATH.read_bytes())

    config.update(changes)
    temporary = CONFIG_PATH.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(config, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, CONFIG_PATH)  # the swap: all or nothing
    return config


def needs_setup():
    """True when the setup window should open before the main window:
    no config.json yet (a fresh install), or no database to show."""
    return not CONFIG_PATH.exists() or not DB_PATH.exists()
