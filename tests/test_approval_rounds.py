"""0.7.7: one 2026-07-28 input round per approval within a budget (no client round-cap aborts), and the
opt-in "Allow for this job on this host" grant."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import httpx
import pytest
from mcp import Client
from mcp import types as mtypes
from mcp.client._input_required import InputRequiredRoundsExceededError

from agent_worker import openai_compat
from agent_worker import tasks as st
from agent_worker.app import create_app
from agent_worker.jobs import JobError, JobManager, JobRequest, Store
from agent_worker.mcp_server import build_mcp

MODERN = "2026-07-28"
APPROVALS = 12


def _manager(settings, engine, **overrides):
    overrides.setdefault("ssh_approval_hosts", ("prod*",))
    overrides.setdefault("mcp_wait_seconds", 5)
    overrides.setdefault("mcp_max_wait", 5)
    return JobManager(replace(settings, **overrides), engine, Store(settings.data_dir / "worker.sqlite"))


def _commands_hook(manager, results, count=APPROVALS, host="prod"):
    """The agent runs `count` commands in a row that each need an approval (none of them read-only)."""

    async def hook(spec):
        for i in range(count):
            stdin = f"systemctl restart app{i}\n".encode() if i % 3 == 0 else None
            command = "bash -s" if stdin else f"systemctl restart app{i}"
            results.append(await manager.remote_call(spec.workspace, "ssh", host, "", "root", command, stdin))

    return hook


class _Progress:
    def __init__(self) -> None:
        self.messages: list[str] = []

    async def __call__(self, progress, total, message):
        self.messages.append(message or "")


def _only(manager):
    assert len(manager.jobs) == 1
    return next(iter(manager.jobs.values()))


# ---- problem 1: a client with maxRounds=10 and a job with 12 approvals -----------------------------


@pytest.mark.parametrize("follow", [True, False])
async def test_twelve_approvals_never_hit_the_clients_round_cap(settings, engine, follow):
    manager = _manager(settings, engine)
    results: list = []
    engine.hook = _commands_hook(manager, results)
    asked: list[str] = []

    async def elicit(_ctx, params):
        asked.append(params.message)
        return mtypes.ElicitResult(action="accept", content={"approve": True, "note": ""})

    progress = _Progress()
    calls = 0
    async with Client(build_mcp(manager), mode=MODERN, elicitation_callback=elicit,
                      input_required_max_rounds=10) as client:
        kwargs = {"progress_callback": progress} if follow else {}
        try:
            data = (await asyncio.wait_for(
                client.call_tool("agent_run", {"task": "restart"}, **kwargs), 30)).structured_content
            calls += 1
            job_id = data["job_id"]
            while data["status"] != "completed":
                # The call ended cleanly with the job status; the approval stays open and answerable.
                assert data["status"] in {"input_required", "working"}, data
                if data["status"] == "input_required":
                    assert data["approval"]["digest"] and data["approval"]["review"]
                    assert manager.get(job_id).status == st.INPUT_REQUIRED
                data = (await asyncio.wait_for(client.call_tool(
                    "agent_job", {"job_id": job_id, "wait_seconds": 5}), 30)).structured_content
                calls += 1
                assert calls < 10
        except InputRequiredRoundsExceededError as exc:  # pragma: no cover - the bug this guards
            pytest.fail(f"client aborted: {exc}")
    assert results == [(True, "")] * APPROVALS
    assert len(asked) == APPROVALS  # every approval asked exactly once, never re-asked
    assert calls >= 2  # the budget (MCP_INPUT_ROUNDS_MAX=8) ended the first call before the client's cap


async def test_twelve_approvals_answered_with_agent_approve(settings, engine):
    """Past the round budget the model passes the user's answer (with digest) to agent_approve."""
    manager = _manager(settings, engine, approval_tool=True, mcp_input_rounds_max=3)
    results: list = []
    engine.hook = _commands_hook(manager, results)
    rounds = 0

    async def elicit(_ctx, params):
        nonlocal rounds
        rounds += 1
        return mtypes.ElicitResult(action="accept", content={"approve": True})

    async with Client(build_mcp(manager), mode=MODERN, elicitation_callback=elicit,
                      input_required_max_rounds=10) as client:
        data = (await client.call_tool("agent_run", {"task": "restart"}, progress_callback=_Progress())
                ).structured_content
        approved_by_tool = 0
        while data["status"] == "input_required":
            approval = data["approval"]
            data = (await client.call_tool("agent_approve", {
                "job_id": data["job_id"], "approve": True, "digest": approval["digest"], "scope": "once",
                "wait_seconds": 5})).structured_content
            approved_by_tool += 1
            if data["status"] == "working":
                data = (await client.call_tool("agent_job", {"job_id": data["job_id"], "wait_seconds": 5})
                        ).structured_content
    assert data["status"] == "completed"
    assert results == [(True, "")] * APPROVALS
    assert rounds + approved_by_tool == APPROVALS and approved_by_tool >= 2


async def test_dismissed_question_is_not_asked_again_in_the_same_call(settings, engine):
    manager = _manager(settings, engine)
    results: list = []
    engine.hook = _commands_hook(manager, results, count=1)
    asked = 0

    async def elicit(_ctx, params):
        nonlocal asked
        asked += 1
        return mtypes.ElicitResult(action="cancel")

    async with Client(build_mcp(manager), mode=MODERN, elicitation_callback=elicit,
                      input_required_max_rounds=10) as client:
        data = (await client.call_tool("agent_run", {"task": "x"}, progress_callback=_Progress())
                ).structured_content
        assert data["status"] == "input_required" and asked == 1
        job = _only(manager)
        assert job.status == st.INPUT_REQUIRED  # still answerable, not cancelled
        manager.decide(job.id, True, digest=data["approval"]["digest"])
        data = (await client.call_tool("agent_job", {"job_id": job.id, "wait_seconds": 5})).structured_content
    assert data["status"] == "completed" and results == [(True, "")]


async def test_elicitation_grant_covers_the_rest_of_the_job_on_that_host(settings, engine):
    manager = _manager(settings, engine)
    results: list = []
    engine.hook = _commands_hook(manager, results)
    asked = 0

    async def elicit(_ctx, params):
        nonlocal asked
        asked += 1
        assert "grant" in params.requested_schema["properties"]
        return mtypes.ElicitResult(action="accept", content={"approve": True, "grant": True})

    progress = _Progress()
    async with Client(build_mcp(manager), mode=MODERN, elicitation_callback=elicit,
                      input_required_max_rounds=10) as client:
        data = (await client.call_tool("agent_run", {"task": "x"}, progress_callback=progress)).structured_content
    assert data["status"] == "completed" and asked == 1
    assert results == [(True, "")] * APPROVALS
    job = _only(manager)
    auto = [e for e in job.events if e.get("auto_approved") == "job grant"]
    assert len(auto) == APPROVALS - 1
    assert all(e["text"].startswith("auto-approved (job grant): ssh root@prod: ") for e in auto)
    # Script capture still happens and is recorded with the auto-approved call.
    scripted = [e for e in auto if e.get("script")]
    assert scripted and scripted[0]["script"].startswith("systemctl restart app") and scripted[0]["digest"]
    # People read it in their language (MCP progress, /v1 chat use the same i18n event text).
    from agent_worker import i18n

    assert i18n.event_text(auto[0], "de").startswith("automatisch freigegeben (Auftragsfreigabe): ssh root@prod")
    assert job.grants == set()  # gone with the job


# ---- problem 2: grants on the job manager --------------------------------------------------------


async def _running(manager, engine, task="t", workspace=""):
    engine.gate = asyncio.Event()
    job = manager.submit(JobRequest(task=task, workspace=workspace))
    await asyncio.sleep(0.05)
    assert job.status == "working"
    return job


async def _ask(manager, job, host="prod", user="root", command="reboot", hostname=""):
    call = asyncio.create_task(manager.remote_call(job.workspace, "ssh", host, hostname, user, command))
    for _ in range(100):
        await asyncio.sleep(0.01)
        if job.status == st.INPUT_REQUIRED or call.done():
            break
    return call


async def test_allow_once_is_the_default(settings, engine):
    manager = _manager(settings, engine)
    job = await _running(manager, engine)
    call = await _ask(manager, job)
    manager.decide(job.id, True)
    assert await call == (True, "")
    assert job.grants == set()
    again = await _ask(manager, job, command="reboot now")
    assert job.status == st.INPUT_REQUIRED  # asked again: once means once
    manager.decide(job.id, False)
    assert (await again)[0] is False
    engine.gate.set()


async def test_job_host_grant_is_scoped_to_job_host_and_user(settings, engine):
    manager = _manager(settings, engine)
    job = await _running(manager, engine)
    call = await _ask(manager, job)
    with pytest.raises(JobError):
        manager.decide(job.id, True, scope="everything")
    manager.decide(job.id, True, scope="job_host")
    assert await call == (True, "")
    assert job.as_dict()["grants"] == ["root@prod"]
    assert any(e.get("text") == "Approved for this job on root@prod" for e in job.events)
    # Same job, host and user: runs without asking, recorded.
    assert await manager.remote_call(job.workspace, "ssh", "prod", "", "root", "rm -rf /tmp/x") == (True, "")
    assert job.events[-1]["text"] == "auto-approved (job grant): ssh root@prod: rm -rf /tmp/x"
    # Another host asks.
    other = await _ask(manager, job, host="prod2")
    assert job.status == st.INPUT_REQUIRED and job.pending_approval["host"] == "prod2"
    manager.decide(job.id, False)
    assert (await other)[0] is False
    # Another user on the same host asks.
    admin = await _ask(manager, job, user="admin")
    assert job.status == st.INPUT_REQUIRED
    manager.decide(job.id, False)
    assert (await admin)[0] is False
    engine.gate.set()
    await manager.wait(job, 5)
    assert job.done and job.grants == set()


async def test_grant_never_applies_to_another_job(settings, engine):
    manager = _manager(settings, engine)
    first = await _running(manager, engine, workspace="one")
    call = await _ask(manager, first)
    manager.decide(first.id, True, scope="job_host")
    assert await call == (True, "")
    engine.gate.set()
    await manager.wait(first, 5)
    second = await _running(manager, engine, workspace="one")
    again = await _ask(manager, second)
    assert second.status == st.INPUT_REQUIRED and second.grants == set()
    manager.decide(second.id, False)
    assert (await again)[0] is False
    engine.gate.set()


async def test_denial_never_grants(settings, engine):
    manager = _manager(settings, engine)
    job = await _running(manager, engine)
    call = await _ask(manager, job)
    manager.decide(job.id, False, scope="job_host")
    assert (await call)[0] is False and job.grants == set()
    engine.gate.set()


async def test_incomplete_stdin_is_refused_even_with_a_grant(settings, engine):
    manager = _manager(settings, engine)
    job = await _running(manager, engine)
    call = await _ask(manager, job)
    manager.decide(job.id, True, scope="job_host")
    await call
    allow, reason = await manager.remote_call(job.workspace, "ssh", "prod", "", "root", "bash -s", b"x", complete=False)
    assert allow is False and "cannot be shown" in reason
    engine.gate.set()


# ---- HTTP approve API and /v1 chat -----------------------------------------------------------------


def _http(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 40000)),
                             base_url="http://127.0.0.1:8787")


async def test_http_approve_takes_a_scope(settings, engine):
    app = create_app(replace(settings, ssh_approval_hosts=("prod",)), engine)
    manager = app.state.jobs
    engine.gate = asyncio.Event()
    async with _http(app) as http:
        job_id = (await http.post("/jobs", json={"task": "t"})).json()["id"]
        await asyncio.sleep(0.05)
        job = manager.get(job_id)
        call = await _ask(manager, job)
        bad = await http.post(f"/jobs/{job_id}/approve", json={"approve": True, "scope": "all_hosts"})
        assert bad.status_code == 422
        digest = (await http.get(f"/jobs/{job_id}")).json()["approval"]["digest"]
        ok = await http.post(f"/jobs/{job_id}/approve", json={"approve": True, "digest": digest, "scope": "job_host"})
        assert ok.status_code == 200 and ok.json()["grants"] == ["root@prod"]
        assert await call == (True, "")
        assert (await manager.remote_call("default", "ssh", "prod", "", "root", "reboot"))[0]
        overview = (await http.get("/jobs/overview")).json()
        engine.gate.set()
    rows = overview.get("jobs", overview) if isinstance(overview, dict) else overview
    assert any(row.get("grants") == ["root@prod"] for row in rows)


@pytest.mark.parametrize("word", ["approve all", "Freigeben für Auftrag", "approve", "deny"])
def test_chat_grant_words(word):
    assert openai_compat.decision_word(word) is (word != "deny")
    assert openai_compat.grant_word(word) is (word.lower() in {"approve all", "freigeben für auftrag"})


async def test_chat_approve_all_grants_the_host_for_this_job(settings, engine):
    app = create_app(replace(settings, ssh_approval_hosts=("prod",)), engine)
    manager = app.state.jobs
    results: list = []
    engine.hook = _commands_hook(manager, results, count=3)
    headers = {"X-OpenWebUI-Chat-Id": "c1", "Accept-Language": "de"}
    ask = {"model": "composer-2.5", "stream": False, "messages": [{"role": "user", "content": "restart"}]}
    async with _http(app) as http:
        first = (await http.post("/v1/chat/completions", json=ask, headers=headers)).json()
        text = first["choices"][0]["message"]["content"]
        assert "freigeben für Auftrag" in text
        yes = {**ask, "messages": [*ask["messages"], {"role": "user", "content": "freigeben für Auftrag"}]}
        second = (await http.post("/v1/chat/completions", json=yes, headers=headers)).json()
    assert second["choices"][0]["message"]["content"].endswith("Done: restart")
    assert results == [(True, "")] * 3
    job = manager.list(1)[0]
    assert sum(1 for e in job.events if e.get("auto_approved") == "job grant") == 2


# ---- agent_approve schema ------------------------------------------------------------------------


async def test_agent_approve_accepts_scope_and_digest(settings, engine):
    manager = _manager(settings, engine, approval_tool=True)
    results: list = []
    engine.hook = _commands_hook(manager, results, count=3)
    async with Client(build_mcp(manager)) as client:
        tool = {t.name: t for t in (await client.list_tools()).tools}["agent_approve"]
        props = tool.input_schema["properties"]
        assert props["scope"]["enum"] == ["once", "job_host"] and "digest" in props
        first = (await client.call_tool("agent_run", {"task": "x", "wait_seconds": 5})).structured_content
        assert first["status"] == "input_required"
        wrong = (await client.call_tool("agent_approve", {
            "job_id": first["job_id"], "approve": True, "digest": "0" * 64})).structured_content
        assert wrong["status"] == "rejected" and "digest" in wrong["error"]
        done = (await client.call_tool("agent_approve", {
            "job_id": first["job_id"], "approve": True, "digest": first["approval"]["digest"],
            "scope": "job_host", "wait_seconds": 5})).structured_content
    assert done["status"] == "completed" and results == [(True, "")] * 3


def test_settings_round_budget_from_env(monkeypatch):
    from agent_worker.settings import Settings

    assert Settings.from_env().mcp_input_rounds_max == 8
    monkeypatch.setenv("MCP_INPUT_ROUNDS_MAX", "3")
    assert Settings.from_env().mcp_input_rounds_max == 3


def test_state_is_json():
    # The request state is plain JSON behind a prefix (sealed by the SDK); a missing counter means 1 round.
    from agent_worker.mcp_server import _Chain

    chain = _Chain.load(json.loads('{"job": "j", "approval": "a"}'))
    assert chain.rounds == 1 and chain.asked == ["a"]
