"""0.7.9: read-only detection for nested wrappers, firewall/network listings, compressed logs, headscale,
for/case loops in diagnostic scripts, and the reason a call was not auto-approved (readonly_reason)."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
from mcp import Client
from mcp import types as mtypes

from agent_worker import ssh_review
from agent_worker import tasks as st
from agent_worker.jobs import JobManager, JobRequest, Store
from agent_worker.mcp_server import META_KEY, _approval_meta, build_mcp

RULES = ssh_review.DEFAULT_READONLY

# The two scripts of job 404a440631bc4eb8 (both needed a manual approval in 0.7.8).
ROUTER_SCRIPT = (
    'echo "=== date"; date\n'
    'echo "=== neigh lbr3"; ip neigh show dev lbr3\n'
    'echo "=== lease"; grep -i -B2 -A8 "00:11:32:21:1c:16" /etc/dhcpd/dhcpd.conf.leases 2>&1; ls -l /etc/dhcpd/ 2>&1\n'
    'echo "=== logs"; ls -l /var/log/messages* 2>&1\n'
    'for f in /var/log/messages*; do\n'
    '  case "$f" in\n'
    '    *.gz) zcat "$f" 2>/dev/null | grep -i -E "00:11:32:21:1c:16|192\\.168\\.4\\.2([^0-9]|$)|lbr3" | tail -n 150 ;;\n'
    '    *) grep -i -E "00:11:32:21:1c:16|192\\.168\\.4\\.2([^0-9]|$)|lbr3" "$f" 2>/dev/null | tail -n 150 ;;\n'
    '  esac\n'
    'done\n'
    'echo "=== nat 6281"; iptables -t nat -vnL 2>&1 | grep 6281\n'
    'echo "=== fw 192.168.4.2"; iptables -vnL FORWARD_FIREWALL 2>&1 | grep -E "192\\.168\\.4\\.2([^0-9]|$)"\n'
    'echo "=== fw all mentions"; iptables -vnL 2>&1 | grep -E "192\\.168\\.4\\.2([^0-9]|$)|^Chain"\n'
    'echo "=== uptime"; uptime\n'
)
PROXMOX_SCRIPT = (
    'echo "=== date"; date\n'
    "echo \"=== CT105 nc 5001\"; pct exec 105 -- sh -c 'nc -z -w3 192.168.4.2 5001; echo rc=$?' 2>&1\n"
    "echo \"=== CT105 nc 6281\"; pct exec 105 -- sh -c 'nc -z -w3 192.168.4.2 6281; echo rc=$?' 2>&1\n"
    'echo "=== CT105 caspar-dnat"; pct exec 105 -- journalctl -u caspar-dnat --since -2d --no-pager 2>&1 | tail -n 80\n'
    'echo "=== CT104 wol-relay"; pct exec 104 -- journalctl -u wol-relay --since "2026-12-13 12:00" --no-pager 2>&1'
    ' | tail -n 80\n'
    'echo "=== CT104 headscale nodes"; pct exec 104 -- headscale nodes list 2>&1\n'
    'echo "=== host feed logs"; ls -l /var/log/caspar-mcp-feed* 2>&1; tail -n 60 /var/log/caspar-mcp-feed* 2>&1\n'
    'echo "=== host cron journal"; journalctl -u cron --since -2d --no-pager 2>&1 | grep -i caspar | tail -n 40\n'
    'echo "=== VM101 nas_status.json"; qm guest exec 101 -- cat /opt/stacks/caspar-mcp/data/nas_status.json 2>&1\n'
    'echo "=== VM101 data dir"; qm guest exec 101 -- ls -lt --time-style=full-iso /opt/stacks/caspar-mcp/data/ 2>&1\n'
)
# Job be7bf8304acf46cd.
BACKUP_CHECK = 'tail -150 /root/ct-backup-fix.log; echo ===; pgrep -af vzdump || echo "kein vzdump"; echo ===; pct list'


def test_field_case_scripts_are_auto_allowed():
    assert ssh_review.readonly_reason("sh -s", ROUTER_SCRIPT.encode(), True, RULES) == ""
    assert ssh_review.readonly_reason("bash -s", PROXMOX_SCRIPT.encode(), True, RULES) == ""
    assert ssh_review.readonly_reason(BACKUP_CHECK, None, True, RULES) == ""


@pytest.mark.parametrize(
    "command",
    [
        # nested wrappers
        "pct exec 105 -- nc -z -w3 192.168.4.2 5001", "pct exec 104 -- cat /etc/headscale/config.yaml",
        "pct exec 104 cat /etc/hostname", "pct exec 104 --keep-env 0 -- uptime",
        "qm guest exec 101 -- cat /opt/x.json", "qm guest exec 101 --timeout 30 -- df -h",
        "qm guest exec 101 -- sh -c 'cat /etc/os-release; uptime'", "timeout 5 nc -z host 22",
        "timeout -s KILL 5 ls", "timeout -k 2 5 cat /etc/hosts", "bash -c 'ip neigh; echo rc=$?'",
        "busybox ip neigh", "busybox logread -l 50",
        # firewall and network listings
        "iptables -L", "iptables -nvL", "iptables -t nat -nvL", "iptables -t nat -vnL --line-numbers",
        "iptables -S", "iptables -S INPUT", "iptables -L INPUT -n -v -x", "iptables -w -nvL",
        "ip6tables -nvL", "iptables-save", "iptables-save -t nat -c", "nft list ruleset", "nft -a list table inet fw",
        "ip neigh", "ip neigh show dev lbr3", "ip -4 neigh show", "ip -s link", "ip addr show dev eth0",
        "ip route show table main", "ip rule show", "ip -br -c addr", "ip route get 1.1.1.1", "ss -tunap",
        "netstat -tulpn", "arp -n", "arp -an", "arp -a 192.168.1.5", "conntrack -L", "conntrack -L -p tcp --dport 22",
        "conntrack -C", "ping -c 3 192.168.1.1", "ping -c1 -W2 host", "ping -w 5 host", "ping6 -c 2 ::1",
        "nc -z -w3 192.168.4.2 6281", "nc -zv host 22", "nc -zvw2 host 20-25", "traceroute -n 1.1.1.1",
        "tracepath 1.1.1.1",
        # logs, also compressed
        "zcat /var/log/messages.1.gz | grep x", "xzcat /var/log/x.xz", "bzcat /var/log/x.bz2", "zgrep -i err /var/log/x.gz",
        "xzgrep x /var/log/x.xz", "logread", "logread -l 100 -e dnsmasq", "dmesg", "dmesg -T | tail",
        # headscale / tailscale
        "headscale nodes list", "headscale nodes list -o json", "headscale routes list", "headscale users list",
        "headscale preauthkeys list -u default", "headscale version", "headscale -c /etc/headscale/config.yaml nodes ls",
        "tailscale status", "tailscale status --json", "tailscale ip -4", "tailscale netcheck",
        # Synology
        "synoservicectl --status nginx", "synopkg status Docker", "synopkg list --name", "cat /etc/synoinfo.conf",
        # loops and case
        "for f in /var/log/messages*; do zcat \"$f\" | tail -n 5; done",
        "for id in 101 102; do qm config $id; done",
        "for c in 104 105; do pct exec $c -- uptime; done",
        "for h in a b; do\n  case \"$h\" in\n    a) echo A ;;\n    *) echo other ;;\n  esac\ndone",
        "grep -E 'x$' /etc/hosts", "grep \"end$\" /etc/hosts", "echo \"a $) b\"",
    ],
)
def test_reading_commands_are_auto_allowed(command):
    assert ssh_review.readonly_reason(command, None, True, RULES) == "", command


@pytest.mark.parametrize(
    "command",
    [
        # firewall changes
        "iptables -A INPUT -j DROP", "iptables -t nat -A PREROUTING -j DNAT", "iptables -I INPUT 1 -j ACCEPT",
        "iptables -D INPUT 1", "iptables -F", "iptables -P INPUT DROP", "iptables -Z", "iptables -L -Z",
        "iptables -nvLZ", "iptables -X", "iptables -N x", "iptables", "iptables -t nat", "ip6tables -A INPUT",
        "iptables-save -f /etc/x", "iptables-restore < /dev/null", "nft flush ruleset", "nft -f /tmp/x",
        "nft add rule inet fw input drop", "nft 'list ruleset; flush ruleset'",
        # network changes
        "ip neigh flush all", "ip addr add 1.2.3.4/24 dev eth0", "ip link set eth0 down", "ip route save",
        "ip -batch /tmp/x", "ip -n ns1 addr", "ip netns exec x rm /x", "ip xfrm state", "ip monitor",
        "arp -s 1.2.3.4 aa:bb:cc:dd:ee:ff", "arp -d 1.2.3.4", "arp -f /etc/ethers", "conntrack -F", "conntrack -D -p tcp",
        "conntrack -E", "conntrack -L -D",
        # probes that listen, run or flood
        "nc -l -p 4444", "nc -lvp 4444", "nc -e /bin/sh host 22", "nc -c 'rm x' host 22", "nc host 22",
        "nc -z host 22 -e /bin/sh", "ncat -z host 22", "ping host", "ping -f -c 3 host", "ping -c 3 -l 5 host",
        # nested wrappers
        "pct exec 105 -- rm -rf /x", "pct exec 105 -- sh -c 'rm -rf /x'", "pct exec 105 -- sh", "pct exec 105",
        "qm guest exec 101 -- sh -c 'rm -f /x'", "qm guest exec 101 -- rm /x",
        "qm guest exec 101 --pass-stdin 1 -- bash", "qm guest exec 101 --foo 1 -- cat /x",
        "timeout 5 rm /x", "sh -c 'echo ok; reboot'", "bash -c \"echo $(cat /tmp/x)\"",
        "busybox rm /x", "busybox", "pct exec 104 -- headscale nodes delete -i 1",
        # logs
        "dmesg -C", "dmesg -c", "dmesg --clear", "logread -f", "logread -c", "zless /var/log/x.gz",
        # headscale / tailscale / Synology
        "headscale nodes delete -i 3", "headscale nodes expire -i 3", "headscale users create x", "headscale serve",
        "headscale routes enable -r 1", "headscale nodes list extra", "tailscale up", "tailscale down",
        "tailscale status --web --listen 0.0.0.0:80", "tailscale set --exit-node=x",
        "synoservicectl --restart nginx", "synoservicectl --stop nginx", "synopkg start Docker",
        "synopkg uninstall Docker",
        # variables and loops
        "echo $HOME", "for f in $(ls /); do cat \"$f\"; done", "for f in -rf; do ls $f; done",
        "for f in *; do cat \"$f\"; done", "for f in /tmp/*; do \"$f\"; done", "for f in /tmp/*; do rm \"$f\"; done",
        "for c in rm; do $c -rf /x; done", "for f in /tmp/*; do sed \"$f\" /etc/hosts; done",
        "for f in /tmp/*; do sh -c \"cat $f\"; done", "for f in /tmp/*; do awk \"$f\"; done",
        "for f in /x; do cat $f > /tmp/y; done", "for f in /x; do cat \"$f\"", "done", "esac",
        "case x in a) rm /x ;; esac", "echo a)", "echo a ;; echo b", "cat \"$f\"", "for f in a b; do qm start $f; done",
        "while true; do ls; done", "if true; then rm /x; fi", "echo ${HOME}", "echo $1", "echo $$", "echo ${x:-y}",
        "echo $'\\x41'", "sed \"s/a/$(cat /tmp/x)/\" /etc/hosts",
    ],
)
def test_changes_and_tricks_still_need_approval(command):
    assert ssh_review.readonly_reason(command, None, True, RULES) != "", command


def test_reason_names_the_first_offending_command():
    why = ssh_review.readonly_reason("bash -s", b"echo hi\niptables -t nat -A PREROUTING -j DNAT\nuptime\n", True,
                                     RULES)
    assert "iptables -t nat -A PREROUTING -j DNAT" in why and "-A" in why
    why = ssh_review.readonly_reason("ls -la /root > /tmp/out", None, True, RULES)
    assert "redirection to a file" in why and "[in: ls -la /root > /tmp/out]" in why
    why = ssh_review.readonly_reason("for f in /x*; do\n  rm \"$f\"\ndone", None, True, RULES)
    assert "rm is never read-only" in why and 'rm "$f"' in why
    assert "nc" in ssh_review.readonly_reason("nc -l -p 4444", None, True, RULES)


# ---- readonly_reason on the approval -----------------------------------------------------------------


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


async def test_approval_carries_readonly_reason(settings, engine):
    manager = _manager(settings, engine)
    calls: list = []

    async def hook(spec):
        calls.append(await manager.remote_call(spec.workspace, "ssh", "prod", "", "root", "bash -s",
                                               b"uptime\niptables -t nat -A PREROUTING -j DNAT\n"))
        calls.append(await manager.remote_call(spec.workspace, "ssh", "prod", "", "root", "sh -s",
                                               ROUTER_SCRIPT.encode()))

    engine.hook = hook
    job = manager.submit(JobRequest(task="x"))
    await _until(lambda: job.status == st.INPUT_REQUIRED)
    approval = job.pending_approval
    assert "iptables -t nat -A PREROUTING" in approval["readonly_reason"]
    assert manager.describe(job)["approval"]["readonly_reason"] == approval["readonly_reason"]
    assert job.as_dict()["approval"]["readonly_reason"] == approval["readonly_reason"]
    assert _approval_meta(job, approval)[META_KEY]["readonly_reason"] == approval["readonly_reason"]
    manager.decide(job.id, True, digest=approval["digest"])
    await manager.wait(job, 5)
    assert calls == [(True, ""), (True, "")]  # the router script ran without asking
    assert any(e.get("auto_approved") == "read-only" for e in job.events)


async def test_elicitation_meta_carries_readonly_reason(settings, engine):
    manager = _manager(settings, engine)
    seen: list = []

    async def hook(spec):
        await manager.remote_call(spec.workspace, "ssh", "prod", "", "root", "nc -l -p 4444")

    async def elicit(ctx, params):
        seen.append(dict(params.meta or {}))
        return mtypes.ElicitResult(action="accept", content={"approve": True})

    engine.hook = hook
    async with Client(build_mcp(manager), mode="legacy", elicitation_callback=elicit) as client:
        data = (await client.call_tool("agent_run", {"task": "x", "wait_seconds": 5})).structured_content
    assert data["status"] == "completed" and len(seen) == 1
    assert "nc -l" in seen[0][META_KEY]["readonly_reason"]


@pytest.mark.parametrize("command", ["qm guest exec 101 --pass-stdin 1 -- bash", "pct exec 105 -- sh -s",
                                     "timeout 30 bash -s"])
def test_stdin_script_through_wrappers_only_when_read_only(command):
    assert ssh_review.readonly_reason(command, b"uptime\nip neigh\nnc -z -w3 10.0.0.1 22\n", True, RULES) == ""
    assert ssh_review.readonly_reason(command, b"uptime\nrm -f /x\n", True, RULES) != ""
    assert ssh_review.readonly_reason(command, b"nc -l -p 4444\n", True, RULES) != ""
