"""Signing in: an API key, or the browser (AkkruData's OAuth sign-in).

A browser sign-in registers a new OAuth client every time (each approval binds one client), with
a callback on a free local port, and uses PKCE. Run from a terminal, the command waits for the
callback; run by an agent (output not to a terminal), it starts a background process that waits
up to five minutes and returns the address at once, so the agent can ask the person to approve
and then check with ``akkru auth status``. Signing in again or signing out first disconnects the
previous browser sign-in, so it does not keep one of the account's connections.
"""
from __future__ import annotations

import base64
import getpass
import hashlib
import os
import secrets
import socket
import subprocess
import sys
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from akkru.client import (
    SIGN_IN_HINT, CliError, auth_headers, call_tool, config_dir, credentials_path,
    definitions, env_key, is_terminal, network_error, read_json, saved_credentials, write_json,
)

CLIENT_NAME = "AkkruData CLI"
SCOPE = "akkru.data"
WAIT_SECONDS = 300
_AGAIN = "Run `akkru auth login` again."


def _pending_path():
    return config_dir() / "pending-login.json"


def _balance(client: httpx.Client, headers: dict[str, str]) -> tuple[int, dict[str, Any]]:
    return call_tool(client, "account", "balance", {}, {}, headers=headers)


def mask(key: str) -> str:
    prefix = "sk_live_" if key.startswith("sk_live_") else key[:4]
    return f"{prefix}…{key[-4:]}"


def revoke(client: httpx.Client, saved: dict[str, Any] | None) -> None:
    """Disconnect a saved browser sign-in on the server; failures are ignored (an expired one
    cannot be identified any more and the server removes it on its own)."""
    if not saved or saved.get("type") != "browser" or not saved.get("revocation_endpoint"):
        return
    # client_secret is sent even when empty: the server's revocation endpoint requires the field.
    form = {"token": saved.get("refresh_token", ""), "token_type_hint": "refresh_token",
            "client_id": saved.get("client_id", ""), "client_secret": saved.get("client_secret") or ""}
    try:
        client.post(saved["revocation_endpoint"], data=form, timeout=15.0)
    except httpx.HTTPError:
        pass


# ---------------------------------------------------------------------------
# API key
# ---------------------------------------------------------------------------

def login_with_key(client: httpx.Client, key: str | None) -> dict[str, Any]:
    if key is None:
        try:
            if sys.stdin is None:
                key = ""
            elif is_terminal(sys.stdin):
                key = getpass.getpass("API key (input hidden): ")
            else:
                key = sys.stdin.readline()
        except EOFError:
            key = ""
    key = (key or "").strip()
    if not key:
        raise CliError("CLI_KEY_MISSING", "No API key was given.",
                       "Pass it after `--with-key`, or create one at https://www.akkrudata.ai/dashboard/api-keys.")
    status, reply = _balance(client, {"X-API-Key": key})
    if not reply.get("ok"):
        error = reply.get("error") or {}
        if str(error.get("code", "")).startswith("AUTH_API_KEY"):
            error["hint"] = "Check the key, or create one at https://www.akkrudata.ai/dashboard/api-keys."
        return reply
    old = saved_credentials()
    write_json(credentials_path(), {"type": "key", "api_key": key}, private=True)
    revoke(client, old)
    return {"ok": True, "data": {"login": "key", "key": mask(key), "credentials_file": str(credentials_path()),
                                 "credits_balance": (reply.get("data") or {}).get("credits_balance")}}


# ---------------------------------------------------------------------------
# Browser
# ---------------------------------------------------------------------------

def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _endpoints(client: httpx.Client) -> dict[str, Any]:
    url = (definitions().get("login") or {}).get("oauth_metadata_url")
    if not url:
        raise CliError("CLI_BROWSER_LOGIN_UNAVAILABLE", "Browser sign-in is not available.",
                       "Use `akkru auth login --with-key`.")
    try:
        response = client.get(url)
    except httpx.HTTPError as exc:
        raise network_error(exc) from None
    try:
        meta = response.json() if response.status_code == 200 else None
    except ValueError:
        meta = None
    if not isinstance(meta, dict) or not all(meta.get(k) for k in ("registration_endpoint", "authorization_endpoint",
                                                                   "token_endpoint")):
        raise CliError("CLI_LOGIN_FAILED", f"The sign-in could not start (HTTP {response.status_code}).",
                       "Try again shortly.")
    return meta


def open_browser(url: str) -> None:
    try:
        webbrowser.open(url)
    except Exception:  # noqa: BLE001 — the address is printed either way
        pass


def start_browser_login(client: httpx.Client) -> dict[str, Any]:
    """Register a new client and prepare the sign-in address; nothing waits yet."""
    meta = _endpoints(client)
    port = _free_port()
    redirect_uri = f"http://127.0.0.1:{port}/callback"
    try:
        response = client.post(meta["registration_endpoint"], json={
            "client_name": CLIENT_NAME,
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "scope": SCOPE,
        })
    except httpx.HTTPError as exc:
        raise network_error(exc) from None
    try:
        registered = response.json() if response.status_code in (200, 201) else None
    except ValueError:
        registered = None
    if not isinstance(registered, dict) or not registered.get("client_id"):
        raise CliError("CLI_LOGIN_FAILED", f"The sign-in could not start (HTTP {response.status_code}).",
                       "Try again shortly.")
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(24)
    url = meta["authorization_endpoint"] + "?" + urlencode({
        "response_type": "code",
        "client_id": registered["client_id"],
        "redirect_uri": redirect_uri,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
        "scope": SCOPE,
    })
    pending = {
        "port": port, "redirect_uri": redirect_uri, "state": state, "verifier": verifier,
        "client_id": registered["client_id"], "client_secret": registered.get("client_secret"),
        "token_endpoint": meta["token_endpoint"], "revocation_endpoint": meta.get("revocation_endpoint"),
        "url": url, "expires_at": time.time() + WAIT_SECONDS,
    }
    return pending


class _Callback(BaseHTTPRequestHandler):
    result: dict[str, str] = {}
    state: str = ""
    timeout = 10   # seconds a connection may sit idle

    def do_GET(self) -> None:  # noqa: N802 — http.server's name
        parsed = urlparse(self.path)
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        if parsed.path != "/callback" or query.get("state") != type(self).state:
            self.send_response(404)
            self.end_headers()
            return
        type(self).result = query
        done = "code" in query
        body = ("<h3>Approved. You can close this tab.</h3>" if done else
                "<h3>The sign-in was not completed. Run <code>akkru auth login</code> again.</h3>").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        pass


def finish_browser_login(client: httpx.Client, pending: dict[str, Any],
                         on_ready: Callable[[], None] | None = None,
                         still_wanted: Callable[[], bool] | None = None) -> dict[str, Any]:
    """Wait for the browser to come back to the local callback, then exchange the code.
    ``on_ready`` runs once the callback is listening (to open the browser); ``still_wanted``,
    asked before the exchange, drops a sign-in that was given up meanwhile (signed out, or
    another sign-in started)."""
    _Callback.result = {}
    _Callback.state = pending["state"]
    try:
        server = HTTPServer(("127.0.0.1", pending["port"]), _Callback)
    except OSError:
        raise CliError("CLI_LOGIN_FAILED", "The local sign-in port is in use.", _AGAIN)
    server.timeout = 1.0
    if on_ready is not None:
        on_ready()
    with server:
        while not _Callback.result and time.time() < pending["expires_at"]:
            server.handle_request()
    query = _Callback.result
    if not query:
        raise CliError("CLI_LOGIN_TIMEOUT", "The sign-in did not complete within 5 minutes.", _AGAIN)
    if "code" not in query:
        raise CliError("CLI_LOGIN_FAILED", "The sign-in was denied or did not complete.", _AGAIN)
    if still_wanted is not None and not still_wanted():
        raise CliError("CLI_LOGIN_FAILED", "The sign-in was given up.", _AGAIN)
    form = {"grant_type": "authorization_code", "code": query["code"], "redirect_uri": pending["redirect_uri"],
            "client_id": pending["client_id"], "code_verifier": pending["verifier"]}
    if pending.get("client_secret"):
        form["client_secret"] = pending["client_secret"]
    try:
        response = client.post(pending["token_endpoint"], data=form)
    except httpx.HTTPError as exc:
        raise network_error(exc) from None
    try:
        tokens = response.json() if response.status_code == 200 else None
    except ValueError:
        tokens = None
    if not isinstance(tokens, dict) or not tokens.get("access_token") or not tokens.get("refresh_token"):
        raise CliError("CLI_LOGIN_FAILED", f"The sign-in could not finish (HTTP {response.status_code}).", _AGAIN)
    old = saved_credentials()
    write_json(credentials_path(), {
        "type": "browser", "client_id": pending["client_id"], "client_secret": pending.get("client_secret"),
        "access_token": tokens["access_token"], "refresh_token": tokens["refresh_token"],
        "expires_at": int(time.time()) + int(tokens.get("expires_in", 3600)),
        "token_endpoint": pending["token_endpoint"], "revocation_endpoint": pending.get("revocation_endpoint"),
    }, private=True)
    revoke(client, old)
    return {"ok": True, "data": {"login": "browser", "credentials_file": str(credentials_path())}}


def wait_in_background(pending: dict[str, Any]) -> None:
    """Hand the wait to a detached process that outlives this command."""
    write_json(_pending_path(), pending, private=True)
    # -P: modules come from the installed package, never from the folder the command ran in
    args = [sys.executable, "-P", "-m", "akkru", "auth", "_wait"]
    options: dict[str, Any] = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
                               "stderr": subprocess.DEVNULL, "close_fds": True, "cwd": str(config_dir())}
    if os.name == "nt":
        options["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        options["start_new_session"] = True
    subprocess.Popen(args, **options)


def background_wait(client: httpx.Client) -> None:
    """The detached process: wait for the callback the pending sign-in expects."""
    pending = read_json(_pending_path())
    if not pending:
        return
    def still_wanted() -> bool:
        return (read_json(_pending_path()) or {}).get("state") == pending.get("state")

    try:
        finish_browser_login(client, pending, still_wanted=still_wanted)
    except CliError:
        pass
    finally:
        if (read_json(_pending_path()) or {}).get("state") == pending.get("state"):
            _pending_path().unlink(missing_ok=True)


def pending_login() -> dict[str, Any] | None:
    pending = read_json(_pending_path())
    if pending and pending.get("expires_at", 0) > time.time():
        return pending
    return None


# ---------------------------------------------------------------------------
# Status and sign-out
# ---------------------------------------------------------------------------

def status(client: httpx.Client) -> dict[str, Any]:
    key = env_key()
    saved = saved_credentials()
    if not key and not saved:
        pending = pending_login()
        if pending:
            raise CliError("CLI_SIGN_IN_PENDING", "Waiting for the sign-in to be approved in the browser.",
                           f"Open {pending['url']} and click Authorize, then run `akkru auth status` again.")
        raise CliError("CLI_NOT_SIGNED_IN", "Not signed in.", SIGN_IN_HINT)
    _, source = auth_headers(client)
    data: dict[str, Any] = {"login": source}
    if source == "environment":
        data["key"] = mask(key)
        data["note"] = "`AKKRU_API_KEY` is set and is used instead of any saved sign-in."
    elif source == "key":
        data["key"] = mask(saved["api_key"])
    if source != "environment":
        data["credentials_file"] = str(credentials_path())
    _, reply = call_tool(client, "account", "balance", {}, {})
    if not reply.get("ok"):
        return reply
    data["credits_balance"] = (reply.get("data") or {}).get("credits_balance")
    return {"ok": True, "data": data}


def logout(client: httpx.Client) -> dict[str, Any]:
    saved = saved_credentials()
    revoke(client, saved)
    credentials_path().unlink(missing_ok=True)
    _pending_path().unlink(missing_ok=True)
    data: dict[str, Any] = {"signed_out": saved is not None}
    if env_key():
        data["note"] = "`AKKRU_API_KEY` is still set and is still used."
    return {"ok": True, "data": data}
