"""Collaborate (#326): a ticket released for outside people as a GitHub issue. Off by default, per project.

The manager offers a ticket nobody works on, with a title and a text written for outsiders (``propose``). A person
publishes, changes or rejects it, or it is published at once (``Project.collab_settings``: ``publish``). That text is
all of the ticket GitHub ever gets, and ``check_public`` refuses private things in it, as in what the manager
answers later.

The published issue (``CollabOffer.issue_id``) is linked to the ticket. Who comments ``COMMAND`` there, or is assigned by
a maintainer, has it (``take``): the ticket is locked for the team until a pull request is taken over, a person takes it
back, or the person is silent for ``days``. If the team starts first, the issue says so. Both ways lock the ticket's
row first (``_lock``), so exactly one of them wins. ``follow`` (from the issue watcher, without a model) does the rest: the
command, assignees, pull requests, silence, and closing the issue once the ticket is done.

A pull request belongs to the release only while it is linked to the ticket (``released``): the taker's own that mentions the issue
is linked by itself, anybody else's once a person or the manager links it. Only there may the manager write.

Everything goes to GitHub through the issues' outbox (services/issues.py) but publishing, which needs the answer: if that got
lost, the issue is recognized by the token in its text (``_recover``) instead of being made twice. With the setting off
nothing is written on its own; what a person does (taking back, ending) still is.
"""

from __future__ import annotations

import ipaddress
import logging
import re
import secrets
import unicodedata
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_config
from ..models import COLLAB_ACTIVE, CollabOffer, Issue, IssueComment, IssueEvent, IssueSource, Landing, LandingStatus, Project, Repository, Task, TaskStatus, User, utcnow
from ..schemas import TaskUpdate
from ..security import decrypt
from . import board as board_service
from . import issues as issue_service
from . import secrets as secret_service
from . import settings as settings_service
from .errors import NotFound, ServiceError
from .github_issues import GitHub, GitHubError, parse_time

log = logging.getLogger(__name__)

COMMAND = "/take"
IS_COMMAND = re.compile(r"\s*/take[\s.!]*", re.IGNORECASE)  # the whole comment
DEFAULTS: dict[str, Any] = {"enabled": False, "publish": "approval", "days": 14}
PUBLISH = ("approval", "manager")
OUT = ("open", "taken", "taken_over", "started")  # published and not over
EVENTS = ("take", "untake", "finish")  # the outbox kinds of releases
FINAL = (401, 403, 404, 410, 422)  # GitHub's no: asking again changes nothing
MAX_TOLD = 20  # "somebody else has it" answers per state of an issue
LOST_AFTER = timedelta(minutes=10)  # a publication GitHub did not answer and no read has found
READ_WITHIN = timedelta(hours=1)  # nobody counts as silent while the repository could not be read
CLOSED_WAIT = timedelta(minutes=10)  # a merge closes the issue: its pull request may be read a moment later
OWN_ANSWER = timedelta(minutes=5)  # our answer changes the pull request too: no sign of the taker's
SECURITY = re.compile(r"\b(security|vulnerab\w*|cve-\d+|exploit\w*|xss|csrf|ssrf|rce|sql[ -]?injection|sicherheits?\w*|schwachstelle\w*)\b", re.IGNORECASE)


# --- settings ---------------------------------------------------------------------------------------------------


def settings(project: Project) -> dict[str, Any]:
    return {**DEFAULTS, **{k: v for k, v in (project.collab_settings or {}).items() if k in DEFAULTS}}


async def target(session: AsyncSession, project_id: int) -> IssueSource | None:
    return await session.scalar(select(IssueSource).where(IssueSource.project_id == project_id, IssueSource.collab.is_(True), IssueSource.kind == "github").limit(1))


async def enabled(session: AsyncSession, project: Project) -> bool:
    if not settings(project)["enabled"]:
        return False
    source = await target(session, project.id)
    return source is not None and source.enabled


async def settings_out(session: AsyncSession, project: Project) -> dict[str, Any]:
    source = await target(session, project.id)
    return {**settings(project), "source_id": source.id if source else None}


async def update_settings(session: AsyncSession, project: Project, changes: dict[str, Any]) -> dict[str, Any]:
    """``source_id``: a GitHub source; its pull requests are read from then on (the answers to a release)."""
    conf = {**settings(project), **{k: v for k, v in changes.items() if k in DEFAULTS and v is not None}}
    if changes.get("source_id") is not None:
        chosen = await issue_service.get_source(session, project.id, changes["source_id"])
        if chosen.kind != "github":
            raise ServiceError("Only a GitHub source can publish tickets.", 422)
        await session.execute(update(IssueSource).where(IssueSource.project_id == project.id, IssueSource.id != chosen.id).values(collab=False).execution_options(synchronize_session="fetch"))
        chosen.collab = True
        await session.flush()
    if conf["enabled"]:
        source = await target(session, project.id)
        if source is None:
            raise ServiceError("Choose the GitHub source the tickets are published to.", 422)
        if not source.pulls:
            source.pulls, source.sync_due_at = True, utcnow()
    project.collab_settings = conf
    await session.commit()
    issue_service.publish(project.id)
    return await settings_out(session, project)


# --- what is private --------------------------------------------------------------------------------------------

EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]{1,64}@[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}")
IPV4 = re.compile(r"(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}(?![\w.]*\d)")
IPV6 = re.compile(r"(?<![\w:])(?=[^\s:]*:[^\s:]*:)[0-9A-Fa-f:]{3,46}(?![\w:])")
TOKENS = re.compile(r"\b(?:gh[pousr]_\w{16,}|github_pat_\w{16,}|glpat-[\w-]{16,}|sk-[\w-]{16,}|AKIA[A-Z0-9]{12,}|xox[abp]-[\w-]{10,}|pb[a-z]_[\w-]{16,})|-----BEGIN [A-Z ]*PRIVATE KEY")
NUMBER = re.compile(r"(?<![\w/&])#(\d{1,9})\b|\bticket\s+(?:no\.?\s*|nr\.?\s*)?#?(\d{1,9})\b", re.IGNORECASE)
INVISIBLE = re.compile(r"[\u00ad\u200b-\u200f\u2060-\u2064\ufeff]")


def _is_private_ip(value: str) -> bool:
    try:
        ip = ipaddress.ip_address(value if value.endswith("::") else value.rstrip(":"))
    except ValueError:
        return False
    if ip.is_loopback or ip.is_unspecified:
        return False
    if ip.version == 6 and not any(c.isdigit() for c in value):
        return False  # Abc::Def in code
    documentation = ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24") if ip.version == 4 else ("2001:db8::/32",)
    return not any(ip in ipaddress.ip_network(net) for net in documentation)


async def _hosts(session: AsyncSession) -> set[str]:
    """Where this installation is reached."""
    config = get_config()
    urls = [await settings_service.get(session, "public_origin") or "", config.preview_origin, config.oidc_redirect_uri, config.mcp_oauth_resource, *config.allowed_origins.split(",")]
    found = set()
    for url in urls:
        try:
            host = urlsplit(url.strip()).hostname
        except ValueError:
            continue
        if host and host not in ("localhost", "127.0.0.1", "::1", "github.com"):
            found.add(host.lower())
    return found


async def _secret_values(session: AsyncSession, project: Project) -> dict[str, str]:
    from . import permissions

    credentials = await permissions.credentials(session, project)
    values = {**credentials.secrets, "GitHub token": credentials.github_token or "", "SSH key": credentials.git_ssh_key or ""}
    for r in await session.scalars(select(Repository).where(Repository.project_id == project.id)):
        values |= {f"token of {r.name}": decrypt(r.token_enc) or "", f"SSH key of {r.name}": decrypt(r.ssh_key_enc) or ""}
    for s in await session.scalars(select(IssueSource).where(IssueSource.project_id == project.id)):
        values |= {f"token of {s.name}": decrypt(s.token_enc) or "", f"webhook secret of {s.name}": decrypt(s.secret_enc) or ""}
    return {name: value.strip() for name, value in values.items() if len(value.strip()) >= secret_service.MIN_REDACT_LENGTH}


async def check_public(session: AsyncSession, project: Project, text: str, own_number: str | None = None) -> None:
    """Refuses (422) a text for GitHub that holds something private, with what it is; a secret by its name only.
    ``own_number``: the issue or pull request it is written in, whose number may be named."""
    raw, text = text, INVISIBLE.sub("", unicodedata.normalize("NFKC", text))
    low, found = text.lower(), []
    found += [f"the value of the secret {name}" for name, value in (await _secret_values(session, project)).items() if value in raw or value in text]
    if TOKENS.search(text):
        found.append("an access token or private key")
    for address in dict.fromkeys(EMAIL.findall(text)):
        domain = address.rsplit("@", 1)[1].lower()
        if not address.lower().startswith("git@") and domain not in ("example.com", "example.org", "example.net") and not domain.endswith(".example"):
            found.append(f"the e-mail address {address}")
    found += [f"the IP address {ip}" for ip in dict.fromkeys([*IPV4.findall(text), *IPV6.findall(text)]) if _is_private_ip(ip)]
    found += [f"this PlainBoard's address {host}" for host in sorted(await _hosts(session)) if re.search(rf"(?<![\w-]){re.escape(host)}(?![\w-])", low)]
    config = get_config()
    roots = {config.workspaces_root, config.runner_uploads_dir, str(config.uploads_dir), str(config.data_dir), "/home/agent"}
    found += [f"a path of this installation ({root}/...)" for root in sorted(r.rstrip("/") for r in roots if len(r.rstrip("/")) > 1) if re.search(rf"(?<![\w.-]){re.escape(root)}(?=/|\W|$)", text)]
    numbers = {int(a or b) for a, b in NUMBER.findall(text)} - ({int(own_number)} if (own_number or "").isdigit() else set())
    if numbers:
        known = sorted(await session.scalars(select(Task.number).where(Task.project_id == project.id, Task.number.in_(numbers))))
        found += [f"the internal ticket number {n} (a GitHub issue: write owner/name#{n})" for n in known]
    if found:
        raise ServiceError(f"Not sent: this text is public and holds {'; '.join(found[:8])}. Take it out and try again.", 422)


def _is_security(task: Task) -> bool:
    return bool(SECURITY.search(task.title) or any(SECURITY.search(label) for label in task.labels or []))


# --- reading ----------------------------------------------------------------------------------------------------


async def _lock(session: AsyncSession, task_id: int) -> None:
    """Until the next commit nobody else starts, offers or takes this ticket (on SQLite nobody writes at all)."""
    await session.execute(update(Task).where(Task.id == task_id).values(updated_at=Task.updated_at).execution_options(synchronize_session=False))


async def active(session: AsyncSession, task_id: int) -> CollabOffer | None:
    q = select(CollabOffer).where(CollabOffer.task_id == task_id, CollabOffer.state.in_(COLLAB_ACTIVE))
    return await session.scalar(q.execution_options(populate_existing=True))


async def get(session: AsyncSession, project_id: int, offer_id: int) -> CollabOffer:
    offer = await session.get(CollabOffer, offer_id, populate_existing=True)
    if offer is None or offer.project_id != project_id:
        raise NotFound("Release not found")
    return offer


async def listing(session: AsyncSession, project_id: int, which: str = "active") -> list[CollabOffer]:
    q = select(CollabOffer).where(CollabOffer.project_id == project_id)
    if which == "active":
        q = q.where(CollabOffer.state.in_(COLLAB_ACTIVE))
    return list(await session.scalars(q.order_by(CollabOffer.id.desc()).limit(200)))


async def waiting(session: AsyncSession, project_id: int) -> int:
    """Proposals a person has to decide."""
    return await session.scalar(select(func.count(CollabOffer.id)).where(CollabOffer.project_id == project_id, CollabOffer.state == "proposed")) or 0


async def of_tasks(session: AsyncSession, task_ids: list[int]) -> dict[int, CollabOffer]:
    """Per ticket its current release, else its last one that was done."""
    q = select(CollabOffer).where(CollabOffer.task_id.in_(task_ids), CollabOffer.state.in_((*COLLAB_ACTIVE, "done"))).order_by(CollabOffer.id)
    found: dict[int, CollabOffer] = {}
    for offer in await session.scalars(q):
        if offer.state != "done" or offer.task_id not in found:
            found[offer.task_id] = offer
    return found


async def outs(session: AsyncSession, offers: list[CollabOffer]) -> dict[int, dict[str, Any]]:
    """What the API shows of releases (schemas.CollabOut), by their id."""
    if not offers:
        return {}
    issues = {i.id: i for i in await session.scalars(select(Issue).where(Issue.id.in_([o.issue_id for o in offers if o.issue_id])))}
    tasks = {t.id: t for t in await session.scalars(select(Task).where(Task.id.in_([o.task_id for o in offers if o.task_id])))}
    pulls: dict[int, list[Issue]] = {}
    for pull in await session.scalars(select(Issue).where(Issue.kind == "pull", Issue.task_id.in_(list(tasks))).order_by(Issue.id)):
        pulls.setdefault(pull.task_id, []).append(pull)
    failed: dict[int, list[IssueEvent]] = {}
    for event in await session.scalars(select(IssueEvent).where(IssueEvent.issue_id.in_(list(issues)), IssueEvent.done_at.is_(None), IssueEvent.error != "").order_by(IssueEvent.id)):
        failed.setdefault(event.issue_id, []).append(event)
    out = {}
    for o in offers:
        issue, task = issues.get(o.issue_id or 0), tasks.get(o.task_id or 0)
        errors = [e.error for e in failed.get(o.issue_id or 0, []) if e.created_at >= o.changed_at]
        has = o.state in ("taken", "taken_over", "done") and bool(o.taker)
        out[o.id] = {
            "id": o.id, "state": o.state, "task_id": o.task_id, "task_number": task.number if task else None, "task_title": task.title if task else "",
            "title": o.title, "body": o.body, "author": o.author, "decided_by": o.decided_by, "note": o.note, "error": o.error or (errors[-1] if errors else ""),
            "issue_id": issue.id if issue else None, "number": issue.number if issue else None, "url": issue.url if issue else "",
            "taker": o.taker if has else "", "taken_at": o.taken_at if has else None, "published_at": o.published_at, "created_at": o.created_at, "changed_at": o.changed_at,
            "pulls": [{"issue_id": p.id, "number": p.number, "url": p.url, "author": p.author, "state": "merged" if (p.pull or {}).get("merged") else p.state}
                      for p in (pulls.get(o.task_id or 0, []) if o.issue_id else []) if _tied(p, o)],
        }  # fmt: skip
    return out


async def ticket_lines(session: AsyncSession, task: Task) -> list[str]:
    """For the agents' view of a ticket."""
    offer = await active(session, task.id)
    if offer is None:
        return []
    issue = await session.get(Issue, offer.issue_id) if offer.issue_id else None
    who = {
        "proposed": "proposed, waits for a person to publish it", "publishing": "being published", "open": "free to take, nobody has it yet",
        "taken": f"taken by {offer.taker} since {offer.taken_at:%Y-%m-%d}, locked for the team" if offer.taken_at else "taken", "taken_over": f"the team finishes the pull request of {offer.taker}",
        "started": "the team does it itself",
    }[offer.state]  # fmt: skip
    return [f"Released for others on GitHub{f' (issue id {issue.id}, {issue.url})' if issue else ''}: {who}."]


async def released(session: AsyncSession, issue: Issue) -> CollabOffer | None:
    """The release an issue or pull request belongs to: the published issue itself, or a pull request linked to its
    ticket. Not what an author claims, only what ``tie`` or a person or the manager linked."""
    states = (*OUT, "done")
    if issue.kind != "pull":
        return await session.scalar(select(CollabOffer).where(CollabOffer.issue_id == issue.id, CollabOffer.state.in_(states)).order_by(CollabOffer.id.desc()).limit(1))
    token = (issue.pull or {}).get("collab")
    if issue.task_id is None or not token:
        return None
    return await session.scalar(select(CollabOffer).where(CollabOffer.token == token, CollabOffer.task_id == issue.task_id, CollabOffer.source_id == issue.source_id, CollabOffer.state.in_(states)))


async def issue_ids(session: AsyncSession) -> set[int]:
    """The published issues: no templates, statuses or assignees of the issue settings go to them."""
    return set(await session.scalars(select(CollabOffer.issue_id).where(CollabOffer.issue_id.is_not(None))))


async def _pulls(session: AsyncSession, offer: CollabOffer) -> list[Issue]:
    if offer.task_id is None:
        return []
    linked = await session.scalars(select(Issue).where(Issue.task_id == offer.task_id, Issue.source_id == offer.source_id, Issue.kind == "pull").order_by(Issue.id))
    return [p for p in linked if _tied(p, offer)]


def _tied(pull: Issue, offer: CollabOffer) -> bool:
    """To this release: one of the ticket's earlier history says nothing about it."""
    return (pull.pull or {}).get("collab") == offer.token


def _merged(pull: Issue) -> bool:
    return bool((pull.pull or {}).get("merged"))


async def _working(session: AsyncSession, task_id: int) -> str:
    """What the team has going on a ticket, "" for nothing."""
    if await board_service.open_assignments(session, task_id):
        return "it has an open assignment"
    flying = (LandingStatus.WAITING, LandingStatus.TRAIN, LandingStatus.BACK, LandingStatus.STUCK)
    if await session.scalar(select(Landing.id).where(Landing.task_id == task_id, Landing.status.in_(flying)).limit(1)) or await board_service.carried(session, [task_id]):
        return "its branch is on the way"
    return ""


async def _not_offerable(session: AsyncSession, task: Task) -> str:
    if task.archived_at or task.status in (TaskStatus.DONE, TaskStatus.REVIEW):
        return "it is finished or in review"
    if why := await _working(session, task.id):
        return why
    linked = await session.execute(select(Issue, IssueSource.kind).join(IssueSource, IssueSource.id == Issue.source_id).where(Issue.task_id == task.id, Issue.state == "open"))
    for issue, kind in linked.all():
        if issue.kind == "pull":
            return f"it takes over pull request {issue.id}"
        if kind in issue_service.POLLED:
            return f"it already belongs to the public issue {issue.id}"
    return ""


# --- telling ----------------------------------------------------------------------------------------------------


def footer(days: int) -> str:
    return (
        f"\n\n---\n**Want to do this?** Comment `{COMMAND}` here and it is yours: the first one gets it assigned. Then open a pull request that mentions this issue. "
        f"After {days} days without a sign of you (a comment here or activity on your pull request) it is free again."
    )


async def _say(session: AsyncSession, offer: CollabOffer, text: str) -> None:
    """A comment of PlainBoard's own on the published issue, sent with the caller's commit."""
    comment = IssueComment(issue_id=offer.issue_id, author="PlainBoard", body=text, outgoing=True)
    session.add(comment)
    await session.flush()
    _queue(session, offer, "comment", {"comment_id": comment.id, "body": text, "author": "PlainBoard"})


def _queue(session: AsyncSession, offer: CollabOffer, kind: str, data: dict[str, Any]) -> None:
    session.add(IssueEvent(project_id=offer.project_id, source_id=offer.source_id, issue_id=offer.issue_id, kind=kind, data=data))


async def _writes(session: AsyncSession, offer: CollabOffer) -> bool:
    """The issue is there to be written to, and the project (still) wants it."""
    project = await session.get(Project, offer.project_id)
    return bool(offer.issue_id and offer.source_id and project and settings(project)["enabled"])


async def _tell(session: AsyncSession, project_id: int, text: str, *, wake: bool = False) -> None:
    """``wake``: there is something to do now; else it comes with the manager's next turn."""
    from ..orchestration import inbox
    from . import agents as agent_service

    if get_config().runnerless:
        return
    try:
        manager = await agent_service.get_manager(session, project_id)
    except NotFound:
        return
    await inbox.push(session, manager.id, text, wake_at=utcnow() if wake else None)


async def _show(session: AsyncSession, offer: CollabOffer, note: str = "") -> None:
    """After a commit: the ticket's history and everybody who looks at it."""
    task = await session.get(Task, offer.task_id) if offer.task_id else None
    if task is not None and note:
        await board_service.add_comment(session, task, note, author_kind="system")
    elif task is not None:
        await board_service.publish_task(session, task)
    issue_service.publish(offer.project_id)


def _become(offer: CollabOffer, state: str, note: str = "") -> None:
    offer.state, offer.changed_at, offer.told, offer.error = state, utcnow(), [], ""
    offer.note = note[:500]


async def _number(session: AsyncSession, offer: CollabOffer) -> str:
    task = await session.get(Task, offer.task_id) if offer.task_id else None
    return f"#{task.number}" if task else "(deleted)"


# --- offering and publishing ------------------------------------------------------------------------------------


async def propose(session: AsyncSession, project: Project, task: Task, title: str, body: str, *, author: str, transport: httpx.AsyncBaseTransport | None = None) -> CollabOffer:
    """The manager offers a ticket (again: the proposal gets the new text). Published at once where he may."""
    if not await enabled(session, project):
        raise ServiceError("Collaborate is off for this project (only the user turns it on).")
    if _is_security(task):
        raise ServiceError(f"Ticket #{task.number} is about security: such tickets are never offered.")
    title, body = _texts(title, body)
    await check_public(session, project, f"{title}\n\n{body}")
    source = await target(session, project.id)
    await _lock(session, task.id)
    await session.refresh(task)
    offer = await active(session, task.id)
    if offer is not None and offer.state != "proposed":
        await session.commit()
        raise ServiceError(f"Ticket #{task.number} is already released. Only the user ends a release.")
    if why := await _not_offerable(session, task):
        await session.commit()
        raise ServiceError(f"Ticket #{task.number} can't be offered: {why}.")
    if offer is None:
        offer = CollabOffer(project_id=project.id, task_id=task.id, token=secrets.token_hex(12), told=[])
        session.add(offer)
    offer.title, offer.body, offer.author, offer.source_id, offer.error = title, body, author[:200], source.id, ""
    await session.commit()
    if settings(project)["publish"] == "manager":
        return await publish(session, project, offer, transport=transport)
    await _show(session, offer, "Proposed as a public GitHub issue; a person publishes it.")
    return offer


def _texts(title: str, body: str) -> tuple[str, str]:
    title, body = " ".join(title.split())[:300], body.strip()
    if not title or not body:
        raise ServiceError("A release needs a title and a text.", 422)
    if len(body) > issue_service.MAX_BODY - 2000:
        raise ServiceError("The text is too long for a GitHub issue.", 422)
    return title, body


async def edit(session: AsyncSession, project: Project, offer: CollabOffer, title: str | None, body: str | None) -> CollabOffer:
    title, body = _texts(offer.title if title is None else title, offer.body if body is None else body)
    await check_public(session, project, f"{title}\n\n{body}")
    done = await session.execute(update(CollabOffer).where(CollabOffer.id == offer.id, CollabOffer.state == "proposed").values(title=title, body=body, updated_at=utcnow()).execution_options(synchronize_session=False))
    await session.commit()
    await session.refresh(offer)
    if not done.rowcount:
        raise ServiceError("Only a proposal can be changed: this one is decided already.", 409)
    await _show(session, offer)
    return offer


async def reject(session: AsyncSession, offer: CollabOffer, by: str, reason: str) -> CollabOffer:
    done = await session.execute(
        update(CollabOffer).where(CollabOffer.id == offer.id, CollabOffer.state == "proposed")
        .values(state="rejected", decided_by=by[:200], note=reason.strip()[:500], changed_at=utcnow()).execution_options(synchronize_session=False)
    )  # fmt: skip
    await session.commit()
    await session.refresh(offer)
    if not done.rowcount:
        raise ServiceError("Only a proposal can be rejected: this one is decided already.", 409)
    await _show(session, offer, f"{by or 'The user'} did not release this ticket for others{': ' + offer.note if offer.note else ''}.")
    await _tell(session, offer.project_id, f"{by or 'The user'} rejected your proposal to release ticket {await _number(session, offer)} on GitHub{': ' + offer.note if offer.note else ''}. The ticket is the team's.")
    return offer


async def publish(session: AsyncSession, project: Project, offer: CollabOffer, *, by: str = "", transport: httpx.AsyncBaseTransport | None = None) -> CollabOffer:
    """The proposal as an issue on GitHub. Checked again: secrets and the ticket may have changed since."""
    if not await enabled(session, project):
        raise ServiceError("Collaborate is off for this project.", 409)
    source = await target(session, project.id)
    await check_public(session, project, f"{offer.title}\n\n{offer.body}")
    task = await session.get(Task, offer.task_id) if offer.task_id else None
    if task is None:
        raise ServiceError("Its ticket is gone.", 409)
    if _is_security(task):
        raise ServiceError(f"Ticket #{task.number} is about security: such tickets are never offered.", 409)
    await _lock(session, task.id)
    await session.refresh(task)
    await session.refresh(offer)
    why = "" if offer.state == "proposed" else "it is decided already"
    if why := why or await _not_offerable(session, task):
        await session.commit()
        raise ServiceError(f"Ticket #{task.number} can't be published: {why}.", 409)
    _become(offer, "publishing")
    offer.source_id, offer.decided_by = source.id, by[:200]
    await session.commit()
    text = f"{offer.body}{footer(settings(project)['days'])}\n\n<!-- plainboard:{offer.token} -->"
    try:
        async with await issue_service.client(session, source, transport) as gh:
            data = await gh.create_issue(source.repo, offer.title, text)
        if not data.get("number"):
            raise GitHubError("GitHub's answer names no issue")
    except GitHubError as exc:
        offer.error = _plain(exc, source, "Issues: write")[:500]
        if exc.status is not None and exc.status < 500 or exc.retry_at:  # surely not made
            offer.state, offer.changed_at = "proposed", utcnow()
        await session.commit()
        await _show(session, offer)
        rest = "" if offer.state == "proposed" else " PlainBoard looks whether the issue was made all the same, and else offers it for publishing again."
        raise ServiceError(f"Not published: {offer.error}{rest}", 502) from exc
    await _published(session, offer, source, data)
    return offer


async def _published(session: AsyncSession, offer: CollabOffer, source: IssueSource, data: dict[str, Any]) -> None:
    """The issue GitHub made, linked to its ticket: never one of the new ones, also if the reading saw it first."""
    offer_id = offer.id
    try:
        async with session.begin_nested():
            issue, _ = await issue_service.upsert_issue(session, source, issue_service._issue_in(data), commit=False)
    except IntegrityError:  # read in this very moment
        issue, _ = await issue_service.upsert_issue(session, source, issue_service._issue_in(data), commit=False)
    offer = await session.get(CollabOffer, offer_id, populate_existing=True)
    if offer.task_id:
        await _lock(session, offer.task_id)
        await session.refresh(offer)
    if offer.issue_id is not None:
        await session.commit()
        return
    task = await session.get(Task, offer.task_id) if offer.task_id else None
    now = utcnow()
    offer.issue_id, offer.published_at, offer.error = issue.id, now, ""
    issue.task_id, issue.task_status, issue.seen, issue.attention_since, issue.delivered_at = (task.id if task else None), (task.status if task else ""), True, None, now
    if offer.state == "publishing":
        offer.state, offer.changed_at = "open", now
    elif offer.state == "started":  # the team started while GitHub was asked
        await _say_started(session, offer)
    await session.commit()
    await _show(session, offer, f"Published as GitHub issue {issue.url or issue.number}: others can take this ticket there.")


async def _recover(session: AsyncSession, offer: CollabOffer, source: IssueSource, now: datetime) -> None:
    """GitHub's answer to a publication got lost: the issue is found by its token once it is read, or was never made."""
    marker = f"plainboard:{offer.token}"
    issue = await session.scalar(select(Issue).where(Issue.source_id == source.id, Issue.kind == "issue", Issue.body.contains(marker)).limit(1))
    if issue is not None:
        data = {"number": issue.external_id, "title": issue.title, "body": issue.body, "state": issue.state, "html_url": issue.url, "user": {"login": issue.author}, "assignees": [{"login": x} for x in _names(issue)]}
        await _published(session, offer, source, data)
    elif offer.state == "started":
        if now - offer.changed_at > LOST_AFTER:
            await _end(session, offer, "The team started on it.")
    elif now - offer.changed_at > LOST_AFTER and source.last_sync_at and source.last_sync_at - offer.changed_at > LOST_AFTER and not source.last_error:
        offer.state, offer.changed_at = "proposed", utcnow()
        offer.error = offer.error or "GitHub did not answer, and the issue was not made. Publish it again."
        await session.commit()
        await _show(session, offer)


# --- the team starts --------------------------------------------------------------------------------------------


async def check_free(session: AsyncSession, task: Task) -> None:
    """Refuses work of the team on a ticket somebody outside has."""
    offer = await active(session, task.id)
    if offer is None or offer.state != "taken":
        return
    pull = next((p for p in await _pulls(session, offer) if p.state == "open"), None)
    project = await session.get(Project, offer.project_id)
    how = (
        f"Their pull request is issue id {pull.id}: take it over first (issue_to_ticket), then the team can finish it."
        if pull else f"It is free again after {settings(project)['days']} days without a sign of them, or when the user takes it back."
    )  # fmt: skip
    raise ServiceError(f"Ticket #{task.number} is taken by {offer.taker} on GitHub since {offer.taken_at:%Y-%m-%d}: the team does not work on it. {how}", 409)


async def starting(session: AsyncSession, task: Task) -> None:
    """The team starts on a ticket: called right before the assignment is written, committed with it. From here on
    nobody outside can take it."""
    await _lock(session, task.id)
    try:
        await check_free(session, task)
    except ServiceError:
        await session.commit()  # nothing changed: only the lock goes
        raise
    offer = await active(session, task.id)
    if offer is None or offer.state not in ("proposed", "publishing", "open"):
        return
    if offer.state == "proposed":
        _become(offer, "ended", "The team started on it.")
        return
    published = offer.state == "open"
    _become(offer, "started")
    if published and await _writes(session, offer):
        await _say_started(session, offer)


async def _say_started(session: AsyncSession, offer: CollabOffer) -> None:
    await _say(session, offer, "We have started on this ourselves, so it is no longer free to take. Thanks for your interest!")
    _queue(session, offer, "assigned", {"assignee": "PlainBoard"})


# --- somebody takes it, and gives it back ----------------------------------------------------------------------


async def take(session: AsyncSession, offer: CollabOffer, login: str, *, assigned_at: datetime | None = None, tell: bool = True, now: datetime | None = None) -> bool:
    """``login`` gets the ticket; False: it is not free (any more). ``assigned_at``: GitHub shows them as assignee already."""
    if offer.task_id is None:
        return False
    await _lock(session, offer.task_id)
    await session.refresh(offer)
    if offer.state != "open" or await _working(session, offer.task_id):
        await session.commit()
        return False
    _become(offer, "taken")
    offer.taker, offer.taken_at, offer.assigned_at = login[:200], now or utcnow(), assigned_at
    project = await session.get(Project, offer.project_id)
    if await _writes(session, offer):
        if assigned_at is None:
            _queue(session, offer, "take", {"login": login})
        await _say(session, offer, f"@{login}, this is yours now. Open a pull request that mentions this issue when you have something. After {settings(project)['days']} days without a sign of you it is free again.")
    await session.commit()
    await _show(session, offer, f"Taken by {login} on GitHub. The team does not work on it meanwhile.")
    if tell:
        await _tell(session, offer.project_id, f"Ticket {await _number(session, offer)} was taken by {login} on GitHub: locked for the team until their pull request comes or it is free again. Nothing to do now.")
    return True


async def give(session: AsyncSession, offer: CollabOffer, login: str) -> None:
    """The manager gives the ticket to somebody who asked for it in the issue's comments (else GitHub can't assign them)."""
    login = login.strip().lstrip("@")
    author = await session.scalar(
        select(IssueComment.author).where(IssueComment.issue_id == offer.issue_id, IssueComment.outgoing.is_(False), func.lower(IssueComment.author) == login.lower()).limit(1)
    )
    if author is None:
        raise ServiceError(f"{login} has not commented on this issue: GitHub only lets people be assigned who did.")
    if not await take(session, offer, author, tell=False):
        raise ServiceError(f"The ticket is not free: {STATE_WORDS[offer.state]}.", 409)


STATE_WORDS = {"open": "free to take", "taken": "somebody has it", "taken_over": "the team finishes a pull request", "started": "the team works on it", "done": "done", "ended": "the release is over"}


async def _set_free(session: AsyncSession, offer: CollabOffer, text: str, *, state: str = "open", by: str = "", expected: tuple[str, ...] = ("taken",), unassign: bool = True, write: bool = True) -> bool:
    """The taker lets go, or has to: the ticket is ``open`` again, or the team's (``started``)."""
    if offer.task_id:
        await _lock(session, offer.task_id)
    await session.refresh(offer)
    if offer.state not in expected:
        await session.commit()
        return False
    was, had = offer.state, offer.state in ("taken", "taken_over") and offer.taker
    _become(offer, state)
    offer.assigned_at, offer.decided_by = None, by[:200] or offer.decided_by
    if write and offer.issue_id and offer.source_id:
        if had and unassign:
            _queue(session, offer, "untake", {"login": offer.taker})
        source = await session.get(IssueSource, offer.source_id)
        if was == "started" and source.login:
            _queue(session, offer, "untake", {"login": source.login})  # PlainBoard's own account
        elif state == "started":
            _queue(session, offer, "assigned", {"assignee": "PlainBoard"})
        await _say(session, offer, text)
    await session.commit()
    return True


async def free(session: AsyncSession, offer: CollabOffer, by: str) -> CollabOffer:
    """A person takes it from who has it (or from the team), for others to take."""
    if offer.state == "started" and offer.task_id and (why := await _working(session, offer.task_id)):
        raise ServiceError(f"The team works on this ticket: {why}.", 409)
    if not await _set_free(session, offer, f"This is free again: comment `{COMMAND}` to take it.", by=by, expected=("taken", "started")):
        raise ServiceError(f"Nobody has to give this ticket back: {STATE_WORDS.get(offer.state, offer.state)}.", 409)
    await _show(session, offer, f"{by or 'The user'} made this ticket free for others again.")
    return offer


async def take_back(session: AsyncSession, offer: CollabOffer, by: str) -> CollabOffer:
    """A person takes the ticket back for the team; the issue stays open and says so."""
    if not await _set_free(session, offer, "We do this ourselves now, so it is no longer free to take. Thanks for your interest!", state="started", by=by, expected=("open", "taken")):
        raise ServiceError(f"There is nothing to take back: {STATE_WORDS.get(offer.state, offer.state)}.", 409)
    await _show(session, offer, f"{by or 'The user'} took this ticket back for the team.")
    await _tell(session, offer.project_id, f"{by or 'The user'} took ticket {await _number(session, offer)} back from GitHub: the team can work on it.", wake=True)
    return offer


async def end(session: AsyncSession, offer: CollabOffer, by: str) -> CollabOffer:
    """A person ends the release: the issue is closed as not planned and the ticket is an ordinary one again."""
    if offer.state not in OUT:
        raise ServiceError("Only a published release can be ended.", 409)
    await _end(session, offer, "ended by a person", "This is no longer offered here. Thanks for your interest!", by=by)
    await _show(session, offer, f"{by or 'The user'} ended the release of this ticket on GitHub.")
    await _tell(session, offer.project_id, f"{by or 'The user'} ended the release of ticket {await _number(session, offer)} on GitHub: it is the team's again.")
    return offer


async def _end(session: AsyncSession, offer: CollabOffer, note: str, text: str = "", by: str = "") -> None:
    """Over, without a result. ``text``: said in the issue, which is then closed; "" where there is nothing to close."""
    if offer.task_id:
        await _lock(session, offer.task_id)
    await session.refresh(offer)
    had = offer.state in ("taken", "taken_over") and offer.taker
    _become(offer, "ended", note)
    offer.decided_by = by[:200] or offer.decided_by
    if text and offer.issue_id and offer.source_id:
        if had:
            _queue(session, offer, "untake", {"login": offer.taker})
        _queue(session, offer, "finish", {"text": text, "reason": "not_planned"})
    issue = await session.get(Issue, offer.issue_id) if offer.issue_id else None
    for item in [*([issue] if issue else []), *await _pulls(session, offer)]:
        await _untie(session, item)
    await session.commit()


async def _untie(session: AsyncSession, item: Issue) -> None:
    for attachment in await issue_service.files(session, item.id):
        if attachment.task_id == item.task_id:
            attachment.task_id = None
    item.task_id, item.task_status = None, ""
    if item.kind == "pull":
        item.pull = {k: v for k, v in (item.pull or {}).items() if k != "collab"}
        if item.state == "open":
            issue_service.require_attention(item)


# --- pull requests ---------------------------------------------------------------------------------------------


def _mentions(pull: Issue, issue: Issue, repo: str) -> bool:
    number = re.escape(issue.number or issue.external_id)
    return bool(re.search(rf"(?<![\w/&])#{number}\b|(?<![\w./-]){re.escape(repo)}(?:#|/issues/){number}\b|github\.com/{re.escape(repo)}/issues/{number}\b", f"{pull.title}\n{pull.body}", re.IGNORECASE))


async def tie(session: AsyncSession, offer: CollabOffer, pull: Issue, *, by_agent_id: int | None = None, by: User | None = None) -> None:
    """A pull request belongs to a release: linked to its ticket, and the manager may write in it. By itself only the
    taker's own (``follow``), else because a person or the manager linked it. Nobody has the ticket yet: its author does now."""
    task = await board_service.get_task(session, offer.task_id)
    source = await session.get(IssueSource, pull.source_id)
    now, comments = utcnow(), await issue_service.comments(session, pull.id)
    pull.task_id, pull.task_status, pull.seen, pull.attention_since = task.id, task.status, True, None
    pull.pull = {k: v for k, v in {**(pull.pull or {}), "collab": offer.token}.items() if k not in ("news", "checks_only", "untied")}
    pull.delivered_at = now
    for comment in comments:
        comment.delivered_at = comment.delivered_at or now
    for attachment in await issue_service.files(session, pull.id):
        attachment.task_id = task.id
    await session.commit()
    kind = "agent" if by_agent_id else "user" if by else "system"
    await board_service.add_comment(session, task, issue_service.ticket_text(pull, source, comments), author_kind=kind, agent_id=by_agent_id, by=by)
    if offer.state == "open" and pull.state == "open" and pull.author:
        await take(session, offer, pull.author, tell=by_agent_id is None)
    issue_service.publish(pull.project_id)


async def taken_over(session: AsyncSession, offer: CollabOffer) -> None:
    """The team finishes the pull request: the ticket is no longer locked."""
    if offer.task_id:
        await _lock(session, offer.task_id)
    await session.refresh(offer)
    if offer.state in ("open", "taken"):
        _become(offer, "taken_over")
    await session.commit()
    await _show(session, offer)


# --- the watcher's work (orchestration/issues.py) ---------------------------------------------------------------


async def pending(session: AsyncSession) -> list[int]:
    return list(await session.scalars(select(CollabOffer.id).where(CollabOffer.state.in_(COLLAB_ACTIVE)).order_by(CollabOffer.id)))


def _names(issue: Issue) -> list[str]:
    return [x.strip() for x in (issue.assignee or "").split(",") if x.strip()]


def _same(a: str, b: str) -> bool:
    return a.lower() == b.lower()


async def follow(session: AsyncSession, offer: CollabOffer, now: datetime) -> None:
    """One look at a release: what changed at its ticket and on GitHub."""
    project = await session.get(Project, offer.project_id)
    if project is None or not settings(project)["enabled"]:
        return
    task = await session.get(Task, offer.task_id, populate_existing=True) if offer.task_id else None
    gone = task is None or (task.archived_at is not None and task.status != TaskStatus.DONE)
    source = await session.get(IssueSource, offer.source_id) if offer.source_id else None
    if offer.state == "proposed":
        if gone or task.status == TaskStatus.DONE:
            await _end(session, offer, "The ticket is gone or done.")
            await _show(session, offer)
        return
    if offer.published_at is None and source is not None:
        await _recover(session, offer, source, now)
        return
    issue = await session.get(Issue, offer.issue_id, populate_existing=True) if offer.issue_id else None
    if source is None or issue is None:
        await _end(session, offer, "The issue or its source is gone.")
        await _show(session, offer, "The release on GitHub is over: its issue or the source is gone.")
        await _tell(session, project.id, f"The release of ticket {await _number(session, offer)} is over: its GitHub issue or the source is gone. The ticket is the team's again.")
        return
    if gone:
        await _end(session, offer, "The ticket is gone.", "This is no longer planned. Thanks for your interest!")
        await _show(session, offer)
        return
    if task.status == TaskStatus.DONE:
        if now - task.updated_at >= issue_service.STATUS_SETTLE:
            await _done(session, offer, issue, task)
        return
    if offer.state == "taken":
        await _tie_own(session, offer, issue, source)
    pulls = await _pulls(session, offer)
    if any(_merged(p) for p in pulls):
        if not await _working(session, task.id):
            await board_service.update_task(session, task, TaskUpdate(status="done"))
            await _tell(session, project.id, f"The pull request for released ticket #{task.number} is merged: the ticket is done, its GitHub issue closes by itself.")
        return
    if issue.state == "closed":
        if any(p.state == "open" for p in pulls) and now - (issue.external_updated_at or now) < CLOSED_WAIT:
            return
        await _end(session, offer, "The issue was closed on GitHub.")
        await _show(session, offer, "The release is over: its issue was closed on GitHub.")
        await _tell(session, project.id, f"The GitHub issue of released ticket #{task.number} was closed there: the release is over and the ticket is the team's again. Check whether it is done.", wake=True)
        return
    await _assignees(session, offer, issue, now)
    await _commands(session, offer, issue, now)
    if offer.state == "taken":  # just now, and the pull request may be there already
        await _tie_own(session, offer, issue, source)
    await _silence(session, offer, source, project, now)


async def _done(session: AsyncSession, offer: CollabOffer, issue: Issue, task: Task) -> None:
    await _lock(session, task.id)
    await session.refresh(offer)
    thanks = f" Thanks @{offer.taker}!" if offer.taker and offer.state in ("taken", "taken_over") else ""
    _become(offer, "done")
    if issue.state == "open":
        _queue(session, offer, "finish", {"text": f"This is done.{thanks}", "reason": "completed"})
    await session.commit()
    await _show(session, offer)


async def _sending(session: AsyncSession, offer: CollabOffer) -> bool:
    """An assignee is on its way to GitHub: what was read there is older."""
    q = select(IssueEvent.id).where(IssueEvent.issue_id == offer.issue_id, IssueEvent.kind.in_(("take", "untake")), IssueEvent.done_at.is_(None), IssueEvent.tries < issue_service.MAX_TRIES)
    return await session.scalar(q.limit(1)) is not None


async def _assignees(session: AsyncSession, offer: CollabOffer, issue: Issue, now: datetime) -> None:
    """Who a maintainer assigned on GitHub has it; the taker unassigned there has not."""
    if offer.state not in ("open", "taken") or await _sending(session, offer):
        return
    names = _names(issue)
    here = any(_same(n, offer.taker) for n in names)
    if offer.state == "open":
        if offer.taker and not here:
            offer.taker = ""  # gone from GitHub too: assigned again, they count again
            await session.commit()
        if others := [n for n in names if not _same(n, offer.taker)]:
            await take(session, offer, others[0], assigned_at=issue.external_updated_at or now, now=now)
        return
    if here:
        if offer.assigned_at is None:
            offer.assigned_at = issue.external_updated_at or utcnow()
            await session.commit()
        return
    if offer.assigned_at is None or (issue.external_updated_at or offer.assigned_at) <= offer.assigned_at:
        return
    before = offer.taker
    text = f"This is free again: comment `{COMMAND}` to take it."
    if names:
        text = f"@{names[0]} has this now."
    if not await _set_free(session, offer, text, unassign=False):
        return
    await _show(session, offer, f"{before} is no longer assigned on GitHub.")
    if not names:
        await _tell(session, offer.project_id, f"{before} was unassigned from released ticket {await _number(session, offer)} on GitHub: it is free for others and the team again.")
        return
    await take(session, offer, names[0], assigned_at=issue.external_updated_at, now=now)


async def _commands(session: AsyncSession, offer: CollabOffer, issue: Issue, now: datetime) -> None:
    """New comments in the order they were written: the first ``COMMAND`` gets the ticket."""
    q = select(IssueComment).where(IssueComment.issue_id == issue.id, IssueComment.id > offer.last_comment_id, IssueComment.outgoing.is_(False))
    items = list(await session.scalars(q.order_by(IssueComment.created_at, IssueComment.id)))
    for comment in items:
        login = comment.author
        if not login or login.endswith("[bot]") or not IS_COMMAND.fullmatch(comment.body):
            continue
        comment.delivered_at = comment.delivered_at or utcnow()  # done here: nothing for the manager
        await session.commit()
        if await take(session, offer, login, now=now) or (offer.state in ("taken", "taken_over") and _same(login, offer.taker)):
            continue
        if offer.state in OUT and login.lower() not in offer.told and len(offer.told) < MAX_TOLD:
            offer.told = [*offer.told, login.lower()]
            await _say(session, offer, f"@{login}, sorry, {'somebody else was first' if offer.state in ('taken', 'taken_over') else 'we already work on this ourselves'}.")
            await session.commit()
    if items:
        offer.last_comment_id = max(c.id for c in items)
        await session.commit()


async def _tie_own(session: AsyncSession, offer: CollabOffer, issue: Issue, source: IssueSource) -> None:
    """The taker's pull requests that mention the issue. A mention alone is no proof: its author has to be the taker."""
    found = await session.scalars(select(Issue).where(Issue.source_id == source.id, Issue.kind == "pull", Issue.task_id.is_(None), func.lower(Issue.author) == offer.taker.lower()).order_by(Issue.id))
    for pull in list(found):
        if (pull.state != "open" and not _merged(pull)) or (pull.pull or {}).get("untied") or not _mentions(pull, issue, source.repo):
            continue
        await tie(session, offer, pull)
        if pull.state == "open":
            await _tell(session, offer.project_id, (
                f"{offer.taker} opened pull request #{pull.number} (issue id {pull.id}) for released ticket {await _number(session, offer)}. Review it. "
                "If something is missing, say it there (reply_issue); issue_to_ticket takes it over, then have it finished and landed."
            ), wake=True)  # fmt: skip


async def _silence(session: AsyncSession, offer: CollabOffer, source: IssueSource, project: Project, now: datetime) -> None:
    """After ``days`` without a sign of the taker the ticket is free again. A pull request that waits for us never is silence."""
    if offer.state != "taken" or not source.enabled or source.last_error or source.last_sync_at is None or now - source.last_sync_at > READ_WITHIN:
        return
    signs = [offer.taken_at]
    pulls = [p for p in await _pulls(session, offer) if _same(p.author, offer.taker)]
    where = (IssueComment.issue_id.in_([offer.issue_id, *(p.id for p in pulls)]), IssueComment.outgoing.is_(False), func.lower(IssueComment.author) == offer.taker.lower())
    if (said := await session.scalar(select(func.max(IssueComment.created_at)).where(*where))) is not None:
        signs.append(said)
    for pull in pulls:
        answered = await session.scalar(select(func.max(func.coalesce(IssueComment.sent_at, IssueComment.created_at))).where(IssueComment.issue_id == pull.id, IssueComment.outgoing.is_(True)))
        changed = pull.external_updated_at or pull.external_created_at
        pushed = parse_time((pull.pull or {}).get("pushed_at"))
        newer = answered is None or any(at is not None and at > answered for at in (said, pushed)) or (changed is not None and changed > answered + OWN_ANSWER)
        if pull.state == "open" and not (pull.pull or {}).get("draft") and newer:
            return
        signs.append(changed if newer else answered)
    days = settings(project)["days"]
    if now - max(s for s in signs if s is not None) < timedelta(days=days):
        return
    before = offer.taker
    if await _set_free(session, offer, f"We have not heard from @{before} for {days} days, so this is free again: comment `{COMMAND}` to take it."):
        await _show(session, offer, f"No sign of {before} for {days} days: this ticket is free again.")
        await _tell(session, offer.project_id, f"No sign of {before} for {days} days: released ticket {await _number(session, offer)} is free again, for others on GitHub and for the team.")


# --- the outbox -------------------------------------------------------------------------------------------------


def _plain(exc: GitHubError, source: IssueSource, right: str) -> str:
    if exc.status in (401, 403, 404):
        return f"The GitHub token may not do this on {source.repo}: it lacks the right \"{right}\" there ({exc})."
    if exc.status == 410:
        return f"Issues are switched off in {source.repo} ({exc})."
    return str(exc)


async def push(session: AsyncSession, event: IssueEvent, issue: Issue, source: IssueSource, gh: GitHub, now: datetime) -> None:
    """One of ``EVENTS`` to GitHub. Raises GitHubError in plain words; a final one (``FINAL``) is not tried again."""
    number = issue.number or issue.external_id
    try:
        if event.kind == "finish":
            if text := str(event.data.get("text") or ""):
                await issue_service._post(session, issue, source, gh, text, "PlainBoard", now)
                event.data = {**event.data, "text": ""}  # a closing tried again does not post it again
                await session.commit()
            status, data = await gh.issue(source.repo, number)
            if status == 200 and data.get("state") != "closed":
                await gh.close(source.repo, number, str(event.data.get("reason") or "completed"))
            issue_service._closed(issue, now)
            return
        login, on = str(event.data.get("login") or ""), event.kind == "take"
        data = await gh.set_assigned(source.repo, number, login, on)
        names = [str(a.get("login") or "") for a in data.get("assignees") or []]
        if on is not any(_same(n, login) for n in names):  # GitHub ignores it silently
            if on and not await gh.assignable(source.repo, number, login):
                raise GitHubError(f"GitHub does not allow {login} as an assignee of this issue", status=422)
            raise GitHubError("GitHub ignored the assignee", status=403)
    except GitHubError as exc:
        right = "Issues: write" if event.kind == "finish" else "Issues: write, with push access to the repository"
        raise GitHubError(_plain(exc, source, right), exc.retry_at, exc.status) from exc
    issue.assignee = ", ".join(names)[:200]
    offer = await session.scalar(select(CollabOffer).where(CollabOffer.issue_id == issue.id).order_by(CollabOffer.id.desc()).limit(1))
    if on and offer is not None and offer.state == "taken" and _same(offer.taker, login):
        offer.assigned_at = parse_time(data.get("updated_at")) or now
