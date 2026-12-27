from concurrent.futures import ThreadPoolExecutor

from conftest import agents_by_slug, idle, wait_for
from test_orchestration import chat, make_dev, runner
from test_todos import tool_results


def test_own_notes_survive_a_new_session_without_touching_the_cache(client, project):
    pid = project["id"]
    manager = agents_by_slug(client, pid)["manager"]
    dev = make_dev(client, pid)

    chat(client, dev["id"], 'TOOL remember {"text": "Use pnpm"}')
    wait_for(lambda: idle(client, pid))
    assert tool_results(client, dev["id"])[-1] == "Saved as own note 1 (8/3000 chars)."
    frozen = runner(client).specs[-1].system_prompt
    assert "Use pnpm" not in frozen

    # What the member wrote itself is not sent again, and the cached system prompt stays as it is.
    chat(client, dev["id"], "SAY hi")
    wait_for(lambda: idle(client, pid))
    spec = runner(client).specs[-1]
    assert spec.resume_session_id and spec.system_prompt == frozen and "[Briefing update]" not in spec.prompt

    # A note from the user arrives once, in the turn.
    added = client.post(f"/api/agents/{dev['id']}/notes", json={"text": "Answer in German"}).json()
    assert added["created_by_agent_id"] is None
    chat(client, dev["id"], "SAY hi")
    wait_for(lambda: idle(client, pid))
    spec = runner(client).specs[-1]
    assert spec.system_prompt == frozen and spec.prompt.startswith("[Briefing update]")
    assert "### Your own notes" in spec.prompt and "- [2] Answer in German" in spec.prompt and "- [1] Use pnpm" in spec.prompt
    chat(client, dev["id"], "SAY hi")
    wait_for(lambda: idle(client, pid))
    assert "[Briefing update]" not in runner(client).specs[-1].prompt

    # A new session (reset or compression) has them in its system prompt; they are private.
    client.post(f"/api/agents/{dev['id']}/reset-session")
    chat(client, dev["id"], "SAY hi")
    wait_for(lambda: idle(client, pid))
    spec = runner(client).specs[-1]
    assert spec.resume_session_id is None and "- [1] Use pnpm" in spec.system_prompt and "- [2] Answer in German" in spec.system_prompt
    chat(client, manager["id"], "SAY hi")
    wait_for(lambda: idle(client, pid))
    assert "Use pnpm" not in runner(client).specs[-1].system_prompt
    assert agents_by_slug(client, pid)["dev"]["own_notes"] == 2


def test_own_notes_are_private_and_limited(client, project):
    pid = project["id"]
    manager = agents_by_slug(client, pid)["manager"]
    dev = make_dev(client, pid)
    mine = client.post(f"/api/agents/{manager['id']}/notes", json={"text": "Ask before deleting"}).json()

    chat(
        client,
        dev["id"],
        f'TOOL forget {{"note_ids": [{mine["id"]}]}}\nTOOL remember {{"text": "x", "note_id": {mine["id"]}}}\n'
        'TOOL remember {"text": "First"}\nTOOL remember {"text": "Second", "note_id": 2}\nTOOL forget {"note_ids": [2]}',
    )
    wait_for(lambda: idle(client, pid))
    results = tool_results(client, dev["id"])
    assert results[0].endswith("not found") and results[1].endswith("not found")
    assert results[2:] == ["Saved as own note 2 (5/3000 chars).", "Saved as own note 2 (6/3000 chars).", "Deleted 1 own note(s)."]
    assert client.get(f"/api/agents/{dev['id']}/notes").json() == []
    assert [n["text"] for n in client.get(f"/api/agents/{manager['id']}/notes").json()] == ["Ask before deleting"]

    # A full budget never blocks: what the user saves may go over it, what an agent saves pushes out the
    # member's oldest notes it wrote itself (never the user's) and hands their text back.
    user = client.post(f"/api/agents/{dev['id']}/notes", json={"text": "u" * 500}).json()
    chat(client, dev["id"], "\n".join(f'TOOL remember {{"text": "{c * 500}"}}' for c in "abcd"))
    wait_for(lambda: idle(client, pid))
    for c in "vw":
        assert client.post(f"/api/agents/{dev['id']}/notes", json={"text": c * 500}).status_code == 201  # 3500 of 3000
    chat(client, dev["id"], 'TOOL remember {"text": "e"}')
    wait_for(lambda: idle(client, pid))
    saved = tool_results(client, dev["id"])[-1]
    assert saved.startswith("Saved as own note") and "(2501/3000 chars)" in saved
    assert "oldest own notes were removed:\n- [" in saved and "a" * 500 in saved and "b" * 500 in saved and "c" * 500 not in saved
    left = [n["text"][0] for n in client.get(f"/api/agents/{dev['id']}/notes").json()]
    assert left == ["u", "c", "d", "v", "w", "e"]
    assert client.patch(f"/api/agent-notes/{user['id']}", json={"text": "short"}).json()["text"] == "short"
    assert client.delete(f"/api/agent-notes/{user['id']}").status_code == 204


def test_old_own_notes_are_put_up_for_review_in_the_next_turn(client, project):
    from datetime import timedelta

    from sqlalchemy import update

    from plainboard.db import sessionmaker
    from plainboard.models import AgentNote, utcnow

    pid = project["id"]
    dev = make_dev(client, pid)
    chat(client, dev["id"], 'TOOL remember {"text": "Old fact"}\nTOOL remember {"text": "New fact"}')
    wait_for(lambda: idle(client, pid))
    client.post(f"/api/agents/{dev['id']}/notes", json={"text": "From the user"})

    async def age_notes():
        async with sessionmaker()() as s:
            await s.execute(update(AgentNote).where(AgentNote.id.in_([1, 3])).values(updated_at=utcnow() - timedelta(days=40)))
            await s.commit()

    client.portal.call(age_notes)
    client.portal.call(client.app_ref.state.scheduler.tick)
    client.portal.call(client.app_ref.state.scheduler.tick)  # asked once, not again
    assert idle(client, pid)  # nobody is woken for it

    chat(client, dev["id"], "SAY ok")
    wait_for(lambda: idle(client, pid))
    prompt = runner(client).specs[-1].prompt
    assert prompt.count("Your own notes 1 have not changed for over 3 days") == 1  # not the new one, not the user's


def test_manager_reads_and_edits_the_own_notes_of_members(client, project):
    pid = project["id"]
    manager = agents_by_slug(client, pid)["manager"]
    dev = make_dev(client, pid)
    chat(client, dev["id"], 'TOOL remember {"text": "Old fact"}')
    wait_for(lambda: idle(client, pid))
    client.post(f"/api/agents/{dev['id']}/notes", json={"text": "From the user"})

    chat(
        client,
        manager["id"],
        'TOOL member_notes {"agent": "dev"}\n'
        'TOOL edit_member_note {"agent": "dev", "note_id": 1, "delete": true}\n'
        'TOOL edit_member_note {"agent": "dev", "text": "Run tests in Docker"}\n'
        'TOOL edit_member_note {"agent": "manager", "text": "x"}',
    )
    wait_for(lambda: idle(client, pid))
    listed, deleted, added, own = tool_results(client, manager["id"])[-4:]
    assert "[1] by Dev, 0d old: Old fact" in listed and "[2] by the user, 0d old: From the user" in listed
    assert deleted == "Deleted note 1 of Dev." and added == "Saved note 3 for Dev."
    assert "remember and forget" in own

    chat(client, dev["id"], "SAY ok")  # the member sees the change in its next turn
    wait_for(lambda: idle(client, pid))
    prompt = runner(client).specs[-1].prompt
    assert prompt.startswith("[Briefing update]") and "- [3] Run tests in Docker" in prompt and "Old fact" not in prompt

    chat(client, dev["id"], 'TOOL member_notes {"agent": "manager"}')  # members can't
    wait_for(lambda: idle(client, pid))
    assert "not available" in tool_results(client, dev["id"])[-1]



def test_a_memory_reset_leaves_nothing_of_the_conversation_and_notes_only_go_on_request(client, project):
    pid = project["id"]
    dev = make_dev(client, pid, context_limit_tokens=5000, keep_recent_messages=1)
    url, fake = f"/api/agents/{dev['id']}", runner(client)

    def reset(**body):
        return client.post(f"{url}/reset-memory", json=body)

    def next_turn():
        turns = len(fake.specs)
        chat(client, dev["id"], "SAY hi")
        wait_for(lambda: idle(client, pid) and len(fake.specs) == turns + 1)
        spec = fake.specs[-1]
        assert spec.resume_session_id is None
        for old in ("SUMMARY", "BANANA"):
            assert old not in spec.system_prompt and old not in spec.prompt
        return spec

    chat(client, dev["id"], 'TOOL remember {"text": "Use pnpm"}\nSAY BANANA')
    wait_for(lambda: idle(client, pid))
    client.post(f"{url}/notes", json={"text": "Answer in German"})
    # Past the hard limit: the next turn would wait for the summary, which is still being made.
    fake.summary_hold = True
    chat(client, dev["id"], "SAY BANANA again\nCONTEXT 9000")
    wait_for(lambda: idle(client, pid) and fake.completions)
    assert reset().status_code == 200
    fake.summary_hold = False
    spec = next_turn()
    assert "Use pnpm" in spec.system_prompt and "Answer in German" in spec.system_prompt
    conv = client.get(f"{url}/conversation").json()
    assert sum("BANANA" in m["content"] for m in conv["messages"]) >= 2  # people still see it
    assert [m["meta"].get("forgotten") for m in conv["messages"] if m["kind"] == "summary"] == [True] and not conv["has_summary"]

    # One a person asked for, finishing after the reset.
    chat(client, dev["id"], "SAY BANANA")
    wait_for(lambda: idle(client, pid))
    fake.summary_hold, made = True, len(fake.completions)
    with ThreadPoolExecutor(1) as pool:
        compressing = pool.submit(client.post, f"{url}/compress")
        wait_for(lambda: len(fake.completions) > made)
        assert reset(delete_notes=True).status_code == 200
        fake.summary_hold = False
        assert compressing.result().json() == {"compressed": False}
    spec = next_turn()
    assert "Use pnpm" not in spec.system_prompt and "Answer in German" in spec.system_prompt

    # Its own chat ends at the reset for the agent, also further back; others still read all of it.
    marker = max(m["id"] for m in client.get(f"{url}/conversation").json()["messages"] if m["meta"].get("forgotten"))
    chat(client, dev["id"], f'TOOL read_chat {{"agent": "dev", "limit": 100}}\nTOOL read_chat {{"agent": "dev", "before_id": {marker}}}')
    wait_for(lambda: idle(client, pid))
    gone = "Your memory was reset: earlier messages are not available."
    recent, before = tool_results(client, dev["id"])[-2:]
    assert recent.startswith(gone) and "SAY hi" in recent and "BANANA" not in recent and before == gone
    manager = agents_by_slug(client, pid)["manager"]
    chat(client, manager["id"], 'TOOL read_chat {"agent": "dev", "limit": 100}')
    wait_for(lambda: idle(client, pid))
    seen = tool_results(client, manager["id"])[-1]
    assert "BANANA" in seen and not seen.startswith(gone)

    chat(client, dev["id"], "HOLD")
    wait_for(lambda: agents_by_slug(client, pid)["dev"]["status"] == "running")
    refused = reset()
    assert refused.status_code == 400 and "working" in refused.json()["detail"]
    fake.released = True
    wait_for(lambda: idle(client, pid))
