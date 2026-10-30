"""Talking to the AkkruData API: where it is, which credentials to send, the saved sign-in, the
tool definitions kept on this machine, and the new-version check.

Everything about the tools themselves (their actions, parameters, help and limits) comes from the
API's tool definitions; this package only carries a command line to them. In every message a
command, a flag or an environment variable is written in backticks.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import httpx

from akkru import __version__

# The only API this command line talks to.
API_URL = "https://api.akkrudata.ai/api/v1"
USER_AGENT = f"akkru-cli/{__version__}"
# Saved tool definitions older than this (the saved file's date, not by calendar day) are
# downloaded again when a command starts.
DEFINITIONS_MAX_AGE = 24 * 3600
UPDATE_CHECK_INTERVAL = 24 * 3600
PYPI_URL = "https://pypi.org/pypi/akkru/json"
# A browser sign-in's access token is refreshed this many seconds before it expires.
REFRESH_MARGIN = 60
# Seconds allowed for a token refresh, and for the definitions download when a command starts.
REFRESH_TIMEOUT = 20.0

# The API's hint for the sign-in codes, used for this machine's own as well.
SIGN_IN_HINT = "Run `akkru auth login` to sign in."
# Error codes that mean the saved sign-in or key no longer works.
SIGN_IN_CODES = frozenset({
    "AUTH_API_KEY_MISSING", "AUTH_API_KEY_INVALID", "AUTH_API_KEY_EXPIRED", "AUTH_API_KEY_INACTIVE",
    "AUTH_MCP_CLIENT_REVOKED", "CLI_NOT_SIGNED_IN", "CLI_SIGN_IN_EXPIRED", "CLI_SIGN_IN_PENDING",
})


class CliError(Exception):
    """A failure on this machine (``source`` ``cli``), printed as the command's error. ``fields``
    are keys an agent reads, as in the API's errors (``params``, ``accepted``)."""

    def __init__(self, code: str, message: str, hint: str | None = None, **fields: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.fields = fields

    def payload(self) -> dict[str, Any]:
        error: dict[str, Any] = {"source": "cli", "code": self.code, "message": self.message, **self.fields}
        if self.hint:
            error["hint"] = self.hint
        return error


def value_text(value: Any) -> str:
    """A value quoted in a message, as the API quotes one."""
    text = json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= 80 else text[:80] + "..."


# The API's own error for an unknown tool or action, given here from the saved definitions.
_USE_ACCEPTED = "Use one of the values in accepted."


def unknown_tool(defs: dict[str, Any], tool: str) -> CliError:
    return CliError("TOOL_UNKNOWN", f"There is no tool {value_text(tool)}.", _USE_ACCEPTED,
                    accepted=[t["name"] for t in defs.get("tools", [])])


def unknown_action(found: dict[str, Any], action: str) -> CliError:
    return CliError("TOOL_PARAM_INVALID", f"Invalid value for action: {value_text(action)}.", _USE_ACCEPTED,
                    params=["action"], accepted=[a["name"] for a in found["actions"]])


def is_terminal(stream: Any) -> bool:
    """Whether a person can read or type at ``stream``. On Windows the null device that tools
    attach when they discard a stream also reports ``isatty()``, so the console is asked."""
    try:
        if not stream.isatty():
            return False
        if os.name != "nt":
            return True
        import ctypes
        import msvcrt

        mode = ctypes.c_uint32()
        return bool(ctypes.windll.kernel32.GetConsoleMode(msvcrt.get_osfhandle(stream.fileno()), ctypes.byref(mode)))
    except (AttributeError, OSError, ValueError):
        return False


def env_key() -> str:
    """``AKKRU_API_KEY``, which comes before any saved sign-in."""
    return (os.environ.get("AKKRU_API_KEY") or "").strip()


def config_dir() -> Path:
    custom = (os.environ.get("AKKRU_CONFIG_DIR") or "").strip()
    return Path(custom).expanduser() if custom else Path.home() / ".akkru"


def credentials_path() -> Path:
    return config_dir() / "credentials.json"


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------

def read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def write_json(path: Path, value: dict[str, Any], *, private: bool = False) -> None:
    """Write through a temporary file, so a reader never sees half a file. ``private``: only the
    owner can read it from the moment it exists (macOS and Linux; on Windows the user's profile
    folder already is)."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600 if private else 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(value, indent=2))
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            # on Windows while another akkru command has the file open for a moment
            if attempt == 4:
                tmp.unlink(missing_ok=True)
                raise
            time.sleep(0.1)


class FileLock:
    """One process at a time refreshes the browser sign-in: two refreshes with the same refresh
    token would look like a stolen token to the server, which then disconnects the sign-in."""

    # longer than a refresh request may take (REFRESH_TIMEOUT), so a live holder is never stale
    STALE = 60.0

    def __init__(self, path: Path) -> None:
        self.path = path
        self.token = f"{os.getpid()}-{time.time_ns()}"

    def __enter__(self) -> "FileLock":
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        deadline = time.monotonic() + 20
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(self.token)
                return self
            except FileExistsError:
                try:
                    if time.time() - self.path.stat().st_mtime > self.STALE:
                        self.path.unlink(missing_ok=True)
                        continue
                except OSError:
                    continue
                if time.monotonic() > deadline:
                    raise CliError("CLI_LOCKED", f"Another akkru command is holding {self.path}.",
                                   f"Wait for it to finish, or delete {self.path}.")
                time.sleep(0.1)

    def __exit__(self, *exc: Any) -> None:
        try:
            if self.path.read_text(encoding="utf-8") == self.token:
                self.path.unlink(missing_ok=True)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def http() -> httpx.Client:
    return httpx.Client(headers={"User-Agent": USER_AGENT},
                        timeout=httpx.Timeout(120.0, connect=15.0), follow_redirects=False)


def network_error(exc: Exception) -> CliError:
    return CliError("CLI_NETWORK_ERROR", f"The request to {API_URL} failed: {exc.__class__.__name__}.",
                    "Check the network connection and try again.")


def parse_body(response: httpx.Response) -> dict[str, Any]:
    """The reply as ``{"ok": ...}``; any other answer (another layer's JSON error, or no JSON) as an
    API error with its HTTP status."""
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict) and isinstance(body.get("ok"), bool):
        return body
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, dict) and detail.get("error_code"):
        error = {"source": "api", "code": str(detail["error_code"]), "message": str(detail.get("message") or ""),
                 "status": response.status_code}
    elif body is None:
        error = {"source": "api", "code": "NON_JSON_RESPONSE", "status": response.status_code,
                 "message": "The API returned a response that is not JSON."}
    else:
        error = {"source": "api", "code": f"HTTP_{response.status_code}", "status": response.status_code,
                 "message": "The API returned an unexpected response."}
    return {"ok": False, "error": error}


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------

def saved_credentials() -> dict[str, Any] | None:
    return read_json(credentials_path())


def _refresh(client: httpx.Client, saved: dict[str, Any]) -> dict[str, Any]:
    """New tokens for a browser sign-in, under the file lock; reread first, in case another
    command refreshed while this one waited."""
    with FileLock(config_dir() / "credentials.lock"):
        current = saved_credentials() or {}
        if (current.get("type") == "browser" and current.get("refresh_token") != saved.get("refresh_token")
                and expires_at(current) - REFRESH_MARGIN > time.time()):
            return current
        form = {"grant_type": "refresh_token", "refresh_token": saved["refresh_token"],
                "client_id": saved["client_id"]}
        if saved.get("client_secret"):
            form["client_secret"] = saved["client_secret"]
        try:
            response = client.post(saved["token_endpoint"], data=form, timeout=REFRESH_TIMEOUT)
        except httpx.HTTPError as exc:
            raise network_error(exc) from None
        try:
            tokens = response.json() if response.status_code == 200 else None
        except ValueError:
            tokens = None
        if not isinstance(tokens, dict) or not tokens.get("access_token"):
            raise CliError("CLI_SIGN_IN_EXPIRED", "The browser sign-in has expired or was disconnected.", SIGN_IN_HINT)
        updated = {**saved, "access_token": tokens["access_token"],
                   "refresh_token": tokens.get("refresh_token", saved["refresh_token"]),
                   "expires_at": int(time.time()) + int(tokens.get("expires_in", 3600))}
        write_json(credentials_path(), updated, private=True)
        return updated


def expires_at(saved: dict[str, Any]) -> float:
    try:
        return float(saved.get("expires_at") or 0)
    except (TypeError, ValueError):
        return 0.0


def auth_headers(client: httpx.Client, *, force_refresh: bool = False) -> tuple[dict[str, str], str]:
    """The headers that sign a call, and where they came from (``environment``, ``key`` or
    ``browser``). ``AKKRU_API_KEY`` comes first, then the saved sign-in."""
    key = env_key()
    if key:
        return {"X-API-Key": key}, "environment"
    saved = saved_credentials()
    if saved and saved.get("type") == "key" and isinstance(saved.get("api_key"), str):
        return {"X-API-Key": saved["api_key"]}, "key"
    if not saved or saved.get("type") != "browser" or not saved.get("refresh_token"):
        raise CliError("CLI_NOT_SIGNED_IN", "Not signed in.", SIGN_IN_HINT)
    if force_refresh or not saved.get("access_token") or expires_at(saved) - REFRESH_MARGIN <= time.time():
        saved = _refresh(client, saved)
    return {"Authorization": f"Bearer {saved['access_token']}"}, "browser"


def call_tool(client: httpx.Client, tool: str, action: str, params: dict[str, Any],
              flags: dict[str, str | bool], *, headers: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
    """One tool call; returns the HTTP status and the reply (``{"ok": ...}``). A browser sign-in
    whose token the API no longer takes is refreshed and the call made once more."""
    body = {"action": action, "params": params, "flags": flags}
    url = f"{API_URL}/tools/{tool}"
    source = "given"
    if headers is None:
        headers, source = auth_headers(client)
    try:
        response = client.post(url, json=body, headers=headers)
        if response.status_code == 401 and source == "browser":
            headers, _ = auth_headers(client, force_refresh=True)
            response = client.post(url, json=body, headers=headers)
    except httpx.HTTPError as exc:
        raise network_error(exc) from None
    except (ValueError, UnicodeEncodeError):
        raise CliError("CLI_USAGE", "The parameters cannot be sent as JSON: a number is not finite, or some text "
                                    "is not valid Unicode.") from None
    reply = parse_body(response)
    error = reply.get("error") or {}
    if source == "environment" and str(error.get("code", "")).startswith("AUTH_API_KEY"):
        # the key in the environment is the one refused; signing in again would not change it
        error["hint"] = "Check the key in `AKKRU_API_KEY`."
    return response.status_code, reply


# ---------------------------------------------------------------------------
# Tool definitions
# ---------------------------------------------------------------------------

def _definitions_path() -> Path:
    return config_dir() / "tools.json"


def download_definitions(client: httpx.Client, timeout: float | None = None) -> dict[str, Any]:
    """Download the tool definitions and save them. Only ``akkru setup`` and
    ``refresh_definitions`` do this; every command reads the saved copy (``definitions``)."""
    try:
        response = client.get(f"{API_URL}/tools", **({"timeout": timeout} if timeout else {}))
    except httpx.HTTPError as exc:
        raise network_error(exc) from None
    try:
        value = response.json() if response.status_code == 200 else None
    except ValueError:
        value = None
    if not isinstance(value, dict) or not isinstance(value.get("tools"), list):
        raise CliError("CLI_DEFINITIONS_UNAVAILABLE",
                       f"Could not download the tool definitions (HTTP {response.status_code}).", "Try again shortly.")
    write_json(_definitions_path(), {"cli_version": __version__, "definitions": value})
    return value


def _saved_definitions() -> dict[str, Any] | None:
    saved = read_json(_definitions_path())
    if saved and isinstance(saved.get("definitions"), dict) and isinstance(saved["definitions"].get("tools"), list):
        return saved
    return None


def refresh_definitions(client: httpx.Client) -> str | None:
    """At the start of a command: download the definitions again when the saved file is
    ``DEFINITIONS_MAX_AGE`` old (its own date: when the last download was saved) or from another
    version of this CLI. Nothing is downloaded when there is no saved copy (``akkru setup`` saves
    the first). Returns a note when the download failed; the saved copy is used meanwhile."""
    saved = _saved_definitions()
    if saved is None:
        return None
    try:
        age = time.time() - _definitions_path().stat().st_mtime
    except OSError:
        return None
    if age < DEFINITIONS_MAX_AGE and saved.get("cli_version") == __version__:
        return None
    try:
        download_definitions(client, timeout=REFRESH_TIMEOUT)
    except (CliError, OSError, ValueError):
        return "The tool definitions could not be updated; if this keeps happening, reinstall akkru."
    return None


def definitions() -> dict[str, Any]:
    """The tool definitions saved on this machine; they are never downloaded on demand."""
    saved = _saved_definitions()
    if saved is None:
        raise CliError("CLI_DEFINITIONS_MISSING", "The tool definitions are missing on this machine.",
                       "Run `akkru setup`.")
    return saved["definitions"]


def find(defs: dict[str, Any], tool: str, action: str | None = None) -> tuple[dict | None, dict | None]:
    """The tool (named with hyphens or underscores) and the action in the definitions."""
    name = tool.replace("_", "-")
    found = next((t for t in defs.get("tools", []) if t["name"] == name), None)
    if found is None or action is None:
        return found, None
    return found, next((a for a in found["actions"] if a["name"] == action), None)


def lookup(tool: str, action: str | None = None) -> tuple[dict, dict, dict | None]:
    """The definitions, the tool and the action (when one is named), from the saved copy; a tool
    or action it does not have is refused with the API's own error."""
    defs = definitions()
    found, act = find(defs, tool, action)
    if found is None:
        raise unknown_tool(defs, tool)
    if action is not None and act is None:
        raise unknown_action(found, action)
    return defs, found, act


# ---------------------------------------------------------------------------
# New version
# ---------------------------------------------------------------------------

def _version_tuple(text: str) -> tuple[int, ...]:
    parts = []
    for piece in text.split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


def start_update_check() -> threading.Thread | None:
    """Ask PyPI for the newest version at most once a day, in the background; the answer is
    saved for ``newer_version``. Any failure is silent."""
    path = config_dir() / "update.json"
    checked = (read_json(path) or {}).get("checked_at")
    if isinstance(checked, (int, float)) and time.time() - checked < UPDATE_CHECK_INTERVAL:
        return None

    def check() -> None:
        latest = None
        try:
            with httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=5.0) as client:
                latest = str(client.get(PYPI_URL).json()["info"]["version"])
        except Exception:  # noqa: BLE001 — the check must never affect the command
            pass
        try:
            write_json(path, {"checked_at": time.time(), "latest": latest})
        except OSError:
            pass

    thread = threading.Thread(target=check, daemon=True)
    thread.start()
    return thread


def newer_version() -> str | None:
    latest = (read_json(config_dir() / "update.json") or {}).get("latest")
    if isinstance(latest, str) and _version_tuple(latest) > _version_tuple(__version__):
        return latest
    return None
