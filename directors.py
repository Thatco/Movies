"""
directors.py

Looks up each movie's director(s) from its Letterboxd page and saves them
in the `directors` column of movies.db, so the app can show a Director
column and let you search by director.

  python directors.py                 fetch directors for every movie that
                                      doesn't have them yet (prints progress)
  python directors.py <letterboxd url>
                                      just try ONE page and print what was
                                      found: a quick way to check that the
                                      lookup works on your machine
  python directors.py find "Heat" 1995
                                      try the auto-find search for a title and
                                      year and print the candidates it saw

Also used by the app's "Get Directors" button (fetch_directors).

How it behaves:
  * One page at a time with a pause in between (REQUEST_DELAY), so it is
    gentle on Letterboxd. 1,100 movies takes roughly 20 minutes.
  * Each movie is saved the moment it's read, so you can cancel (or close
    the app) at any time and the next run continues where this one stopped.
  * Movies that already have directors are never fetched again.
  * It stops with a clear message if Letterboxd starts refusing requests
    (HTTP 403 / 429), or if page after page yields no director at all, which
    would mean the page layout changed and the parser needs an update.

The same page reading is used by the app's "add a movie from a Letterboxd
link" feature (lookup_film): it reads the title, year and director(s) from
the pasted link so a movie that isn't in your export can be added.

find_film() goes one step further for the "Auto-Find on Letterboxd & Link"
feature: given a title and year guessed from a file name, it searches
Letterboxd, picks the best match and returns that film's details.

Letterboxd has no public API for this, so the director is read from the
film page itself. parse_directors() tries three places in turn (the page's
structured data, the /director/ links, and the social-card tags), so a
small layout change is unlikely to break all of them at once.
"""

import html as html_lib
import json
import re
import sqlite3
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

import links

HERE = Path(__file__).parent
DB_PATH = HERE / "movies.db"

# Seconds to wait between pages.
REQUEST_DELAY = 1.0

# Give up (and say why) after this many pages in a row with no director found.
MAX_CONSECUTIVE_EMPTY = 10
# ...or this many network failures in a row.
MAX_CONSECUTIVE_ERRORS = 5

# A normal browser's identity; plain "Python-urllib" is often refused.
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

# Stop reading a page after this many bytes (film pages are well under it).
MAX_PAGE_BYTES = 3_000_000


class DirectorFetchError(Exception):
    """The lookup had to stop (blocked, layout changed, no network...)."""


# ----------------------------------------------------------------------
# Reading directors out of a page
# ----------------------------------------------------------------------
_JSON_LD = re.compile(
    r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', re.IGNORECASE | re.DOTALL
)
_DIRECTOR_LINK = re.compile(
    r'<a\b[^>]*href="/director/[^"/]+/?"[^>]*>(.*?)</a>', re.IGNORECASE | re.DOTALL
)
_META = re.compile(r"<meta\b([^>]*)>", re.IGNORECASE)
_ATTRIBUTE = re.compile(r'([\w:-]+)\s*=\s*"([^"]*)"')
_TAG = re.compile(r"<[^>]+>")


def _clean(name):
    """Tidy one name: no tags, HTML entities decoded, whitespace collapsed."""
    return " ".join(html_lib.unescape(_TAG.sub("", name)).split())


def _unique(names):
    """Remove blanks and repeats, keeping the original order."""
    seen = set()
    result = []
    for name in names:
        name = _clean(name)
        if name and name.casefold() not in seen:
            seen.add(name.casefold())
            result.append(name)
    return result


def _json_ld_items(page):
    """The objects in the page's structured data (JSON-LD blocks)."""
    for block in _JSON_LD.findall(page):
        # Letterboxd wraps its JSON in /* <![CDATA[ */ ... /* ]]> */ comments.
        block = re.sub(r"/\*.*?\*/", "", block, flags=re.DOTALL).strip()
        try:
            data = json.loads(block)
        except ValueError:
            continue
        for item in data if isinstance(data, list) else [data]:
            if isinstance(item, dict):
                yield item


def _from_json_ld(page):
    """Directors from the page's structured data ("director": [...])."""
    names = []
    for item in _json_ld_items(page):
        directors = item.get("director")
        if isinstance(directors, dict):
            directors = [directors]
        for director in directors or []:
            if isinstance(director, dict):
                names.append(director.get("name", ""))
            elif isinstance(director, str):
                names.append(director)
    return _unique(names)


def _from_links(page):
    """Directors from links like <a href="/director/michael-mann/">."""
    return _unique(_DIRECTOR_LINK.findall(page))


def _from_meta(page):
    """Directors from the social-card tags: label "Directed by", data "Name"."""
    tags = {}
    for attributes in _META.findall(page):
        found = dict(_ATTRIBUTE.findall(attributes))
        key = found.get("name") or found.get("property")
        if key and "content" in found:
            tags[key.lower()] = found["content"]
    for number in ("1", "2"):
        label = tags.get(f"twitter:label{number}", "")
        if label.lower().startswith("directed"):
            return _unique(tags.get(f"twitter:data{number}", "").split(","))
    return []


def parse_directors(page):
    """The directors named on a Letterboxd film page, as a list of names."""
    return _from_json_ld(page) or _from_links(page) or _from_meta(page)


_TITLE_YEAR = re.compile(r"^(.*?)\s*\((\d{4})\)")
_PAGE_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)


def parse_title_year(page):
    """(title, year) from a Letterboxd film page; either can be None.

    Tries, in order: the social-card title ("Heat (1995)"), the structured
    data (name + release year), and the browser-tab title
    ("Heat (1995) directed by ... • Letterboxd").
    """
    tags = {}
    for attributes in _META.findall(page):
        found = dict(_ATTRIBUTE.findall(attributes))
        key = found.get("property") or found.get("name")
        if key and "content" in found:
            tags[key.lower()] = html_lib.unescape(found["content"])
    match = _TITLE_YEAR.match(tags.get("og:title", "").strip())
    if match and match.group(1):
        return match.group(1).strip(), int(match.group(2))

    for item in _json_ld_items(page):
        name = item.get("name")
        if not name:
            continue
        year = None
        events = item.get("releasedEvent") or []
        if isinstance(events, dict):
            events = [events]
        for event in events:
            found = re.search(r"\d{4}", str(event.get("startDate", ""))) if isinstance(event, dict) else None
            if found:
                year = int(found.group(0))
                break
        if year is None:
            found = re.search(r"\d{4}", str(item.get("datePublished", "")))
            year = int(found.group(0)) if found else None
        return _clean(name), year

    tab = _PAGE_TITLE.search(page)
    if tab:
        match = _TITLE_YEAR.match(_clean(tab.group(1)))
        if match and match.group(1):
            return match.group(1).strip(), int(match.group(2))
    return None, None


# ----------------------------------------------------------------------
# Fetching pages
# ----------------------------------------------------------------------
def fetch_page(url):
    """Download one page and return its text (see fetch_page_with_url)."""
    return fetch_page_with_url(url)[1]


def fetch_page_with_url(url, timeout=20):
    """Download one page. Returns (final_url, text).

    final_url is where the request ended up after redirects, so a short
    boxd.it link turns into the film's full letterboxd.com address.

    Raises DirectorFetchError when Letterboxd is refusing requests (the
    lookup should stop), and OSError for ordinary failures (this one movie
    is skipped; see fetch_directors).
    """
    if not re.match(r"^https?://", url, re.IGNORECASE):
        url = "https://" + url.lstrip("/")
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(MAX_PAGE_BYTES)
            charset = response.headers.get_content_charset() or "utf-8"
            final_url = response.geturl()
    except urllib.error.HTTPError as error:
        if error.code in (403, 429, 503):
            raise DirectorFetchError(
                f"Letterboxd refused the request (HTTP {error.code}). It may be limiting "
                "requests, so wait a while and try again; what was fetched so far is saved."
            ) from error
        raise  # e.g. 404 for one movie: HTTPError is an OSError, so it just skips this one
    return final_url, raw.decode(charset, errors="replace")


@dataclass
class FilmInfo:
    """What a Letterboxd film page told us (any field can be missing)."""
    title: str | None
    year: int | None
    directors: list = field(default_factory=list)
    url: str = ""  # the film's full letterboxd.com address


def lookup_film(url, fetch=fetch_page_with_url):
    """Read the title, year and director(s) from a pasted Letterboxd link.

    Raises DirectorFetchError / OSError if the page can't be fetched; the
    fields of the result are None / empty if the page loaded but its layout
    wasn't understood (the app then lets you type them in).
    """
    final_url, page = fetch(url)
    title, year = parse_title_year(page)
    return FilmInfo(title, year, parse_directors(page), final_url)


# ----------------------------------------------------------------------
# Finding a film on Letterboxd from a title and year
# ----------------------------------------------------------------------
SEARCH_URL = "https://letterboxd.com/search/films/{query}/"
FILM_URL = "https://letterboxd.com/film/{slug}/"

# Pause between the requests of ONE lookup (a search, then the film page).
LOOKUP_PAUSE = 0.4


@dataclass
class Candidate:
    """One film from a Letterboxd search (title/year may be None if unknown)."""
    slug: str
    title: str | None = None
    year: int | None = None


_FILM_LINK = re.compile(r'<a\b[^>]*href="/film/([^/"?#]+)/?"[^>]*>(.*?)</a>', re.IGNORECASE | re.DOTALL)
_DATA_SLUG_TAG = re.compile(r'<[^>]*data-film-slug="[^"]+"[^>]*>', re.IGNORECASE)
_YEAR_NEAR = re.compile(r"<small[^>]*>\s*(?:<a[^>]*>)?\s*(\d{4})\b", re.IGNORECASE)
_SLUG_YEAR = re.compile(r"-((?:18|19|20)\d{2})$")


def slugify(title):
    """A title the way Letterboxd writes it in a film address.

    "Amélie" -> "amelie", "Tom & Jerry" -> "tom-and-jerry",
    "Ocean's Eleven" -> "oceans-eleven".
    """
    plain = "".join(
        c for c in unicodedata.normalize("NFKD", title or "") if not unicodedata.combining(c)
    )
    plain = plain.lower().replace("&", " and ").replace("'", "").replace("\u2019", "")
    return re.sub(r"[^a-z0-9]+", "-", plain).strip("-")


def parse_search_results(page):
    """The films listed on a Letterboxd search page, best (first) first.

    Reads the poster tags' data attributes (name and release year) when they
    are there, and otherwise the film links and the year printed next to
    them. A slug ending in -1995 gives the year as a last resort.
    """
    found = {}  # slug -> Candidate, in order of first appearance

    for tag in _DATA_SLUG_TAG.findall(page):
        attributes = dict(_ATTRIBUTE.findall(tag))
        slug = attributes.get("data-film-slug")
        if not slug or slug in found:
            continue
        year = attributes.get("data-film-release-year", "")
        found[slug] = Candidate(
            slug, _clean(attributes.get("data-film-name", "")) or None,
            int(year) if year.isdigit() else None,
        )

    for match in _FILM_LINK.finditer(page):
        slug = match.group(1)
        text = _clean(match.group(2))
        candidate = found.setdefault(slug, Candidate(slug))
        if text and not candidate.title:
            candidate.title = text
        if candidate.year is None and text:
            near = _YEAR_NEAR.search(page, match.end(), match.end() + 400)
            if near:
                candidate.year = int(near.group(1))

    for candidate in found.values():
        if candidate.year is None:
            from_slug = _SLUG_YEAR.search(candidate.slug)
            if from_slug:
                candidate.year = int(from_slug.group(1))
    return list(found.values())


def _title_key(text):
    return re.sub(r"[\W_]+", " ", "".join(
        c for c in unicodedata.normalize("NFKD", text or "") if not unicodedata.combining(c)
    )).casefold().strip()


def score_candidate(candidate, title, year):
    """How well a search result fits the title/year we're after (higher is better).

    Title: +2 if it matches exactly (ignoring case, accents, punctuation).
    Year: +2 for the same year, +1 for one year off.
    """
    score = 0
    wanted = _title_key(title)
    if candidate.title:
        score += 2 if _title_key(candidate.title) == wanted else 0
    else:
        base = _SLUG_YEAR.sub("", candidate.slug)
        score += 2 if base == slugify(title) else 0
    if year and candidate.year:
        score += {0: 2, 1: 1}.get(abs(year - candidate.year), 0)
    return score


def is_confident_match(info, title, year):
    """True if a found film's title and year agree with what we were looking for."""
    if not info or not info.title:
        return False
    same_title = _title_key(info.title) == _title_key(title)
    close_year = year is None or info.year is None or abs(year - info.year) <= 1
    return same_title and close_year


def find_film(title, year, fetch=None, pause=time.sleep):
    """Find a film on Letterboxd from a title and (optional) year.

    Searches Letterboxd, picks the best-scoring result and returns that
    film's FilmInfo. If the search shows nothing usable it tries the
    addresses Letterboxd would normally use ("heat-1995", then "heat").
    Returns None if nothing was found. Raises DirectorFetchError if
    Letterboxd is refusing requests, and OSError if it can't be reached.
    """
    fetch = fetch or fetch_page_with_url
    title = (title or "").strip()
    if not title:
        return None

    query = urllib.parse.quote_plus(f"{title} {year}" if year else title)
    candidates = []
    try:
        candidates = parse_search_results(fetch(SEARCH_URL.format(query=query))[1])
    except urllib.error.HTTPError as error:
        if error.code != 404:
            raise
    if candidates:
        best = max(candidates[:10], key=lambda c: score_candidate(c, title, year))
        pause(LOOKUP_PAUSE)
        return lookup_film(FILM_URL.format(slug=best.slug), fetch=fetch)

    # No usable search results: try the likely addresses directly.
    base = slugify(title)
    guesses = [f"{base}-{year}", base] if year else [base]
    for slug in guesses:
        pause(LOOKUP_PAUSE)
        try:
            info = lookup_film(FILM_URL.format(slug=slug), fetch=fetch)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                continue
            raise
        if info.title and (year is None or info.year is None or abs(info.year - year) <= 1):
            return info
    return None


# ----------------------------------------------------------------------
# The lookup itself
# ----------------------------------------------------------------------
def count_pending(db_path=DB_PATH):
    """How many movies still need their directors looked up."""
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        links.ensure_tables(conn)
        return conn.execute(
            "SELECT COUNT(*) FROM movies "
            "WHERE letterboxd_url IS NOT NULL AND directors_checked IS NULL"
        ).fetchone()[0]
    finally:
        conn.close()


def fetch_directors(db_path=DB_PATH, progress=None, cancel_event=None,
                    delay=REQUEST_DELAY, fetch=fetch_page):
    """Look up directors for every movie that doesn't have them yet.

    progress      optional function(done, total, message)
    cancel_event  optional threading.Event; set it to stop (what is already
                  saved stays saved)
    fetch         the function that downloads a page (replaceable for tests)

    Returns a dict: fetched (movies saved), missing (pages with no director
    found), remaining (movies still to do), cancelled (bool) and error (a
    message if the lookup had to stop early, else None).
    """
    conn = sqlite3.connect(db_path, timeout=30)
    summary = {"fetched": 0, "missing": 0, "remaining": 0, "cancelled": False, "error": None}
    try:
        links.ensure_tables(conn)
        conn.commit()
        todo = conn.execute(
            "SELECT id, title, letterboxd_url FROM movies "
            "WHERE letterboxd_url IS NOT NULL AND directors_checked IS NULL ORDER BY id"
        ).fetchall()
        total = len(todo)
        summary["remaining"] = total

        empty_in_a_row = 0
        errors_in_a_row = 0
        for done, (movie_id, _title, url) in enumerate(todo):
            if cancel_event is not None and cancel_event.is_set():
                summary["cancelled"] = True
                break
            if progress:
                progress(done, total, "Fetching directors")

            try:
                names = parse_directors(fetch(url))
                errors_in_a_row = 0
            except DirectorFetchError as error:
                summary["error"] = str(error)
                break
            except OSError:
                errors_in_a_row += 1
                if errors_in_a_row >= MAX_CONSECUTIVE_ERRORS:
                    summary["error"] = (
                        "Several requests in a row failed. Check your internet connection "
                        "and try again; what was fetched so far is saved."
                    )
                    break
                names = None  # this movie is skipped and retried next time

            if names:
                conn.execute(
                    "UPDATE movies SET directors = ?, directors_checked = datetime('now') "
                    "WHERE id = ?",
                    (", ".join(names), movie_id),
                )
                conn.commit()
                summary["fetched"] += 1
                summary["remaining"] -= 1
                empty_in_a_row = 0
            elif names is not None:
                # A page that loaded but named no director. Leave it unchecked
                # (so it is retried), and watch for a run of these: that means
                # the page layout changed, not that every film is director-less.
                summary["missing"] += 1
                empty_in_a_row += 1
                if empty_in_a_row >= MAX_CONSECUTIVE_EMPTY:
                    summary["error"] = (
                        f"{MAX_CONSECUTIVE_EMPTY} pages in a row had no director. Letterboxd's page "
                        "layout may have changed (or the pages are being blocked), so the "
                        "lookup was stopped. Try 'python directors.py <a film's Letterboxd link>' "
                        "to see what is coming back."
                    )
                    break

            # Pause politely, but wake straight away if cancelled.
            if cancel_event is not None:
                cancel_event.wait(delay)
            else:
                time.sleep(delay)
        else:
            if progress:
                progress(total, total, "Fetching directors")
    finally:
        conn.close()
    return summary


def main():
    if len(sys.argv) > 2 and sys.argv[1] == "find":
        title = sys.argv[2]
        year = int(sys.argv[3]) if len(sys.argv) > 3 and sys.argv[3].isdigit() else None
        query = urllib.parse.quote_plus(f"{title} {year}" if year else title)
        try:
            candidates = parse_search_results(fetch_page_with_url(SEARCH_URL.format(query=query))[1])
        except (DirectorFetchError, OSError) as error:
            sys.exit(f"Couldn't search: {error}")
        print(f"Search results for {title!r} {year or ''}: {len(candidates)}")
        for candidate in candidates[:10]:
            print(f"  score {score_candidate(candidate, title, year)}: {candidate}")
        try:
            info = find_film(title, year)
        except (DirectorFetchError, OSError) as error:
            sys.exit(f"Couldn't look it up: {error}")
        print("Best match:", info)
        return

    if len(sys.argv) > 1:
        url = sys.argv[1]
        try:
            page = fetch_page(url)
        except (DirectorFetchError, OSError) as error:
            sys.exit(f"Couldn't fetch the page: {error}")
        names = parse_directors(page)
        print(f"Page size: {len(page)} characters")
        print("Directors found:", ", ".join(names) if names else "(none)")
        for label, method in (("structured data", _from_json_ld),
                              ("/director/ links", _from_links),
                              ("social-card tags", _from_meta)):
            print(f"  via {label}: {method(page)}")
        return

    if not DB_PATH.exists():
        sys.exit("movies.db not found. Run database.py first.")

    def print_progress(done, total, _message):
        if done % 25 == 0 or done == total:
            print(f"Looked up {done} of {total} movies...")

    summary = fetch_directors(progress=print_progress)
    print(f"\nSaved directors for {summary['fetched']} movies; "
          f"{summary['remaining']} still to do.")
    if summary["missing"]:
        print(f"{summary['missing']} pages loaded but named no director (they'll be retried next run).")
    if summary["error"]:
        print(f"\nStopped early: {summary['error']}")


if __name__ == "__main__":
    main()