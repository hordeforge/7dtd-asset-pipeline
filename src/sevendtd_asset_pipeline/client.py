"""Fresh-client acceptance: the half of validation that runs in the real game.

Every offline gate in this package ends with the same sentence: acceptance is
a fresh client that loads the changed asset, plus a human look or listen. This
module is the plumbing for the first half of that sentence, so "fresh client"
is a mechanical definition rather than a hope:

* **where the client puts things** on a Proton host — its user data, its
  `Mods/` folder, and its log — derived from the game directory the pipeline
  already knows;
* **deploying** the modlet there, through an allow-list, so authoring files
  never ship by accident;
* **launching** through Steam with the test-friendly startup arguments, and
  refusing to launch over a client that is already running, because a bundle
  is cached for the session under its path and a reused process proves
  nothing;
* **muting** the client at the OS audio layer for runs that are not listening
  runs, and unmuting it again — including the saved WirePlumber state that
  otherwise keeps the game silent for normal play;
* **finding the log this launch wrote** (the client rewrites it every start)
  and **scanning it** for the positive lines that prove a mod, its atlas, and
  its localization loaded, and the negative lines that name each silent
  failure this pipeline knows;
* **capturing** the frame a person made a visual judgement on, paired with the
  observable they were asked to check, because that judgement is otherwise the
  one acceptance step that leaves no artefact at all (see `capture.py`).

Everything here reads the installed game and writes only below the client's
per-user data directory and the mod's `.local/acceptance/`, both outside the
install. Nothing in this module can prove an asset *looks* or *sounds* right;
it proves the client is fresh, the mod loaded, and the log is clean, records
what was on screen, and then hands the verdict to a person.

The facts it encodes come from hordeforge/7dtd-playtest's harness and its
`docs/environment.md`, confirmed on a Proton client of V 3.1.0 b14. The target
build is now V3.5.0 b16, while the Steam client remains V3.4.0 b10 and was not
re-extracted, so the client-side values are the last known b10 measurements. A
fresh b16 client run is what re-confirms the harness start to finish. See
docs/validation.md and docs/research/research-provenance.md.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import io
import json
import math
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import unicodedata
from collections.abc import Callable, Generator, Mapping, MutableMapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib.util import find_spec
from pathlib import Path

from . import atomic
from .capture import (
    DEFAULT_ROOT,
    Capture,
    ClipCapture,
    capture,
    read_manifest,
    record_existing,
    record_existing_clip,
)
from .errors import PipelineError
from .references import read_mod_name
from .text import (
    CHILD_DECODE_ERRORS,
    CHILD_ENCODING,
    WINDOWS_RESERVED_CHARS,
    names_windows_device,
)

STEAM_APP_ID = 251570
# Proton launches the Windows client; the EAC wrapper is a second executable.
# Match the executables, not the bare substring: `7DaysToDie` also matches
# `7DaysToDie_Data` paths in tooling and the Linux dedicated server binary.
CLIENT_PROCESS_NAMES = ("7DaysToDie.exe", "7DaysToDie_EAC.exe")
# Arguments the client accepts on its command line; neither has a mute.
STARTUP_ARGS = ("-skipintro", "-skipnewsscreen=true")
LOG_GLOB = "output_log_client__*.txt"
# The deployable modlet. Anything not listed stays behind: authoring sources,
# the Unity project, the pipeline configuration, build state, documentation.
DEPLOY_ALLOWLIST = (
    "ModInfo.xml",
    "Config",
    "Resources",
    "UIAtlases",
    "Prefabs",
    "UI",
    "README.txt",
    "LICENSE",
    "LICENSE.txt",
)


# ----------------------------------------------------------------- locations


def steamapps_dir(game_dir: Path) -> Path | None:
    """The `steamapps/` directory that contains a Steam-installed game, or None."""
    for parent in Path(game_dir).resolve().parents:
        if parent.name == "steamapps":
            return parent
    return None


def compatdata_dir(game_dir: Path, app_id: int = STEAM_APP_ID) -> Path | None:
    """The Proton prefix for the game: `steamapps/compatdata/<app>/`."""
    steamapps = steamapps_dir(game_dir)
    if steamapps is None:
        return None
    return steamapps / "compatdata" / str(app_id)


def proton_user_data_dir(game_dir: Path, app_id: int = STEAM_APP_ID) -> Path | None:
    """Where the Proton client keeps its per-user data.

    `<prefix>/pfx/drive_c/users/steamuser/AppData/Roaming/7DaysToDie/` — the
    Windows `%APPDATA%` of the wine user. Its `Mods/` is where the client
    actually loads mods from on a Proton host, and its `logs/` is where the
    client log lands.
    """
    prefix = compatdata_dir(game_dir, app_id)
    if prefix is None:
        return None
    return prefix / "pfx/drive_c/users/steamuser/AppData/Roaming/7DaysToDie"


def client_log_dir(game_dir: Path | None, env: Mapping[str, str] | None = None) -> Path:
    """The directory the client writes `output_log_client__*.txt` into.

    `SEVEN_DAYS_TO_DIE_LOG_DIR` overrides the derivation, for a native Windows
    client or a non-standard prefix.
    """
    env = os.environ if env is None else env
    explicit = env.get("SEVEN_DAYS_TO_DIE_LOG_DIR")
    if explicit:
        return Path(explicit)
    user_data = proton_user_data_dir(game_dir) if game_dir else None
    if user_data is None:
        raise PipelineError(
            "cannot derive the client log directory: the game directory is not below a Steam "
            "library (steamapps/common/...). Set SEVEN_DAYS_TO_DIE_LOG_DIR explicitly."
        )
    return user_data / "logs"


def user_mods_dir(game_dir: Path | None, env: Mapping[str, str] | None = None) -> Path:
    """The per-user `Mods/` folder a Proton client loads from.

    The game also scans `<install>/Mods/`, but a mod present in both places is
    loaded from the per-user copy and the install copy is ignored with a
    duplicate warning — and the install is read-only evidence for this
    pipeline anyway. `SEVEN_DAYS_TO_DIE_MODS_DIR` overrides the derivation.
    """
    env = os.environ if env is None else env
    explicit = env.get("SEVEN_DAYS_TO_DIE_MODS_DIR")
    if explicit:
        return Path(explicit)
    user_data = proton_user_data_dir(game_dir) if game_dir else None
    if user_data is None:
        raise PipelineError(
            "cannot derive the client Mods directory: the game directory is not below a Steam "
            "library (steamapps/common/...). Set SEVEN_DAYS_TO_DIE_MODS_DIR explicitly."
        )
    return user_data / "Mods"


# -------------------------------------------------------------- exclusivity

# One machine has one client, and it is shared with hordeforge/7dtd-playtest
# and every mod repository that drives it. That exclusivity is a lock file
# owned by 7dtd-playtest (`scripts/playtest_lock.py`), the only implementation
# of the protocol on a host; this module reads and holds that same file rather
# than inventing a second one. A second path is not a second lock, it is a
# holder nobody else can see: the process check below catches a client that is
# already up, but it is blind in the seconds between two runs of an
# orchestrator that releases and re-acquires, which is exactly when a deploy
# into the shared Mods/ folder lands in someone else's next run.
LOCK_ENV = "PLAYTEST_LOCK_FILE"
LOCK_SESSION_ENV = "PLAYTEST_SESSION_ID"
LOCK_STALE_ENV = "PLAYTEST_LOCK_STALE_SEC"
DEFAULT_LOCK_RELATIVE = Path(".cache") / "7dtd-playtest" / "playtest_running"
DEFAULT_LOCK_STALE_SECONDS = 120.0
LOCK_HEARTBEAT_SECONDS = 30.0
# A staleness window has to outlast the beat that keeps it fresh. A hold
# rewrites its heartbeat every LOCK_HEARTBEAT_SECONDS, so a window at or below
# one beat expires a live holder between its own beats: the next `lock_holder`
# reads that session free and a second session takes the lock over the top of
# it, which is the overwrite the lock exists to prevent. Two beats leaves a
# whole missed beat of slack.
MIN_STALE_HEARTBEATS = 2
# Steam hands the app off to its own process and returns; a launch that has
# not returned by now is Steam's single-instance lock or a modal, not progress.
# Unbounded, it runs inside `held_lock`, whose heartbeat restamps the record
# for as long as the body runs: the lock then never goes stale, no other
# session on the host can reclaim it, and every deploy and launch refuses
# against a lock nobody can see being used.
STEAM_LAUNCH_TIMEOUT = 120.0

# A process-table query is `ps` over a few hundred lines and answers in
# milliseconds; the bound is there so a wedged one cannot hold the client lock
# open, not because the query is slow. Ten seconds is already generous for the
# platform's own process lister.
PROCESS_TABLE_TIMEOUT_SECONDS = 10.0


def lock_path(env: Mapping[str, str] | None = None) -> Path:
    """The shared client lock: `PLAYTEST_LOCK_FILE`, else 7dtd-playtest's default."""
    environment = os.environ if env is None else env
    override = environment.get(LOCK_ENV, "").strip()
    return Path(override).expanduser() if override else Path.home() / DEFAULT_LOCK_RELATIVE


def read_lock(path: Path) -> dict[str, str]:
    """The lock's `key=value` fields. A missing file reads free.

    A file that exists and cannot be read does not: `EACCES` on a lock owned
    by another account, a read error mid-write, a directory where the file
    should be. Every one of those is a live claim this caller cannot see, and
    a caller that reads it as free writes into another session's run, which is
    the one thing the lock exists to prevent. Refusing is recoverable; taking
    over a live lock is not.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise PipelineError(
            f"cannot read the shared client lock {path}: {exc}; refusing to treat a "
            "lock this process cannot read as free"
        ) from exc
    fields: dict[str, str] = {}
    for line in text.splitlines():
        key, separator, value = line.partition("=")
        if separator:
            fields[key.strip()] = value.strip()
    return fields


def _stale_seconds(env: Mapping[str, str] | None = None) -> float:
    """The staleness window, refused rather than defaulted when it is wrong.

    A misspelled or non-numeric `PLAYTEST_LOCK_STALE_SEC` used to fall back to
    the default silently, and a zero or negative one made every claim read as
    free — which is the path that overwrites another session's live lock and
    deploys into their run. An unusable value is a configuration error and is
    named as one.

    Short of a full heartbeat interval is unusable in the same way, and less
    visibly: `PLAYTEST_LOCK_STALE_SEC=20` on a host that beats every 30 s
    expires the holder's own claim before its next beat lands, so the lock
    reads free while the session is provably still writing to it.
    """
    environment = os.environ if env is None else env
    raw = environment.get(LOCK_STALE_ENV, "").strip()
    if not raw:
        return DEFAULT_LOCK_STALE_SECONDS
    try:
        seconds = float(raw)
    except ValueError as exc:
        raise PipelineError(
            f"{LOCK_STALE_ENV}={raw!r} is not a number of seconds; unset it for the "
            f"default of {DEFAULT_LOCK_STALE_SECONDS:g}"
        ) from exc
    if not math.isfinite(seconds) or seconds <= 0:
        raise PipelineError(
            f"{LOCK_STALE_ENV}={raw!r} must be a positive number of seconds; a window of "
            "zero or less reads every claim as free and takes over a live session's lock"
        )
    shortest = MIN_STALE_HEARTBEATS * LOCK_HEARTBEAT_SECONDS
    if seconds < shortest:
        raise PipelineError(
            f"{LOCK_STALE_ENV}={raw!r} is shorter than the {shortest:g}s a holder needs to "
            f"stay live: a hold beats every {LOCK_HEARTBEAT_SECONDS:g}s, so a window under "
            f"{MIN_STALE_HEARTBEATS} beats expires a running session's own claim and hands "
            f"its lock to the next caller. Use {shortest:g} or more, or unset it for the "
            f"default of {DEFAULT_LOCK_STALE_SECONDS:g}"
        )
    return seconds


def _parse_lock_timestamp(value: str) -> datetime | None:
    """A lock `heartbeat`/`acquired` stamp as an aware UTC datetime.

    The protocol writes `<UTC ISO8601 Z>`, and that is what this repository
    stamps. The owner (`7dtd-playtest`) also accepts a unix-epoch number and
    an offset-less stamp, reading the latter as UTC so a host in
    `America/New_York` during EDT cannot shift staleness by four hours. This
    parser matches that contract: a format we reject while `running=yes` is
    how a live claim gets overwritten.
    """
    stamp = value.strip()
    if not stamp:
        return None
    if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", stamp):
        try:
            epoch = float(stamp)
        except ValueError:
            return None
        if not math.isfinite(epoch):
            return None
        return datetime.fromtimestamp(epoch, UTC)
    if stamp.endswith("Z"):
        stamp = stamp[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment


def lock_holder(
    path: Path | None = None,
    env: Mapping[str, str] | None = None,
    now: float | None = None,
) -> str | None:
    """The session id currently holding the client, or None when it is free.

    Held means `running=yes` with a heartbeat inside the stale window. A stale
    holder reads as free, because taking one over is the documented reclaim
    path; the live-process check is what still refuses in that case.
    `running=yes` with a stamp this parser cannot read is still held: treating
    it as free is the overwrite path.
    """
    fields = read_lock(path if path is not None else lock_path(env))
    if fields.get("running") != "yes":
        return None
    session = fields.get("session") or "unknown"
    stamp = fields.get("heartbeat") or fields.get("acquired")
    if not stamp:
        return None
    heartbeat = _parse_lock_timestamp(stamp)
    if heartbeat is None:
        return session
    moment = datetime.now(UTC) if now is None else datetime.fromtimestamp(now, UTC)
    age = (moment - heartbeat).total_seconds()
    return session if age <= _stale_seconds(env) else None


def refuse_while_held(action: str, env: Mapping[str, str] | None = None) -> None:
    """Refuse an exclusive-client action while another session holds the lock."""
    environment = os.environ if env is None else env
    holder = lock_holder(env=environment)
    if holder is None or holder == environment.get(LOCK_SESSION_ENV, ""):
        return
    raise PipelineError(
        f"another session holds the shared client lock ({holder}); refusing to {action}. "
        f"The lock is {lock_path(environment)}; wait for it to release, or set "
        f"{LOCK_SESSION_ENV} to that session if this run is part of it."
    )


def _write_lock(path: Path, fields: dict[str, str]) -> None:
    """Publish one lock-file body through an atomic rename.

    The temporary name carries this process's pid plus a random suffix, like
    7dtd-playtest's own writer. A fixed `<lock>.tmp` is a second race: this
    module's heartbeat thread writes without holding the flock for long, and
    another session's acquirer can be inside its own flock at that moment —
    two writers then truncate one temp file together and publish interleaved
    bytes, or the second `os.replace` renames a file the first already moved
    and dies, taking the heartbeat down with it.
    """
    body = "".join(f"{key}={value}\n" for key, value in fields.items())
    with atomic.staged_write(path) as staged:
        staged.write_text(body, encoding="utf-8", newline="\n")


@contextmanager
def _flocked(path: Path) -> Generator[None]:
    """Hold the protocol's sidecar flock around a critical section.

    Function scope on purpose, like the other fcntl import below: the module
    only exists on Unix, and every client subcommand stays importable without
    it so `--help` and the Windows-facing paths keep working.
    """
    import fcntl

    with open(str(path) + ".flock", "a+", encoding="utf-8") as sidecar:
        fcntl.flock(sidecar.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(sidecar.fileno(), fcntl.LOCK_UN)


@contextmanager
def held_lock(session: str, path: Path | None = None) -> Generator[Path]:
    """Hold the shared client lock for `session`, refreshing its heartbeat.

    Acquire is serialized with `flock` on the same `<lock>.flock` sidecar
    7dtd-playtest uses, so the two implementations exclude each other rather
    than racing. Every write of the record happens inside that flock — the
    heartbeat's and the release's included — because a writer outside it does
    not serialize with an acquirer mid-critical-section. The heartbeat also
    re-reads the holder before each refresh: if this process sat frozen past
    the stale window, another session may have taken the documented reclaim,
    and blindly restamping our id over their fresh claim would hand two
    sessions the same client. When that happens the heartbeat stops touching
    the file; exclusivity is lost, never faked. The thread is a daemon that
    retries transient `OSError`s — dying silently would stale the record
    while the client it guards is still running.

    A record this session already holds is *borrowed*, not acquired: the run
    that took it is still live, so this hold keeps its `acquired` stamp and
    leaves the record held on the way out. The release in the opposite case
    is the incident the lock exists to prevent. An orchestrator exports
    `PLAYTEST_SESSION_ID` for the whole run, and every command it runs
    inherits it, so `shamway client deploy` in the middle of a live run takes
    the same id, and releasing that borrow published `running=no` over a claim
    the orchestrator was still heartbeating: a second session could acquire the
    client and write into `Mods/` under a run already in progress. The same
    holds for two nested holds in one process.
    """
    # Availability probe, not an import: the module itself is imported where
    # it is used, and function scope keeps Unix-only fcntl out of every other
    # client subcommand (deploy, log, capture against a native Windows client).
    if find_spec("fcntl") is None:
        raise PipelineError(
            "the shared client lock needs flock (fcntl), which only exists on Unix; "
            "this Proton-host operation cannot run here"
        ) from None
    target = path if path is not None else lock_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    with _flocked(target):
        holder = lock_holder(target)
        borrowed = holder == session
        if holder is not None and not borrowed:
            raise PipelineError(f"another session holds the shared client lock ({holder})")
        # A borrow refreshes the heartbeat and nothing else: restamping
        # `acquired` would date the run from the command inside it.
        acquired = (read_lock(target).get("acquired") or stamp) if borrowed else stamp
        _write_lock(
            target,
            {
                "running": "yes",
                "session": session,
                "acquired": acquired,
                "heartbeat": stamp,
            },
        )
    stop = threading.Event()
    reported: set[str] = set()

    def beat() -> None:
        while not stop.wait(LOCK_HEARTBEAT_SECONDS):
            try:
                with _flocked(target):
                    if lock_holder(target) == session:
                        _write_lock(
                            target,
                            {
                                "running": "yes",
                                "session": session,
                                "acquired": acquired,
                                "heartbeat": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                            },
                        )
            except (OSError, PipelineError) as exc:
                # Retried, not fatal: dying here would stale the record while
                # the client it guards is still running. But a failure that
                # repeats is a lock nobody is refreshing, so the hold says so
                # once per distinct cause rather than spinning silently until
                # another session reclaims a client that is still up.
                message = str(exc)
                if message not in reported:
                    reported.add(message)
                    print(
                        f"note: the client-lock heartbeat could not refresh {target}: {message}",
                        file=sys.stderr,
                    )

    thread = threading.Thread(target=beat, name="playtest-lock-heartbeat", daemon=True)
    thread.start()
    try:
        yield target
    finally:
        stop.set()
        thread.join(timeout=LOCK_HEARTBEAT_SECONDS)
        try:
            # Read, decide, and clear inside one critical section: split
            # across processes, a scheduling pause between the check and the
            # write lets a reclaim land in the gap and gets wiped by the
            # stale exit. And like 7dtd-playtest's own release, only a record
            # this hold acquired is ours to clear — publishing running=no over
            # a free, foreign, unreadable, or borrowed record erases a live
            # claim.
            with _flocked(target):
                if not borrowed and lock_holder(target) == session:
                    _write_lock(target, {"running": "no"})
        except (OSError, PipelineError) as exc:
            # The record keeps reading `running=yes` for a session that is
            # gone, so the next command here refuses until the window expires.
            # That is the safe direction, but it is a surprise without a word
            # about where it came from.
            print(
                f"note: the client lock {target} was not released: {exc}; it reads held "
                f"for up to {_stale_seconds():g}s",
                file=sys.stderr,
            )


@contextmanager
def hold_for_write(action: str, env: MutableMapping[str, str] | None = None) -> Generator[None]:
    """Hold the shared client lock across a write into the shared Mods/ folder.

    Refuse-then-copy is check-then-act across processes: between the refusal
    and the copy finishing, another session can acquire the lock and launch,
    and the deployment lands in that run — exactly the incident the lock
    exists to prevent. Holding makes the refusal atomic with the write, so
    every writer into the shared Mods folder serializes through the same
    flock the launcher uses. On a host without flock there is no protocol to
    hold, so it degrades to today's refuse-only check instead of taking the
    write away from a native Windows client.

    The session is published into `env` for the duration, so a command this
    hold wraps inherits it and borrows rather than refusing itself.
    """
    environment = os.environ if env is None else env
    if find_spec("fcntl") is None:
        refuse_while_held(action, environment)
        yield
        return
    session = environment.get(LOCK_SESSION_ENV) or new_session_id()
    with held_lock(session, lock_path(environment)):
        # Publish the session for the duration of the hold, so a pipeline
        # command this one wraps inherits it. `shamway client hold -- shamway
        # client deploy MOD` is the composition `hold` exists for, and without
        # this the child mints a second id and refuses itself against the very
        # hold that invoked it, naming that hold in the error. The value is
        # restored rather than popped: an outer caller may have had one.
        inherited = environment.get(LOCK_SESSION_ENV)
        environment[LOCK_SESSION_ENV] = session
        try:
            yield
        finally:
            if inherited is None:
                environment.pop(LOCK_SESSION_ENV, None)
            else:
                environment[LOCK_SESSION_ENV] = inherited


def run_held_command(argv: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
    """Run a held command so the lock is only released once nothing writes.

    `subprocess.run` lets a `KeyboardInterrupt` out of `wait` and returns,
    which unwinds `hold_for_write` and frees the lock while the child may
    still be running: a `bash -c 'rm -rf … && cp -a …'` mid-copy, a command
    that traps SIGINT, or any descendant put in its own session, which never
    sees the terminal's signal at all. A lock that says "nobody is writing"
    while something is writing is worse than no lock, because the next
    session trusts it.

    So the child gets its own session, and every exit that is not a clean
    return signals that whole session first, exactly as `unity_process` does
    for the editor's AssetImportWorkers. Where there are no process groups
    (Windows) the direct-child kill is all the platform offers.
    """
    try:
        process = subprocess.Popen(
            list(argv),
            # False where there are no sessions (Windows); True nowhere else.
            start_new_session=hasattr(os, "setsid"),
        )
    except OSError as exc:
        # Nothing was started, so there is nothing to reap and the lock is
        # released by the caller's context. The command is the operator's own
        # argv, so naming it is the whole of the context they need.
        raise PipelineError(f"cannot run {argv[0] if argv else 'the command'}: {exc}") from exc
    try:
        returncode = process.wait()
    except BaseException:
        with contextlib.suppress(ProcessLookupError):
            if hasattr(os, "killpg"):
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        process.wait()
        raise
    return subprocess.CompletedProcess(list(argv), returncode)


def new_session_id(prefix: str = "shamway") -> str:
    """A lock session id in the protocol's `<agent>-<UTC stamp>-<hex>` shape."""
    return f"{prefix}-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(6)}"


# ------------------------------------------------------------------- deploy


# Bidirectional overrides in a folder name reverse adjacent text in logs and
# listings, so a name can display as a different mod than the one written.
_BIDI_CLASSES = frozenset({"RLE", "LRE", "RLO", "LRO", "PDF", "FSI", "LRI", "RLI", "PDI"})


def _deploy_name(mod_name: str) -> str:
    """Validate a deployment folder name as one plain path component.

    The name can come from a mod's own ModInfo.xml or an API parameter, so it
    is untrusted input at this boundary: without this check a name like
    `../../elsewhere` or `/tmp/x` would aim the `rmtree`/`mkdir` below outside
    the Mods directory. Control characters and bidi overrides are refused too:
    they do not traverse, but they spoof the name in logs and listings.

    The set refused is the one every host agrees on, so a deployment written
    on Linux is the same folder a Windows host makes: separators, control
    characters, the characters Windows forbids, a trailing dot or space
    (silently dropped there, kept here, so the two hosts deploy to different
    folders), and the reserved device names.
    """
    name = mod_name.strip()
    if (
        not name
        or name in (".", "..")
        or "/" in name
        or "\\" in name
        or "\0" in name
        or any(ord(character) < 32 or ord(character) == 0x7F for character in name)
        or any(unicodedata.bidirectional(character) in _BIDI_CLASSES for character in name)
        or (WINDOWS_RESERVED_CHARS & set(name))
        or name.endswith((".", " "))
        or names_windows_device(name)
    ):
        raise PipelineError(
            f"mod name {mod_name!r} is not a single folder name; refusing to derive "
            "a deployment path from it"
        )
    return name


def _reject_symlinks(path: Path, *, role: str) -> None:
    """Refuse a tree `copytree`/`copy2` would follow out of the modlet.

    Those copies follow links by default. A ModInfo.xml, Config file, or
    nested asset that is a symlink to a host path would then be published
    into the shared Mods folder as that file's contents.
    """
    if path.is_symlink():
        raise PipelineError(
            f"refusing to deploy {role} {path.name!r}: it is a symlink, and a "
            "deploy copies only real files inside the modlet"
        )
    if path.is_dir():
        for child in path.iterdir():
            _reject_symlinks(child, role=role)


def _managed_source_without_dll(mod_root: Path) -> bool:
    """Whether this looks like a C# source modlet but carries no built DLL."""
    if any(mod_root.glob("*.dll")):
        return False
    if any(mod_root.glob("*.csproj")):
        return True
    for source_dir in (mod_root / "src", mod_root / "Source"):
        if source_dir.is_dir() and (
            next(source_dir.rglob("*.cs"), None) is not None
            or next(source_dir.rglob("*.csproj"), None) is not None
        ):
            return True
    return False


def deploy_mod(mod_root: Path, mods_dir: Path, mod_name: str, replace: bool = True) -> list[str]:
    """Copy the deployable part of a modlet into `<mods_dir>/<mod_name>/`.

    Only `DEPLOY_ALLOWLIST` entries and root-level `.dll` files are copied,
    so `assets-src/`, `tools/`, `.shamway.toml`, build state and the Unity
    project can never reach a client by accident. With `replace`, an existing
    deployment is removed first, so a stale bundle cannot survive next to a
    new one. Returns the relative paths copied.

    The copy lands in a temporary folder beside the destination and is renamed
    into place only after every entry has been copied, so a failure midway (a
    full disk, a permission error) leaves the previous deployment intact
    instead of a half modlet the client would load as silently broken state.
    An existing deployment is moved aside for that rename and deleted only
    once the new one is in place, so a failure or a kill between the two
    renames restores rather than discards it.
    """
    name = _deploy_name(mod_name)
    mod_root = Path(mod_root).resolve()
    if not (mod_root / "ModInfo.xml").is_file():
        raise PipelineError(f"{mod_root} has no ModInfo.xml; nothing deployable here")
    if _managed_source_without_dll(mod_root):
        raise PipelineError(
            f"{mod_root} contains C# mod source but no root-level DLL; refusing an "
            "XML/resources-only deployment. Build the mod and deploy its dist/release "
            "modlet directory instead"
        )
    destination = Path(mods_dir) / name
    if destination.exists():
        if not replace:
            raise PipelineError(f"{destination} already exists; pass replace=True to refresh it")
        if destination.resolve() == mod_root:
            raise PipelineError(f"{destination} is the mod root itself; refusing to delete it")
    candidates = [mod_root / entry for entry in DEPLOY_ALLOWLIST]
    candidates += sorted(path for path in mod_root.glob("*.dll") if path.is_file())
    for source in candidates:
        if source.exists():
            _reject_symlinks(source, role=source.name)
    staged = destination.with_name(f".{name}.tmp.{os.getpid()}.{secrets.token_hex(4)}")
    copied: list[str] = []
    try:
        staged.mkdir(parents=True)
        for source in candidates:
            if not source.exists():
                continue
            target = staged / source.name
            if source.is_dir():
                shutil.copytree(source, target, ignore=shutil.ignore_patterns(".git*", "*.meta"))
            else:
                shutil.copy2(source, target)
            copied.append(source.name)
        # The old deployment is moved aside, not deleted, and the swap back is
        # two renames: `rmtree` then `replace` left a window in which the
        # folder the client loads from did not exist at all, and a failure or
        # a kill inside it cost the previous deployment with no way back.
        replaced: Path | None = None
        if destination.exists():
            replaced = destination.with_name(f".{name}.old.{os.getpid()}.{secrets.token_hex(4)}")
            destination.replace(replaced)
        try:
            staged.replace(destination)
        except BaseException:
            # BaseException, not OSError: a KeyboardInterrupt or a MemoryError
            # between the two renames leaves the previous deployment parked
            # under its `.old` name and the destination missing, and the
            # client's Mods/ folder is shared with every other session here.
            if replaced is not None and not destination.exists():
                replaced.replace(destination)
            raise
        if replaced is not None:
            if replaced.is_symlink():
                replaced.unlink(missing_ok=True)
            else:
                shutil.rmtree(replaced, ignore_errors=True)
    except OSError as exc:
        raise PipelineError(f"could not finish deploying {name} to {mods_dir}: {exc}") from exc
    finally:
        if staged.exists():
            shutil.rmtree(staged, ignore_errors=True)
    return copied


# ------------------------------------------------------------------ process


def _ps_process_table(selector: str | None = None) -> list[tuple[int, str]]:
    """Every process as `(pid, argv0)`, from `ps` rather than from `/proc`.

    macOS has no `/proc`, so the walk below finds nothing there, and a caller
    that reads that as "no client is running" is wrong in the way this module
    exists to prevent: `client launch` would start over a live client, whose
    bundle cache then makes the run prove nothing, and `client capture` would
    refuse a screenshot of a client that is plainly on screen. `ps -o pid= -o
    args=` is the same query in the portable spelling, and the executable is
    the first whitespace-separated field of `args`.

    Returns nothing when `ps` cannot answer; `_process_table` decides what to
    try next.
    """
    argv = ["ps", "-o", "pid=", "-o", "args="]
    if selector is not None:
        argv = ["ps", "-p", selector, "-o", "pid=", "-o", "args="]
    try:
        listed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=PROCESS_TABLE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if listed.returncode != 0:
        return []
    table: list[tuple[int, str]] = []
    for line in listed.stdout.splitlines():
        fields = line.strip().split(None, 1)
        if len(fields) != 2 or not fields[0].isdigit():
            continue
        table.append((int(fields[0]), fields[1].split(" ", 1)[0]))
    return table


def _tasklist_process_table(pid: int | None = None) -> list[tuple[int, str]]:
    """Every process as `(pid, image name)`, from Windows' own `tasklist`.

    A native Windows client has neither `/proc` nor `ps`, and the `ps` query
    above answers nothing there, so the result read as "no client is
    running" in the exact way this module exists to prevent: `client launch`
    would start over a live client, whose bundle cache then makes the run
    prove nothing. `tasklist /FO CSV /NH` is the platform's own spelling of
    the same question, and the image name is the field `_names_client`
    matches on, as the argv[0] is everywhere else.

    Returns nothing when `tasklist` cannot answer, the same contract
    `_ps_process_table` keeps.
    """
    argv = ["tasklist", "/FO", "CSV", "/NH"]
    if pid is not None:
        argv += ["/FI", f"PID eq {pid}"]
    try:
        listed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=PROCESS_TABLE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if listed.returncode != 0:
        return []
    table: list[tuple[int, str]] = []
    # CSV, not split: tasklist's memory column is localized and thousands-
    # separated, so only a real reader parses this portably.
    for row in csv.reader(io.StringIO(listed.stdout)):
        if len(row) < 2 or not row[1].strip().isdigit():
            continue
        table.append((int(row[1].strip()), row[0].strip()))
    return table


def _process_table(selector: str | None = None) -> list[tuple[int, str]]:
    """The process table from whichever of the two platform tools answers.

    `ps` is the Unix query and `tasklist` the Windows one; probing the tools
    rather than branching on the OS name means a host with either one, and
    only that host, can answer.
    """
    table = _ps_process_table(selector)
    if table or shutil.which("ps") is not None:
        return table
    return _tasklist_process_table(int(selector) if selector is not None else None)


def running_client_pids(proc: Path = Path("/proc")) -> list[int]:
    """PIDs of running game clients, found by executable name in `/proc`."""
    if not proc.is_dir():
        return sorted(pid for pid, argv0 in _process_table() if _names_client(argv0))
    pids: list[int] = []
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        argv0 = cmdline.split(b"\0", 1)[0].decode("utf-8", "replace")
        if _names_client(argv0):
            pids.append(int(entry.name))
    return sorted(pids)


def _names_client(argv0: str) -> bool:
    """Whether an argv[0] is the game client or its EAC wrapper, by suffix.

    A suffix rather than a substring: the shipped server binary and this
    package's own tooling both carry the client's name inside their own.
    """
    return any(argv0.endswith(name) for name in CLIENT_PROCESS_NAMES)


def _is_client_pid(pid: int, proc: Path = Path("/proc")) -> bool:
    """True while the process named `pid` is still a game-client executable.

    A bare `kill(pid, 0)` cannot tell the launched client from whatever process
    later recycled its PID: between the SIGTERM grace loop and the SIGKILL
    decision the client can exit, the kernel can hand the number to an
    unrelated one, and the stale id would then receive our SIGKILL. Re-reading
    the argv this module matched in the first place closes that window.
    """
    if not proc.is_dir():
        return any(
            found == pid and _names_client(argv0) for found, argv0 in _process_table(str(pid))
        )
    try:
        cmdline = (proc / str(pid) / "cmdline").read_bytes()
    except OSError:
        return False
    argv0 = cmdline.split(b"\0", 1)[0].decode("utf-8", "replace")
    return _names_client(argv0)


def stop_client(pids: list[int], grace_seconds: float = 5.0, proc: Path = Path("/proc")) -> None:
    # SIGKILL does not exist on every platform the CLI claims to run on, and
    # the module keeps Unix-only facilities out of the Windows-facing paths
    # (the fcntl probe in held_lock follows the same rule). Where the kernel
    # has no SIGKILL, SIGTERM again is the strongest signal available.
    kill_signal = getattr(signal, "SIGKILL", signal.SIGTERM)
    for pid in pids:
        if _is_client_pid(pid, proc):
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + grace_seconds
    while time.monotonic() < deadline and any(_is_client_pid(pid, proc) for pid in pids):
        time.sleep(0.2)
    for pid in pids:
        if _is_client_pid(pid, proc):
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, kill_signal)


def launch_command(steam_bin: str = "steam", extra_args: tuple[str, ...] = ()) -> list[str]:
    """The Steam launch line for a test client.

    `steam -applaunch` hands the request to the already-running Steam client,
    so the game inherits **Steam's** environment, not this shell's. Anything a
    mod or harness reads from the environment must go into the game's Steam
    launch options (`VAR=value %command%`) instead; confirm with
    `tr '\\0' '\\n' < /proc/<pid>/environ`.
    """
    return [steam_bin, "-applaunch", str(STEAM_APP_ID), *STARTUP_ARGS, *extra_args]


def disable_discord_integration(user_reg: Path) -> bool:
    """Set the persisted `DiscordDisabled` player pref in a Proton `user.reg`.

    The client re-enables its Discord integration per launch from this pref,
    and an unattended test run does not want a rich-presence handshake. The
    edit touches the Proton prefix only, never the game install. Returns
    whether an entry was found and rewritten.
    """
    try:
        data = user_reg.read_bytes()
    except OSError as exc:
        raise PipelineError(f"cannot read {user_reg}: {exc}") from exc
    # On the bytes, not on decoded text: the hive belongs to Proton and to the
    # player behind it, and decoding it would rewrite the whole file on the way
    # back out, turning every byte that is not valid UTF-8 into U+FFFD and its
    # CRLF line ends into LF. Only the one pref this asks for should differ
    # afterwards; the value is also written whole, so a truncated edit cannot
    # leave a half-written dword behind. The carriage return is part of what
    # the pattern has to step over rather than something to drop: Wine writes
    # this file in the Windows line-ending convention, and the text form only
    # ever matched the pref because reading the file normalized the line ends
    # away first.
    pattern = re.compile(rb'^("DiscordDisabled_h\d+"=dword:)[0-9a-fA-F]+(?=\r?$)', re.MULTILINE)
    rewritten, count = pattern.subn(rb"\g<1>00000001", data)
    if count:
        # Published through a rename, never truncated in place: `user.reg` is
        # the whole Proton registry hive, and a write that dies midway would
        # corrupt every setting in the prefix, not just this one pref.
        with atomic.staged_write(user_reg) as staged:
            staged.write_bytes(rewritten)
    return bool(count)


# -------------------------------------------------------------------- audio


def _run_pactl(*args: str, subject: str = "pactl") -> subprocess.CompletedProcess[str]:
    """One bounded pactl call: a wedged audio server must fail the run, not hang it."""
    try:
        return subprocess.run(
            # PATH lookup is deliberate: pactl is a user tool located by shutil.which.
            ["pactl", *args],  # noqa: S607
            capture_output=True,
            encoding=CHILD_ENCODING,
            errors=CHILD_DECODE_ERRORS,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PipelineError(f"{subject} did not answer: {exc}") from exc


def _sink_inputs() -> list[dict[str, object]]:
    if shutil.which("pactl") is None:
        raise PipelineError("pactl is not installed; cannot reach the PipeWire/Pulse sink inputs")
    result = _run_pactl("-f", "json", "list", "sink-inputs")
    if result.returncode != 0:
        raise PipelineError(f"pactl failed: {result.stderr.strip() or result.returncode}")
    try:
        parsed = json.loads(result.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise PipelineError(f"pactl produced unparseable JSON: {exc}") from exc
    # External tool output: name the expected shape instead of trusting it.
    if not isinstance(parsed, list) or not all(isinstance(item, dict) for item in parsed):
        raise PipelineError("pactl produced unexpected JSON: expected a list of objects")
    return parsed


def client_sink_inputs(inputs: list[dict[str, object]] | None = None) -> list[int]:
    """Sink-input indexes that belong to the game, by application name or binary."""
    inputs = _sink_inputs() if inputs is None else inputs
    indexes: list[int] = []
    for entry in inputs:
        properties = entry.get("properties") or {}
        if not isinstance(properties, dict):
            continue
        haystack = " ".join(
            str(properties.get(key, ""))
            for key in ("application.name", "application.process.binary")
        )
        # An entry without an integer index is malformed pactl output, not the
        # game; it can no more be muted than a matching one.
        raw_index = entry.get("index")
        if not isinstance(raw_index, int):
            continue
        if "7daystodie" in haystack.lower():
            indexes.append(raw_index)
    return indexes


def set_client_mute(
    muted: bool,
    wait_seconds: int = 60,
    applied: list[int] | None = None,
) -> list[int]:
    """Mute or unmute the running client's audio stream at the OS layer.

    The stream only exists once the game has initialised audio, so this polls.
    It never touches game settings: no GamePrefs, no in-game sliders, no
    registry audio prefs. WirePlumber persists per-application stream mute,
    which is why an unmute is needed after a muted run, not only a mute
    before it. Returns the sink-input indexes changed.

    `applied`, when given, collects each index as it is changed rather than at
    the end, so a failure on the second stream still leaves the caller holding
    the first. A raise otherwise returns nothing at all, and the caller's
    `finally` is blind to a mute it did apply — WirePlumber would keep that
    stream silent for every later session of the game.
    """
    deadline = time.monotonic() + max(1, wait_seconds)
    while True:
        indexes = client_sink_inputs()
        if indexes:
            for index in indexes:
                # A mute that failed at the audio server must not be reported
                # as applied: WirePlumber persists the stream's state, so a
                # silent failure here outlives this run.
                changed = _run_pactl(
                    "set-sink-input-mute",
                    str(index),
                    "1" if muted else "0",
                    subject=f"pactl for sink input {index}",
                )
                if changed.returncode != 0:
                    raise PipelineError(
                        f"pactl could not {'mute' if muted else 'unmute'} sink input "
                        f"{index}: {changed.stderr.strip() or changed.returncode}"
                    )
                if applied is not None:
                    applied.append(index)
            return indexes
        if time.monotonic() >= deadline:
            return []
        time.sleep(1)


def wireplumber_state_file(env: Mapping[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    state_home = env.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    return Path(state_home) / "wireplumber/stream-properties"


def saved_mute_state(state_file: Path) -> bool | None:
    """Whether WirePlumber's saved state still mutes the game; None when unknown."""
    try:
        text = state_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("Output/Audio:application.name:") and "7daystodie" in line.lower():
            return '"mute":true' in line.replace(" ", "")
    return None


# ---------------------------------------------------------------------- log


@dataclass(frozen=True)
class Marker:
    key: str
    pattern: str
    meaning: str
    positive: bool
    """True when the line proves something loaded; False when it names a failure."""
    warning: bool = False
    """A negative marker that is reported but does not fail the run: it may be vanilla's."""


def ships_localization(mods_dir: Path | None, mod_name: str | None) -> bool:
    """Whether the deployed mod actually carries a `Config/Localization.csv`.

    The `localization_loaded` marker exists to catch a localization file in the
    *wrong place*. A mod that ships none cannot produce the line, so requiring
    it turns a correct mod into a FAIL - which it did for this repository's own
    `examples/SelfTestMod` on 2026-08-24, alongside a `mod_loaded` that was a
    timing race. Two false failures in one verdict is how a gate stops being
    read.

    Unknown mod or unknown directory answers False: an unprovable requirement
    is not a requirement.
    """
    if mods_dir is None or not mod_name:
        return False
    return (Path(mods_dir) / mod_name / "Config" / "Localization.csv").is_file()


def markers_for(mod_name: str | None, expect_localization: bool = True) -> tuple[Marker, ...]:
    # A specific name must not match by prefix: without the boundary after it,
    # scanning for MyMod accepts a log line naming MyModPlus, and a verdict
    # can pass on another mod's load. The engine writes `<Name> (<version>)`,
    # so whitespace, an open parenthesis or end of line are the only things
    # that may follow.
    end = r"(?=[\s(]|$)"
    name = (re.escape(mod_name) + end) if mod_name else r"[^\s]+"
    return (
        Marker(
            "mod_loaded", rf"Loaded Mod: {name}", "the mod folder was discovered and loaded", True
        ),
        Marker(
            "localization_loaded",
            rf"\[MODS\] Loading localization from mod: {name}",
            "Config/Localization.csv was found; absent means the file is in the wrong place",
            # Required only when the mod ships the file: see `ships_localization`.
            expect_localization,
        ),
        Marker(
            "atlas_packed",
            r"UIAtlas ItemIconAtlas: Pack took",
            "the mod's UIAtlases/ItemIconAtlas cells were packed at runtime",
            True,
        ),
        Marker(
            "mod_reference_not_loaded",
            r"\[MODS\] Mod reference for a mod that is not loaded",
            "an @modfolder(Name) URI names a mod that is not loaded — wrong ModInfo Name",
            False,
        ),
        Marker(
            "bundle_load_failed",
            r"Loading AssetBundle .* failed"
            r"|not compatible with this newer version of the Unity runtime",
            "the bundle did not open: revision mismatch, missing class 142, or a wrong path",
            False,
        ),
        Marker(
            "model_wrong_name",
            r"Model has a wrong name|ERR Model '",
            "a Model/Meshfile stem did not match the loaded object — case, stem, or membership",
            False,
        ),
        Marker(
            "duplicate_mod",
            # Scoped flag form, not a leading (?i): scan_log_text joins these
            # patterns into one alternation, and Python rejects a global flag
            # that is not at the very start of an expression.
            r"(?i:duplicate mod|mod .* already loaded)",
            "the mod exists in both the per-user Mods/ and the install Mods/;"
            " the second copy is ignored",
            False,
        ),
        Marker(
            "steam_api_failed",
            r"SteamAPI_Init\(\) failed",
            "Steam was not running when the client started; the menu never builds",
            False,
        ),
        Marker(
            "particle_curve_mode",
            r"curves must all be in the same mode",
            "a particle module mixes MinMaxCurve modes;"
            " this logs on every frame the system updates",
            False,
        ),
        Marker(
            "unfocused_start",
            r"Awake IsFocused: False",
            "the window started unfocused; under Proton async loading can starve and hang",
            False,
        ),
        Marker(
            "falling_block",
            r"EntityFallingBlock.*fell off the world",
            "a placed ModelEntity block had no support and the stability pass dropped it",
            False,
        ),
        Marker(
            "exception",
            r"Exception|NullReferenceException|MissingMethodException",
            "an exception — vanilla throws some; read the first and decide whether it is yours",
            False,
            warning=True,
        ),
    )


@dataclass(frozen=True)
class LogReport:
    log: str
    mod_name: str | None
    found: dict[str, str] = field(default_factory=dict)
    """marker key -> first matching line, for markers that matched."""
    missing_positive: tuple[str, ...] = ()
    problems: tuple[str, ...] = ()
    """Lines matching a negative marker, prefixed by the marker key."""
    warnings: tuple[str, ...] = ()
    """Negative lines that may be vanilla's; reported, never failed."""

    @property
    def ok(self) -> bool:
        return not self.problems and not self.missing_positive

    def as_dict(self) -> dict[str, object]:
        return {
            "log": self.log,
            "mod_name": self.mod_name,
            "found": dict(self.found),
            "missing_positive": list(self.missing_positive),
            "problems": list(self.problems),
            "warnings": list(self.warnings),
            "ok": self.ok,
        }


PROBLEM_LIMIT = 50
WARNING_LIMIT = 20


def scan_log_text(
    text: str,
    mod_name: str | None,
    log_path: str = "-",
    expect_localization: bool = True,
) -> LogReport:
    """Classify a client log by the markers this pipeline knows about.

    With a `mod_name`, every positive marker becomes required and any it did
    not find fails the report; callers pass `mod_name=None` to treat every
    positive marker as informational.

    A runaway log (thousands of lines a second from one broken particle
    system) is the case this must survive, so the scan carries its own stop:
    negative lines are kept only up to their report caps, and once the caps
    are full and every positive marker has been seen, no later line can
    change any field of the report.
    """
    found: dict[str, str] = {}
    problems: list[str] = []
    warnings: list[str] = []
    markers = markers_for(mod_name, expect_localization)
    compiled = [(marker, re.compile(marker.pattern)) for marker in markers]
    # A client log runs to hundreds of thousands of lines and almost all of
    # them match nothing, so each line first meets one combined alternation —
    # a single C-level search — and only a line it hits pays the per-marker
    # searches that attribute the match. Same verdicts, one twelfth the scans.
    any_marker = re.compile("|".join(f"(?:{marker.pattern})" for marker in markers))
    required = {marker.key for marker in markers if marker.positive}
    for line in text.splitlines():
        if not any_marker.search(line):
            continue
        stripped = line.strip()
        for marker, pattern in compiled:
            if pattern.search(line):
                found.setdefault(marker.key, stripped)
                if marker.positive:
                    continue
                if marker.warning:
                    if len(warnings) < WARNING_LIMIT:
                        warnings.append(f"{marker.key}: {stripped}")
                elif len(problems) < PROBLEM_LIMIT:
                    problems.append(f"{marker.key}: {stripped}")
        saturated = (
            len(problems) >= PROBLEM_LIMIT
            and len(warnings) >= WARNING_LIMIT
            and required <= found.keys()
        )
        if saturated:
            break
    missing = (
        tuple(marker.key for marker in markers if marker.positive and marker.key not in found)
        if mod_name
        else ()
    )
    return LogReport(
        log=log_path,
        mod_name=mod_name,
        found=found,
        missing_positive=missing,
        problems=tuple(problems[:PROBLEM_LIMIT]),
        warnings=tuple(warnings[:WARNING_LIMIT]),
    )


def scan_log(path: Path, mod_name: str | None, expect_localization: bool = True) -> LogReport:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise PipelineError(f"cannot read client log {path}: {exc}") from exc
    return scan_log_text(text, mod_name, str(path), expect_localization)


# How long the positive markers may take to appear *after* the log exists. The
# log file is created before the engine has loaded a single mod: measured on a
# Proton host, the file appeared at 20:24:09 and `[MODS] Loaded Mod:` was
# written at 20:24:12. Scanning the instant the file appears therefore reports
# `mod_loaded MISSING` for a mod that loads perfectly three seconds later.
#
# That is worse than no verdict. A false FAIL sends the next session looking
# for a deployment bug that is not there, which is exactly what it did on
# 2026-08-24.
MARKERS_SETTLE_WITHIN_SEC = 120.0


def scan_log_settled(
    path: Path,
    mod_name: str | None,
    expect_localization: bool = True,
    timeout: float = MARKERS_SETTLE_WITHIN_SEC,
    poll: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], float] = time.monotonic,
) -> LogReport:
    """Scan repeatedly until the log stops gaining positive markers.

    Returns as soon as the report is clean, so a healthy client costs one scan
    plus however long the engine took. A log that never completes still gets a
    verdict at `timeout`, and it is the *last* scan's verdict rather than the
    first - so what it reports missing was genuinely never written.
    """
    deadline = now() + timeout
    report = scan_log(path, mod_name, expect_localization)
    while report.missing_positive and now() < deadline:
        sleep(poll)
        report = scan_log(path, mod_name, expect_localization)
    return report


# How long a client may take to write its first log line before the absence is
# treated as a failure to start. Measured on a Proton host: Steam's shim, the
# prefix and the engine's own startup put ten to twenty seconds between the
# launch returning and the log existing. Zero wait made "the client did not
# start" the standard answer for a client that had started perfectly.
LOG_APPEARS_WITHIN_SEC = 60.0


def latest_client_log(
    log_dir: Path,
    written_after: float | None = None,
    wait_seconds: float = 0.0,
) -> Path:
    """The newest client log, optionally required to post-date a launch.

    The client rewrites its log on every start, so a log older than the launch
    means this launch never got as far as logging — and a report quoting line
    numbers from a live log is only meaningful for the run that produced it.

    `wait_seconds` polls for that log to appear instead of demanding it be
    there already. Launching returns as soon as Steam has been handed the
    request, which is well before the client has opened its log, so a caller
    that checked immediately reported a healthy client as one that never
    started — the opposite of what happened, in the one message someone would
    act on.
    """
    if not log_dir.is_dir():
        raise PipelineError(f"client log directory does not exist: {log_dir}")
    # Whole seconds: the client often lives on a filesystem that stores mtime
    # at 1 s resolution (exFAT Steam libraries, some NFS). `time.time()` is a
    # float, so a log written in the launch second reports `floor(started_at)`
    # and `mtime >= started_at` rejects the file the client just wrote. The
    # sibling capture script compares `stat -c %Y` against `date +%s`, both
    # integers; floor is the same cutoff.
    cutoff = None if written_after is None else math.floor(written_after)
    deadline = time.monotonic() + max(0.0, wait_seconds)
    while True:
        logs = sorted(log_dir.glob(LOG_GLOB), key=lambda path: path.stat().st_mtime)
        newest = logs[-1] if logs else None
        if newest is not None and (cutoff is None or newest.stat().st_mtime >= cutoff):
            return newest
        if time.monotonic() >= deadline:
            break
        time.sleep(1.0)
    if not logs:
        raise PipelineError(f"no {LOG_GLOB} in {log_dir}")
    waited = f" after waiting {wait_seconds:.0f}s" if wait_seconds else ""
    raise PipelineError(
        f"{logs[-1]} predates this launch{waited}; the client did not start or did "
        "not log. Is Steam running? Grep the previous log for SteamAPI_Init."
    )


# --------------------------------------------------------------- acceptance


@dataclass(frozen=True)
class AcceptanceRun:
    log: LogReport
    launched: list[str]
    run_seconds: int | None
    muted: bool
    unmuted_again: bool

    def as_dict(self) -> dict[str, object]:
        return {
            "log": self.log.as_dict(),
            "launched": list(self.launched),
            "run_seconds": self.run_seconds,
            "muted": self.muted,
            "unmuted_again": self.unmuted_again,
            "ok": self.log.ok,
        }


def fresh_client_run(
    game_dir: Path | None,
    mod_name: str | None,
    run_seconds: int | None = None,
    mute: bool = False,
    steam_bin: str = "steam",
    extra_args: tuple[str, ...] = (),
    log_dir: Path | None = None,
) -> AcceptanceRun:
    """Launch a genuinely fresh client and classify the log it writes.

    Refuses to start while another session holds the shared client lock, and
    holds it for the duration of this run. Refuses too while a client is
    running: a bundle stays cached for the life of the process, so a reused
    client cannot prove a rebuilt bundle. A timed (`run_seconds`) mute run is
    muted at the OS layer and unmuted again before returning; an unbounded one
    leaves the client running and still muted, and the report says so via
    `muted` and `unmuted_again`. A *listening* run must not be muted, and says
    so in its report.
    """
    refuse_while_held("launch a client")
    if shutil.which(steam_bin) is None:
        raise PipelineError(f"{steam_bin!r} is not on PATH; set --steam-bin to the Steam launcher")
    logs = log_dir or client_log_dir(game_dir)
    # Whether the deployed mod ships a Localization.csv decides whether its
    # absence from the log is a failure or the correct answer. An unknown mods
    # directory answers "do not require it" rather than raising: this is a
    # refinement of a verdict, never a reason to fail a launch.
    mods: Path | None = None
    with contextlib.suppress(PipelineError, OSError):
        mods = user_mods_dir(game_dir)
    session = os.environ.get(LOCK_SESSION_ENV) or new_session_id()
    with held_lock(session):
        # Inside the hold, not before it. The process check is what makes this
        # run a fresh client, and a check taken before the lock belongs to a
        # client this run never contended for: another session could take the
        # lock and start the game in the gap, and this run would then launch
        # over it, hold the lock it shares, and report a rebuild proved by a
        # client that was already warm. `held_lock` above is the check that
        # counts; this one is the client it guards.
        if running_client_pids():
            raise PipelineError(
                "a 7 Days to Die client is already running; close it first. A reused client "
                "keeps the old bundle cached and proves nothing about a rebuild."
            )
        started_at = time.time()
        command = launch_command(steam_bin, extra_args)
        try:
            subprocess.run(command, check=False, timeout=STEAM_LAUNCH_TIMEOUT)
        except OSError as exc:
            # The which() probe above catches a missing binary; this catches
            # the exec that still failed (permissions, ENOEXEC), so it reaches
            # the caller as one ERROR line instead of a raw traceback.
            raise PipelineError(f"cannot launch through {steam_bin}: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise PipelineError(
                f"{steam_bin} did not return within {STEAM_LAUNCH_TIMEOUT:.0f}s of "
                "-applaunch. Steam's own single-instance lock or a modal dialog is "
                "the usual cause; the client lock has been released."
            ) from exc
        muted_indexes: list[int] = []
        unmuted = False
        try:
            if mute:
                # Collected as it goes: a pactl failure on the second stream
                # raises, and the `finally` below still has to undo the first.
                set_client_mute(True, applied=muted_indexes)
            if run_seconds:
                time.sleep(run_seconds)
                if mute and muted_indexes:
                    # While the stream still exists, so WirePlumber saves the
                    # unmuted state, not the mute.
                    set_client_mute(False, wait_seconds=5)
                    unmuted = True
            # An untimed launch hands the client to the person and returns, so
            # the log has to be waited for rather than demanded; a timed run
            # has already slept past it and finds it immediately.
            newest = latest_client_log(
                logs,
                written_after=started_at,
                wait_seconds=0.0 if run_seconds else LOG_APPEARS_WITHIN_SEC,
            )
        finally:
            # A mute this run applied and never undid is not this run's to
            # leave: WirePlumber persists the stream's state, so it silences
            # every later session of the game, not just this one. An untimed run
            # hands a live, muted client to a person on purpose, so that is the
            # one case where the mute stays — unless the run is unwinding
            # through an exception, which nobody handed the client to.
            unwinding = sys.exc_info()[0] is not None
            if mute and muted_indexes and not unmuted and (run_seconds or unwinding):
                with contextlib.suppress(PipelineError):
                    set_client_mute(False, wait_seconds=5)
            if run_seconds:
                # And a timed run owns its client's lifetime: whatever way the
                # window ended, the client must not survive to hold the
                # exclusivity check against every later run. The stop comes
                # after any needed unmute, because once the client exits there
                # is no stream whose state WirePlumber could save.
                stop_client(running_client_pids())
    return AcceptanceRun(
        # An untimed launch hands the client to a person the moment the log
        # exists, which is before the engine has loaded any mod; a timed run has
        # already slept past that. Both settle rather than snap-judge.
        log=scan_log_settled(
            newest,
            mod_name,
            ships_localization(mods, mod_name),
            # A timed run has already slept past the whole client lifetime, so
            # its log is complete and settling would only add latency. An
            # untimed launch returns the moment the log exists, which is before
            # any mod has loaded.
            timeout=0.0 if run_seconds else MARKERS_SETTLE_WITHIN_SEC,
        ),
        launched=command,
        run_seconds=run_seconds,
        muted=bool(muted_indexes),
        unmuted_again=unmuted,
    )


# ---------------------------------------------------------------------- CLI


def game_dir_from_env(env: Mapping[str, str] | None = None) -> Path | None:
    """`SEVEN_DAYS_TO_DIE_DIR`, or None — the same override every derivation honours."""
    environment = os.environ if env is None else env
    value = environment.get("SEVEN_DAYS_TO_DIE_DIR")
    return Path(value) if value else None


def where_info(game_dir: Path | None) -> dict[str, object]:
    """The per-user paths and launch line a consumer asks `client where` for.

    One shape serves both the CLI's `where` command and the API/operation of
    the same name; a derivation that raises because the game directory is not
    below a Steam library is reported as None rather than failing the report.
    """
    return {
        "game_dir": str(game_dir) if game_dir else None,
        "compatdata": _maybe(compatdata_dir, game_dir),
        "user_data": _maybe(proton_user_data_dir, game_dir),
        "mods_dir": _maybe(user_mods_dir, game_dir),
        "log_dir": _maybe(client_log_dir, game_dir),
        "launch": launch_command(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="shamway client",
        description="fresh-client acceptance: deploy, launch, mute, scan the client log,"
        " and capture what a person saw",
    )
    parser.add_argument(
        "--game-dir", type=Path, default=None, help="defaults to SEVEN_DAYS_TO_DIE_DIR"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    where = sub.add_parser("where", help="print the per-user Mods/ and logs/ paths the client uses")
    where.add_argument("--json", action="store_true", help="emit machine-readable output")

    deploy = sub.add_parser(
        "deploy", help="copy the deployable modlet into the client's Mods/ folder"
    )
    deploy.add_argument("mod_root", type=Path, help="the modlet directory to deploy")
    deploy.add_argument(
        "--name", default=None, help="folder name; defaults to the ModInfo.xml Name"
    )
    deploy.add_argument("--mods-dir", type=Path, default=None)
    deploy.add_argument("--keep-existing", action="store_true", help="fail instead of replacing")

    launch = sub.add_parser(
        "launch", help="start a fresh client through Steam (refuses if one runs)"
    )
    launch.add_argument(
        "--mute", action="store_true", help="mute at the OS audio layer; never for a listening run"
    )
    launch.add_argument(
        "--run-seconds", type=int, default=None, help="stop the client after this long"
    )
    launch.add_argument("--mod-name", default=None, help="require 'Loaded Mod: NAME' in the log")
    launch.add_argument("--steam-bin", default="steam")
    launch.add_argument("--log-dir", type=Path, default=None)
    launch.add_argument("--json", action="store_true", help="emit machine-readable output")
    launch.add_argument("extra", nargs="*", help="additional client arguments")

    hold = sub.add_parser(
        "hold",
        help="run a command while holding the shared client lock, for a raw Mods/ write",
    )
    hold.add_argument(
        "--action",
        default="write into the shared Mods folder",
        help="what the refusal message says this run was trying to do",
    )
    # Not `command`: the subparser's own dest is `command`, and a positional of
    # the same name overwrites it, so dispatch falls through to "unknown
    # command" and the guard silently never runs.
    hold.add_argument("argv", nargs="+", help="the command to run under the lock")

    log = sub.add_parser("log", help="find the newest client log and classify it")
    log.add_argument("--path", type=Path, default=None, help="a specific log instead of the newest")
    log.add_argument("--mod-name", default=None)
    log.add_argument("--log-dir", type=Path, default=None)
    log.add_argument("--json", action="store_true", help="emit machine-readable output")

    mute = sub.add_parser("mute", help="mute the running client's audio stream")
    mute.add_argument("--wait", type=int, default=60)
    unmute = sub.add_parser("unmute", help="unmute it, and report saved WirePlumber state")
    unmute.add_argument("--wait", type=int, default=5)

    shot = sub.add_parser(
        "capture",
        help="record one screenshot and its observable, for the human visual sign-off",
    )
    shot.add_argument("label", nargs="?", help="how this frame is cited later, e.g. held-nuke")
    shot.add_argument("--observable", default="", help="what the reviewer is being asked to check")
    shot.add_argument(
        "--wait",
        type=float,
        default=0.0,
        metavar="SECONDS",
        help="setup time before the shutter, to frame the shot in the client",
    )
    shot.add_argument(
        "--out", type=Path, default=None, help="evidence directory (default .local/acceptance)"
    )
    shot.add_argument(
        "--file", type=Path, default=None, help="record an image already taken instead of capturing"
    )
    shot.add_argument(
        "--clip",
        type=Path,
        default=None,
        help="adopt an already-captured 7dtd-playtest clip directory (frames, muxed "
        "video, client.log) instead of taking a screenshot; the same record, one level up",
    )
    shot.add_argument("--list", action="store_true", help="print the manifest recorded so far")
    shot.add_argument(
        "--allow-no-client",
        action="store_true",
        help="capture even though no client is running;"
        " a frame of a menu proves nothing about an asset",
    )
    shot.add_argument("--json", action="store_true", help="emit machine-readable output")

    discord = sub.add_parser("disable-discord", help="set DiscordDisabled in the Proton user.reg")
    discord.add_argument("--user-reg", type=Path, default=None)

    args = parser.parse_args(argv)
    game_dir = args.game_dir or game_dir_from_env()
    try:
        return _dispatch(args, game_dir)
    except PipelineError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


def _dispatch(args: argparse.Namespace, game_dir: Path | None) -> int:
    if args.command == "where":
        info = where_info(game_dir)
        if args.json:
            print(json.dumps(info, indent=2))
        else:
            for key, value in info.items():
                print(f"{key:12} {value if not isinstance(value, list) else ' '.join(value)}")
        return 0
    if args.command == "deploy":
        name = args.name or read_mod_name(args.mod_root / "ModInfo.xml")
        mods_dir = args.mods_dir or user_mods_dir(game_dir)
        # Guarded here rather than on entry: the lock guards the *write*, and a
        # malformed modlet should say so whoever happens to hold the client.
        # The Mods/ folder is shared with that holder, so the write happens
        # under the held lock — refusing and copying as two separate steps
        # leaves a window where an acquirer slips between them and loads this
        # deployment into their next launch.
        with hold_for_write("deploy into the shared Mods folder"):
            copied = deploy_mod(args.mod_root, mods_dir, name, replace=not args.keep_existing)
        print(f"deployed {name} to {mods_dir / name}: {', '.join(copied)}")
        return 0
    if args.command == "launch":
        if args.run_seconds is not None and args.run_seconds < 0:
            # time.sleep raises a bare ValueError, and a traceback names
            # neither the flag nor the command; every other boundary here
            # refuses with a single ERROR line.
            raise PipelineError("--run-seconds must not be negative")
        run = fresh_client_run(
            game_dir,
            args.mod_name,
            run_seconds=args.run_seconds,
            mute=args.mute,
            steam_bin=args.steam_bin,
            extra_args=tuple(args.extra),
            log_dir=args.log_dir,
        )
        if args.json:
            print(json.dumps(run.as_dict(), indent=2))
        else:
            _print_log_report(run.log)
            print(
                f"AUDIO {'muted at the OS layer (not a listening run)' if run.muted else 'unmuted'}"
            )
        return 0 if run.log.ok else 1
    if args.command == "hold":
        # For writers this package does not own: a shell script copying the
        # harness mods in, a one-off `cp` a person is about to run. Those
        # bypass `deploy`'s guard entirely and land in whatever run currently
        # holds the client, which is how a live session's Mods folder gets
        # rewritten underneath it. Running them here puts them behind the same
        # flock every other writer serializes through.
        with hold_for_write(args.action):
            completed = run_held_command(args.argv)
        return completed.returncode
    if args.command == "log":
        path = args.path or latest_client_log(args.log_dir or client_log_dir(game_dir))
        # The Mods/ directory only refines the verdict (whether a missing
        # localization line is a failure); a host that cannot derive it can
        # still classify the log it was handed, so it answers "do not require
        # it" rather than refusing, the way launch does.
        mods: Path | None = None
        with contextlib.suppress(PipelineError, OSError):
            mods = user_mods_dir(game_dir)
        report = scan_log(path, args.mod_name, ships_localization(mods, args.mod_name))
        if args.json:
            print(json.dumps(report.as_dict(), indent=2))
        else:
            _print_log_report(report)
        return 0 if report.ok else 1
    if args.command == "mute":
        changed = set_client_mute(True, args.wait)
        print(f"muted sink inputs: {changed or 'none found'}")
        return 0 if changed else 1
    if args.command == "unmute":
        changed = set_client_mute(False, args.wait)
        print(f"unmuted sink inputs: {changed or 'none found (the game must be running)'}")
        state = wireplumber_state_file()
        saved = saved_mute_state(state)
        if saved:
            print(
                f"WirePlumber still saves the game as muted in {state}; start the game and run "
                "unmute again, or edit that file and `systemctl --user restart wireplumber`",
                file=sys.stderr,
            )
            return 1
        return 0
    if args.command == "capture":
        return _capture(args)
    if args.command == "disable-discord":
        user_reg = args.user_reg
        if user_reg is None:
            prefix = compatdata_dir(game_dir) if game_dir else None
            if prefix is None:
                raise PipelineError("pass --user-reg or a Steam-library game dir")
            user_reg = prefix / "pfx/user.reg"
        if disable_discord_integration(user_reg):
            print(f"DiscordDisabled set in {user_reg}")
            return 0
        print(
            f"no DiscordDisabled entry in {user_reg}; launch the game once first", file=sys.stderr
        )
        return 1
    raise PipelineError(f"unknown command {args.command}")


def _capture(args: argparse.Namespace) -> int:
    """`client capture`: record a frame and what it was meant to show.

    The client-running check is not bureaucracy. A screenshot of a main menu,
    or of the terminal the operator alt-tabbed to, files cleanly into the
    manifest and looks exactly like evidence to the next reader.
    """
    root = args.out or DEFAULT_ROOT

    if args.list:
        entries = read_manifest(root)
        if args.json:
            print(json.dumps(entries, indent=2, sort_keys=True))
            return 0
        if not entries:
            print(f"no captures recorded under {root}")
            return 0
        for record in entries:
            subject = record.get("directory") or record.get("file") or "?"
            files = record.get("files")
            detail = f" ({len(files)} file(s))" if isinstance(files, list) else ""
            print(f"{record.get('label', '?'):24} {subject}{detail}")
            print(f"{'':24} {record.get('observable') or '(no observable recorded)'}")
        print()
        print("A recorded frame is not a verdict. Only a person signs these off.")
        return 0

    if not args.label.strip():
        raise PipelineError("capture needs a LABEL, or --list to print the manifest")

    supplied = [name for name, value in (("--file", args.file), ("--clip", args.clip)) if value]
    if len(supplied) > 1:
        raise PipelineError(
            f"capture takes {supplied[0]} or {supplied[1]}, never both: one is a single "
            "frame somebody already took, the other is a captured clip directory"
        )
    if args.wait and supplied:
        # A wait frames a shutter this command is about to press. With --file or
        # --clip nothing is captured, so a silent wait is a pause the caller
        # asked for and never got.
        raise PipelineError(
            f"--wait only applies to a frame this command takes itself; {supplied[0]} "
            "records something already captured"
        )

    entry: Capture | ClipCapture
    if args.clip is not None:
        entry = record_existing_clip(args.clip, args.label, args.observable, root)
    elif args.file is not None:
        entry = record_existing(args.file, args.label, args.observable, root)
    else:
        if not args.allow_no_client and not running_client_pids():
            raise PipelineError(
                "no 7DaysToDie.exe is running, so there is nothing to look at. Start "
                "one with 'shamway client launch', or pass --allow-no-client if you "
                "really mean to capture whatever is on screen."
            )
        entry = capture(args.label, args.observable, root, args.wait)

    if args.json:
        print(json.dumps(entry.as_dict(), indent=2, sort_keys=True))
        return 0
    subject = entry.directory if isinstance(entry, ClipCapture) else Path(root) / entry.file
    print(f"captured {subject} (via {entry.backend})")
    if isinstance(entry, ClipCapture):
        print(f"clip files: {', '.join(item.name for item in entry.files)}")
    if entry.observable:
        print(f"look for: {entry.observable}")
    for note in entry.notes:
        print(f"note: {note}")
    print("Recorded, not accepted. The verdict is yours to write into the manifest.")
    return 0


def _maybe(fn: Callable[[Path], Path | None], game_dir: Path | None) -> str | None:
    if game_dir is None:
        return None
    try:
        value = fn(game_dir)
    except PipelineError:
        return None
    return str(value) if value is not None else None


def _print_log_report(report: LogReport) -> None:
    print("CLIENT LOG")
    print(f"  {report.log}")
    print("FOUND")
    for key, line in report.found.items():
        print(f"  {key:26} {line}")
    if report.missing_positive:
        print("MISSING")
        meaning_for = {marker.key: marker.meaning for marker in markers_for(report.mod_name)}
        for key in report.missing_positive:
            print(f"  {key:26} {meaning_for[key]}")
    if report.problems:
        print("PROBLEMS")
        for line in report.problems:
            print(f"  {line}")
    if report.warnings:
        print("WARNINGS (not failed: may be vanilla's)")
        for line in report.warnings:
            print(f"  {line}")
    print("RESULT")
    print(f"  {'PASS: log is clean and the mod loaded' if report.ok else 'FAIL: see above'}")
    print("  This proves loadability. Whether the asset looks or sounds right is a human call.")


if __name__ == "__main__":
    raise SystemExit(main())
