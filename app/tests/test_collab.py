"""Tickets released for others as GitHub issues (#326, services/collab.py). GitHub is simulated: nothing real is ever written to."""

import asyncio
import json
from datetime import timedelta

import httpx
import pytest
from conftest import idle, wait_for
from test_flow import make_member, manager_of
from test_issues import source, tick
from test_signals import inbox_of, manager_tool

BODY = "The date picker ignores the week start. See `src/picker.ts`; done when Monday comes first."
SECRET = "s3cr3t-value-9"


class FakeGitHub:
    """A repository o/r with issues, comments and pull requests; ``refuse``: (method, end of the path) -> status."""

    def __init__(self):
        self.items: dict[int, dict] = {}
        self.comments: list[dict] = []
        self.writes: list[tuple] = []
        self.refuse: dict[tuple[str, str], int] = {}
        self.push_access = True
        self.at = None

    def now(self) -> str:
        from plainboard.models import utcnow

        return (self.at or utcnow()).strftime("%Y-%m-%dT%H:%M:%SZ")

    def add(self, author: str, title: str, body: str, **more) -> dict:
        number = 40 + len(self.items)
        self.items[number] = {"number": number, "title": title, "body": body, "state": "open", "user": {"login": author}, "assignees": [], "labels": [],
                              "html_url": f"https://github.com/o/r/issues/{number}", "created_at": self.now(), "updated_at": self.now(), **more}  # fmt: skip
        return self.items[number]

    def pull(self, author: str, body: str, **more) -> dict:
        return self.add(author, "Fix the picker", body, pull_request={"merged_at": None}, head={"ref": "fix", "sha": "a1"}, base={"ref": "main"}, draft=False, **more)

    def comment(self, number: int, author: str, body: str) -> dict:
        self.comments.append({"id": 900 + len(self.comments), "issue_url": f"https://api.github.com/repos/o/r/issues/{number}", "body": body, "user": {"login": author},
                              "html_url": "x", "created_at": self.now(), "updated_at": self.now()})  # fmt: skip
        self.items[number]["updated_at"] = self.now()
        return self.comments[-1]

    def handle(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path.removeprefix("/repos/o/r")
        data = json.loads(request.content) if request.content else {}
        if method != "GET":
            self.writes.append((method, path, data))
        for (m, end), status in self.refuse.items():
            if m == method and path.endswith(end):
                return httpx.Response(status, json={"message": "Resource not accessible by personal access token"})
        if path == "/user":
            return httpx.Response(200, json={"login": "plainboard-bot"})
        if method == "GET" and path == "/issues":
            return httpx.Response(200, json=list(self.items.values()))
        if method == "GET" and path == "/issues/comments":
            return httpx.Response(200, json=self.comments)
        if method == "GET" and path == "/pulls":
            return httpx.Response(200, json=[i for i in self.items.values() if "pull_request" in i and i["state"] == "open"])
        if path.endswith("/reviews"):
            return httpx.Response(200, json=[])
        if path.endswith("/check-runs"):
            return httpx.Response(200, json={"check_runs": []})
        if method == "POST" and path == "/issues":
            return httpx.Response(201, json=self.add("plainboard-bot", data["title"], data["body"]))
        parts = path.split("/")
        item = self.items.get(int(parts[2])) if len(parts) > 2 and parts[2].isdigit() else None
        if item is None:
            return httpx.Response(404, json={"message": "Not Found"})
        if path.endswith("/comments"):
            return httpx.Response(201, json=self.comment(item["number"], "plainboard-bot", data["body"]))
        if path.endswith("/assignees"):
            if self.push_access:
                rest = [a for a in item["assignees"] if a["login"] not in data["assignees"]]
                item["assignees"] = rest + ([{"login": x} for x in data["assignees"]] if method == "POST" else [])
                item["updated_at"] = self.now()
            return httpx.Response(201, json=item)
        if len(parts) == 5 and parts[3] == "assignees":
            return httpx.Response(204)
        if method == "PATCH":
            item.update({k: v for k, v in data.items() if k in ("state", "state_reason")})
        return httpx.Response(200, json=item)

    def said(self, number: int) -> list[str]:
        return [d["body"] for m, p, d in self.writes if m == "POST" and p == f"/issues/{number}/comments"]


@pytest.fixture
def agent(client, project):
    return make_member(client, project["id"], "Dev")


@pytest.fixture
def github(client, project):
    fake = FakeGitHub()
    client.app_ref.state.issues.transport = httpx.MockTransport(fake.handle)
    client.patch(f"/api/projects/{project['id']}", json={"github_token": "ghp_test"})
    fake.source = source(client, project["id"], kind="github", repo="o/r")
    return fake


def collaborate(client, pid: int, github: FakeGitHub, **more) -> dict:
    resp = client.put(f"/api/projects/{pid}/collab-settings", json={"enabled": True, "source_id": github.source["id"], **more})
    assert resp.status_code == 200, resp.text
    return resp.json()


def ticket(client, pid: int, **more) -> dict:
    return client.post(f"/api/projects/{pid}/tasks", json={"title": "Picker", "description": "Customer Meier is angry", "status": "todo", **more}).json()


def offer(client, pid: int, number: int, text: str = BODY, title: str = "Week start in the date picker") -> str:
    return manager_tool(client, pid, "TOOL offer_ticket " + json.dumps({"ticket_number": number, "title": title, "text": text}))


def release(client, task: dict) -> dict:
    return client.get(f"/api/tasks/{task['id']}").json()["collab"]


def published(client, pid: int, github: FakeGitHub) -> tuple[dict, int]:
    collaborate(client, pid, github, publish="manager")
    task = ticket(client, pid)
    out = offer(client, pid, task["number"])
    assert "Published as https://github.com/o/r/issues/" in out, out
    return task, int(release(client, task)["number"])


def delegate(client, pid: int, number: int) -> str:
    return manager_tool(client, pid, "TOOL delegate " + json.dumps({"agent": "dev", "title": "Do it", "instructions": "x", "ticket_number": number}))


def db(client, fn):
    from plainboard.db import sessionmaker

    async def call():
        async with sessionmaker()() as s:
            return await fn(s)

    return client.portal.call(call)


def test_off_by_default_and_a_person_releases_each_issue(client, project, github):
    pid = project["id"]
    assert client.get(f"/api/projects/{pid}/collab-settings").json() == {"enabled": False, "source_id": None, "publish": "approval", "days": 14}
    task = ticket(client, pid)
    assert "not available" in manager_tool(client, pid, 'TOOL extra_tool {"name": "offer_ticket"}')
    assert "off for this project" in offer(client, pid, task["number"])
    assert client.put(f"/api/projects/{pid}/collab-settings", json={"enabled": True}).status_code == 422  # no source

    assert collaborate(client, pid, github)["publish"] == "approval"
    assert client.get(f"/api/projects/{pid}/issue-sources").json()[0]["pulls"] is True  # the answers are pull requests
    assert client.patch(f"/api/projects/{pid}/issue-sources/{github.source['id']}", json={"pulls": False}).status_code == 409
    assert "Proposed" in offer(client, pid, task["number"])
    assert github.writes == []
    item = release(client, task)
    assert (item["state"], item["title"], item["body"]) == ("proposed", "Week start in the date picker", BODY)
    page = client.get(f"/api/projects/{pid}/collab").json()
    assert page["enabled"] and page["waiting"] == 1 and "/take" in page["footer"] and client.get(f"/api/projects/{pid}/issues/count").json()["collab"] == 1

    base = f"/api/projects/{pid}/collab/{item['id']}"
    assert client.patch(base, json={"body": f"Ask at 10.1.2.3, see ticket {task['number']}"}).status_code == 422
    assert client.patch(base, json={"title": "Weeks start on Monday"}).json()["title"] == "Weeks start on Monday"
    out = client.post(f"{base}/publish").json()
    assert out["state"] == "open" and out["url"].startswith("https://github.com/o/r/issues/") and out["decided_by"]
    ((method, path, sent),) = github.writes
    assert (method, path, sent["title"]) == ("POST", "/issues", "Weeks start on Monday") and sent["body"].startswith(BODY) and "Meier" not in json.dumps(sent)
    assert client.post(f"{base}/publish").status_code == 409

    # Read again it is no new issue and no second ticket, and later changes of the ticket stay here.
    client.patch(f"/api/tasks/{task['id']}", json={"description": "More internal text", "status": "backlog"})
    client.put(f"/api/projects/{pid}/issue-settings", json={"auto_reply": True, "set_assignee": True})
    tick(client, 3)
    tick(client, 6)
    (issue,) = client.get(f"/api/projects/{pid}/issues?filter=all").json()["items"]
    assert issue["task_id"] == task["id"] and not issue["new"] and len(github.writes) == 1
    assert not any("new:" in t for t in inbox_of(client, manager_of(client, pid)["id"]))

    other = ticket(client, pid)
    offer(client, pid, other["number"])
    rejected = client.post(f"/api/projects/{pid}/collab/{release(client, other)['id']}/reject", json={"reason": "Too soon"}).json()
    assert (rejected["state"], rejected["note"]) == ("rejected", "Too soon") and "Too soon" in inbox_of(client, manager_of(client, pid)["id"])[-1]
    assert len(github.writes) == 1


def test_private_things_and_security_tickets_never_go_out(client, project, github):
    pid = project["id"]
    client.post(f"/api/projects/{pid}/secrets", json={"name": "API_KEY", "value": SECRET})
    collaborate(client, pid, github, publish="manager")
    task = ticket(client, pid)
    for text, said in (
        (f"Use {SECRET}", "secret API_KEY"), ("Ask anna@firma.de", "anna@firma.de"), ("Server 10.20.30.40:8080", "10.20.30.40"), ("On fd12:3456::1", "fd12:3456::1"),
        ("Open http://testserver/tasks", "testserver"), ("In /workspaces/acme/dev/x.py", "/workspaces"), (f"See #{task['number']}", "ticket number"), ("Token ghp_abcdefghijklmnop1234", "access token"),
    ):  # fmt: skip
        out = offer(client, pid, task["number"], text)
        assert "Not sent" in out and said in out and SECRET not in out, (text, out)
    assert "about security" in offer(client, pid, ticket(client, pid, title="Fix XSS in comments")["number"])
    assert "about security" in offer(client, pid, ticket(client, pid, labels=["Security"])["number"])
    assert github.writes == []
    fine = "Listens on 127.0.0.1, version 1.2.3.4.5, `Abc::Def`, me@example.com, git@github.com:o/r.git, o/r#1, #999, at 12:30:45"
    assert "Published" in offer(client, pid, task["number"], fine)


def test_the_first_command_wins_and_the_ticket_is_locked_until_it_is_handed_in(client, project, github, agent):
    pid = project["id"]
    task, number = published(client, pid, github)
    github.comment(number, "ann", "/take")
    github.comment(number, "bob", " /TAKE ")
    github.comment(number, "cat", "Can I `/take` this later?")
    tick(client, 3)
    tick(client, 4)
    item = release(client, task)
    assert (item["state"], item["taker"]) == ("taken", "ann") and item["taken_at"]
    assert [a["login"] for a in github.items[number]["assignees"]] == ["ann"]
    said = github.said(number)
    assert len(said) == 2 and "@ann, this is yours" in said[0] and "@bob, sorry" in said[1]

    # Locked: ordering work is refused, nothing pushes the ticket.
    assert "taken by ann" in delegate(client, pid, task["number"])
    assert client.post(f"/api/tasks/{task['id']}/start").status_code == 409

    async def untouched(s):
        from plainboard.services import board

        return [t.id for t in await board.untouched(s, pid, ("todo", "backlog", "in_progress"))]

    assert task["id"] not in db(client, untouched)

    client.put(f"/api/projects/{pid}/issue-settings", json={"manager_manages": True})
    # A stranger naming the issue changes nothing: no tie, no writing there.
    stranger = github.pull("eve", f"Fixes #{number}")
    tick(client, 7)
    pulls = {p["number"]: p for p in client.get(f"/api/projects/{pid}/issues?kind=pull").json()["items"]}
    foreign = pulls[str(stranger["number"])]
    assert foreign["task_id"] is None
    assert "never write" in manager_tool(client, pid, f'TOOL reply_issue {{"issue_id": {foreign["id"]}, "text": "hi"}}')

    # The taker's own is tied: the manager hears of it and may answer, but nothing private.
    own = github.pull("ann", f"Fixes #{number}")
    tick(client, 10)
    manager = manager_of(client, pid)
    assert any(f"ann opened pull request #{own['number']}" in t for t in inbox_of(client, manager["id"]))
    (tied,) = release(client, task)["pulls"]
    assert tied["number"] == str(own["number"])
    assert "e-mail" in manager_tool(client, pid, f'TOOL reply_issue {{"issue_id": {tied["issue_id"]}, "text": "Ask anna@firma.de"}}')
    assert "queued" in manager_tool(client, pid, f'TOOL reply_issue {{"issue_id": {tied["issue_id"]}, "text": "A test is missing"}}')
    tick(client, 11)
    assert github.said(own["number"]) == ["A test is missing"]
    own["head"]["sha"], own["updated_at"] = "b2", github.now()
    github.comment(own["number"], "ann", "Added")
    tick(client, 25)
    news = inbox_of(client, manager["id"])[-1]
    assert "Pull requests of released tickets" in news and "new commits" in news and "1 new comments" in news
    assert "Never write" not in news.split("Pull requests: ")[0] and "Never write" in news  # still so for the stranger's
    client.put(f"/api/projects/{pid}/collab-settings", json={"enabled": False})
    assert "never write" in manager_tool(client, pid, f'TOOL reply_issue {{"issue_id": {tied["issue_id"]}, "text": "hi"}}')
    client.put(f"/api/projects/{pid}/collab-settings", json={"enabled": True})

    # Taken over: the team may finish it. Merged: ticket and issue are done.
    assert "taken over" in manager_tool(client, pid, f'TOOL issue_to_ticket {{"issue_id": {tied["issue_id"]}}}')
    assert release(client, task)["state"] == "taken_over"
    own["state"], own["pull_request"] = "closed", {"merged_at": github.now()}
    tick(client, 30)
    assert client.get(f"/api/tasks/{task['id']}").json()["status"] == "done"
    tick(client, 32)
    assert release(client, task)["state"] == "done"
    assert github.items[number]["state"] == "closed" and github.items[number]["state_reason"] == "completed" and "Thanks @ann" in github.said(number)[-1]

    # Released once more, the merged pull request of the first time says nothing.
    client.patch(f"/api/tasks/{task['id']}", json={"status": "todo"})
    assert "Published" in offer(client, pid, task["number"])
    tick(client, 36)
    assert (release(client, task)["state"], release(client, task)["pulls"], client.get(f"/api/tasks/{task['id']}").json()["status"]) == ("open", [], "todo")


def test_the_team_first_and_a_person_who_ends_it(client, project, github, agent):
    pid = project["id"]
    task, number = published(client, pid, github)
    assert "queued" in delegate(client, pid, task["number"])
    assert release(client, task)["state"] == "started"
    github.comment(number, "ann", "/take")
    tick(client, 3)
    tick(client, 4)
    assert release(client, task)["taker"] == "" and [a["login"] for a in github.items[number]["assignees"]] == ["plainboard-bot"]
    assert "We have started on this" in github.said(number)[0] and "@ann, sorry" in github.said(number)[1]
    wait_for(lambda: idle(client, pid))
    assert client.post(f"/api/projects/{pid}/collab/{release(client, task)['id']}/end").json()["state"] == "ended"
    tick(client, 5)
    assert (github.items[number]["state"], github.items[number]["state_reason"]) == ("closed", "not_planned")
    assert release(client, task) is None


def test_start_and_takeover_at_the_same_moment_have_one_winner(client, project, github, agent):
    """Two people and the team at once, each in its own session."""
    from plainboard.db import sessionmaker
    from plainboard.models import Agent, CollabOffer, Task
    from plainboard.services import collab
    from plainboard.services.errors import ServiceError

    pid = project["id"]
    collaborate(client, pid, github, publish="manager")
    runs = client.app_ref.state.runs
    for n in range(6):
        task = ticket(client, pid, title=f"Picker {n}")
        assert "Published" in offer(client, pid, task["number"])
        offer_id = release(client, task)["id"]

        async def take(login: str) -> str:
            async with sessionmaker()() as s:
                return login if await collab.take(s, await s.get(CollabOffer, offer_id), login) else ""

        async def start() -> str:
            async with sessionmaker()() as s:
                try:
                    await runs.delegate(s, None, await s.get(Agent, agent["id"]), "Do it", "x", await s.get(Task, task["id"]))
                except ServiceError:
                    return ""
                return "team"

        async def race(first: int = n) -> list[str]:
            jobs = [take("ann"), start(), take("bob")]
            return await asyncio.gather(*jobs[first % 3 :], *jobs[: first % 3])

        (won,) = [w for w in client.portal.call(race) if w]
        item = release(client, task)
        assert (item["state"], item["taker"]) == (("started", "") if won == "team" else ("taken", won))
        if won != "team":
            assert client.get(f"/api/tasks/{task['id']}").json()["active_agent_ids"] == []
    wait_for(lambda: idle(client, pid))


def test_silence_frees_a_ticket_but_never_while_a_pull_request_waits_for_us(client, project, github):
    from plainboard.models import utcnow

    pid, day = project["id"], 24 * 60
    task, number = published(client, pid, github)
    client.put(f"/api/projects/{pid}/collab-settings", json={"days": 10})
    github.comment(number, "ann", "/take")
    tick(client, 3)
    github.at = utcnow() + timedelta(days=8)
    github.comment(number, "ann", "Still on it")
    tick(client, 11 * day)
    assert release(client, task)["state"] == "taken"
    tick(client, 19 * day)
    item = release(client, task)
    assert (item["state"], item["taker"]) == ("open", "")
    tick(client, 19 * day + 3)
    assert github.items[number]["assignees"] == [] and "@ann for 10 days" in github.said(number)[-1]
    assert "No sign of ann for 10 days" in inbox_of(client, manager_of(client, pid)["id"])[-1]

    # A maintainer assigns somebody: that counts too. Their pull request waits for us: no silence, however long.
    github.at = utcnow() + timedelta(days=19, minutes=10)
    github.items[number].update(assignees=[{"login": "bob"}], updated_at=github.now())
    github.pull("bob", "See https://github.com/o/r/issues/" + str(number))
    tick(client, 19 * day + 12)
    tick(client, 60 * day)
    item = release(client, task)
    assert (item["state"], item["taker"], len(item["pulls"])) == ("taken", "bob", 1)

    # Unassigned on GitHub: free again.
    github.at = utcnow() + timedelta(days=61)
    github.items[number].update(assignees=[], updated_at=github.now())
    tick(client, 61 * day)
    assert release(client, task)["state"] == "open"


def test_githubs_refusals_are_said_and_not_repeated(client, project, github):
    pid = project["id"]
    collaborate(client, pid, github)
    task = ticket(client, pid)
    offer(client, pid, task["number"])
    base = f"/api/projects/{pid}/collab/{release(client, task)['id']}"
    github.refuse = {("POST", "/issues"): 403}
    resp = client.post(f"{base}/publish")
    assert resp.status_code == 502 and "Issues: write" in resp.text
    assert release(client, task)["state"] == "proposed" and "Issues: write" in release(client, task)["error"]

    # An answer that got lost: the issue is there all the same, and is recognized instead of made twice.
    github.refuse = {}
    handle = github.handle

    def lost(request: httpx.Request) -> httpx.Response:
        answer = handle(request)
        return httpx.Response(502) if request.method == "POST" and request.url.path.endswith("/issues") else answer

    client.app_ref.state.issues.transport = httpx.MockTransport(lost)
    assert client.post(f"{base}/publish").status_code == 502 and release(client, task)["state"] == "publishing"
    tick(client, 3)
    item = release(client, task)
    assert item["state"] == "open" and len(github.items) == 1
    client.app_ref.state.issues.transport = httpx.MockTransport(handle)

    # Without push access GitHub ignores the assignee silently.
    github.push_access = False
    number = int(item["number"])
    github.comment(number, "ann", "/take")
    tick(client, 6)
    tick(client, 7)
    tick(client, 8)
    item = release(client, task)
    assert item["taker"] == "ann" and "push access" in item["error"]
    assert len([w for w in github.writes if w[1].endswith("/assignees")]) == 1 and len(github.said(number)) == 1


def test_a_strangers_pull_request_counts_once_it_is_linked_by_hand(client, project, github, agent):
    pid = project["id"]
    task, number = published(client, pid, github)
    pull = github.pull("eve", f"Fixes #{number}")
    tick(client, 3)
    (item,) = client.get(f"/api/projects/{pid}/issues?kind=pull").json()["items"]
    assert item["task_id"] is None and release(client, task)["state"] == "open"
    out = manager_tool(client, pid, f'TOOL issue_to_ticket {{"issue_id": {item["id"]}, "ticket_number": {task["number"]}}}')
    assert "reply_issue may answer there" in out
    assert (release(client, task)["state"], release(client, task)["taker"]) == ("taken", "eve")
    assert "queued" in manager_tool(client, pid, f'TOOL reply_issue {{"issue_id": {item["id"]}, "text": "Thanks, looking"}}')
    tick(client, 4)
    assert github.said(pull["number"]) == ["Thanks, looking"]

    # Unlinked by a person: a stranger's again, and it stays so. Taken back, the team may start.
    assert client.delete(f"/api/projects/{pid}/issues/{item['id']}/ticket").status_code == 204
    tick(client, 7)
    assert release(client, task)["pulls"] == []
    assert "does not let you write" in manager_tool(client, pid, f'TOOL reply_issue {{"issue_id": {item["id"]}, "text": "hi"}}')
    base = f"/api/projects/{pid}/collab/{release(client, task)['id']}"
    assert client.delete(f"/api/projects/{pid}/issues/{release(client, task)['issue_id']}/ticket").status_code == 409
    assert client.post(f"{base}/take-back").json()["state"] == "started"
    tick(client, 8)
    tick(client, 9)
    assert [a["login"] for a in github.items[number]["assignees"]] == ["plainboard-bot"]
    assert "queued" in delegate(client, pid, task["number"])
    wait_for(lambda: idle(client, pid))
