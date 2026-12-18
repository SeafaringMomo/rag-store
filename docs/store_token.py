#!/usr/bin/env python3
"""Fetch an access token from the rag-store gateway without a browser.

Put the gateway's ``rag-store-ca.crt`` beside this file, then run::

    python3 store_token.py

The script walks the same OAuth 2.1 authorization-code + PKCE flow the browser
would, but fills the consent form itself. The access token is printed on
stdout (last line) and diagnostics go to stderr, so::

    TOKEN=$(python3 store_token.py)

works. Credentials come from a prompt and the password is not echoed. For
unattended use set ``RAG_STORE_USER`` and ``RAG_STORE_PASSWORD`` instead --
prefer the prompt: an environment variable is readable by anything that can
read the process environment.

Pass ``--json`` to print the whole token document, including the refresh
token, for a client that must run longer than one access-token lifetime. A
client that can implement the device code grant (RFC 8628, `API.md` §3.3)
should use that instead: this script depends on the consent page's form.

It is deliberately not part of the installed package or the container image:
it runs on an operator's machine and only needs the standard library.

What this does *not* do
-----------------------
It does not weaken any gateway check. The browser's only job was posting the
consent form on the gateway itself, over TLS verified against the pinned CA
beside this file; this script does exactly that. The user still authenticates,
scopes are still capped by the client's registration, and the token is still
short-lived. What it does change is phishing exposure: you are typing your
password into a script, not a page whose address you can see in a browser
bar. That is why the script refuses to run without the CA file and never has a
"skip verification" switch.
"""
from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import html
import json
import os
import re
import secrets
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# Neutral default: the script ships in the repository, so it must not assume a
# particular deployment's address. `--url` or `RAG_STORE_TUI_URL` overrides it.
DEFAULT_URL = os.getenv("RAG_STORE_TUI_URL") or "https://127.0.0.1:8765"
CA_NAME = "rag-store-ca.crt"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Return the 3xx itself rather than following it.

    The redirect Location is where the authorization code lives, and the
    placeholder ``redirect_uri`` is not listening, so following it would only
    turn a usable answer into a connection error.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _fetch(opener, url: str, data: bytes | None = None):
    """Return ``(status, headers, body)``; a 3xx is a result, not an error."""
    request = urllib.request.Request(url, data=data)
    if data is not None:
        request.add_header("content-type", "application/x-www-form-urlencoded")
    try:
        with opener.open(request, timeout=20) as response:
            return response.status, response.headers, response.read().decode(
                "utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read().decode("utf-8", "replace")


def _error_text(body: str) -> str:
    """The gateway's JSON error or its consent-page notice, whichever arrived."""
    try:
        payload = json.loads(body)
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        return (payload.get("error_description") or payload.get("message")
                or payload.get("error") or body[:200])
    match = re.search(r'<div class="notice"><p>(.*?)</p></div>', body, re.S)
    if match:
        return html.unescape(match.group(1))
    return body[:200].strip() or "(no error message)"


def _ask_password(label: str) -> str:
    from_env = os.getenv("RAG_STORE_PASSWORD", "")
    if from_env:
        return from_env
    return getpass.getpass(label)


def _ask(prompt: str) -> str:
    """Prompt on stderr: stdout carries only the token, so `$(...)` is clean.

    `input()` writes its prompt to stdout, which put `username: ` into the
    captured value and broke `TOKEN=$(python3 store_token.py)`.
    """
    print(prompt, end="", file=sys.stderr, flush=True)
    try:
        return sys.stdin.readline().strip()
    except (EOFError, KeyboardInterrupt):
        return ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="store_token.py",
        description="Get a rag-store access token without a browser. Put "
                    f"{CA_NAME} next to this script and run it.")
    parser.add_argument("--url", default=DEFAULT_URL,
                        help=f"gateway base URL (default: {DEFAULT_URL})")
    parser.add_argument("--cafile", default=str(Path(__file__).with_name(CA_NAME)),
                        help=f"the gateway's root certificate (default: {CA_NAME} "
                             "beside this script)")
    parser.add_argument("--client-id", default="workbench")
    parser.add_argument("--redirect-uri", required=True,
                        help="must match the client's registration exactly; "
                             "there is no safe default, and a mismatch is "
                             "rejected by /authorize")
    parser.add_argument("--scope", action="append", default=None,
                        help="repeatable; default rag:read rag:write")
    parser.add_argument("--username", default="",
                        help="account to sign in as; asked for if omitted")
    parser.add_argument("--attempts", type=int, default=3,
                        help="password attempts before giving up (default: 3). "
                             "The consent endpoint has no throttling of its own, "
                             "so this is the only limit on guessing.")
    parser.add_argument("--json", action="store_true",
                        help="print the whole /token document on stdout "
                             "({access_token, refresh_token, expires_in, scope, "
                             "token_type}) instead of only the access token. The "
                             "refresh token is what makes an unattended client "
                             "last beyond one access-token lifetime.")
    args = parser.parse_args(argv)

    cafile = Path(args.cafile).expanduser()
    if not cafile.is_file():
        print(f"error: {cafile} not found. Copy the gateway's {CA_NAME} "
              "next to this script (on the gateway: "
              "`rag-store-pki ca-out --copy-to /tmp/rag-store-ca.crt`).",
              file=sys.stderr)
        return 1
    if not args.url.startswith("https://"):
        # OAuth off loopback needs TLS; refusing early is clearer than a
        # connection reset from the TLS port.
        print(f"error: {args.url!r} is not https; the gateway's OAuth surface "
              "only speaks TLS.", file=sys.stderr)
        return 1

    context = ssl.create_default_context(cafile=str(cafile))
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=context), _NoRedirect)
    base = args.url.rstrip("/")

    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    scope = " ".join(args.scope or ["rag:read", "rag:write"])
    authorize_url = f"{base}/authorize?" + urllib.parse.urlencode({
        "response_type": "code", "client_id": args.client_id,
        "redirect_uri": args.redirect_uri, "code_challenge": challenge,
        "code_challenge_method": "S256", "state": secrets.token_urlsafe(8),
        "scope": scope})

    status, headers, body = _fetch(opener, authorize_url)
    if status != 302 or "request_id=" not in (headers.get("Location") or ""):
        print(f"error: /authorize returned {status}: {_error_text(body)}",
              file=sys.stderr)
        return 1
    consent_url = headers["Location"]
    if consent_url.startswith("/"):
        consent_url = base + consent_url
    request_id = urllib.parse.parse_qs(
        urllib.parse.urlparse(consent_url).query)["request_id"][0]

    status, _headers, page = _fetch(opener, consent_url)
    if status != 200:
        print(f"error: consent page returned {status}: {_error_text(page)}",
              file=sys.stderr)
        return 1
    wants_username = 'name="username"' in page
    username = args.username or os.getenv("RAG_STORE_USER", "")
    if wants_username and not username:
        username = _ask("username: ")
    if wants_username and not username:
        print("error: the consent page asks for a username", file=sys.stderr)
        return 1
    if not wants_username:
        # Bootstrap: no accounts exist yet, so the page asks for the
        # administrator password and the token's subject is "operator".
        print("note: no user accounts exist yet; using the administrator "
              "password", file=sys.stderr)

    redirect_uri = ""
    for attempt in range(1, max(1, args.attempts) + 1):
        label = "password: " if wants_username else "administrator password: "
        password = _ask_password(label)
        form = urllib.parse.urlencode({
            "request_id": request_id, "username": username,
            "password": password, "decision": "approve"}).encode()
        status, headers, body = _fetch(
            opener, f"{base}/authorize/consent", data=form)

        if status == 303:
            redirect_uri = headers.get("Location") or ""
            break
        if status == 403:
            # The pending request survives a bad password, so retry in place.
            print(f"rejected ({attempt}/{args.attempts}): {_error_text(body)}",
                  file=sys.stderr)
            continue
        print(f"error: consent returned {status}: {_error_text(body)}",
              file=sys.stderr)
        return 1

    if not redirect_uri:
        print("error: no authorization code; check the account and password",
              file=sys.stderr)
        return 1
    code = urllib.parse.parse_qs(
        urllib.parse.urlparse(redirect_uri).query).get("code", [""])[0]
    if not code:
        print(f"error: the approve redirect carried no code: {redirect_uri}",
              file=sys.stderr)
        return 1

    token_form = urllib.parse.urlencode({
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": args.redirect_uri, "client_id": args.client_id,
        "code_verifier": verifier}).encode()
    status, _headers, body = _fetch(opener, f"{base}/token", data=token_form)
    if status != 200:
        print(f"error: /token returned {status}: {_error_text(body)} "
              "(a code lives 120 s; rerun if it was slow)", file=sys.stderr)
        return 1
    payload = json.loads(body)
    token = payload.get("access_token", "")
    if not token:
        print("error: /token returned no access_token", file=sys.stderr)
        return 1

    expires = payload.get("expires_in")
    print(f"scopes: {payload.get('scope', '')}  expires_in: {expires}s",
          file=sys.stderr)
    if args.json:
        # The token document verbatim, so a caller can store the refresh token
        # and keep running after the access token expires. `json.dumps` rather
        # than a fixed template: the gateway may add a member and a client that
        # asks for the document should receive it.
        document = {key: payload.get(key) for key in
                    ("access_token", "refresh_token", "expires_in", "scope",
                     "token_type")}
        print(json.dumps(document))
    else:
        print(token)
    return 0


if __name__ == "__main__":
    sys.exit(main())
