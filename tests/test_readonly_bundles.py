"""0.7.8: compound read-only command lines, safe redirections and substitutions, more inspection
commands; withdrawn approvals linked to the one that replaces them; job_host documented."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
from mcp import Client
from mcp import types as mtypes

from agent_worker import ssh_review
from agent_worker import tasks as st
from agent_worker.engine import BASE_INSTRUCTIONS
from agent_worker.jobs import JobManager, JobRequest, Store
from agent_worker.mcp_server import META_KEY, build_mcp

RULES = ssh_review.DEFAULT_READONLY
MODERN = "2026-07-28"

FIELD_CASE = [
    "dmidecode -t baseboard -t memory",
    "grep -rn -i snap /etc/cron* /var/spool/cron 2>/dev/null; echo '== which'; which cv4pve-autosnap; "
    "echo '== /usr/local/bin'; ls -la /usr/local/bin; echo '== /root'; ls -la /root",
    "dmidecode -t slot",
    "lspci -nnk",
    "lspci -vvv -s 01:00.0",
    "ls /dev/dri",
    "ls -la /dev/dri /dev/dri/by-path 2>/dev/null",
]


@pytest.mark.parametrize(
    "command",
    FIELD_CASE + [
        "lsusb", "lsblk -o NAME,SIZE,MODEL", "blkid", "lscpu", "lshw -short -class display", "sensors", "free -h",
        "df -h", "du -sh /var/lib/vz", "uptime", "ip -br addr", "ip route show", "ip link show", "ss -tlnp",
        "lvs", "vgs", "pvs", "lvdisplay", "vgdisplay -v", "pvdisplay", "pvesm status", "pvesm list local",
        "pvesh get /nodes/pve/qemu --output-format json", "qm list", "qm config 101", "qm status 101",
        "pct list", "pct config 200", "pct status 200", "zfs list -t snapshot", "zfs get all rpool",
        "zpool status", "zpool list", "systemctl status pve-cluster", "systemctl list-timers --all",
        "systemctl list-units --failed", "systemctl cat cron.service", "journalctl -b -p err --no-pager",
        "crontab -l", "crontab -l -u root", "crontab -u root -l", "stat /etc/hosts", "which qm",
        "command -v cv4pve-autosnap", "true", "printf '%s\\n' '== x'",
        "nvidia-smi", "nvidia-smi -L", "nvidia-smi -q -d TEMPERATURE",
        "nvidia-smi --query-gpu=name,memory.used --format=csv,noheader",
        "find /etc -name '*.conf' -mtime -1", "find /etc/cron.d -type f 2>/dev/null",
        "cat /etc/pve/qemu-server/101.conf 2>&1 | head -n 50", "ls /root >/dev/null 2>&1 || echo none",
        "ls /x &>/dev/null && echo yes", "echo err >&2", "qm list </dev/null",
        "which cv4pve-autosnap || command -v cv4pve-autosnap || true",
        "ls /lib/modules/\"$(uname -r)\"", "echo \"kernel $(uname -r)\"", "cat `which qm` | head -n 5",
        "find /etc -type f -name '*.timer' 2>/dev/null | xargs -r grep -l snap",
        "echo '== a'\nls /\necho '== b'\ndf -h",
    ],
)
def test_bundled_read_only_lines_are_auto_allowed(command):
    assert ssh_review.readonly_reason(command, None, True, RULES) == "", command


def test_field_case_as_one_stdin_script_is_auto_allowed():
    script = ("\n".join(FIELD_CASE) + "\n").encode()
    assert ssh_review.readonly_reason("bash -s", script, True, RULES) == ""


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf /tmp/x", "ls; rm -rf /tmp/x", "ls -la /root > /tmp/out", "ls 2>/tmp/err", "ls >>/etc/x",
        "ls &>/tmp/x", "ls >/dev/null/x", "ls 2>\"/dev/null\"", "ls '2'>/dev/null", "ls 3>/dev/null",
        "ls 2>&3", "cat <<EOF\nx\nEOF", "pkill -f qm", "qm destroy 101", "qm list; qm destroy 101",
        "sed -i s/a/b/ /etc/hosts", "find / -delete", "find /tmp -name x -delete 2>/dev/null",
        "find / -exec rm {} +", "find / -execdir rm x ;", "find / -ok rm", "find / -fprint /etc/x",
        "ls $(rm -rf /)", "echo \"$(rm -f /x)\"", "echo `reboot`", "$(echo rm) -rf /", "`echo reboot`",
        "find / $(echo -delete)", "find / \"$(echo -delete)\"", "ls $((1+2))", "ls $(qm destroy 1)",
        "echo $(cat /etc/x > /y)", "xargs rm", "ls | xargs rm", "ls | xargs -I x rm x", "ls | xargs sh -c 'rm x'",
        "ls | xargs find -delete", "sudo dmidecode", "sudo ls", "crontab -r", "crontab -e", "crontab /tmp/x",
        "crontab -l -r", "nvidia-smi -pm 1", "nvidia-smi -r", "nvidia-smi -l 1", "nvidia-smi -q -f /tmp/x",
        "nvidia-smi -pl 100", "dmidecode --dump-bin /tmp/x", "dmidecode --dump-b /tmp/x", "echo $HOME",
        "ls | tee /tmp/x", "systemctl restart cron", "zfs destroy rpool/x", "pvesh set /x", "pct destroy 200",
        "journalctl --vacuum-size=1M", "ip link set eth0 down", "dmidecode -t 2 && reboot",
    ],
)
def test_writes_and_tricks_still_need_approval(command):
    assert ssh_review.readonly_reason(command, None, True, RULES) != "", command


def test_instructions_ask_to_bundle_approvals():
    assert "ONE call" in BASE_INSTRUCTIONS and "ONE reviewed script" in BASE_INSTRUCTIONS
    assert "never base64" in BASE_INSTRUCTIONS and "human-readable" in BASE_INSTRUCTIONS


# ---- withdrawn approvals and their replacement -------------------------------------------------------


def _manager(settings, engine, **overrides):
    overrides.setdefault("ssh_approval_hosts", ("prod*",))
    overrides.setdefault("mcp_wait_seconds", 5)
    overrides.setdefault("mcp_max_wait", 5)
    return JobManager(replace(settings, **overrides), engine, Store(settings.data_dir / "worker.sqlite"))


async def _until(predicate, timeout=5.0):
    for _ in range(int(timeout / 0.01)):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("timed out")


async def test_withdrawn_approval_is_linked_to_its_replacement(settings, engine):
    manager = _manager(settings, engine)
    calls: dict = {}
    release = asyncio.Event()

    async def hook(spec):
        first = asyncio.ensure_future(manager.remote_call(spec.workspace, "ssh", "prod", "", "root", "rm /tmp/a"))
        calls["first"] = first
        await release.wait()
        calls["second"] = await manager.remote_call(spec.workspace, "ssh", "prod", "", "root", "rm -f /tmp/a")

    engine.hook = hook
    job = manager.submit(JobRequest(task="x"))
    await _until(lambda: job.status == st.INPUT_REQUIRED)
    old = dict(job.pending_approval)
    assert "replaces_digest" not in old
    calls["first"].cancel()  # the guard went away: withdrawn
    await _until(lambda: job.pending_approval is None)
    assert any(e.get("type") == "approval_withdrawn" and e["digest"] == old["digest"] for e in job.events)
    release.set()
    await _until(lambda: job.status == st.INPUT_REQUIRED)
    new = job.pending_approval
    assert new["digest"] != old["digest"]
    assert new["replaces_digest"] == old["digest"] and new["replaces_id"] == old["id"]
    row = manager.describe(job)
    assert row["approval"]["replaces_digest"] == old["digest"]
    manager.decide(job.id, True, digest=new["digest"])
    await manager.wait(job, 5)
    assert calls["second"] == (True, "")


async def test_answered_approval_is_not_a_replacement(settings, engine):
    manager = _manager(settings, engine)

    async def hook(spec):
        await manager.remote_call(spec.workspace, "ssh", "prod", "", "root", "rm /tmp/a")
        await manager.remote_call(spec.workspace, "ssh", "prod", "", "root", "rm /tmp/b")

    engine.hook = hook
    job = manager.submit(JobRequest(task="x"))
    await _until(lambda: job.status == st.INPUT_REQUIRED)
    manager.decide(job.id, False)
    await _until(lambda: job.status == st.INPUT_REQUIRED or job.done)
    if job.status == st.INPUT_REQUIRED:
        assert "replaces_digest" not in job.pending_approval
        manager.decide(job.id, True)
    await manager.wait(job, 5)


# ---- job_host in the schemas -----------------------------------------------------------------------


async def test_agent_approve_schema_documents_job_host(settings, engine):
    manager = _manager(settings, engine, approval_tool=True)
    async with Client(build_mcp(manager)) as client:
        tool = {t.name: t for t in (await client.list_tools()).tools}["agent_approve"]
    props = tool.input_schema["properties"]
    assert props["scope"]["enum"] == ["once", "job_host"]
    assert "Allow for this job on this host" in props["scope"]["description"]
    assert "digest" in props["digest"]["description"]
    assert "grant" in tool.description and "job_host" in tool.description


async def test_elicitation_meta_carries_digest_and_grant_mapping(settings, engine):
    """Legacy elicitation (server-initiated request): the params' _meta."""
    manager = _manager(settings, engine)
    seen: list = []

    async def hook(spec):
        await manager.remote_call(spec.workspace, "ssh", "prod", "", "root", "systemctl restart app")

    async def elicit(ctx, params):
        seen.append(dict(params.meta or {}))
        return mtypes.ElicitResult(action="accept", content={"approve": True})

    engine.hook = hook
    async with Client(build_mcp(manager), mode="legacy", elicitation_callback=elicit) as client:
        data = (await client.call_tool("agent_run", {"task": "x", "wait_seconds": 5})).structured_content
    assert data["status"] == "completed" and len(seen) == 1
    meta = seen[0][META_KEY]
    assert meta["grant"] == {"field": "grant", "false": "once", "true": "job_host"}
    assert len(meta["digest"]) == 64 and meta["host"] == "prod" and "replaces_digest" not in meta


async def test_input_required_result_meta_names_the_approval_and_what_it_replaces(settings, engine):
    """2026-07-28: the InputRequiredResult's _meta (elicitation params have no _meta on that wire)."""
    from agent_worker.mcp_server import _approval_meta

    manager = _manager(settings, engine)
    job = manager.submit(JobRequest(task="x"))
    approval = {"id": "a1", "digest": "d" * 64, "host": "prod", "hostname": "prod", "user": "root",
                "replaces_digest": "c" * 64, "replaces_id": "a0"}
    meta = _approval_meta(job, approval)[META_KEY]
    assert meta["replaces_digest"] == "c" * 64 and meta["replaces_id"] == "a0" and meta["approval_id"] == "a1"
    result = mtypes.InputRequiredResult(input_requests={}, request_state="x", _meta={META_KEY: meta})
    wire = result.model_dump(by_alias=True, exclude_none=True, mode="json")
    assert wire["_meta"][META_KEY]["replaces_digest"] == "c" * 64
    manager.cancel(job.id)
    await manager.wait(job, 5)
