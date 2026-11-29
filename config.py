"""
config.py

Two jobs:

1. Where everything lives. Every file the app reads or writes is defined
   once here, so moving a folder means changing one line, not hunting
   through every module. All of it sits in data/, which is gitignored
   (it holds your file paths, your Letterboxd history and hand-made work).

2. Loading config.json: your settings, including secrets such as the Plex
   token, so it stays OUT of git (it's in .gitignore). The checked-in
   template is config_example.json.
"""

import json
from pathlib import Path

HERE = Path(__file__).parent
CONFIG_PATH = HERE / "config.json"

DATA_DIR = HERE / "data"
DB_PATH = DATA_DIR / "movies.db"                  # the library: holds hand-made work, back it up
BACKUPS_DIR = DATA_DIR / "backups"                # copies of movies.db
MOVIE_LIST_PATH = DATA_DIR / "MovieList.json"     # movie_list_export.py -> database.py
UI_SETTINGS_PATH = DATA_DIR / "ui_settings.json"  # the window's saved layout (settings.py)
EXPORTS_FOLDER = DATA_DIR / "letterboxd-exports"  # unzip each Letterboxd export in here
REMOTE_CACHE_DIR = DATA_DIR / "remote_cache"      # last good Plex lists (plex_remote.py)

# A fresh copy of the project has no data/ yet; create it so the first
# database.py run (or the app saving its settings) has somewhere to write.
DATA_DIR.mkdir(exist_ok=True)


def load_config():
    """Read config.json and return its contents as a dict."""
    if not CONFIG_PATH.exists():
        raise SystemExit(
            "config.json not found. Copy config_example.json to config.json "
            "and fill in your values."
        )
    # utf-8-sig tolerates a leading BOM (invisible marker) that some
    # Windows editors add to the start of the file.
    with open(CONFIG_PATH, encoding="utf-8-sig") as f:
        return json.load(f)
