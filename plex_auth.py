"""
plex_auth.py

Signing in to Plex without copying a token out of a browser's developer
console. This is Plex's "PIN" sign-in for third-party apps, as described
in Plex's forum post "Authenticating with Plex" (Dev/API Corner,
https://forums.plex.tv/t/authenticating-with-plex/609370), and listed as
"Traditional Token Authentication" on https://developer.plex.tv/pms/:

  1. create_pin()      asks plex.tv for a one-time PIN (an id + a code)
  2. auth_url()        the address of Plex's own sign-in page for that PIN;
                       the user signs in there, in their browser, so their
                       password never passes through this program
  3. wait_for_token()  checks the PIN every few seconds until the user has
                       approved it, then returns the account token
  4. check_token()     later on: is a saved token still accepted?

Plex now also offers a newer sign-in with short-lived tokens (JWT, 7 days,
refreshed by the app). This program uses the classic token because the
Plex code (plex_remote.py) already works with it and it needs no extra
packages. If Plex ever stops accepting it, check_token() reports
"invalid" and the setup window simply asks you to sign in again.

Every function takes `http` (normally the `requests` module) so tests can
pass a fake one and send nothing to Plex.

The token is a password-like secret: it's only ever saved in config.json
(gitignored) and sent in a request header, never in a URL (error messages
include URLs, and those get shown on screen).
"""

import time
import uuid
from dataclasses import dataclass
from urllib.parse import urlencode

import requests

PLEX_TV = "https://plex.tv/api/v2"
AUTH_APP = "https://app.plex.tv/auth#?"
PRODUCT = "MovieSearch"  # the name Plex shows on its sign-in page and in Authorized Devices

# Plex's post suggests checking once per second; every 2 s is gentler and
# still feels instant. Give up after 10 minutes: by then the user has
# clearly walked away, and the PIN may have expired anyway.
POLL_SECONDS = 2
WAIT_LIMIT_SECONDS = 10 * 60
REQUEST_TIMEOUT = 20


class PinExpired(Exception):
    """The PIN ran out before it was approved; start a new sign-in."""


class PlexRefused(Exception):
    """plex.tv answered "slow down" or "unavailable"; stop rather than retry."""


def new_client_identifier():
    """A fresh id for this install. Plex asks each app install to send the
    same id every time (it's how your account lists MovieSearch under
    Authorized Devices); a random UUID is what Plex's docs suggest. The
    setup window saves it in config.json as plex_client_identifier."""
    return f"moviesearch-{uuid.uuid4()}"


def _headers(client_id, token=None):
    headers = {
        "Accept": "application/json",
        "X-Plex-Product": PRODUCT,
        "X-Plex-Client-Identifier": client_id,
    }
    if token:
        headers["X-Plex-Token"] = token
    return headers


def _stop_if_refused(response):
    """Too many requests / service unavailable: give up politely."""
    if response.status_code in (429, 503):
        raise PlexRefused(
            f"plex.tv asked us to wait (HTTP {response.status_code}). Try again in a few minutes."
        )


def create_pin(client_id, http=requests):
    """Step 1: ask plex.tv for a new PIN. Returns (pin_id, code).

    strong=true gives a long code meant for the sign-in page (rather than
    the 4-character code typed in at plex.tv/link on a TV).
    """
    response = http.post(
        f"{PLEX_TV}/pins", data={"strong": "true"},
        headers=_headers(client_id), timeout=REQUEST_TIMEOUT,
    )
    _stop_if_refused(response)
    response.raise_for_status()
    pin = response.json()
    return pin["id"], pin["code"]


def auth_url(client_id, code):
    """Step 2: Plex's sign-in page for this PIN.

    The settings go after "#?" (the part of an address the browser keeps
    to itself), as Plex's post shows. urlencode turns the square brackets
    in context[device][product] into %5B / %5D, which is what Plex expects.
    """
    return AUTH_APP + urlencode({
        "clientID": client_id,
        "code": code,
        "context[device][product]": PRODUCT,
    })


def check_pin(pin_id, code, client_id, http=requests):
    """One look at the PIN: the token once approved, else None.

    Plex leaves authToken empty until the user approves the sign-in. A 404
    means the PIN no longer exists (it expired).
    """
    response = http.get(
        f"{PLEX_TV}/pins/{pin_id}", params={"code": code},
        headers=_headers(client_id), timeout=REQUEST_TIMEOUT,
    )
    if response.status_code == 404:
        raise PinExpired("The sign-in code expired. Click Sign in with Plex to start again.")
    _stop_if_refused(response)
    response.raise_for_status()
    return response.json().get("authToken") or None


def wait_for_token(pin_id, code, client_id, cancel_event=None, http=requests,
                   sleep=time.sleep, limit=WAIT_LIMIT_SECONDS):
    """Step 3: check the PIN every POLL_SECONDS until it's approved.

    Returns the token, or None if cancelled or the time limit passed.
    `sleep` can be replaced in tests so they don't really wait.
    """
    waited = 0
    while waited < limit:
        if cancel_event is not None and cancel_event.is_set():
            return None
        token = check_pin(pin_id, code, client_id, http=http)
        if token:
            return token
        sleep(POLL_SECONDS)
        waited += POLL_SECONDS
    return None


@dataclass
class TokenCheck:
    state: str          # "valid", "invalid" (sign in again) or "unknown" (couldn't tell)
    username: str = ""
    detail: str = ""


def check_token(token, client_id, http=requests):
    """Step 4: is this saved token still accepted by Plex?

    Following Plex's post: 200 means valid, 401 means invalid (discard it).
    Anything else, including plex.tv being unreachable, does NOT prove the
    token is bad, so it's reported as "unknown" and the token is kept.
    """
    if not token:
        return TokenCheck("invalid", detail="Not signed in.")
    try:
        response = http.get(
            f"{PLEX_TV}/user", headers=_headers(client_id, token), timeout=REQUEST_TIMEOUT,
        )
    except requests.RequestException as error:
        return TokenCheck("unknown", detail=f"Couldn't reach plex.tv ({type(error).__name__}).")
    if response.status_code == 200:
        user = response.json()
        return TokenCheck("valid", username=user.get("username") or user.get("title") or "")
    if response.status_code == 401:
        return TokenCheck("invalid", detail="Plex no longer accepts the saved sign-in.")
    return TokenCheck("unknown", detail=f"plex.tv answered HTTP {response.status_code}.")


@dataclass
class Server:
    name: str
    owned: bool         # your own server (True) or shared with you by a friend
    owner: str = ""     # the friend's Plex name, for shared servers


def list_servers(token, client_id, http=requests):
    """Every Plex Media Server this account can see, friends' first.

    Same plex.tv request plex_remote.py makes before each Plex refresh.
    """
    response = http.get(
        f"{PLEX_TV}/resources", params={"includeHttps": 1},
        headers=_headers(client_id, token), timeout=REQUEST_TIMEOUT,
    )
    _stop_if_refused(response)
    response.raise_for_status()
    servers = [
        Server(r.get("name", ""), bool(r.get("owned")), r.get("sourceTitle") or "")
        for r in response.json()
        if r.get("product") == "Plex Media Server"
    ]
    return sorted(servers, key=lambda s: (s.owned, s.name.casefold()))


def sign_in(client_id, show_url, cancel_event=None, http=requests, sleep=time.sleep):
    """The whole sign-in, for a background thread: returns the token or None.

    show_url(url) is called once the PIN exists; the window opens the
    browser there and also shows the link, in case no browser opened.
    """
    pin_id, code = create_pin(client_id, http=http)
    show_url(auth_url(client_id, code))
    return wait_for_token(pin_id, code, client_id, cancel_event, http=http, sleep=sleep)
