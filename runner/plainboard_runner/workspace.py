"""Workspace preparation and process environment for agent runs."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import logging
import os
import re
import signal
import shutil
import tempfile
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from plainboard_protocol import SCRATCH, Credentials, FolderMove, RepoSpec, WorkspaceSpec, sign_in

from . import push_check
from .config import WORKSPACES_ROOT

log = logging.getLogger(__name__)

FETCH_TIMEOUT_SECONDS = 120
SETUP_TIMEOUT_SECONDS = 1800

# Scripts that succeeded since this container started, and the secrets they had to do without (WorkspaceSpec.setup_lacks).
# In memory on purpose: system packages are gone after a rebuild, so every script has to run again.
_setup_done: set[tuple[str, frozenset[str]]] = set()
_setup_failed: Counter[tuple[str, frozenset[str]]] = Counter()  # ... that failed without some secrets
SETUP_TRIES = 3  # so often such a script is tried: without the secret it would fail in every turn
_setup_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)  # by script: turns with the same one wait for the install instead of repeating it
_setup_running: set[str] = set()
_setup_starts = 0  # scripts started so far: whether one ran beside another
_setup_killed = False  # a script was stopped half way: dpkg may have to finish first
SETUP_MARK = "PLAINBOARD_SETUP"  # in a script's environment: what belongs to it is found by it
SETUP_END_SECONDS = 2.0  # a stopped script's processes get this long to end by themselves
REPAIR_SECONDS = 120

Say = Callable[[str, str], Awaitable[None]]  # a phase of the turn (``PhaseEvent``) and its detail


async def _say_nothing(_phase: str, _detail: str) -> None:
    pass


class WorkspaceError(RuntimeError):
    code: int | None = None  # the exit code of a command that failed


def resolve_workspace(spec: WorkspaceSpec) -> Path:
    path = Path(spec.path).resolve()
    root = WORKSPACES_ROOT.resolve()
    if path != root and root not in path.parents:
        raise WorkspaceError(f"Workspace {path} is outside {root}")
    return path


def project_folder(path: str) -> Path:
    """A folder that may be deleted with a project: below the workspaces root, never the root itself."""
    found = resolve_workspace(WorkspaceSpec(path=path))
    if found == WORKSPACES_ROOT.resolve():
        raise WorkspaceError("Not the folder of one project")
    return found


def remove_folder(path: Path) -> bool:
    """Delete a folder with everything in it. False: there was none."""
    if path.is_symlink():  # the link goes, never what it points at
        path.unlink()
        return True
    if not path.exists():
        return False
    shutil.rmtree(path)
    return True


def _movable(path: str) -> Path:
    """A folder below the workspaces root, never the root itself. A link is moved as a link."""
    found = Path(os.path.abspath(path))
    root = WORKSPACES_ROOT.resolve()
    parent = found.parent.resolve()
    if found.name in ("", ".", "..") or (parent != root and root not in parent.parents):
        raise WorkspaceError(f"{path} is not a folder below {root}")
    return parent / found.name


def move_folders(moves: list[FolderMove]) -> int:
    """Rename folders in place (a project's or repository's new name), so everything in them stays:
    uncommitted work, stashes, local branches, snapshots. All or none: a target that exists refuses
    all of them, and a rename that fails takes back the ones before it. Returns how many moved."""
    todo: list[tuple[Path, Path]] = []
    for move in moves:
        source, target = _movable(move.source), _movable(move.target)
        if source == target or not (source.exists() or source.is_symlink()):
            continue
        if target.exists() or target.is_symlink():
            raise WorkspaceError(f"{target} exists already")
        todo.append((source, target))
    done: list[tuple[Path, Path]] = []
    try:
        for source, target in todo:
            target.parent.mkdir(parents=True, exist_ok=True)
            os.rename(source, target)
            done.append((source, target))
    except OSError:
        for source, target in reversed(done):
            os.rename(target, source)
        raise
    return len(done)


def git_env(creds: Credentials) -> dict[str, str]:
    env: dict[str, str] = {
        "GIT_AUTHOR_NAME": creds.git_author_name,
        "GIT_AUTHOR_EMAIL": creds.git_author_email,
        "GIT_COMMITTER_NAME": creds.git_author_name,
        "GIT_COMMITTER_EMAIL": creds.git_author_email,
        "GIT_TERMINAL_PROMPT": "0",
    }
    if creds.github_token:
        env["GH_TOKEN"] = creds.github_token
        env["GITHUB_TOKEN"] = creds.github_token
    return env


SSH_COMMAND = "core.sshCommand"
AUTH_MARKER = "plainboard.auth"  # set in clones whose git config carries a repository's own access


def _key_file(key: str) -> Path:
    """The private key as a file only the agent user can read (ssh refuses anything else)."""
    folder = Path.home() / ".plainboard" / "git-keys"
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)
    path = folder / hashlib.sha256(key.encode()).hexdigest()[:32]
    if not path.exists():
        path.touch(mode=0o600)
        path.write_text(key.strip() + "\n")
        path.chmod(0o600)
    return path


def _header_key(url: str) -> str:
    """The token goes only to the repository's own host, never to e.g. a submodule's."""
    parts = urlsplit(url)
    return f"http.{parts.scheme}://{parts.netloc.rsplit('@', 1)[-1]}/.extraHeader"


def _over_ssh(url: str) -> bool:
    return not url.startswith(("https://", "http://", "file://", "/")) and (url.startswith("ssh://") or "@" in url.split(":", 1)[0])


def repo_config(repo: RepoSpec, creds: Credentials | None = None) -> dict[str, str]:
    """Git config that makes git use the repository's own access, or for an SSH address the general
    SSH key (empty: nothing to set, e.g. the GitHub token through the credential helper)."""
    key = repo.ssh_key or (creds.git_ssh_key if creds and not repo.token and _over_ssh(repo.url) else None)
    if key:
        return {SSH_COMMAND: f"ssh -i {_key_file(key).as_posix()} -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"}
    if repo.token and repo.url.startswith(("https://", "http://")):
        basic = base64.b64encode(f"{repo.token_user or 'x-access-token'}:{repo.token}".encode()).decode()
        return {_header_key(repo.url): f"Authorization: Basic {basic}"}
    return {}


def _no_secrets(text: str, repo: RepoSpec, creds: Credentials | None = None) -> str:
    """Error texts quote the command line, which carries the token's header, and may quote an address with a password in it."""
    for value in (*repo_config(repo, creds).values(), repo.token):
        if value:
            text = text.replace(value, "[access]")
    return re.sub(r"(https?://)[^/@\s']+@", r"\1", text)


def git_problem(error: str, repo: RepoSpec, creds: Credentials | None = None) -> str:
    """The end of a git error without secrets; where git could not sign in, with where the access is entered."""
    text = _no_secrets(error, repo, creds)
    return text[-300:] + sign_in.hint(text, bool(repo.token or repo.ssh_key))


def config_args(repo: RepoSpec, creds: Credentials | None = None) -> list[str]:
    return [arg for key, value in repo_config(repo, creds).items() for arg in ("-c", f"{key}={value}")]


async def _sync_auth(target: Path, repo: RepoSpec, env: dict[str, str], creds: Credentials | None = None) -> None:
    """Keep the clone's own git config in line with the repository's access, so the agent's git
    commands (push, fetch) work like the runner's. Clones without our marker are left alone."""
    wanted = repo_config(repo, creds)
    try:
        marked = bool(await run_cmd(["git", "config", "--local", "--get", AUTH_MARKER], cwd=target, env=env))
    except WorkspaceError:
        marked = False
    if not wanted and not marked:
        return
    stale = [SSH_COMMAND] + ([_header_key(repo.url)] if repo.url.startswith(("https://", "http://")) else [])
    for key in [k for k in stale if k not in wanted] + ([] if wanted else [AUTH_MARKER]):
        try:
            await run_cmd(["git", "config", "--local", "--unset-all", key], cwd=target, env=env)
        except WorkspaceError:
            pass  # was not set
    for key, value in wanted.items():
        await run_cmd(["git", "config", "--local", key, value], cwd=target, env=env)
    if wanted:
        await run_cmd(["git", "config", "--local", AUTH_MARKER, "ssh" if SSH_COMMAND in wanted else "token"], cwd=target, env=env)


def tool_env(creds: Credentials) -> dict[str, str]:
    """Environment for the agent's own commands: the user's secrets, then git (git wins), and the check of its pushes."""
    return {**creds.secrets, **git_env(creds), **push_check.environment(creds)}


def _kill(proc: asyncio.subprocess.Process) -> None:
    """With what it started (git's helpers): each command leads a process group of its own."""
    with contextlib.suppress(ProcessLookupError, PermissionError):  # it ended just now
        os.killpg(proc.pid, signal.SIGKILL)


def _kill_started(starting: asyncio.Future[asyncio.subprocess.Process]) -> None:
    if not starting.cancelled() and starting.exception() is None:
        _kill(starting.result())


async def _start(args: list[str], cwd: Path | None, env: dict[str, str], **options: Any) -> asyncio.subprocess.Process:
    # asyncio waits forever when it is cancelled while it starts a process: the start is always let finish.
    starting = asyncio.ensure_future(
        asyncio.create_subprocess_exec(
            *args,
            cwd=str(cwd) if cwd else None,
            env={**os.environ, **env},
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
            **options,
        )
    )
    try:
        return await asyncio.shield(starting)
    except asyncio.CancelledError:
        starting.add_done_callback(_kill_started)
        raise


async def run_cmd(args: list[str], cwd: Path | None, env: dict[str, str], timeout: float = 600) -> str:
    proc = await _start(args, cwd, env, stdout=asyncio.subprocess.PIPE)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except (TimeoutError, asyncio.CancelledError) as exc:
        _kill(proc)
        if isinstance(exc, TimeoutError):
            raise WorkspaceError(f"Command timed out: {' '.join(args[:2])}") from None
        raise
    text = out.decode(errors="replace").strip()
    if proc.returncode != 0:
        error = WorkspaceError(f"{' '.join(args[:2])} failed: {text[-1000:]}")
        error.code = proc.returncode
        raise error
    return text


async def _follow_url(target: Path, repo: RepoSpec, env: dict[str, str]) -> None:
    """The repository got another address: only origin changes, the clone and its work stay."""
    try:
        current = await run_cmd(["git", "remote", "get-url", "origin"], cwd=target, env=env)
    except WorkspaceError:
        return  # no origin: not ours to set
    if not current or current == repo.url:
        return
    log.info("Origin of %s: %s -> %s", target, current, repo.url)
    await run_cmd(["git", "remote", "set-url", "origin", repo.url], cwd=target, env=env)
    if current.startswith(("https://", "http://")) and _header_key(current) != (_header_key(repo.url) if repo.url.startswith(("https://", "http://")) else None):
        try:  # the old host's token header goes with the old address
            await run_cmd(["git", "config", "--local", "--unset-all", _header_key(current)], cwd=target, env=env)
        except WorkspaceError:
            pass  # was not set


async def _update_clone(repo: RepoSpec, target: Path, env: dict[str, str], *, shared: bool, creds: Credentials | None = None) -> str | None:
    """Bring an existing clone up to date without touching local work. Returns a problem, if any."""
    name = repo.name
    if not (target / ".git").exists():
        return None
    try:
        if not shared:
            await _follow_url(target, repo, env)
        await _sync_auth(target, repo, env, creds)
        await run_cmd(["git", "fetch", "--all", "--prune"], cwd=target, env=env, timeout=FETCH_TIMEOUT_SECONDS)
    except WorkspaceError as exc:
        return f"Could not update '{name}', it may be out of date: {git_problem(str(exc), repo, creds)}"
    if shared:  # the user's own folder: only refresh the remote branches
        return None
    try:
        if not await run_cmd(["git", "status", "--porcelain", "--untracked-files=no"], cwd=target, env=env):
            await run_cmd(["git", "merge", "--ff-only", "@{u}"], cwd=target, env=env)
    except WorkspaceError as exc:  # no upstream or own commits: local work stays as it is
        log.info("Not fast-forwarding %s: %s", name, exc)
    return None


def _setup_is_done(key: str, lacks: frozenset[str]) -> bool:
    """A run that had all this one would have (or more) counts for it."""
    return any(done == key and without <= lacks for done, without in _setup_done)


async def _run_setup(script: str, cwd: Path, env: dict[str, str], say: Say = _say_nothing, lacks: frozenset[str] = frozenset()) -> str | None:
    """Run the project's setup script once per container and version. Returns a problem, if any. Different scripts run
    beside each other; what they share is kept apart by apt_queue.py, and one that failed beside another runs once more.
    ``lacks``: secrets this agent does not get. An agent that gets more of them runs the script once more."""
    key = hashlib.sha256(script.encode()).hexdigest()
    if _setup_is_done(key, lacks):
        return None
    lock = _setup_locks[key]
    if lock.locked():
        await say("setup_wait", "")
    async with lock:
        if _setup_is_done(key, lacks):
            return None
        without = f"This agent does not get these secrets of the project, which the script may need: {', '.join(sorted(lacks))}. " if lacks else ""
        if lacks and _setup_failed[key, lacks] >= SETUP_TRIES:
            return (
                f"The project's setup script is not run for you again, so tools may be missing: it failed {SETUP_TRIES} times. {without}"
                "It counts as done for you once it succeeds for an agent that gets them; if what is missing stops you, say so in your report."
            )
        await say("setup", "")
        _setup_running.add(key)
        try:
            for again in (True, False):
                beside, before = len(_setup_running) > 1, _setup_starts
                log.info("Running setup script %s", key[:12])
                try:
                    await _run_script(script, cwd, env)
                    break
                except WorkspaceError as exc:
                    if exc.code is not None and again and (beside or _setup_starts > before + 1):
                        log.info("Setup script %s failed beside another one, once more: %s", key[:12], str(exc)[-300:])
                        continue
                    if lacks:
                        _setup_failed[key, lacks] += 1
                    return f"The project's setup script failed, so tools may be missing. {without}{str(exc)[-600:]}" if lacks else f"The project's setup script failed, so tools may be missing: {str(exc)[-600:]}"
        finally:
            _setup_running.discard(key)
        _setup_done.add((key, lacks))
    return None


async def _run_script(script: str, cwd: Path, env: dict[str, str]) -> None:
    """The script is over when its shell ends: what it leaves in the background (a server) goes on. Stopped or out of
    time, nothing of it stays."""
    global _setup_starts, _setup_killed
    _setup_starts += 1
    if _setup_killed:
        _setup_killed = False
        try:  # a dpkg that was cut off refuses every install until this
            await run_cmd(["sudo", "-n", "env", "DEBIAN_FRONTEND=noninteractive", "dpkg", "--configure", "-a"], cwd=None, env={}, timeout=REPAIR_SECONDS)
        except (WorkspaceError, OSError) as exc:
            log.info("dpkg had nothing to finish or could not: %s", exc)
    mark = uuid.uuid4().hex
    with tempfile.TemporaryFile() as out:
        proc = await _start(["bash", "-e", "-c", script], cwd, {**env, SETUP_MARK: mark}, stdin=asyncio.subprocess.DEVNULL, stdout=out)
        try:
            code = await asyncio.wait_for(proc.wait(), SETUP_TIMEOUT_SECONDS)
        except (TimeoutError, asyncio.CancelledError) as exc:
            _setup_killed = True
            ending = asyncio.create_task(asyncio.to_thread(_end_script, proc.pid, mark))
            while not ending.done():  # also when the turn is cancelled a second time: the next one with this script waits for it
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.wait([ending])
            if isinstance(exc, TimeoutError):
                raise WorkspaceError(f"It was stopped after {SETUP_TIMEOUT_SECONDS // 60} minutes") from None
            raise
        if code:
            out.seek(max(0, out.seek(0, os.SEEK_END) - 4000))
            error = WorkspaceError(f"exit code {code}: {out.read().decode(errors='replace').strip()[-1000:]}")
            error.code = code
            raise error


def _end_script(root: int, mark: str) -> None:
    """End every process of a setup script: its session, what descends from it (sudo starts sessions of its own) and what
    carries its mark (detached). First asked, then killed."""
    from . import leftovers  # it imports jobs, which imports this

    known = {root}
    deadline = time.monotonic() + SETUP_END_SECONDS
    asked: set[int] = set()
    for _ in range(100):
        procs = leftovers._processes()
        while more := {p.pid for p in procs if p.pid not in known and (p.ppid in known or p.session == root or (p.env or {}).get(SETUP_MARK) == mark)}:
            known |= more
        left = [p for p in procs if p.pid in known]
        if not left:
            return
        if time.monotonic() >= deadline:
            leftovers._signal(left, signal.SIGKILL)
        elif new := [p for p in left if p.pid not in asked]:
            asked |= {p.pid for p in new}
            leftovers._signal(new, signal.SIGTERM)
        time.sleep(0.1)
    log.warning("Processes of a stopped setup script do not end: %s", [p.pid for p in left])


async def prepare_workspace(spec: WorkspaceSpec, creds: Credentials, say: Say = _say_nothing) -> tuple[Path, list[str]]:
    """Create the agent's working directory, clone missing repositories into sub folders, update
    existing clones and run the project's setup script.

    Returns the workspace path and human-readable problems (a failing step must not block the agent;
    it is told about it instead). ``say``: told each step as it begins.
    """
    path = resolve_workspace(spec)
    path.mkdir(parents=True, exist_ok=True)
    if not spec.shared:
        (path / SCRATCH).mkdir(exist_ok=True)  # its work data, instead of the shared home (counted to its project)
    problems: list[str] = []
    for repo in spec.repos:
        target = (path / repo.name).resolve()
        if path not in target.parents:
            problems.append(f"Repository name '{repo.name}' is not a valid folder name")
            continue
        if target.exists() and any(target.iterdir()):
            await say("fetch", repo.name)
            if problem := await _update_clone(repo, target, git_env(creds), shared=spec.shared, creds=creds):
                problems.append(problem)
            continue
        args = ["git", *config_args(repo, creds), "clone"] + (["--branch", repo.branch] if repo.branch else []) + [repo.url, str(target)]
        log.info("Cloning %s into %s", repo.url, target)
        await say("clone", repo.name)
        try:
            await run_cmd(args, cwd=None, env=git_env(creds))
            await _sync_auth(target, repo, git_env(creds), creds)
        except WorkspaceError as exc:
            problems.append(f"Could not clone '{repo.name}' ({_no_secrets(repo.url, repo, creds)}): {git_problem(str(exc), repo, creds)}")
        except asyncio.CancelledError:  # stopped half way: the next turn would take what is there for a clone
            shutil.rmtree(target, ignore_errors=True)
            raise
    if spec.setup_script.strip() and (problem := await _run_setup(spec.setup_script, path, tool_env(creds), say, frozenset(spec.setup_lacks))):
        problems.append(problem)
    return path, problems
