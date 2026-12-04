"""Stand-in for ssh, scp and sftp on the agent's PATH.

Before the real program runs, the guard tells the worker which host and command are about to run.
The worker records it in the job and, for hosts in SSH_APPROVAL_HOSTS, holds the call until a human
approves or denies it. rsync and git call `ssh` from PATH, so they pass through here as well.

When the remote command runs code from stdin (`bash -s`, a heredoc to the login shell, `python3 -`,
`base64 -d | sh`, `qm guest exec <id> --pass-stdin 1 -- bash`, `pct exec <id> -- sh`, `ssh host2 bash`, ...)
or writes stdin to a file (`cat > f`), the guard reads stdin first (up to 64 KiB), sends it along so the
human sees the real script, and after approval hands ssh exactly those bytes. stdin that comes with any
other command is read and shown as well (a command may read it in ways not recognised here); when
nothing arrives within a moment, the remote side gets an empty stdin, so no stdin passes unseen. Only
the protocol streams of rsync, git, scp and sftp (and `ssh -W`/`-s`) pass through as they are. The approval is bound to a sha256 digest of the call and its stdin; the guard only runs when the
worker answers with that same digest.

This is a guardrail for an agent that follows its instructions, not a sandbox: a process that calls
/usr/bin/ssh directly is not seen. Hard limits belong on the server (key, user, authorized_keys).

Standard library only, run with `python3 -I`.
"""

from __future__ import annotations

import base64
import json
import os
import select
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

# -I leaves the script's own directory off sys.path: add the package root explicitly (not the cwd).
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agent_worker.ssh_review import STDIN_LIMIT, digest, stdin_reader, transfer_protocol  # noqa: E402

# ssh options that take a value (from ssh(1)).
_SSH_VALUE_OPTS = set("BbcDEeFIiJLlmOoPpQRSWw")
# scp/sftp options that take a value.
_SCP_VALUE_OPTS = set("cDFiJloPSX")
_PASS_THROUGH = {"-V", "-G", "-Q", "-h", "--help"}
DONE_ENV = "AGENT_WORKER_GUARD_DONE"
# Longest command sent for review; a longer one is refused (it could not be shown in full).
COMMAND_LIMIT = 16000
# How long stdin may stay silent before the guard stops waiting for its end.
STDIN_IDLE_SECONDS = 30.0
# For a command not known to read stdin: how long to wait for a first byte before giving it an empty stdin.
STDIN_FIRST_BYTE_SECONDS = 2.0


def real_program(name: str, own_dir: str) -> str:
    own = os.path.realpath(own_dir)
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry or os.path.realpath(entry) == own:
            continue
        candidate = os.path.join(entry, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return f"/usr/bin/{name}"


def parse_ssh(args: list[str]) -> tuple[list[str], str, list[str]] | None:
    """(options, destination, remote command) or None when there is no destination (ssh -V and friends)."""
    opts: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            i += 1
            break
        if not arg.startswith("-") or arg == "-":
            break
        if arg in _PASS_THROUGH or (len(arg) == 2 and arg[1] in "GVQ"):
            return None
        opts.append(arg)
        # -p22 carries its value; -p 22 takes the next argument. Flags can be grouped: -tt, -vp 22.
        letters = arg[1:]
        for pos, letter in enumerate(letters):
            if letter in _SSH_VALUE_OPTS:
                if pos == len(letters) - 1:
                    i += 1
                    if i < len(args):
                        opts.append(args[i])
                break
        i += 1
    if i >= len(args):
        return None
    return opts, args[i], args[i + 1 :]


def scp_hosts(args: list[str]) -> list[str]:
    """Remote hosts named in scp/sftp arguments: user@host:path, host:path, scp://host/..., sftp host."""
    hosts: list[str] = []
    i = 0
    operands: list[str] = []
    while i < len(args):
        arg = args[i]
        if arg == "--":
            operands.extend(args[i + 1 :])
            break
        if arg.startswith("-") and len(arg) > 1:
            if arg[-1] in _SCP_VALUE_OPTS and len(arg) == 2:
                i += 1
            i += 1
            continue
        operands.append(arg)
        i += 1
    for item in operands:
        if "://" in item:
            item = item.split("://", 1)[1].split("/", 1)[0]
        elif ":" in item and not item.startswith(("/", ".")) and "/" not in item.split(":", 1)[0]:
            item = item.split(":", 1)[0]
        else:
            continue
        host = item.rsplit("@", 1)[-1].split(":", 1)[0].strip("[]")
        if host and host not in hosts:
            hosts.append(host)
    return hosts


def resolve(real_ssh: str, opts: list[str], destination: str) -> tuple[str, str, str]:
    """(alias, hostname, user) as ssh itself resolves them through ~/.ssh/config."""
    target = destination
    if target.startswith("ssh://"):
        target = target[6:].split("/", 1)[0]
    alias = target.rsplit("@", 1)[-1]
    if alias.startswith("[") and "]" in alias:
        alias = alias[1 : alias.index("]")]
    elif alias.count(":") == 1:
        alias = alias.split(":", 1)[0]
    hostname, user = alias, ""
    try:
        out = subprocess.run(
            [real_ssh, "-G", *opts, destination], capture_output=True, text=True, timeout=10, check=False
        ).stdout
        for line in out.splitlines():
            key, _, value = line.partition(" ")
            if key == "hostname":
                hostname = value.strip()
            elif key == "user":
                user = value.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return alias, hostname, user


def capture_stdin(limit: int = STDIN_LIMIT, idle: float = STDIN_IDLE_SECONDS,
                  first: float | None = None) -> tuple[bytes, bool] | None:
    """(bytes read, complete) from stdin, or None when stdin is a terminal or closed.

    complete is False when stdin had more than limit bytes or went silent for idle seconds (for the
    first byte: first seconds, when given); what was read is returned anyway, so a call that needs no
    approval can still pass it on."""
    try:
        if os.isatty(0):
            return None
        os.fstat(0)
    except OSError:
        return None
    data = bytearray()
    while len(data) <= limit:
        try:
            ready, _, _ = select.select([0], [], [], first if first is not None and not data else idle)
        except (OSError, ValueError):
            ready = [0]
        if not ready:
            return bytes(data), False
        try:
            chunk = os.read(0, 65536)
        except OSError:
            return bytes(data), True
        if not chunk:
            return bytes(data), True
        data.extend(chunk)
    return bytes(data), False


def feed_stdin(data: bytes, rest: bool) -> None:
    """Make fd 0 deliver exactly data (then, with rest, whatever the original stdin still has)."""
    if not rest:
        try:
            fd = os.memfd_create("agent-worker-stdin")
        except (AttributeError, OSError):
            handle = tempfile.TemporaryFile()
            fd = os.dup(handle.fileno())
            handle.close()
        os.write(fd, data)
        os.lseek(fd, 0, os.SEEK_SET)
        os.dup2(fd, 0)
        os.close(fd)
        return
    read_end, write_end = os.pipe()
    if os.fork() == 0:  # pragma: no cover - child process
        os.close(read_end)
        try:
            os.write(write_end, data)
            while True:
                chunk = os.read(0, 65536)
                if not chunk:
                    break
                os.write(write_end, chunk)
        except OSError:
            pass
        os._exit(0)
    os.close(write_end)
    os.dup2(read_end, 0)
    os.close(read_end)


def _ssh_flags(opts: list[str]) -> set[str]:
    """The single-letter flags among ssh options (not the values of -p 22, -o X=y, ...)."""
    letters: set[str] = set()
    skip = False
    for opt in opts:
        if skip:
            skip = False
            continue
        if not opt.startswith("-") or opt.startswith("--"):
            continue
        for pos, letter in enumerate(opt[1:]):
            letters.add(letter)
            if letter in _SSH_VALUE_OPTS:
                skip = pos == len(opt) - 2
                break
    return letters


def ask_worker(payload: dict) -> tuple[bool, str]:
    url = os.environ.get("AGENT_WORKER_URL", "").rstrip("/") + "/internal/remote"
    try:
        timeout = float(os.environ.get("AGENT_WORKER_APPROVAL_TIMEOUT", "900")) + 30
    except ValueError:
        timeout = 930.0
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "Host": "127.0.0.1"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            body = json.loads(resp.read().decode() or "{}")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return False, f"could not reach the agent worker to record this call ({exc}); refusing to run it"
    allow = bool(body.get("allow"))
    if allow and body.get("digest") != payload.get("digest"):
        # The worker approved something else than what would run here: never run it.
        return False, "the approval does not match this exact command and stdin (digest mismatch); refusing to run it"
    return allow, str(body.get("reason") or "")


def _payload(tool: str, alias: str, hostname: str, user: str, command: str,
             stdin: bytes | None = None, complete: bool = True) -> dict:
    shown = stdin[:STDIN_LIMIT] if stdin is not None else None
    payload = {
        "workspace": os.environ.get("AGENT_WORKER_WORKSPACE", ""),
        "cwd": os.getcwd(),
        "tool": tool,
        "alias": alias,
        "hostname": hostname,
        "user": user,
        "command": command,
        "digest": digest(tool, alias, hostname, user, command, shown),
    }
    if shown is not None:
        payload["stdin_b64"] = base64.b64encode(shown).decode()
        payload["stdin_complete"] = complete
    return payload


def main(argv: list[str]) -> int:
    tool, args = argv[1], argv[2:]
    own_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bin")
    real = real_program(tool, own_dir)
    guarded = bool(os.environ.get("AGENT_WORKER_URL")) and not os.environ.get(DONE_ENV)
    if not guarded:
        os.execv(real, [real, *args])
    real_ssh = real if tool == "ssh" else real_program("ssh", own_dir)
    captured: tuple[bytes, bool] | None = None
    empty = False  # stdin with nothing in it for a command not known to read it: give it an empty one
    if tool == "ssh":
        parsed = parse_ssh(args)
        if parsed is None:
            os.execv(real, [real, *args])
        opts, destination, command = parsed
        alias, hostname, user = resolve(real_ssh, opts, destination)
        remote = " ".join(command)
        if len(remote) > COMMAND_LIMIT:
            sys.stderr.write(f"agent-worker: the remote command is longer than {COMMAND_LIMIT} characters and "
                             "cannot be shown for review; send a plain-text script via stdin instead\n")
            return 255
        # -n / -N / -f: ssh does not read stdin. -W / -s and rsync, git, scp, sftp: stdin is a protocol
        # stream that waits for the remote side, passed through. Otherwise stdin is read and shown: in full
        # when the remote side runs or stores it, and also with any other command (it might read it in a
        # way not recognised here); when nothing arrives there within a moment, it gets an empty stdin.
        flags = _ssh_flags(opts)
        if not flags & set("nNfWs"):
            if stdin_reader(remote):
                captured = capture_stdin()
            elif not transfer_protocol(remote):
                captured = capture_stdin(first=STDIN_FIRST_BYTE_SECONDS)
                if captured is not None and not captured[0]:
                    empty = True
                    captured = None
        calls = [(alias, hostname, user, remote)]
    else:
        calls = []
        for host in scp_hosts(args):
            alias, hostname, user = resolve(real_ssh, [], host)
            calls.append((alias, hostname, user, " ".join(args)))
    for alias, hostname, user, command in calls:
        stdin, complete = captured if captured is not None else (None, True)
        allow, reason = ask_worker(_payload(tool, alias, hostname, user, command, stdin, complete))
        if not allow:
            sys.stderr.write(f"agent-worker: {reason or 'this call was refused'}\n")
            return 255
    if captured is not None:
        # Exactly the bytes that were shown and approved (and, only where nothing needed approval,
        # the rest of a stdin that was too long or did not end).
        data, complete = captured
        feed_stdin(data, rest=not complete)
    elif empty:
        feed_stdin(b"", rest=False)
    if tool in {"scp", "sftp"}:
        # Their inner ssh call was covered above; point them at the guard so PATH stays honest.
        os.environ[DONE_ENV] = "1"
        args = ["-S", os.path.join(own_dir, "ssh"), *args]
    os.execv(real, [real, *args])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
