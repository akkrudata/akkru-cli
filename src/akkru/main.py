"""The ``akkru`` command line.

``akkru <tool> <action> [--flag value ...] [--json JSON]`` sends one tool call to the API, which
reads the flags by the action's parameters and answers with what is printed:
``{"ok": true, "data": ...}`` or ``{"ok": false, "error": {...}}``; a call the API would refuse for
what the tool definitions say (a name, a flag, a value) is refused here first (``akkru.checks``).
``--pages N`` repeats the call page by page, paced under the action's per-minute limit. The rest
is signing in, help, setup and uninstall.

The tool definitions are read from the copy on this machine. It is downloaded by ``akkru setup``,
and again when a command starts and the copy is 24 hours old or from another version of the CLI;
never otherwise.

Exit codes: 0 success; 1 the API returned an error; 2 the command was wrong or failed on this
machine; 3 a multi-page run stopped early; 4 sign-in needed.
"""
from __future__ import annotations

import json
import math
import os
import shutil
import stat
import sys
import time
from importlib import resources
from pathlib import Path
from typing import Any

import httpx

from akkru import __version__, checks, client, login
from akkru.client import CliError

EXIT_OK, EXIT_API, EXIT_USAGE, EXIT_PARTIAL, EXIT_SIGN_IN = 0, 1, 2, 3, 4

# A multi-page run uses this share of the action's per-minute limit; on a 429 it waits and tries
# the same page again, a few times.
PACE = 0.8
RATE_LIMIT_WAIT = 60
RATE_LIMIT_RETRIES = 3
SKILL_NAME = "akkrudata"
REMOVE_PACKAGE = ("Remove the package with `pipx uninstall akkru`, `uv tool uninstall akkru` or "
                  "`pip uninstall akkru`.")

TOP_HELP = """\
akkru: AkkruData from the command line. Financial statements, facts, metrics, insider and
institutional holdings, major holders (13D/G) and corporate events from regulatory filings.

Usage:
  akkru <tool> <action> [--flag value ...] [--json JSON]
  akkru <tool> --help             the tool's actions and their prices
  akkru <tool> <action> --help    the action's flags and an example
  akkru schema <tool>.<action>    every parameter of an action, as JSON Schema
  akkru help actions              every action of every tool
  akkru help agent                how an AI agent should use akkru
{tools}
Sign-in:
  akkru auth login                sign in with the browser
  akkru auth login --with-key     sign in with an API key (or set `AKKRU_API_KEY`)
  akkru auth status               how this machine is signed in, and the credits left
  akkru auth logout               sign out
  akkru setup                     install the AkkruData skill for Claude Code and Codex, and sign in
  akkru uninstall                 sign out and remove the skill and every file akkru saved (with `--yes`)

Options of a tool action:
  --json JSON|@FILE|-             parameters as a JSON object (lists and objects go here)
  --pages N                       fetch up to N pages in one run; beyond the first page it needs `--yes`
  --yes                           go ahead with a multi-page run (every page is charged)
  --detail full|light|minimal     response detail, same price at every level
{limits}
Output is JSON.
"""

# What `akkru setup` says next; how to reload or install a skill is the agent's to know.
_SKILL_INSTALLED = "Skill installed. Ask your agent to reload the akkrudata skill."
_SKILL_NOT_INSTALLED = "Skill not installed. Ask your agent to help you install the akkrudata skill."


def usage(message: str, hint: str | None = None) -> CliError:
    return CliError("CLI_USAGE", message, hint)


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def emit(value: Any) -> None:
    if client.is_terminal(sys.stdout):
        text = json.dumps(value, ensure_ascii=False, indent=2)
    else:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    sys.stdout.write(text + "\n")


def note(text: str) -> None:
    sys.stderr.write(text + "\n")


def exit_code(reply: dict[str, Any]) -> int:
    if reply.get("ok"):
        return EXIT_OK
    error = reply.get("error") or {}
    if error.get("code") in client.SIGN_IN_CODES:
        return EXIT_SIGN_IN
    if error.get("source") == "api" or error.get("code") == "CLI_NETWORK_ERROR":
        return EXIT_API
    return EXIT_USAGE


def print_reply(reply: dict[str, Any]) -> int:
    hint = reply.pop("hint", None) if reply.get("ok") else None
    emit(reply)
    if hint:
        note(hint)
    return exit_code(reply)


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

_NO_VALUE = {"yes", "help", "no-browser"}


def parse_options(tokens: list[str]) -> tuple[list[str], dict[str, str | bool]]:
    """Positional words, and ``--name value`` / ``--name=value`` / ``--name`` options (the last
    one means true; ``--yes`` and ``--help`` never take a value)."""
    positional: list[str] = []
    options: dict[str, str | bool] = {}
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if token in ("-h", "--help"):
            name, value = "help", True
        elif token.startswith("--") and len(token) > 2:
            name, eq, text = token[2:].partition("=")
            value = text if eq else True
            if not eq and name not in _NO_VALUE and i + 1 < len(tokens) and not tokens[i + 1].startswith("--"):
                value = tokens[i + 1]
                i += 1
        else:
            positional.append(token)
            i += 1
            continue
        if name in options:
            raise usage(f"`--{name}` is given twice.")
        options[name] = value
        i += 1
    return positional, options


def _unexpected(word: str, hint: str | None = None) -> CliError:
    return usage(f"Unexpected argument: {json.dumps(word, ensure_ascii=False)}.", hint)


def _decode(data: bytes, source: str) -> str:
    """A file's or standard input's text: UTF-8 (with or without a byte order mark), or UTF-16
    with one (what Windows PowerShell writes)."""
    try:
        if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
            return data.decode("utf-16")
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise usage(f"{source} is not UTF-8 or UTF-16 text.") from None


def _finite(text: str) -> float:
    number = float(text)
    if not math.isfinite(number):
        raise ValueError(f"{text} is too large")
    return number


def _no_constant(name: str) -> Any:
    raise ValueError(f"{name} is not allowed")


def load_json(value: str | bool | None) -> dict[str, Any]:
    """``--json``: a JSON object written out, ``@file``, or ``-`` for standard input."""
    if value is None:
        return {}
    if value is True:
        raise usage("`--json` needs a value: a JSON object, `@FILE` or `-`.")
    text = value
    if value == "-":
        if sys.stdin is None:
            raise usage("`--json -` needs standard input.")
        text = _decode(sys.stdin.buffer.read(), "Standard input")
    elif value.startswith("@"):
        try:
            text = _decode(Path(value[1:]).expanduser().read_bytes(), value[1:])
        except OSError as exc:
            raise usage(f"Cannot read {value[1:]}: {exc.strerror}.") from None
    try:
        parsed = json.loads(text, parse_constant=_no_constant, parse_float=_finite)
    except ValueError as exc:
        raise usage(f"`--json` is not valid JSON: {exc}.") from None
    except RecursionError:
        raise usage("`--json` is nested too deeply.") from None
    if not isinstance(parsed, dict):
        raise usage("`--json` must be a JSON object, e.g. `{\"ticker\": \"AAPL\"}`.")
    try:
        json.dumps(parsed, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        raise usage("`--json` has text that is not valid Unicode.") from None
    return parsed


def _positive(name: str, value: Any) -> int:
    if value is True:
        raise usage(f"`--{name}` needs a value.")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise usage(f"`--{name}` must be a whole number.") from None
    if number < 1:
        raise usage(f"`--{name}` must be 1 or more.")
    return number


# ---------------------------------------------------------------------------
# Tool calls
# ---------------------------------------------------------------------------

def tool_command(http: httpx.Client, argv: list[str]) -> int:
    tool, rest = argv[0], argv[1:]
    action = rest[0] if rest and not rest[0].startswith("-") else None
    positional, options = parse_options(rest[1:] if action else rest)
    if positional:
        raise _unexpected(positional[0], f"Run `akkru {tool} --help`.")
    defs, found, act = client.lookup(tool, action)
    if act is None or options.get("help"):
        print((act or found)["help"])
        return EXIT_OK
    params = load_json(options.pop("json", None))
    pages = options.pop("pages", None)
    yes = options.pop("yes", False) is True
    checks.check(found, act, params, options)
    if pages is None:
        _, reply = client.call_tool(http, tool, action, params, options)
        return print_reply(reply)
    return paged(http, defs, found, act, params, options, _positive("pages", pages), yes)


def _take(params: dict[str, Any], flags: dict[str, Any], name: str) -> Any:
    """A paging parameter given in --json or as a flag (with a hyphen or an underscore)."""
    for key in (name, name.replace("_", "-")):
        if key in flags:
            return flags.pop(key)
    return params.pop(name, None)


def paged(http: httpx.Client, defs: dict[str, Any], found: dict[str, Any], act: dict[str, Any],
          params: dict[str, Any], flags: dict[str, Any], count: int, yes: bool) -> int:
    tool, action = found["name"], act["name"]
    if count == 1 and "page_size_max" not in act:
        # one page is a plain call
        _, reply = client.call_tool(http, tool, action, params, flags)
        return print_reply(reply)
    command = f"akkru {tool} {action}"
    if "page_size_max" not in act:
        raise usage(f"`{command}` returns no pages, so `--pages` does not apply.")
    limit = int(defs.get("pages_max", 2000))
    if count > limit:
        raise usage(f"`--pages` can be at most {limit:,}.")
    page = _positive("page", _take(params, flags, "page") or 1)
    size = _take(params, flags, "page_size")
    params["page_size"] = _positive("page-size", size) if size is not None else act["page_size_max"]
    interval = 60.0 / (PACE * act["per_minute"]) if act.get("per_minute") else 0.0

    results: list[Any] = []
    hints: list[str] = []
    next_page: int | None = page
    warning: str | None = None
    stopped: dict[str, Any] | None = None
    last_start = 0.0
    try:
        for _ in range(count):
            params["page"] = next_page
            retries = 0
            while True:
                wait = last_start + interval - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
                last_start = time.monotonic()
                try:
                    _, reply = client.call_tool(http, tool, action, params, flags)
                except CliError as exc:
                    reply = {"ok": False, "error": exc.payload()}
                error = reply.get("error") or {}
                if not reply.get("ok") and error.get("code") == "RATE_LIMIT_EXCEEDED" and retries < RATE_LIMIT_RETRIES:
                    retries += 1
                    time.sleep(RATE_LIMIT_WAIT)
                    continue
                break
            if not reply.get("ok"):
                if not results:
                    return print_reply(reply)
                stopped = reply["error"]
                break
            data = reply.get("data")
            results.append(data)
            if reply.get("hint") and reply["hint"] not in hints:
                hints.append(reply["hint"])
            next_page = data.get("next_page") if isinstance(data, dict) else None
            if not next_page:
                break
            if not yes and count > 1:
                warning = (f"Only page {page} was fetched. Add `--yes` to fetch up to {count:,} pages; every page "
                           f"is charged. To go on from here instead, run the same command with "
                           f"`--page {next_page} --pages {count - 1:,} --yes`.")
                break
    except KeyboardInterrupt:
        if not results:
            raise
        stopped = {"source": "cli", "code": "CLI_INTERRUPTED", "message": "Stopped with Ctrl+C."}
    if stopped is not None:
        remaining = count - len(results)
        warning = (f"Stopped at page {next_page} after {len(results):,} pages: {stopped.get('message', '')} "
                   f"To go on, run the same command with `--page {next_page} --pages {remaining:,} --yes`.")
    out: dict[str, Any] = {"ok": True, "data": results, "next_page": next_page}
    if warning:
        out["warning"] = warning
    if stopped is not None:
        out["error"] = stopped
    emit(out)
    for hint in hints:
        note(hint)
    return EXIT_PARTIAL if stopped is not None else EXIT_OK


# ---------------------------------------------------------------------------
# Help, schema, sign-in
# ---------------------------------------------------------------------------

def _limits_help(limits: dict[str, Any]) -> str:
    lines = []
    if limits.get("tool_calls_per_minute"):
        lines.append(f"  {limits['tool_calls_per_minute']} tool calls a minute per account, all tools together; "
                     "each action's limit is in its `--help`")
    if limits.get("definitions_per_minute"):
        lines.append(f"  {limits['definitions_per_minute']} downloads of the tool definitions a minute")
    return "\nLimits:\n" + "".join(f"{line}\n" for line in lines) if lines else ""


def top_help(http: httpx.Client) -> int:
    limits = ""
    try:
        defs = client.definitions()
        tools = defs["tools"]
        width = max(len(t["name"]) for t in tools)
        listing = "\nTools:\n" + "".join(f"  {t['name'].ljust(width)}  {t['title']}\n" for t in tools)
        limits = _limits_help(defs.get("limits") or {})
    except CliError as exc:
        listing = f"\nTools: {exc.message} {exc.hint}\n"
    print(TOP_HELP.format(tools=listing, limits=limits), end="")
    return EXIT_OK


def help_command(http: httpx.Client, args: list[str]) -> int:
    topic = args[0] if args else None
    if topic is None:
        return top_help(http)
    if topic == "agent":
        print(client.definitions()["agent_help"], end="")
        return EXIT_OK
    if topic == "actions":
        lines = []
        for tool in client.definitions()["tools"]:
            for action in tool["actions"]:
                lines.append((f"akkru {tool['name']} {action['name']}", action["summary"]))
        width = max(len(c) for c, _ in lines)
        print("\n".join(f"{c.ljust(width)}  {s}" for c, s in lines))
        return EXIT_OK
    raise usage(f"There is no help topic {json.dumps(topic, ensure_ascii=False)}.",
                "Use `akkru help actions` or `akkru help agent`.")


def schema_command(http: httpx.Client, args: list[str]) -> int:
    if len(args) != 1 or "." not in args[0]:
        raise usage("Give the action as `<tool>.<action>`, e.g. `akkru schema facts.get`.")
    tool, action = args[0].split(".", 1)
    _, _, act = client.lookup(tool, action)
    emit({"ok": True, "data": act["schema"]})
    return EXIT_OK


def sign_in_with_browser(http: httpx.Client, open_browser: bool) -> dict[str, Any]:
    """In a terminal, wait here for the approval; otherwise (an agent) leave the wait to a
    background process and return the address at once."""
    pending = login.start_browser_login(http)
    if client.is_terminal(sys.stdout):
        def ready() -> None:
            if open_browser:
                login.open_browser(pending["url"])
            note("Sign in to AkkruData in the browser and click Authorize. If the browser did not open, go to:\n"
                 f"{pending['url']}\nWaiting up to 5 minutes...")
        return login.finish_browser_login(http, pending, on_ready=ready)
    login.wait_in_background(pending)
    if open_browser:
        login.open_browser(pending["url"])
    return {"ok": True, "data": {
        "login": "waiting",
        "url": pending["url"],
        "next": "Ask the user to open the address, sign in and click Authorize; then run `akkru auth status`.",
    }}


def auth_command(http: httpx.Client, args: list[str]) -> int:
    sub = args[0] if args else None
    positional, options = parse_options(args[1:])
    if sub == "login":
        if positional:
            raise _unexpected(positional[0])
        if "with-key" in options:
            key = options["with-key"]
            return print_reply(login.login_with_key(http, key if isinstance(key, str) else None))
        return print_reply(sign_in_with_browser(http, open_browser=not options.get("no-browser")))
    if sub == "status":
        return print_reply(login.status(http))
    if sub == "logout":
        return print_reply(login.logout(http))
    if sub == "_wait":
        login.background_wait(http)
        return EXIT_OK
    raise usage("Use `akkru auth login`, `akkru auth status` or `akkru auth logout`.")


# ---------------------------------------------------------------------------
# Setup and uninstall
# ---------------------------------------------------------------------------

def _agents() -> list[tuple[str, Path, Path]]:
    """Each agent the skill is for: its name, the folder whose presence means it is installed,
    and its skills folder. Claude Code: ``CLAUDE_CONFIG_DIR`` or ``~/.claude``, skills inside it.
    Codex: ``CODEX_HOME`` or ``~/.codex``, skills in ``~/.agents/skills``."""
    home = Path.home()
    claude = Path((os.environ.get("CLAUDE_CONFIG_DIR") or "").strip() or home / ".claude").expanduser()
    codex = Path((os.environ.get("CODEX_HOME") or "").strip() or home / ".codex").expanduser()
    return [("Claude Code", claude, claude / "skills"), ("Codex", codex, home / ".agents" / "skills")]


def setup_command(http: httpx.Client, args: list[str]) -> int:
    """Download the tool definitions, install the skill for each agent found on this machine, then
    show the sign-in (signing in with the browser when there is none)."""
    positional, options = parse_options(args)
    if positional:
        raise _unexpected(positional[0])
    unknown = sorted(set(options) - {"no-browser"})
    if unknown:
        raise usage(f"Unknown option `--{unknown[0]}`.", "Run `akkru --help`.")
    try:
        client.download_definitions(http)
    except OSError as exc:
        raise usage(f"Cannot save the tool definitions in {client.config_dir()}: {exc.strerror}.") from None
    source = resources.files("akkru").joinpath("skill", "SKILL.md")
    text = source.read_text(encoding="utf-8")
    installed: list[str] = []
    for _, marker, skills in _agents():
        if not marker.is_dir():
            continue
        folder = skills / SKILL_NAME
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "SKILL.md").write_text(text, encoding="utf-8", newline="\n")   # the file as shipped
        installed.append(str(folder / "SKILL.md"))
    skill = {"installed": installed, "note": _SKILL_INSTALLED if installed else _SKILL_NOT_INSTALLED}
    try:
        reply = login.status(http)
    except CliError as exc:
        if exc.code != "CLI_NOT_SIGNED_IN":
            raise
        reply = sign_in_with_browser(http, open_browser=not options.get("no-browser"))
    if reply.get("ok"):
        reply["data"] = {"skill": skill, **reply["data"]}
    else:
        reply["skill"] = skill
    return print_reply(reply)


# The files akkru writes in its folder (``write_json`` leaves ``<name>.<pid>.tmp`` only when cut off).
_SAVED_FILES = ("credentials.json", "credentials.lock", "pending-login.json", "tools.json", "update.json")


def _is_link(path: Path) -> bool:
    """A symbolic link, or on Windows a junction (both are reparse points)."""
    if path.is_symlink():
        return True
    try:
        return bool(os.lstat(path).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    except (OSError, AttributeError):
        return False


# A key each of akkru's JSON files has, so a file of the same name that akkru did not write stays.
_SAVED_FILE_KEYS = {"credentials.json": "type", "pending-login.json": "state", "tools.json": "definitions",
                    "update.json": "checked_at"}


def _ours(path: Path) -> bool:
    key = _SAVED_FILE_KEYS.get(path.name)
    return key is None or key in (client.read_json(path) or {})


def _saved_paths() -> list[Path]:
    """Everything akkru put on this machine: its own files (not the folder, which may be one the
    user named with ``AKKRU_CONFIG_DIR``) and the skill's folder for each agent, found or not."""
    folder = client.config_dir()
    paths = [folder / name for name in _SAVED_FILES if (folder / name).exists() and _ours(folder / name)]
    if folder.is_dir():
        paths += sorted(p for name in _SAVED_FILES for p in folder.glob(f"{name}.*.tmp"))
    for _, _, skills in _agents():
        skill = skills / SKILL_NAME
        if skill.exists() or _is_link(skill):
            paths.append(skill)
    return paths


def _remove(path: Path) -> None:
    if _is_link(path):
        try:
            path.unlink()
        except OSError:
            os.rmdir(path)   # a junction on Windows
    elif path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def uninstall_command(http: httpx.Client, args: list[str]) -> int:
    """Sign out and remove the skill and akkru's files, so a reinstall starts clean. Without
    ``--yes`` it only lists them."""
    positional, options = parse_options(args)
    if positional:
        raise _unexpected(positional[0])
    paths = _saved_paths()
    if options.get("yes") is not True:
        data: dict[str, Any] = {"remove": [str(p) for p in paths], "next": REMOVE_PACKAGE}
        reply: dict[str, Any] = {"ok": True, "data": data}
        if paths:
            reply["warning"] = ("Nothing was removed. Run `akkru uninstall --yes` to sign out and remove these; "
                                "then remove the package.")
        emit(reply)
        return EXIT_OK
    login.revoke(http, client.saved_credentials())
    removed = []
    for path in paths:
        if path.exists() or _is_link(path):
            _remove(path)
            removed.append(str(path))
    try:
        client.config_dir().rmdir()   # only when nothing else is in it
    except OSError:
        pass
    data = {"removed": removed, "next": REMOVE_PACKAGE}
    if client.env_key():
        data["note"] = "`AKKRU_API_KEY` is still set in the environment."
    emit({"ok": True, "data": data})
    return EXIT_OK


def run(argv: list[str]) -> int:
    with client.http() as http:
        # every start renews the tool definitions when due, but setup's (it downloads them),
        # uninstall's and the background sign-in's
        if argv[:1] not in (["setup"], ["uninstall"]) and argv[:2] != ["auth", "_wait"]:
            failed = client.refresh_definitions(http)
            if failed:
                note(failed)
        command = argv[0] if argv else None
        # these commands' help is the overview, which lists them; asking it never runs them
        if command in (None, "-h", "--help") or (
                command in ("help", "schema", "auth", "setup", "uninstall") and {"-h", "--help"} & set(argv[1:])):
            return top_help(http)
        if command in ("-V", "--version"):
            print(f"akkru {__version__}")
            return EXIT_OK
        if command == "help":
            return help_command(http, argv[1:])
        if command == "schema":
            return schema_command(http, argv[1:])
        if command == "auth":
            return auth_command(http, argv[1:])
        if command == "setup":
            return setup_command(http, argv[1:])
        if command == "uninstall":
            return uninstall_command(http, argv[1:])
        if command.startswith("-"):
            raise usage(f"Unknown option `{command}`.", "Run `akkru --help`.")
        return tool_command(http, argv)


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    for stream in (sys.stdout, sys.stderr):
        if not client.is_terminal(stream) and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    # no version check in the background sign-in process, nor while removing akkru's files
    check_update = argv[:2] != ["auth", "_wait"] and argv[:1] != ["uninstall"]
    if check_update:
        client.start_update_check()
    try:
        code = run(argv)
    except CliError as exc:
        reply = {"ok": False, "error": exc.payload()}
        emit(reply)
        code = exit_code(reply)
    except KeyboardInterrupt:
        code = EXIT_USAGE
    except BrokenPipeError:
        # the reader stopped reading (`| head`); nothing more can be written to it
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
        code = EXIT_OK
    except Exception as exc:  # noqa: BLE001 — printed as an error object, never a traceback
        reply = {"ok": False, "error": {"source": "cli", "code": "CLI_INTERNAL_ERROR",
                                        "message": f"akkru failed unexpectedly: {exc.__class__.__name__}."}}
        emit(reply)
        code = EXIT_USAGE
    if check_update:
        latest = client.newer_version()
        if latest:
            note(f"akkru {latest} is available (this is {__version__}). Upgrade with `pipx upgrade akkru`, "
                 "`uv tool upgrade akkru` or `pip install -U akkru`, then run `akkru setup` to update the skill.")
    sys.exit(code)
