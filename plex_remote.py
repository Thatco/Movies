"""
plex_remote.py

Python port of API_call.ps1: asks each friend's Plex server which movies
it has. For every server in config.json's "friend_server_names" it:

  1. Asks plex.tv for your account's servers and finds the named one.
  2. Tries its connections (direct first, then relay, then local) until
     one answers.
  3. Finds the server's movie library (asking you once if there are
     several, then remembering the answer in library_defaults.json).
  4. Downloads the movie list and saves it to a per-server cache file.
  5. If the live check fails (server offline, expired token...), uses
     the cached list from the last successful run instead.

Returns {server_name: [{"title": ..., "year": ...}, ...]}.

Setup: `python -m pip install requests`, then fill in config.json.
Run this file directly for a test that prints counts and a sample.
"""

import json
from pathlib import Path

import requests

from config import HERE, REMOTE_CACHE_DIR, load_config

REQUEST_TIMEOUT = 30  # seconds to wait before giving up on a server
CONNECT_TIMEOUT = 10  # shorter wait per address while finding one that answers


def _get_json(url, token, client_id, params=None, timeout=REQUEST_TIMEOUT):
    """GET a URL and return the parsed JSON.

    The token goes in a header rather than in the URL. That matters
    because error messages from `requests` include the URL, and we print
    those messages as warnings: a token in the URL would be printed too.
    """
    response = requests.get(
        url,
        params=params,
        headers={
            "Accept": "application/json",
            "X-Plex-Token": token,
            "X-Plex-Client-Identifier": client_id,
        },
        timeout=timeout,
    )
    response.raise_for_status()  # turns HTTP errors (401, 500...) into exceptions
    return response.json()


class LibraryChoiceNeeded(RuntimeError):
    """A server has several movie libraries and none has been picked yet.

    Carries the choices so a window can ask (see save_library_choice).
    It's a RuntimeError, so older code that just shows the message still works.
    """

    def __init__(self, server_name, libraries):
        super().__init__(
            f"'{server_name}' has several movie libraries and none is chosen yet."
        )
        self.server_name = server_name
        self.libraries = [(lib["key"], lib["title"]) for lib in libraries]  # (key, name)


def cache_folder_for(config):
    """data/remote_cache unless config.json names another folder
    (relative to the project folder, or absolute)."""
    folder = config.get("remote_cache_folder")
    return HERE / folder if folder else REMOTE_CACHE_DIR


def save_library_choice(server_name, key, config=None):
    """Remember which movie library to use on a server (library_defaults.json)."""
    path = cache_folder_for(config if config is not None else load_config()) / "library_defaults.json"
    defaults = _load_library_defaults(path)
    defaults[server_name] = key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(defaults, indent=2), encoding="utf-8")


def check_plex_config(config):
    """Raise a clear error if Plex hasn't been set up in config.json."""
    if not config.get("plex_account_token") or not config.get("plex_client_identifier"):
        raise RuntimeError("Plex isn't set up yet. Use File > Setup to sign in to Plex.")
    if not config.get("friend_server_names"):
        raise RuntimeError("No Plex servers are chosen yet. Use File > Setup to pick them.")


def _load_library_defaults(path):
    """Read the saved {server name: library key} map (empty if none yet)."""
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


def _choose_library(server_name, libraries, defaults_path, interactive=True):
    """Return the key of the movie library to use on this server.

    interactive=False (used by the app's background refresh, which has no
    console to type into) raises instead of asking when a choice is needed.
    """
    defaults = _load_library_defaults(defaults_path)

    # A saved choice wins, as long as that library still exists.
    saved_key = defaults.get(server_name)
    if any(lib["key"] == saved_key for lib in libraries):
        return saved_key

    if len(libraries) == 1:
        return libraries[0]["key"]

    if not interactive:
        # The app catches this and asks with a small window instead.
        raise LibraryChoiceNeeded(server_name, libraries)

    # Several movie libraries: ask once, then remember the answer.
    while True:
        print(f"Multiple movie libraries were found on '{server_name}':")
        for number, lib in enumerate(libraries, start=1):
            print(f"  {number}: {lib['title']}")
        answer = input("Enter the number of the library to use (remembered next time): ")
        if answer.isdigit() and 1 <= int(answer) <= len(libraries):
            break
    key = libraries[int(answer) - 1]["key"]

    defaults[server_name] = key
    defaults_path.parent.mkdir(parents=True, exist_ok=True)
    defaults_path.write_text(json.dumps(defaults, indent=2), encoding="utf-8")
    return key


def _fetch_live(server_name, config, cache_folder, peek=False, interactive=True):
    """Ask the server directly for its movie list. Raises on any failure."""
    token = config["plex_account_token"]
    client_id = config["plex_client_identifier"]

    # Step 1: find the server among the account's resources.
    resources = _get_json(
        "https://plex.tv/api/v2/resources", token, client_id,
        params={"includeHttps": 1},
    )
    server = next(
        (r for r in resources
         if r.get("name") == server_name and r.get("product") == "Plex Media Server"),
        None,
    )
    if server is None:
        raise RuntimeError(f"No server named '{server_name}' was found.")

    # Step 2: try the server's connections until one answers. A server can
    # list several addresses and some may be dead (an old IP, a blocked
    # port), so we can't trust the first one. Order of preference: direct
    # (we're not on their network, so "local" addresses rarely work), then
    # relay (slow but usually reachable), then local as a last resort.
    connections = server.get("connections", [])
    if not connections:
        raise RuntimeError(f"'{server_name}' has no connections listed.")
    connections = sorted(
        connections,
        key=lambda c: 0 if not c.get("relay") and not c.get("local") else 1 if c.get("relay") else 2,
    )
    server_token = server["accessToken"]  # per-server token, not your account token

    # Step 3: find the movie libraries on that server. The first connection
    # that returns them becomes the one used for the rest of this check.
    sections = None
    failures = []
    for connection in connections:
        try:
            sections = _get_json(
                f"{connection['uri']}/library/sections", server_token, client_id,
                timeout=CONNECT_TIMEOUT,
            )
            base_url = connection["uri"]
            break
        except requests.RequestException as error:
            failures.append(type(error).__name__)
    if sections is None:
        raise RuntimeError(
            f"none of its {len(connections)} connections answered ({', '.join(failures)})"
        )
    libraries = [d for d in sections["MediaContainer"].get("Directory", [])
                 if d.get("type") == "movie"]
    if not libraries:
        raise RuntimeError(f"No movie library was found on '{server_name}'.")
    key = _choose_library(
        server_name, libraries, cache_folder / "library_defaults.json", interactive
    )

    # Step 4: download every movie in that library.
    listing = _get_json(f"{base_url}/library/sections/{key}/all", server_token, client_id)
    raw_movies = listing["MediaContainer"].get("Metadata", [])

    if peek and raw_movies:
        # Discovery aid: shows which fields Plex gives us for each movie
        # (year, file sizes, ...) so we can decide what else to store.
        print(f"  Fields available per movie: {sorted(raw_movies[0].keys())}")

    return [{"title": m["title"], "year": m.get("year")} for m in raw_movies]


def get_remote_movies(config=None, peek=False, interactive=True, progress=None, log=print,
                      choices_needed=None):
    """Return {server_name: [{"title", "year"}, ...]} for every friend server.

    interactive    : may ask you (in the terminal) which library to use.
    progress       optional function(done, total, message) for progress updates.
    log            function that receives notes about problems (default: print).
                   The app passes its own so notes can be shown in a window.
    choices_needed optional list; each server that needs a library picked
                   (non-interactive runs) is added to it as a
                   LibraryChoiceNeeded, so the app can ask afterwards.
    """
    config = config or load_config()
    check_plex_config(config)
    cache_folder = cache_folder_for(config)
    cache_folder.mkdir(parents=True, exist_ok=True)

    server_names = config["friend_server_names"]
    results = {}
    for number, server_name in enumerate(server_names, start=1):
        if progress:
            progress(number - 1, len(server_names), f"Checking {server_name}")
        cache_file = cache_folder / f"{server_name}.json"
        try:
            movies = _fetch_live(server_name, config, cache_folder, peek=peek, interactive=interactive)
            # Refresh the cache so a future outage has something recent.
            cache_file.write_text(json.dumps(movies, ensure_ascii=False), encoding="utf-8")
            print(f"Live-checked '{server_name}': {len(movies)} movies.")
        except LibraryChoiceNeeded as needed:
            if choices_needed is None:
                raise
            choices_needed.append(needed)  # asked about after the refresh
            if not cache_file.exists():
                continue
            movies = json.loads(cache_file.read_text(encoding="utf-8"))
        except Exception as error:
            log(f"Live check of '{server_name}' failed ({error}) - trying the cached list.")
            if not cache_file.exists():
                log(f"No cached list for '{server_name}' either - skipping it this run.")
                continue
            movies = json.loads(cache_file.read_text(encoding="utf-8"))
        results[server_name] = movies
    if progress:
        progress(len(server_names), len(server_names), "Matching movies")
    return results


if __name__ == "__main__":
    remote = get_remote_movies(peek=True)
    for name, movies in remote.items():
        print(f"\n{name}: {len(movies)} movies. First three:")
        for movie in movies[:3]:
            print(f"  {movie['title']} ({movie['year']})")