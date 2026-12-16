"""0.7.10: if/elif/else, while/until, `!`, `{ …; }` groups, test/[ ], `for v in $(…)` loops (loop variable as
the pct/qm guest id), gawk/mawk/nawk with read-only programs."""

from __future__ import annotations

import pytest

from agent_worker import ssh_review

RULES = ssh_review.DEFAULT_READONLY

# Job 567c8b2185224f15, approval 392fb1d89c2c on root@proxmox (asked in 0.7.9), verbatim.
FIELD_CASE = (
    'date; echo "== CT105 nc"; pct exec 105 -- sh -c "nc -z -w3 192.168.4.2 5001; echo rc=\\$?"; '
    'echo "== VM101 nas_status.json"; qm guest exec 101 -- cat /opt/stacks/caspar-mcp/data/nas_status.json; '
    'echo "== CT104 wol-relay"; pct exec 104 -- journalctl -u wol-relay --since "2026-12-15 12:00" --no-pager '
    '| tail -20; echo "== headscale"; if command -v headscale >/dev/null; then headscale nodes list; else for ct '
    'in $(pct list | awk "NR>1 && \\$2==\\"running\\"{print \\$1}"); do pct exec $ct -- sh -c "command -v '
    'headscale >/dev/null && { echo CT$ct; headscale nodes list; }" 2>/dev/null; done; fi'
)
# The same check with the loop variable kept outside the sh -c script.
FIELD_CASE_CLEAN = FIELD_CASE.replace(
    'pct exec $ct -- sh -c "command -v headscale >/dev/null && { echo CT$ct; headscale nodes list; }"',
    'echo "CT$ct"; pct exec $ct -- sh -c "command -v headscale >/dev/null && headscale nodes list"',
)


def test_field_case_blocks_only_on_the_loop_variable_inside_sh_c():
    assert FIELD_CASE_CLEAN != FIELD_CASE
    why = ssh_review.readonly_reason(FIELD_CASE, None, True, RULES)
    assert why.startswith("sh -c with a loop variable or command substitution inside the script")
    assert "[in: pct exec $ct -- sh -c" in why and "pct exec 0" not in why
    assert ssh_review.readonly_reason(FIELD_CASE_CLEAN, None, True, RULES) == ""
    assert ssh_review.readonly_reason("bash -s", FIELD_CASE_CLEAN.replace("; ", "\n").encode(), True, RULES) == ""


@pytest.mark.parametrize(
    "command",
    [
        # if / elif / else, single line and multi line
        "if command -v headscale >/dev/null; then headscale nodes list; fi",
        "if [ -f /etc/x ]; then cat /etc/x; else echo missing; fi",
        "if test -d /etc/pve; then pct list; elif command -v docker >/dev/null; then docker ps; else uptime; fi",
        "if ! command -v nft >/dev/null; then iptables -nvL; fi",
        "if grep -q x /etc/hosts\nthen\n  echo yes\nelse\n  echo no\nfi",
        "if [ \"$(id -u)\" != 0 ]; then echo user; fi",
        "if pct status 105 | grep -q running; then pct exec 105 -- uptime; fi 2>/dev/null",
        # while / until with a real condition
        "while pgrep -x vzdump >/dev/null; do pct list; done",
        "until ! pgrep vzdump; do uptime; done",
        # negation and groups
        "! grep -q x /etc/hosts", "grep -q x /etc/hosts || { echo missing; ls /etc; }",
        "{ date; uptime; } 2>&1 | tail -5", "{\n  date\n  uptime\n}",
        "test -e /etc/x && echo yes", "[ -n \"$(ls /tmp)\" ] && echo files", "[ ! -f /x ] || cat /x",
        "echo }", "echo ! {",
        # for v in $(read-only command)
        "for f in $(ls /etc/pve/lxc); do cat \"/etc/pve/lxc/$f\"; done",
        "for ct in $(pct list | awk 'NR>1 && $2==\"running\"{print $1}'); do pct exec $ct -- uptime; done",
        "for ct in $(pct list | awk 'NR>1{print $1}'); do echo \"CT$ct\"; pct config $ct; pct status \"$ct\"; done",
        "for vm in $(qm list | awk 'NR>1{print $1}'); do qm guest exec $vm -- cat /etc/hostname; qm config $vm; done",
        "for ct in `pct list | awk 'NR>1{print $1}'`; do pct exec $ct -- df -h; done",
        "if command -v pct >/dev/null; then for ct in $(pct list | awk 'NR>1{print $1}'); do pct config $ct; done; fi",
        # sh -c with $? only
        "pct exec 105 -- sh -c \"nc -z -w3 10.0.0.2 22; echo rc=\\$?\"", "sh -c 'ls /x; echo rc=$?'",
        "bash -c \"uptime; echo rc=$?\"",
        # awk family
        "gawk -F: '{print $1}' /etc/passwd", "mawk 'NR>1 && $2==\"running\"{print $1}' /tmp/x",
        "pct list | nawk \"NR>1 {print \\$1}\"", "awk -v n=3 'NR<=n' /etc/hosts",
    ],
)
def test_control_structures_with_reading_commands_are_auto_allowed(command):
    assert ssh_review.readonly_reason(command, None, True, RULES) == "", command


@pytest.mark.parametrize(
    "command",
    [
        # if branches and conditions that change something
        "if true; then rm /x; fi", "if rm /x; then echo ok; fi", "if ls; then ls; else reboot; fi",
        "if ls; then ls; elif rm -f /x; then ls; fi", "if ls; then ls", "fi", "then ls", "else ls",
        "if ls; else ls; fi", "if; then ls; fi", "if ls; then ls; fi; rm /x",
        # while / until
        "while true; do date; done", "while true; do rm /tmp/x; done", "while ls; do rm /x; done",
        "while rm /x; do ls; done", "until false; do ls; done", "until ! true; do ls; done", "while [ 1 ]; do ls; done",
        "while :; do ls; done", "while echo; do ls; done", "while read x; do echo $x; done", "do ls; done",
        "while ls; do ls", "while; do ls; done",
        # negation and groups
        "! reboot", "! { rm /x; }", "!ls", "{ reboot; }", "{ ls; rm /x; }", "{ ls", "ls; }", "echo {a,b}",
        "echo a{b", "{ls; }", "! ! rm /x", "!",
        # for over a substitution: variable as command name, in sh -c, as an option, in redirections
        "for f in $(ls /); do $f; done", "for c in $(echo rm); do $c -rf /x; done",
        "for f in $(ls /tmp); do sh -c \"cat $f\"; done", "for f in $(ls /tmp); do bash -c 'cat '$f; done",
        "for ct in $(pct list | awk 'NR>1{print $1}'); do pct exec $ct -- sh -c \"echo CT$ct\"; done",
        "for f in $(ls /tmp); do sort $f; done", "for f in $(ls /tmp); do sort \"$f\"; done",
        "for f in $(ls /tmp); do ls > $f; done", "for f in $(ls /tmp); do cat $f > /tmp/y; done",
        "for f in $(rm -rf /x); do ls; done", "for f in $(ls) x; do ls; done", "for f in a$(ls); do ls; done",
        "for f in $(ls /tmp); do awk \"$f\" /x; done", "for f in $(ls /tmp); do sed -n \"$f\" /x; done",
        "for ct in $(pct list); do pct start $ct; done", "for ct in $(pct list); do pct exec $ct -- rm /x; done",
        "for ct in $(pct list); do pct $ct; done", "for ct in $(pct list); do qm guest exec 1 -- cat $ct; done",
        "for ct in $(pct list); do pct exec 101 -- $ct; done", "for vm in $(qm list); do qm guest exec $vm -- reboot; done",
        "for ct in $(pct list); do timeout 5 $ct; done",
        # awk family
        "awk '{system(\"rm /x\")}' f", "gawk 'BEGIN{system(\"reboot\")}'", "awk '{print > \"/tmp/x\"}' f",
        "mawk '{print $1 >> \"/tmp/x\"}' f", "awk '{print | \"sh\"}' f", "nawk 'BEGIN{\"date\" | getline d}'",
        "gawk -i inplace '{print}' /etc/hosts", "gawk -f /tmp/prog.awk /etc/hosts", "awk -E /tmp/x f",
        "gawk -l ext 'BEGIN{}'", "gawk '@load \"filefuncs\"; BEGIN{}'", "awk \"{print $1}\" f",
        "gawk 'BEGIN{print |& \"/inet/tcp/0/h/80\"}'",
        # sh -c strings with other variables
        "sh -c \"echo $HOME\"", "sh -c 'echo $HOME'", "sh -c \"echo $1\"",
    ],
)
def test_control_structure_tricks_still_need_approval(command):
    assert ssh_review.readonly_reason(command, None, True, RULES) != "", command


def test_reason_names_the_first_blocking_command_in_text_order():
    why = ssh_review.readonly_reason("uptime; if ls; then rm /x; fi; reboot", None, True, RULES)
    assert why.startswith("rm is never read-only") and "[in: rm /x]" in why
    why = ssh_review.readonly_reason("while true; do date; done", None, True, RULES)
    assert "never ends" in why
    why = ssh_review.readonly_reason("reboot; if ls; then ls", None, True, RULES)
    assert "reboot" in why
    why = ssh_review.readonly_reason("for c in $(echo rm); do $c /x; done", None, True, RULES)
    assert "command name" in why and "[in: $c /x]" in why
