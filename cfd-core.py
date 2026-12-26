#!/usr/bin/env python3
"""
cfd-core.py - the whole cfd app, platform-neutral.

cfd.bat (Windows) and cfd.sh (Linux/WSL/macOS) are thin launchers: they
find Python 3, set CFD_LAUNCHER to their own path, and hand every argument
to this file. The launcher exists only because Windows PATH needs a .bat
and Linux needs an executable shebang - the logic lives here, once, so the
two platforms cannot drift apart.

The lock file is a claim on the folder, not a liveness probe. It is only
removed when the worker finishes normally or when the user runs
`cfd continue`. Never delete .cfd.lock without flushing its deferred lines
back to the queue - line 2+ of the lock IS the deferred list.

Env overrides:
  CFD_SMALL_DELAY        seconds between retries (default 10)
  CFD_WORKER_EXIT_DELAY  seconds to linger after the queue empties when the
                         worker has no window to keep open (default 5)
  CFD_TERMINAL           Linux only: command used to open the worker window
  CFD_WORKER_MODE        window | background | inline (default: window)
  CFD_ROUTE              auto | off | direct | <proxy url> (default: auto)
  CFD_PROBE_BYTES        bytes pulled per route when measuring (default 4 MiB)
  CFD_PROBE_TIMEOUT      seconds a single route probe may take (default 15)
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

SEP = "=" * 51
BAR = "-" * 51

LOCK_NAME = ".cfd.lock"
QUEUE_NAME = ".cfd.queue"
CURRENT_NAME = ".cfd.current"
LOG_NAME = ".cfd.log"
TMUX_NAME = ".cfd.tmux"   # detached worker's tmux session, for `cfd watch`
CACHE_NAME = ".cache"

SMALL_RETRIES = 3
BIG_RETRIES = 3

# A model split with gguf-split is name-00001-of-00004.gguf ... name-00004-of-00004.gguf.
SHARD_RE = re.compile(r"-(\d{5})(-of-)(\d{5})(?=\.gguf)", re.IGNORECASE)
MAX_SHARDS = 500

# Programs worth trying for the worker's own window on Linux, in
# preference order. Each entry is (program, needs_display, argv). The
# {wdir} token is replaced with the download folder and {pid} with the
# spawning process' id; {command} is replaced with the quoted worker
# command for the terminals that take it as one string (xfce4, mate) -
# every other entry gets `sh -c <command>` appended after the argv.
# tmux stays last because it needs no display server: it is the
# fallback for SSH sessions, headless boxes and WSL, where a window is
# impossible. The worker holds its own window open for a keypress, so
# every route below keeps its log readable.
TERMINALS = (
    # Ptyxis first: the GNOME Console fork by Hergert that does what
    # Console never will - accepts a command from the CLI - and it is the
    # look and feel GNOME users already have.
    ("ptyxis", True,
     ["ptyxis", "--new-window", "--working-directory", "{wdir}", "--"]),
    ("gnome-terminal", True,
     ["gnome-terminal", "--working-directory", "{wdir}", "--"]),
    ("konsole", True, ["konsole", "--cd", "{wdir}", "-e"]),
    ("alacritty", True, ["alacritty", "--working-directory", "{wdir}", "-e"]),
    ("kitty", True, ["kitty", "--no-parent", "--working-directory", "{wdir}"]),
    ("foot", True, ["foot", "--working-directory", "{wdir}", "--"]),
    ("wezterm", True, ["wezterm", "start", "--cwd", "{wdir}", "--"]),
    ("ghostty", True, ["ghostty", "--working-directory={wdir}", "--"]),
    ("xfce4-terminal", True,
     ["xfce4-terminal", "--working-directory={wdir}", "--command", "{command}"]),
    ("mate-terminal", True,
     ["mate-terminal", "--working-directory", "{wdir}", "-e", "{command}"]),
    ("tilix", True, ["tilix", "--working-directory", "{wdir}", "-e", "{command}"]),
    ("terminator", True, ["terminator", "--working-directory", "{wdir}", "-e", "{command}"]),
    ("xterm", True, ["xterm", "-e"]),
    ("tmux", False, ["tmux", "new-session", "-d", "-s", "cfd-worker-{pid}"]),
)


# ---------------------------------------------------------------------------
# Bookkeeping files
# ---------------------------------------------------------------------------
def paths(wdir: str) -> tuple[Path, Path, Path]:
    base = Path(wdir)
    return base / LOCK_NAME, base / QUEUE_NAME, base / CURRENT_NAME


def read_lines(path: Path) -> list[str]:
    """Read a bookkeeping file, dropping blank lines so a stray empty line
    never becomes a download."""
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        return [line.rstrip("\r\n") for line in fh if line.strip()]


def write_lines(path: Path, lines: list[str]) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        for line in lines:
            fh.write(line + "\n")


def append_line(path: Path, line: str) -> None:
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(line + "\n")


def remove_file(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Parsing the pasted command
# ---------------------------------------------------------------------------
def join_args(argv: list[str]) -> str:
    """Rebuild the command the user typed, exactly as the shell saw it.

    cmd's %* behaves the same way: whatever quoting the user typed is kept
    verbatim, so a path with a space still survives as one token if the user
    quoted it.
    """
    return " ".join(argv)


def looks_like_hf(command: str) -> bool:
    return "hf download" in command.lower()


def looks_like_url(command: str) -> bool:
    low = command.strip().lower()
    return low.startswith("http://") or low.startswith("https://")


def url_to_curl(command: str) -> str:
    """A plain download-button URL becomes a curl command. The query
    string is dropped (…?download=true) and -f makes curl exit non-zero on
    4xx/5xx, so the retry loop can see the failure instead of curl writing
    the error body to disk as if it were content."""
    url = command.strip().split("?", 1)[0]
    return 'curl -fL -C - -O "{0}"'.format(url)


# ---------------------------------------------------------------------------
# Which file a command fetches
# ---------------------------------------------------------------------------
# The route probe below needs a concrete URL to measure, and only some of the
# commands cfd accepts carry one: a pasted URL does, `hf download` spells its
# target in two different ways, and a whole-repo download has no single file
# at all - that last case simply skips the probe.

HF_VALUE_FLAGS = frozenset((
    "--local-dir", "--revision", "-r", "--include", "--include-glob",
    "--exclude", "--repo-type", "--cache-dir", "--token", "--etag-timeout",
    "--local-dir-use-symlinks", "--format",
))


def hf_positionals(command: str) -> list[str]:
    """The non-option words of an `hf download` command: the repository and
    any hf:// path. Flags and the values they take are skipped, so a
    `--local-dir .` or a `--revision v2` is never read as a repo name.

    shlex runs in POSIX mode on both platforms: only URLs and repo slugs are
    read back out of the result, and neither carries the quoting that would
    make a Windows line parse differently."""
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        tokens = command.split()
    out: list[str] = []
    skip = False
    for token in tokens:
        if skip:
            skip = False
            continue
        if token.startswith("-"):
            if "=" not in token and token.lower() in HF_VALUE_FLAGS:
                skip = True
            continue
        out.append(token)
    return out


def hf_revision(command: str) -> str:
    match = re.search(r"(?:--revision|-r)(?:=|\s+)\"?([^\s\"]+)", command)
    return match.group(1) if match else "main"


def resolve_url(kind: str, repo: str, leaf: str, command: str) -> str:
    """`org/repo[/dir]` plus `file.gguf` as the URL a browser would
    download: exactly the path the website's own download button uses, which
    is the only path with a speed worth measuring."""
    return "https://huggingface.co/{0}{1}/resolve/{2}/{3}".format(
        kind, repo.strip("/"), hf_revision(command), leaf.strip("/"))


def hf_kind(command: str) -> str:
    match = re.search(r"--repo-type(?:=|\s+)\"?(\w+)", command, re.IGNORECASE)
    if not match:
        return ""
    kind = match.group(1).lower()
    if kind.startswith("dataset"):
        return "datasets/"
    if kind.startswith("space"):
        return "spaces/"
    return ""


def hf_download_url(command: str) -> str:
    """The one file an `hf download` command fetches, as a plain URL, or ""
    when it names none (a repo-wide download, or an --include glob that could
    match anything)."""
    positionals = hf_positionals(command)

    # The single-path form the website copies: hf download hf://org/repo/dir/file.gguf
    for token in positionals:
        if not token.lower().startswith("hf://"):
            continue
        parts = [p for p in token[5:].strip("/").split("/") if p]
        if "*" in token or not parts:
            return ""
        kind = ""
        if parts[0].lower() in ("datasets", "spaces"):
            kind = parts[0].lower() + "/"
            parts = parts[1:]
        if len(parts) < 3:      # a repo with no file in it
            return ""
        # Only the first two segments name the repository; whatever follows
        # belongs to the path inside it.
        return resolve_url(kind, "/".join(parts[:2]), "/".join(parts[2:]), command)

    # The repo plus filter form: hf download org/repo --include "dir/file.gguf".
    # The grammar is fixed, so the repository is the word right after
    # `download`; the "/" scan is only there for a command typed without the
    # `hf download` prefix being pasted as-is.
    repo = ""
    for index, token in enumerate(positionals):
        if index and positionals[index - 1].lower() == "download":
            repo = token
            break
    if not repo:
        for token in positionals:
            if token.lower() not in ("hf", "download") and "/" in token:
                repo = token
                break
    if repo.lower().startswith("hf://"):
        return ""
    match = re.search(
        r"--include(?:-glob)?(?:=|\s+)\"([^\"]+)\"|--include(?:-glob)?(?:=|\s+)(\S+)",
        command)
    if not repo or not match:
        return ""
    leaf = (match.group(1) or match.group(2)).strip()
    if "*" in leaf or "?" in leaf:
        return ""
    return resolve_url(hf_kind(command), repo, leaf, command)


def target_url(command: str) -> str:
    """What to measure a route against: the file this command downloads, as
    a plain URL. "" means there is nothing to measure, and cfd runs the
    command on whatever the environment already says."""
    for token in command.split():
        piece = token.strip("\"'")
        if piece.lower().startswith(("http://", "https://")):
            return piece
    if looks_like_hf(command):
        return hf_download_url(command)
    return ""


# ---------------------------------------------------------------------------
# Route selection: which network path gets the bytes here fastest
# ---------------------------------------------------------------------------
# A machine commonly carries a proxy setting that curl cannot use at all - a
# bare `socks://` means SOCKS4 to curl, so a SOCKS5-only listener resets the
# connection before a byte of the model arrives - or one that works but is
# several times slower than going direct. Rather than trust whatever the
# shell happened to export, the worker measures the routes it can see against
# the file it is about to download and keeps the fastest.
#
# A route is applied when a command runs, never when it is queued: queue
# lines stay one stable identity, and `cfd status` still shows what the user
# pasted.

PROXY_ENV_VARS = ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy",
                  "HTTP_PROXY", "http_proxy")
# Everything a route has to take over, including the variables only other
# tools read: a leftover NO_PROXY would quietly undo a chosen proxy.
ROUTE_ENV_VARS = PROXY_ENV_VARS + ("FTP_PROXY", "ftp_proxy", "NO_PROXY", "no_proxy")

DEFAULT_PROBE_BYTES = 4 * 1024 * 1024
DEFAULT_PROBE_TIMEOUT = 15
DEFAULT_CONNECT_TIMEOUT = 6
MAX_ROUTES = 5

# host -> the route measured for it, so a split model is measured once and
# every shard after it reuses the answer. None means "no route beat the
# environment as handed to us", which is a legitimate answer to keep.
routes: dict[str, dict | None] = {}

# host -> labels that were measured good and then delivered nothing. A route
# curl can use is not necessarily one huggingface_hub can (a SOCKS proxy
# needs PySocks installed for it), so a route that fails is eliminated rather
# than trusted again by the next measurement.
route_failures: dict[str, set[str]] = {}


def int_env(name: str, fallback: int) -> int:
    """One of the CFD_* numbers above, or the default when it is unset,
    blank or nonsense."""
    try:
        return max(1, int(os.environ.get(name, "") or fallback))
    except ValueError:
        return fallback


def shell_quote(value: str) -> str:
    """Quote one argument for the shell the command is handed to. A POSIX
    shell wants single quotes around a proxy URL; cmd.exe only understands
    double ones."""
    return '"{0}"'.format(value) if os.name == "nt" else "'{0}'".format(value)


def route_env(proxy: str | None) -> dict:
    """The environment to hand one download. Every proxy variable this
    process was born with goes first: a half-overridden mix is exactly how a
    download ends up on a route nobody chose."""
    env = os.environ.copy()
    for name in ROUTE_ENV_VARS:
        env.pop(name, None)
    if proxy:
        for name in PROXY_ENV_VARS:
            env[name] = proxy
    else:
        env["NO_PROXY"] = "*"
        env["no_proxy"] = "*"
    return env


def direct_route() -> dict:
    return {"label": "direct", "env": route_env(None), "curl_args": ["--noproxy", "*"]}


def proxy_variants(value: str) -> list[str]:
    """This proxy URL, plus the spelling curl is more likely to accept.

    `socks://` asks curl for SOCKS4 and `socks5://` asks curl to look the
    host up itself; a local VPN proxy usually wants SOCKS5 with the proxy
    doing the DNS, which is the `h` suffix. Repairing the scheme is what
    turns a broken export into a usable route instead of a dead one.
    """
    out = [value]
    for prefix in ("socks4a://", "socks4h://", "socks4://", "socks5://", "socks://"):
        if value.lower().startswith(prefix):
            repaired = "socks5h://" + value[len(prefix):]
            if repaired.lower() != value.lower():
                out.append(repaired)
            break
    return out


def route_candidates() -> list[dict]:
    """The direct route plus every proxy this process was told about.

    A value carrying a quote is dropped: it cannot be quoted safely into the
    command line a shell is about to parse.
    """
    out = [direct_route()]
    seen = set()
    for name in PROXY_ENV_VARS:
        value = os.environ.get(name, "").strip()
        if not value or '"' in value or "'" in value:
            continue
        for variant in proxy_variants(value):
            if variant.lower() in seen:
                continue
            seen.add(variant.lower())
            out.append({"label": variant, "env": route_env(variant),
                        "curl_args": ["--proxy", variant]})
    return out[:MAX_ROUTES]


def curl_flags(route: dict) -> str:
    """The route as command-line flags. curl lets a flag beat an environment
    variable, which is precisely the override this feature needs."""
    return " ".join(shell_quote(arg) for arg in route["curl_args"])


def probe_rate(url: str, route: dict) -> float:
    """Bytes per second this route can pull from `url`, 0.0 if it cannot
    deliver a single byte.

    A short ranged GET is enough: what differs between routes is the
    connection and the pipe behind it, not the file. The clock is ours, so a
    route that has to pay for a slow handshake or an extra redirect is
    measured as paying for it.
    """
    probe_bytes = int_env("CFD_PROBE_BYTES", DEFAULT_PROBE_BYTES)
    timeout = int_env("CFD_PROBE_TIMEOUT", DEFAULT_PROBE_TIMEOUT)
    argv = ["curl", "-fsSL", "-o", os.devnull,
            "--connect-timeout", str(DEFAULT_CONNECT_TIMEOUT),
            "--max-time", str(timeout),
            "-r", "0-{0}".format(probe_bytes - 1),
            "-w", "%{size_download} %{speed_download}"]
    argv += route["curl_args"]
    argv.append(url)
    started = time.time()
    try:
        done = subprocess.run(argv, env=route["env"], capture_output=True,
                              text=True, timeout=timeout + 15)
    except (subprocess.TimeoutExpired, OSError):
        return 0.0
    try:
        got = float(done.stdout.split()[0])
    except (ValueError, IndexError):
        return 0.0
    if got <= 0:
        return 0.0
    return got / max(time.time() - started, 0.001)


def human_rate(bytes_per_second: float) -> str:
    if bytes_per_second >= 1024 ** 2:
        return "{0:.1f} MB/s".format(bytes_per_second / 1024 ** 2)
    if bytes_per_second >= 1024:
        return "{0:.0f} KB/s".format(bytes_per_second / 1024)
    return "{0:.0f} B/s".format(bytes_per_second)


def host_of(url: str) -> str:
    return urlparse(url).netloc.lower()


def measure_routes(url: str) -> dict | None:
    """The fastest route to this URL, or None when there was nothing worth
    comparing and the command should just run as the environment has it."""
    forced = os.environ.get("CFD_ROUTE", "auto").strip()
    key = host_of(url)
    failed = route_failures.get(key, set())
    low = forced.lower()

    forced_route = None
    if low in ("off", "none", "env", "environment"):
        return None
    if low in ("", "auto"):
        pass
    elif low in ("direct", "noproxy", "none-proxy"):
        forced_route = direct_route()
    else:
        forced_route = {"label": forced, "env": route_env(forced),
                        "curl_args": ["--proxy", forced]}
    if forced_route is not None:
        if forced_route["label"].lower() in failed:
            # A route the user insisted on has already failed here once, and
            # insisting again cannot make it work. Fall back to measuring.
            print("[CFD] The forced route {0} already failed for {1}."
                  " Measuring the rest.".format(forced_route["label"], key))
        else:
            return forced_route

    candidates = [r for r in route_candidates() if r["label"].lower() not in failed]
    if len(candidates) < 2:
        return None

    print("[CFD] Measuring download routes to {0} ...".format(key))
    if failed:
        print("[CFD]   Skipping: {0}".format(", ".join(sorted(failed))))
    scored = [(probe_rate(url, route), route) for route in candidates]

    if not any(rate > 0 for rate, _ in scored):
        print("[CFD] No route reached the file. Continuing with the settings"
              " this folder was started with.")
        return None

    scored.sort(key=lambda pair: pair[0], reverse=True)
    for rate, route in scored:
        print("[CFD]   {0:<32} {1}".format(
            route["label"], human_rate(rate) if rate > 0 else "unreachable"))
    print("[CFD] Fastest: {0} at {1}.".format(
        scored[0][1]["label"], human_rate(scored[0][0])))
    return scored[0][1]


def route_for(command: str) -> dict | None:
    """The route to run this command on, measured once per host and then
    reused while it holds up."""
    url = target_url(command)
    if not url:
        return None
    key = host_of(url)
    if key in routes:
        if routes[key]:
            print("[CFD] Route: {0} (measured earlier for this host)".format(
                routes[key]["label"]))
        return routes[key]
    routes[key] = measure_routes(url)
    return routes[key]


def drop_route(command: str) -> None:
    """Forget the route used for this command, so the next attempt measures
    again with that one eliminated.

    Called when an attempt came back non-zero having written nothing new:
    a route that produced no bytes is a route that stopped working, or one
    the tool in front of it cannot use."""
    url = target_url(command)
    if not url:
        return
    key = host_of(url)
    route = routes.get(key)
    if not route:
        return
    route_failures.setdefault(key, set()).add(route["label"].lower())
    print("[CFD] The {0} route delivered nothing. Eliminating it and"
          " re-measuring before the next attempt.".format(route["label"]))
    del routes[key]


def run_command(command: str, wdir: str, route: dict | None = None) -> int:
    """Run one download attempt and return its exit code.

    The command goes through the platform shell because cfd accepts
    whatever the user pastes.

    The chosen route is applied to this run only, twice over: as curl flags,
    which beat the environment, and as the child's environment, because
    `hf download` has no proxy flags of its own and follows the variables
    instead.
    """
    if looks_like_hf(command):
        command = command + ' --local-dir "{0}"'.format(wdir)
    if route and command.strip().lower().startswith("curl"):
        command = command + " " + curl_flags(route)
    try:
        return subprocess.run(command, shell=True,
                              env=route["env"] if route else None).returncode
    except OSError as exc:
        print("[CFD] Could not run command: {0}".format(exc))
        return 1



def other_shards(command: str) -> list[str]:
    """The commands for shards 2..N when `command` downloads shard 1 of a
    split model, so adding the first shard queues the whole model. Any other
    command, including a later shard added on purpose, gives [].

    Each command is the original with only the shard number changed, so it
    works for hf and URL commands alike.
    """
    shards = {(m.group(1), m.group(3)) for m in SHARD_RE.finditer(command)}
    if len(shards) != 1:
        return []
    index, total = next(iter(shards))
    count = int(total)
    if int(index) != 1 or count < 2:
        return []
    if count > MAX_SHARDS:
        print("[CFD] Shard 1 of {0}: too many shards to queue automatically.".format(count))
        return []
    return [
        SHARD_RE.sub(lambda m, n=n: "-{0:05d}{1}{2}".format(n, m.group(2), m.group(3)), command)
        for n in range(2, count + 1)
    ]


def command_key(line: str) -> str:
    """What makes two queue entries the same download: the command itself,
    without an [E:n] prefix or differences in spacing."""
    return " ".join(parse_item(line)[2].split())


def pending_commands(wdir: str) -> dict[str, str]:
    """Every command already in this folder's pipeline, mapped to where it
    is: the one downloading now, the queued ones, and the ones a worker has
    parked in the lock file."""
    lock, queue, current = paths(wdir)
    found: dict[str, str] = {}
    for line in read_lines(current):
        found[command_key(line)] = "downloading"
    for line in read_lines(queue) + read_lines(lock)[1:]:
        found.setdefault(command_key(line), "in the queue")
    return found


# ---------------------------------------------------------------------------
# Progress measurement
# ---------------------------------------------------------------------------
def derive_target(command: str) -> str:
    """Name of the exact file this command writes.

      - curl -o <file>  -> that file
      - curl -O <url>   -> basename of the URL, query string dropped
      - hf download ... -> the file named in the command
    Returns "" when the command names no file at all.
    """
    target = ""
    match = re.search(r'(?:--output|-o)(?:=|\s+)"?([^\s"]+)', command)
    if match:
        target = match.group(1)
    else:
        for token in command.split():
            piece = token.strip('"').split("?")[0]
            if not target and "://" in piece:
                target = piece.split("/")[-1]
            elif not target and re.fullmatch(r"[^-][^\"]*\.[A-Za-z0-9]+", piece):
                target = piece
    return target


def measure_disk(wdir: str, command: str) -> tuple[int, str]:
    """Return (bytes, target) for the file this command downloads.

    Counted in Python, which is 64-bit everywhere: model files and their
    partial downloads pass the 2 GiB mark routinely, so a progress check
    must never compare a truncated byte count.
    """
    base = Path(wdir)
    target = derive_target(command)

    if target:
        leaf = re.split(r"[\\/]", target)[-1]
        best = None
        for root, _dirs, files in os.walk(base):
            for name in files:
                if name != leaf:
                    continue
                try:
                    size = os.path.getsize(os.path.join(root, name))
                except OSError:
                    continue
                if best is None or size > best:
                    best = size
        if best is not None:
            return best, leaf

        # The exact file is not there yet: hf download keeps partial data
        # in .cache until the file is finalised.
        total = 0
        cache = base / CACHE_NAME
        if cache.exists():
            for root, _dirs, files in os.walk(cache):
                for name in files:
                    try:
                        total += os.path.getsize(os.path.join(root, name))
                    except OSError:
                        pass
        return total, leaf

    total = 0
    for root, _dirs, files in os.walk(base):
        for name in files:
            if name.startswith(".cfd"):
                continue
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total, "folder"


def check_progress(state: dict) -> None:
    """Compare the bytes on disk against the previous attempt of this item.

    Sets state["prev_bytes"], state["attempt_progress"], state["attempt_target"].
    """
    bytes_now, target = measure_disk(state["wdir"], state["next_cmd"])
    state["attempt_progress"] = bytes_now > state["prev_bytes"]
    state["prev_bytes"] = bytes_now
    state["attempt_target"] = target


def attempt_once(state: dict) -> int:
    route = route_for(state["next_cmd"])
    state["route_label"] = route["label"] if route else "environment"
    state["attempt_exit"] = run_command(state["next_cmd"], state["wdir"], route)
    check_progress(state)
    return state["attempt_exit"]


# ---------------------------------------------------------------------------
# The lock: a claim on the folder
# ---------------------------------------------------------------------------
def try_claim_folder(wdir: str) -> bool:
    """Atomically create the lock. True means this invocation claimed the
    folder, False means a worker already owns it.

    open(path, "x") makes check-and-claim a single operation, so two `cfd`
    commands fired in the same instant cannot both start a worker.
    """
    lock, _queue, _current = paths(wdir)
    try:
        with lock.open("x", encoding="utf-8") as fh:
            fh.write("cfd worker running\n")
        return True
    except OSError:
        return False


def release_lock(wdir: str) -> None:
    """Delete the lock, after flushing its deferred lines back to the queue.

    Deferred items live on lock lines 2+; dropping the lock without flushing
    would silently lose downloads.

    When nothing is left queued - not counting the lines just flushed back -
    the queue file itself is deleted too, so a folder whose downloads all
    finished keeps no bookkeeping behind. An empty .cfd.queue is just clutter
    that makes a completed folder look unfinished. The queue goes before the
    lock: an add that races in right now recreates the file and finds the
    claim still held, rather than losing its line to this cleanup.
    """
    lock, queue, _current = paths(wdir)
    deferred = read_lines(lock)[1:]
    for line in deferred:
        append_line(queue, line)
    if not read_lines(queue):
        remove_file(queue)
    remove_file(lock)


def lock_worker_pid(wdir: str) -> int:
    """The worker PID stamped in the lock header, 0 if absent or legacy."""
    lines = read_lines(paths(wdir)[0])
    if lines and lines[0].startswith("PID:"):
        try:
            return int(lines[0][4:])
        except ValueError:
            pass
    return 0


def pid_alive(pid: int) -> bool:
    """Is this PID a running process right now?"""
    if os.name == "nt":
        # os.kill() on Windows would TERMINATE the process, not probe it,
        # so query via the kernel API instead.
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if handle:
            ctypes.windll.kernel32.CloseHandle(handle)
            return True
        return ctypes.windll.kernel32.GetLastError() == 5  # access denied: it exists
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def stamp_lock_pid(wdir: str) -> None:
    """Make the claim carry the live worker's PID.

    The claim says a folder is owned; the PID says who is still alive to
    prove it. Without this a window-less worker looks like a crash, and
    `cfd continue` would happily start a second worker - two curls then
    append the same partial file from different offsets and corrupt it.
    """
    lock, _queue, _current = paths(wdir)
    if not lock.exists():
        return
    lines = read_lines(lock)
    header = "PID:{0}".format(os.getpid())
    if lines:
        lines[0] = header
    else:
        lines = [header]
    write_lines(lock, lines)


def _gui_available() -> bool:
    """Can a real terminal window be opened on this machine right now?

    The GUI terminals fail silently without a display server (gnome-terminal
    in particular returns as if it had succeeded), so gate them on the
    environment instead of discovering the miss after the worker is already
    running invisibly. WSL often has a DISPLAY set that answers nothing -
    no X server on the Windows side - which would hide the worker for good;
    tmux and the log file are the honest choices there.
    """
    return _desktop_env() is not None


def _desktop_env() -> "dict | None":
    """Environment able to reach this machine's own desktop session.

    A worker window must land on the monitor the user looks at, and the
    shell cfd runs from may know nothing about the display server (SSH,
    web terminals). So when the inherited environment is silent, aim
    directly at the local graphical session: its runtime directory, its
    session bus, and whichever display socket exists there (Wayland
    first, then X11). None means this machine has no desktop session to
    show anything in.
    """
    if "WSL_DISTRO_NAME" in os.environ or "WSLENV" in os.environ:
        return None
    env = dict(os.environ)
    if env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"):
        return env
    if not hasattr(os, "getuid"):
        return None
    runtime = "/run/user/{0}".format(os.getuid())
    if not os.path.exists(runtime + "/bus"):
        return None
    env["XDG_RUNTIME_DIR"] = runtime
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", "unix:path={0}/bus".format(runtime))
    try:
        waylands = sorted(p.name for p in Path(runtime).glob("wayland-*"))
    except OSError:
        waylands = []
    if waylands:
        env["WAYLAND_DISPLAY"] = waylands[0]
    elif os.path.exists("/tmp/.X11-unix/X0"):
        env["DISPLAY"] = ":0"
    else:
        return None
    return env


def hold_window() -> bool:
    """Keep the worker's own window open until one key is pressed.

    Without this the window dies with the very last log line: the console
    closes and the tmux session is destroyed exactly when the log is worth
    reading. Same deal as install.bat's `pause` and install.sh's
    hold_window - one raw keypress, Enter not required. Returns False when
    there is nobody to ask (no console on stdin - background mode, pipes,
    the test suite), so the caller falls back to its timed linger.
    """
    if not sys.stdin or not sys.stdin.isatty():
        return False
    print()
    print("Press any key to close this window . . .")
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.getwch()
        else:
            import termios
            import tty
            fd = sys.stdin.fileno()
            saved = termios.tcgetattr(fd)
            try:
                tty.setcbreak(fd)
                sys.stdin.read(1)
            finally:
                termios.tcsetattr(fd, termios.TCSADRAIN, saved)
    except Exception:
        # A dead console or a Ctrl+C counts as the keypress; no second
        # wait on a window the user was already done with.
        pass
    return True


def _spawn_background_worker(wdir: str, core: str) -> None:
    """Detached worker: output goes to .cfd.log in the download folder."""
    log_path = Path(wdir) / LOG_NAME
    # Line-buffered so `cfd log` / `tail -f` show progress as it happens
    # instead of after a 8 KB block fills up.
    with log_path.open("w", encoding="utf-8", buffering=1) as log:
        subprocess.Popen(
            [sys.executable, core, "__worker__", wdir],
            # stdin must not stay on the launching terminal: the worker
            # would see a tty and wait for a keypress nobody can send,
            # hanging instead of draining the queue into the log.
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    print("[CFD] Worker started in the background (no terminal window available).")
    print("[CFD] Watch it with:  tail -f {0}".format(log_path))
    print("[CFD] Or run:  cfd log")


def spawn_worker(wdir: str) -> None:
    """Start the worker as a separate, user-visible process.

    Windows: a new console window, launched through cfd.bat because that
    is where the window gets its "CFD Worker" title.
    Linux: a new terminal window from the first terminal emulator that is
    both installed and reachable from this session; when no window can
    exist (SSH, headless, WSL) tmux is the fallback, and without tmux a
    detached background process writes its output to .cfd.log.

    Every windowed route ends inside hold_window(), so the log stays on
    screen until a key is pressed before the window can go away - on POSIX
    through hold_window(), on Windows through cmd's appended `& pause`.
    """
    mode = os.environ.get("CFD_WORKER_MODE", "window")
    if mode == "inline":
        worker_loop(wdir)
        return

    core = os.path.abspath(__file__)

    if os.name == "nt":
        launcher = os.environ.get("CFD_LAUNCHER") or core
        if launcher.lower().endswith((".bat", ".cmd")):
            cmdline = 'cmd /c ""{0}" __worker__ "{1}" & pause"'.format(launcher, wdir)
        else:
            cmdline = 'cmd /c ""{0}" "{1}" __worker__ "{2}" & pause"'.format(
                sys.executable, launcher, wdir)
        try:
            subprocess.Popen(cmdline, creationflags=subprocess.CREATE_NEW_CONSOLE)
        except OSError:
            _spawn_background_worker(wdir, core)
        return

    forced = os.environ.get("CFD_TERMINAL")
    if forced in ("none", "background", "log"):
        candidates = []
    elif forced:
        # A forced program is trusted: no display-server gate on it.
        candidates = [(forced, False, [forced])]
    else:
        candidates = list(TERMINALS)
    script = '{0} "{1}" __worker__ "{2}"'.format(sys.executable, core, wdir)
    gui_names = [name for name, gui, _t in TERMINALS if gui]

    for name, gui, template in candidates:
        if not shutil.which(name):
            continue
        if gui and not _gui_available():
            continue
        if name == "tmux" and os.environ.get("TMUX"):
            # Handled after the list: inside tmux a new window beats a
            # detached session, and a real terminal beats both.
            continue
        command = "sh -c " + shlex.quote(script)
        # replace(), not format(): the download folder may contain braces.
        argv = [token.replace("{wdir}", wdir)
                    .replace("{pid}", str(os.getpid()))
                    .replace("{command}", command)
                for token in template]
        if not template or template[-1] != "{command}":
            argv += ["sh", "-c", script]
        try:
            subprocess.Popen(argv, env=_desktop_env() if gui else None)
        except OSError:
            continue
        if name == "tmux":
            if _gui_available():
                # A display exists but none of the window programs we know
                # is installed - say so, otherwise the tmux fallback looks
                # like a bug ("why no window on my desktop?").
                print("[CFD] No known terminal window program found - falling back to tmux.")
                print("[CFD] Tried: {0}.".format(", ".join(gui_names)))
                print("[CFD] Point CFD_TERMINAL=<command> at your terminal to change this.")
            # Unique session name: the session now outlives the downloads
            # until a key is pressed in it, and a fixed name would make
            # every next start fail with "session exists".
            session = "cfd-worker-{0}".format(os.getpid())
            print("[CFD] Worker started in a detached tmux session '{0}'.".format(session))
            print("[CFD] Watch it with:  tmux attach -t {0}".format(session))
            write_lines(Path(wdir) / TMUX_NAME, [session])
            print("[CFD] Or run:  cfd watch")
            print("[CFD] The session stays open until you press a key in it.")
        else:
            print("[CFD] Worker started in a new {0} window.".format(name))
            print("[CFD] The window stays open until you press a key in it.")
        return

    # No terminal app could be opened. Inside tmux, a new window of the
    # user's session still counts as "in front of them".
    if os.environ.get("TMUX"):
        try:
            opened = subprocess.run(
                ["tmux", "new-window", "-c", wdir, script],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            opened = None
        if opened is not None and opened.returncode == 0:
            print("[CFD] No terminal window program available - opened the")
            print("[CFD] worker in a new tmux window of this session instead.")
            print("[CFD] The window stays open until you press a key in it.")
            return

    # Nothing matched at all. Name the reason and the fix instead of
    # silently detaching - a worker nobody can see looks like a lost download.
    if _gui_available():
        print("[CFD] No known terminal window program found (tried: {0}).".format(
            ", ".join(gui_names)))
        print("[CFD] Install one, or set CFD_TERMINAL=<command> for your terminal.")
    _spawn_background_worker(wdir, core)


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------
def strip_error_flags(queue: Path) -> None:
    """Remove all [E:n] prefixes so every item gets a fresh set of
    big-cycle retries for this worker session."""
    if not queue.exists():
        return
    stripped = []
    for line in read_lines(queue):
        stripped.append(line[5:] if line[:3] == "[E:" else line)
    write_lines(queue, stripped)


def parse_item(line: str) -> tuple[bool, int, str]:
    """Split an "[E:n]<command>" line into (errored, completed_cycles, command)."""
    if line[:3] == "[E:":
        digit = line[3:4]
        return True, int(digit) if digit.isdigit() else 0, line[5:]
    return False, 0, line


def worker_loop(wdir: str, hold: bool = False) -> None:
    wdir = os.path.abspath(wdir)
    lock, queue, current = paths(wdir)

    small_delay = int(os.environ.get("CFD_SMALL_DELAY", "10"))
    exit_delay = int(os.environ.get("CFD_WORKER_EXIT_DELAY", "5"))

    # The worker owns the folder. The claim normally already exists (the
    # launcher created it atomically); create it when run directly.
    if not lock.exists():
        try_claim_folder(wdir)
    stamp_lock_pid(wdir)

    print(SEP)
    print("CFD Worker")
    print("Folder: {0}".format(wdir))
    print(SEP)

    # Strip all [E:n] prefixes so every item gets a fresh set of big-cycle
    # retries for this worker session.
    strip_error_flags(queue)

    while True:
        queue_lines = read_lines(queue)
        if not queue_lines:
            break

        next_line = queue_lines[0]
        write_lines(queue, queue_lines[1:])

        errored, big_count, next_cmd = parse_item(next_line)

        # Defensive: an [E:n] item already at the cycle limit should not be
        # retried in this session - defer it straight away.
        if errored and big_count >= BIG_RETRIES:
            append_line(lock, "[E:{0}]{1}".format(big_count, next_cmd))
            print("[CFD] Session retry budget already exhausted. Deferring: {0}".format(next_cmd))
            continue

        # Mark this one as "currently downloading" in case of a crash.
        write_lines(current, [next_cmd])

        print(BAR)
        print("[CFD] Downloading: {0}".format(next_cmd))
        print(BAR)

        # Baseline for the progress check: every attempt of this item is
        # compared against the byte count the previous attempt left behind.
        state = {
            "wdir": wdir,
            "next_cmd": next_cmd,
            "prev_bytes": 0,
            "attempt_progress": False,
            "attempt_target": "folder",
            "attempt_exit": 1,
            "route_label": "",
        }
        check_progress(state)

        # ---- Initial attempt (only on the first pickup of an item) ----
        initial_ok = False
        if not errored:
            if attempt_once(state) == 0:
                initial_ok = True
            elif not state["attempt_progress"]:
                drop_route(state["next_cmd"])

        if initial_ok:
            finish_item(wdir, current, next_cmd)
            continue

        # ---- Retry loop: up to SMALL_RETRIES retries with delay ----
        retry = 0
        while retry < SMALL_RETRIES:
            retry += 1
            print("[CFD] Retry {0} of {1}. Waiting {2}s...".format(retry, SMALL_RETRIES, small_delay))
            if small_delay > 0:
                time.sleep(small_delay)

            if attempt_once(state) == 0:
                break

            # Progress beats retries: if this attempt wrote new bytes the
            # download is resumable and moving forward, so the item is
            # treated as brand new - no retries used, no big cycles counted.
            if state["attempt_progress"]:
                retry = 0
                big_count = 0
                errored = False
                print("[CFD] {0} grew since the last attempt - retry counters reset.".format(
                    state["attempt_target"]))
            else:
                # An attempt that failed without writing anything is a route
                # problem until proven otherwise: eliminate the route it used
                # and let the next attempt measure the rest.
                drop_route(state["next_cmd"])

        if state["attempt_exit"] == 0:
            finish_item(wdir, current, next_cmd)
            continue

        # ---- A big cycle just completed for this item ----
        new_cycle = 1 if not errored else big_count + 1
        if new_cycle >= BIG_RETRIES:
            append_line(lock, "[E:{0}]{1}".format(new_cycle, next_cmd))
            print("[CFD] Retry budget exhausted for this session. Deferring: {0}".format(next_cmd))
        else:
            append_line(queue, "[E:{0}]{1}".format(new_cycle, next_cmd))
            print("[CFD] Requeued as [E:{0}]: {1}".format(new_cycle, next_cmd))
        remove_file(current)

    # The deferred lines ride on the lock; count them before release flushes
    # them back into the queue, so the closing words can tell the truth.
    deferred = max(len(read_lines(lock)) - 1, 0)
    release_lock(wdir)

    print(SEP)
    if deferred:
        print("[CFD] {0} item(s) ran out of retries for this session.".format(deferred))
        print("[CFD] They are saved in the queue - run `cfd continue` in this")
        print("[CFD] folder to try them again with a fresh retry budget.")
    else:
        print("[CFD] Queue empty - all downloads for this folder are complete.")
    print(SEP)

    # A worker that owns its window stays open for a keypress so the log
    # is readable; the timed linger is only what a windowless worker -
    # background mode, inline runs - has left to show its final lines.
    # Windows holds its console with the `& pause` cmd appends at spawn, so
    # its worker never waits here. The tmux session file outlives the queue
    # for exactly as long as the window does - a finished worker still on
    # its keypress hold is worth `cfd watch`-ing into to read its log - and
    # is retired as soon as that window is about to go away.
    if hold and hold_window():
        remove_file(Path(wdir) / TMUX_NAME)
        return
    remove_file(Path(wdir) / TMUX_NAME)
    if exit_delay > 0:
        time.sleep(exit_delay)


def finish_item(wdir: str, current: Path, next_cmd: str) -> None:
    """A successful download discards any errored state."""
    cache = Path(wdir) / CACHE_NAME
    if cache.exists():
        print("Cleaning up .cache folder...")
        shutil.rmtree(cache, ignore_errors=True)
    remove_file(current)
    print("[CFD] Finished: {0}".format(next_cmd))


# ---------------------------------------------------------------------------
# Helper commands
# ---------------------------------------------------------------------------
def cmd_status() -> None:
    wdir = os.getcwd()
    lock, queue, current = paths(wdir)

    if lock.exists():
        print("[CFD] A download worker is active in this folder.")
        pid = lock_worker_pid(wdir)
        if pid and not pid_alive(pid):
            print("[CFD] That worker (PID {0}) is gone - a stale lock remains.".format(pid))
            print("[CFD] `cfd continue` will clear it and resume safely.")
        if (Path(wdir) / TMUX_NAME).exists():
            print("[CFD] Run `cfd watch` to view its screen.")
    else:
        print("[CFD] No active worker in this folder.")

    for line in read_lines(current):
        print("[CFD] In progress: {0}".format(line))

    queue_lines = read_lines(queue)
    if queue_lines:
        print("[CFD] Pending items in queue:")
        for index, line in enumerate(queue_lines, start=1):
            print("{0}. {1}".format(index, line))
    else:
        print("[CFD] Queue is empty.")


def cmd_clear() -> None:
    wdir = os.getcwd()
    _lock, queue, current = paths(wdir)
    found = False

    if queue.exists():
        remove_file(queue)
        found = True
    if current.exists():
        remove_file(current)
        found = True

    if found:
        print("[CFD] Pending queue and in-progress marker cleared for this folder.")
        print("[CFD] Note: any partially downloaded .cache folder is left untouched.")
    else:
        print("[CFD] Queue was already empty.")


def cmd_continue() -> None:
    wdir = os.getcwd()
    lock, queue, current = paths(wdir)

    # A stale lock can carry session-deferred items from the previous
    # session. Flush them back to the queue before clearing the claim, so
    # a fresh worker starts them again with a full retry budget.
    if lock.exists():
        pid = lock_worker_pid(wdir)
        if pid and pid_alive(pid):
            # The worker is alive; it may simply have no window the user
            # can see (its terminal lives on another machine). Stealing
            # the claim here is how two curls race one partial file.
            print("[CFD] A worker for this folder is still running (PID {0}).".format(pid))
            print("[CFD] View its screen with `cfd watch`, or stop it there.")
            print("[CFD] Refusing to start a second worker over the same files.")
            return
        release_lock(wdir)

    current_lines = read_lines(current)
    current_cmd = current_lines[0] if current_lines else ""
    queue_lines = read_lines(queue)

    if not current_cmd and not queue_lines:
        # A queue file that read back empty (the line after a killed
        # session, say) is the same clutter a drained worker would have
        # deleted; drop it while we are here.
        remove_file(queue)
        print("[CFD] Nothing to continue - no saved queue or in-progress download found here.")
        return

    if current_cmd:
        write_lines(queue, [current_cmd] + queue_lines)
        remove_file(current)
        print("[CFD] Resuming interrupted download (existing .cache will be reused/verified): {0}".format(
            current_cmd))
    else:
        print("[CFD] Resuming queued downloads for this folder...")

    spawn_worker(wdir)


def cmd_watch() -> None:
    """Attach to this folder's detached tmux worker screen.

    The user's own terminal may live on another machine (SSH/web terminal),
    so returning to the worker must be one plain command, not a remembered
    session name. A recorded but dead session means the worker already
    finished; the stale file is cleaned up on the spot.
    """
    wdir = os.getcwd()
    lines = read_lines(Path(wdir) / TMUX_NAME)
    session = lines[0] if lines else ""
    if not session:
        # No record (worker started before this feature existed): if the
        # server holds exactly one worker window, there is no doubt which
        # one the user means; with several, refuse to guess.
        try:
            probe = subprocess.run(["tmux", "list-sessions", "-F", "#S"],
                                   capture_output=True, text=True, timeout=5)
            names = [n for n in probe.stdout.split() if n.startswith("cfd-worker-")]
        except Exception:
            names = []
        if len(names) == 1:
            session = names[0]
    if session and subprocess.run(
            ["tmux", "has-session", "-t", session],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
        try:
            os.execvp("tmux", ["tmux", "attach", "-t", session])
        except OSError as exc:
            print("[CFD] Could not attach: {0}".format(exc))
            return
    remove_file(Path(wdir) / TMUX_NAME)
    print("[CFD] No live worker window recorded for this folder.")


def cmd_log() -> None:
    log_path = Path(os.getcwd()) / LOG_NAME
    if not log_path.exists():
        print("[CFD] No worker log in this folder yet.")
        print("[CFD] On Windows the worker runs in its own window, so there is nothing here to show.")
        return
    for line in read_lines(log_path)[-40:]:
        print(line)


def cmd_uninstall() -> None:
    launcher = Path(os.environ.get("CFD_LAUNCHER") or __file__)
    install_dir = launcher.parent

    print(SEP)
    print("CFD - Uninstalling")
    print(SEP)
    print("Install folder: {0}".format(install_dir))
    print()

    if os.name == "nt":
        import winreg

        removed = False
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0,
                                winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
                try:
                    current = winreg.QueryValue(key, "Path")
                except OSError:
                    current = ""
                parts = [p for p in str(current).split(";") if p]
                kept = [p for p in parts
                        if p.rstrip("\\").lower() != str(install_dir).rstrip("\\").lower()]
                if len(kept) != len(parts):
                    winreg.setValue(key, "Path", ";".join(kept))
                    removed = True
        except OSError as exc:
            print("Could not edit PATH: {0}".format(exc))

        if removed:
            print("Removed {0} from PATH.".format(install_dir))
        else:
            print("{0} was not in PATH.".format(install_dir))
    else:
        print("To finish removing cfd, drop {0} from your PATH if you added it".format(install_dir))
        print("in a shell profile (~/.bashrc, ~/.zshrc, ~/.profile).")

    print("Removing installed files...")
    leftovers = [name for name in ("cfd", "cfd.bat", "cfd.cmd", "cfd.sh",
                                   "cfd-core.py", "install.bat", "install.sh")
                 if (install_dir / name).exists()]
    for name in leftovers:
        remove_file(install_dir / name)
    try:
        install_dir.rmdir()
    except OSError:
        if install_dir.exists():
            if any(install_dir.iterdir()):
                print("Install folder is not empty: {0}".format(install_dir))
            else:
                print("The install folder is empty but could not be removed"
                      " (you may be standing in it). Delete it by hand:")
                print("  rmdir \"{0}\"".format(install_dir))

    print()
    print(SEP)
    print("Done. cfd has been uninstalled.")
    print("Close and reopen any terminal windows for the change to take effect.")
    print(SEP)


def usage() -> None:
    print(SEP)
    print("CFD - Current Folder Downloader")
    print(SEP)
    print("Usage:")
    print("  cfd hf download <hf-url>")
    print("  cfd <direct-https-url>")
    print("    (adding shard 1 of a split model, name-00001-of-0000N.gguf, queues all its shards)")
    print("  cfd status          - show active/current/queued downloads here")
    print("  cfd continue / c    - resume after a crash/interruption")
    print("  cfd clear           - wipe the pending queue here")
    print("  cfd log             - show the tail of the worker log (background mode)")
    print("  cfd watch           - view this folder's worker screen (tmux worker)")
    print("  cfd uninstall       - remove cfd")
    print()
    print("Examples:")
    print("  cfd hf download hf://prism-ml/Bonsai-27B-gguf/Bonsai-27B-Q1_0.gguf")
    print("  cfd https://huggingface.co/prism-ml/Bonsai-27B-gguf/resolve/main/Bonsai-27B-Q1_0.gguf?download=true")


def cmd_add(command: str) -> None:
    target_dir = os.getcwd()

    is_hf = looks_like_hf(command)
    is_url = looks_like_url(command)

    if not is_hf and not is_url:
        print("[Error] Invalid command format.")
        print('Paste either an "hf download ..." command, or a direct download')
        print('URL (e.g. the "download" button link from a huggingface.co file page).')
        sys.exit(1)

    if not is_hf and is_url:
        command = url_to_curl(command)
        print("[CFD] Parsed as direct URL - will run: {0}".format(command))

    # Adding shard 1 of a split model queues the rest of it too.
    shards = other_shards(command)
    if shards:
        print("[CFD] Split model: shard 1 of {0}. Also queueing shards 2-{0}.".format(len(shards) + 1))

    lock, queue, _current = paths(target_dir)

    # A command that is already downloading or waiting (say a shard added by
    # hand earlier) is not queued a second time.
    known = pending_commands(target_dir)
    added = []
    for item in [command] + shards:
        key = command_key(item)
        if key in known:
            print("[CFD] Already {0}, skipped: {1}".format(known[key], item))
            continue
        known[key] = "in the queue"
        append_line(queue, item)
        added.append(item)
    first_position = len(read_lines(queue)) - len(added) + 1

    running = lock.exists()
    claimed = False
    # Nothing new may still leave a queue with no worker behind it.
    if not running and (added or read_lines(queue)):
        claimed = try_claim_folder(target_dir)
        running = not claimed

    if added:
        if running:
            print("[CFD] A download is already running in this folder.")
            print("[CFD] Added to queue at position {0}: {1}".format(first_position, added[0]))
            print("[CFD] It will start automatically once earlier downloads finish.")
        else:
            print("[CFD] Queued (position {0}): {1}".format(first_position, added[0]))
        for offset, item in enumerate(added[1:], start=1):
            print("[CFD] Added to queue at position {0}: {1}".format(first_position + offset, item))
    else:
        print("[CFD] Nothing new to queue.")

    if claimed:
        print("[CFD] Opening download worker window...")
        spawn_worker(target_dir)


def main(argv: list[str]) -> int:
    if not argv or not join_args(argv).strip():
        usage()
        return 1

    first = argv[0].lower()
    if first == "uninstall":
        cmd_uninstall()
        return 0
    if first in ("status", "queue"):
        cmd_status()
        return 0
    if first == "clear":
        cmd_clear()
        return 0
    if first in ("continue", "c"):
        cmd_continue()
        return 0
    if first == "log":
        cmd_log()
        return 0
    if first in ("watch", "attach"):
        cmd_watch()
        return 0
    if first == "__worker__":
        # The python key-wait only holds where python's stdin really is the
        # worker's window; Windows holds its console with `& pause` instead.
        worker_loop(argv[1] if len(argv) > 1 else os.getcwd(),
                    hold=os.name != "nt")
        return 0

    cmd_add(join_args(argv))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        print("\n[CFD] Interrupted.")
        sys.exit(130)
