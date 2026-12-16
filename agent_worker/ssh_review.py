"""What an ssh call really runs, for the human who approves it, and which calls are read-only.

The guard (agent_worker.remote_guard) sends the remote command and, when that command reads code from
stdin (`bash -s`, `python3 -`, a heredoc to the login shell, ...), the exact stdin bytes. This module
- describes the call for the approval question: the command, the script from stdin, nested `sh -c`
  commands (also inside `qm guest exec` / `pct exec`), and what base64 / hex / printf escapes decode to;
- decides whether a call is read-only by a strict allowlist (SSH_READONLY_COMMANDS, SSH_READONLY_HOSTS),
  so it can run on an approval host without asking;
- computes the digest that binds an approval to exactly the command and stdin that run.

Decoding is for display only: what runs is always the bytes that were sent and approved.
Standard library only.
"""

from __future__ import annotations

import base64
import binascii
import gzip
import hashlib
import json
import logging
import re
import shlex
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import Any, Callable, Iterable, Iterator

logger = logging.getLogger(__name__)

# Most stdin the guard buffers for review (it refuses larger stdin on approval hosts).
STDIN_LIMIT = 64 * 1024
# The approval message shows at most this much of each block; the rest is in GET /jobs/{id} and the events.
SHOW_LINES = 60
SHOW_CHARS = 4000

SHELLS = frozenset({"sh", "bash", "dash", "ash", "zsh", "ksh", "mksh", "fish", "csh", "tcsh", "yash", "posh"})
_INTERP = re.compile(r"^(python[0-9.]*|perl[0-9.]*|ruby[0-9.]*|node|nodejs|php[0-9.]*|lua[0-9.]*|tclsh[0-9.]*)$")


# ---- the digest an approval is bound to ---------------------------------------------------------


def digest(tool: str, alias: str, hostname: str, user: str, command: str, stdin: bytes | None) -> str:
    """sha256 over the call: what a human approves is exactly what runs. Same function in remote_guard."""
    stdin_sha = hashlib.sha256(stdin).hexdigest() if stdin is not None else None
    head = json.dumps([tool, alias, hostname, user, command, stdin_sha], separators=(",", ":"))
    return hashlib.sha256(head.encode()).hexdigest()


# ---- decoding hidden content (display only) -----------------------------------------------------

_B64_HINT = re.compile(
    r"\bbase64\b[^|;&\n]*?(?:\s-[a-zA-Z]*[dD][a-zA-Z]*\b|\s--decode\b)"
    r"|b64decode|frombase64|FromBase64String|decode_base64|\bopenssl\b[^|;&\n]*\b(?:base64|enc)\b[^|;&\n]*\s-d\b",
    re.I,
)
_HEX_HINT = re.compile(r"\bxxd\b[^|;&\n]*\s-[a-z]*r|\bunhexlify\b|bytes\.fromhex", re.I)
_ESC_HINT = re.compile(r"\\x[0-9a-fA-F]{2}|\\0?[0-7]{3}")
_B64_TOKEN = re.compile(r"[A-Za-z0-9+/_-]{16,}={0,2}")
_HEX_TOKEN = re.compile(r"(?:[0-9a-fA-F]{2}){8,}")
_ESCAPED = re.compile(r"(?:\\x[0-9a-fA-F]{2}|\\0?[0-7]{1,3}|\\[abfnrtv\\'\"]|[^\s'\"\\])+")
_ESC_COUNT = re.compile(r"\\x[0-9a-fA-F]{2}|\\0?[0-7]{1,3}")


@dataclass
class Decoded:
    encoding: str
    text: str


def _as_text(raw: bytes) -> str | None:
    """raw as text when it looks like text (UTF-8, mostly printable), gunzipped first if it is gzip."""
    if raw[:2] == b"\x1f\x8b":
        try:
            raw = gzip.decompress(raw)[: 4 * STDIN_LIMIT]
        except (OSError, EOFError, ValueError):
            return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if not text.strip():
        return None
    printable = sum(1 for ch in text if ch.isprintable() or ch in "\n\r\t")
    return text if printable / len(text) >= 0.95 else None


def _b64(token: str) -> str | None:
    if re.fullmatch(r"[a-z/._-]+", token) or re.fullmatch(r"[A-Z/._-]+", token):
        return None  # a path or a plain word, not base64
    padded = token + "=" * (-len(token) % 4)
    for decoder in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            raw = decoder(padded.encode()) if decoder is base64.urlsafe_b64decode else decoder(padded, validate=True)
        except (binascii.Error, ValueError):
            continue
        text = _as_text(raw)
        if text is not None:
            return text
    return None


def _unescape(run: str) -> str | None:
    out = bytearray()
    i = 0
    simple = {"a": 7, "b": 8, "f": 12, "n": 10, "r": 13, "t": 9, "v": 11, "\\": 92, "'": 39, '"': 34}
    while i < len(run):
        ch = run[i]
        if ch == "\\" and i + 1 < len(run):
            nxt = run[i + 1]
            if nxt == "x":
                out.append(int(run[i + 2 : i + 4], 16))
                i += 4
                continue
            octal = re.match(r"0?[0-7]{1,3}", run[i + 1 :])
            if octal:
                out.append(int(octal.group(0), 8) & 0xFF)
                i += 1 + len(octal.group(0))
                continue
            if nxt in simple:
                out.append(simple[nxt])
                i += 2
                continue
        out.extend(ch.encode())
        i += 1
    return _as_text(bytes(out))


def decode_hidden(text: str, depth: int = 0) -> tuple[list[Decoded], list[str]]:
    """What base64, hex and printf escapes in text decode to (display only), and what could not be decoded."""
    found: list[Decoded] = []
    undecodable: list[str] = []
    if depth > 3 or not text:
        return found, undecodable
    seen: set[str] = set()

    def add(encoding: str, plain: str) -> None:
        if plain in seen:
            return
        seen.add(plain)
        found.append(Decoded(encoding, plain))
        more, bad = decode_hidden(plain, depth + 1)
        found.extend(Decoded(f"{d.encoding} (inside {encoding})", d.text) for d in more)
        undecodable.extend(bad)

    b64_hint = bool(_B64_HINT.search(text))
    hits = 0
    for match in _B64_TOKEN.finditer(text):
        token = match.group(0)
        if not b64_hint and len(token) < 80:
            continue  # without a decoder in sight, only long opaque strings are worth a try
        plain = _b64(token)
        if plain is not None:
            hits += 1
            add("base64", plain)
    if b64_hint and not hits:
        undecodable.append("base64")
    if _HEX_HINT.search(text):
        hex_hits = 0
        for match in _HEX_TOKEN.finditer(text):
            try:
                plain = _as_text(bytes.fromhex(match.group(0)))
            except ValueError:
                plain = None
            if plain is not None:
                hex_hits += 1
                add("hex", plain)
        if not hex_hits:
            undecodable.append("hex")
    if _ESC_HINT.search(text):
        for match in _ESCAPED.finditer(text):
            run = match.group(0)
            if len(_ESC_COUNT.findall(run)) >= 4:
                plain = _unescape(run)
                if plain is not None:
                    add("printf escapes", plain)
    return found, list(dict.fromkeys(undecodable))


# ---- nested commands (sh -c '...', qm guest exec, pct exec) -------------------------------------


def _words(text: str) -> list[str] | None:
    lexer = shlex.shlex(text, posix=True, punctuation_chars=";&|<>()")
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError:
        return None


def nested_commands(text: str, depth: int = 0) -> list[tuple[str, str]]:
    """(via, inner command) for every `sh -c '...'` in text, also inside qm guest exec / pct exec / docker exec."""
    out: list[tuple[str, str]] = []
    words = _words(text) if depth <= 3 else None
    if not words:
        return out
    for i, word in enumerate(words):
        name = word.rsplit("/", 1)[-1]
        if name not in SHELLS or i + 2 >= len(words):
            continue
        flag = words[i + 1]
        if not (flag.startswith("-") and not flag.startswith("--") and "c" in flag[1:]):
            continue
        inner = words[i + 2]
        via = f"{name} {flag}"
        before = " ".join(words[max(0, i - 8) : i])
        found = re.search(r"\b(qm guest exec|pct exec)\s+(\S+)", before) or re.search(
            r"\b(docker exec)\s+(?:-\S+\s+)*(\S+)", before)
        if found:
            via = f"{found.group(1)} {found.group(2)} → {via}"
        out.append((via, inner))
        out.extend(nested_commands(inner, depth + 1))
    return out


# ---- the review of one call ---------------------------------------------------------------------


def stdin_reader(command: str) -> str:
    """"script" when the remote command runs code from stdin, "data" when it writes stdin to a file,
    "" otherwise. An empty command with stdin is a script for the remote login shell.

    Wrappers that hand their stdin to another program are looked through: sudo/doas (also `sudo -s`,
    `sudo -i`), su/runuser, env, timeout, `qm guest exec <id> --pass-stdin 1 -- …`, `pct exec|enter`,
    lxc-attach, docker/podman exec|run, kubectl exec, a nested `ssh host2 …`; and generally any command
    whose program further right is a shell or interpreter without `-c` or a script file."""
    if not command.strip():
        return "script"
    words = _words(command)
    if words is None:
        return ""
    return _reader(words, 0)


# File-transfer protocols that talk over the ssh session's stdin/stdout (rsync, git, scp, sftp): their
# stdin is the protocol stream of the local client, which waits for the remote side first.
_PROTOCOL_PROGRAMS = frozenset({"git-upload-pack", "git-receive-pack", "git-upload-archive", "sftp-server",
                                "internal-sftp"})


def transfer_protocol(command: str) -> bool:
    """True when the remote command is the server side of rsync, git, scp or sftp (and runs no stdin code)."""
    words = _words(command)
    if not words or stdin_reader(command):
        return False
    for pipe in _pipelines(words):
        for seg in pipe:
            argv = _strip_wrappers(seg)
            if not argv:
                continue
            name = argv[0].rsplit("/", 1)[-1]
            if name in _PROTOCOL_PROGRAMS:
                return True
            if name == "rsync" and "--server" in argv:
                return True
            if name == "scp" and any(re.fullmatch(r"-[a-zA-Z]*[tf][a-zA-Z]*", a) for a in argv[1:]):
                return True
    return False


_SEP = {";", "&&", "||", "|", "&", "\n", "(", ")"}
_TRUE = {"1", "true", "yes", "on"}
# ssh options that take a value (ssh(1)); -n -N -f -W -s mean no stdin for a remote shell.
_SSH_VALUE = set("BbcDEeFIiJLlmOoPpQRSWw")


def _ssh_inner(args: list[str]) -> list[str]:
    """What a nested `ssh [opts] host [cmd…]` runs with its stdin: a shell reading it, `sh -c cmd`, or []
    (-n -N -f -W -s: no remote shell reads stdin)."""
    i = 0
    while i < len(args) and args[i].startswith("-") and args[i] != "--":
        opt = args[i]
        for j, c in enumerate(opt[1:], 1):
            if c in "nNfWs":
                return []
            if c in _SSH_VALUE:
                i += 1 if j < len(opt) - 1 else 2
                break
        else:
            i += 1
    if i < len(args) and args[i] == "--":
        i += 1
    if i >= len(args):
        return []
    rest = args[i + 1 :]
    return ["sh", "-c", " ".join(rest)] if rest else ["sh"]


def _su_inner(args: list[str]) -> list[str]:
    """su/runuser: `-c cmd` runs cmd in a shell, without it the user's shell reads stdin."""
    i = 0
    while i < len(args):
        a = args[i]
        if a in {"-c", "--command", "--session-command"} and i + 1 < len(args):
            return ["sh", "-c", args[i + 1]]
        if a.startswith(("--command=", "--session-command=")):
            return ["sh", "-c", a.split("=", 1)[1]]
        if a == "--":
            return args[i + 1 :] or ["sh"]
        if a in {"-s", "--shell", "-g", "--group", "-G", "--supp-group", "-w", "--whitelist-environment", "-u",
                 "--user"}:
            i += 2
            continue
        i += 1
    return ["sh"]


def _after_options(rest: list[str], takes: set[str]) -> list[str]:
    while rest and rest[0].startswith("-") and rest[0] != "--":
        rest = rest[2:] if rest[0] in takes else rest[1:]
    return rest[1:] if rest and rest[0] == "--" else rest


def _qm_guest_exec(args: list[str]) -> list[str]:
    """`qm guest exec <id> [--pass-stdin 1] [--synchronous 0] [--timeout n] [--] argv`: argv gets the
    ssh session's stdin only with --pass-stdin 1/true."""
    rest, passes = args[1:], False
    while rest and rest[0].startswith("--") and rest[0] != "--":
        opt, _, value = rest[0].partition("=")
        if not value and len(rest) > 1 and not rest[1].startswith("-"):
            value, rest = rest[1], rest[2:]
        else:
            rest = rest[1:]
        if opt == "--pass-stdin":
            passes = value.lower() in _TRUE if value else True
    if rest and rest[0] == "--":
        rest = rest[1:]
    return rest if passes else []


def _strip_wrappers(seg: list[str]) -> list[str]:
    """Wrappers in front of the real command that hand it their stdin: sudo / doas / env / exec / nohup /
    timeout / su, `qm guest exec … --pass-stdin 1 --`, `pct exec|enter`, lxc-attach, docker/podman exec|run,
    kubectl exec, a nested ssh. A wrapper that starts a shell with no command (`sudo -s`, `su`, `ssh host`,
    `pct enter 101`) becomes ["sh"]: a shell reading stdin."""
    seg = list(seg)
    changed = True
    while seg and changed:
        changed = False
        head = seg[0].rsplit("/", 1)[-1]
        if head in {"sudo", "doas"}:
            shell, seg = False, seg[1:]
            while seg and seg[0].startswith("-"):
                opt = seg[0]
                if opt == "--":
                    seg = seg[1:]
                    break
                if not opt.startswith("--") and set(opt[1:]) & set("si"):
                    shell = True  # -s / -i: a shell, which reads stdin when no command follows
                takes = opt in {"-u", "-g", "-C", "-h", "-p", "-U", "-r", "-t", "-D", "-R", "-T", "--user",
                                "--group", "--chdir", "--prompt", "--chroot"} or (
                    not opt.startswith("--") and len(opt) > 2 and opt[-1] in "ugCpUrtDRT")  # -iu root
                seg = seg[2:] if takes else seg[1:]
            if not seg:
                return ["sh"] if shell else []
            changed = True
        elif head in {"exec", "nohup", "command", "nice", "time", "setsid", "stdbuf", "ionice", "chrt", "taskset",
                      "unbuffer", "busybox"}:
            seg = seg[1:]
            while seg and seg[0].startswith("-"):
                takes = seg[0] in {"-a", "-n", "-c", "-p", "-o", "-e", "-i", "--adjustment", "--class"}
                seg = seg[2:] if takes else seg[1:]
            if head in {"chrt", "taskset"} and seg:
                seg = seg[1:]  # the priority / cpu mask
            changed = True
        elif head == "timeout":
            seg = _after_options(seg[1:], {"-k", "--kill-after", "-s", "--signal"})
            seg = seg[1:] if seg else seg
            changed = True
        elif head == "env":
            seg = seg[1:]
            while seg and (seg[0].startswith("-") or "=" in seg[0]):
                seg = seg[2:] if seg[0] in {"-u", "-C", "-S", "--unset", "--chdir"} else seg[1:]
            changed = True
        elif head in {"su", "runuser"}:
            seg = _su_inner(seg[1:])
            changed = True
        elif head == "ssh":
            return _ssh_inner(seg[1:])
        elif head == "qm" and seg[1:3] == ["guest", "exec"]:
            seg = _qm_guest_exec(seg[3:])
            changed = True
        elif head == "pct" and len(seg) > 2 and seg[1] in {"exec", "enter"}:
            if seg[1] == "enter":
                return ["sh"]
            rest = seg[3:]
            seg = rest[rest.index("--") + 1 :] if "--" in rest else rest
            if not seg:
                return ["sh"]
            changed = True
        elif head in {"lxc-attach", "lxc", "incus"}:
            if "--" in seg:
                seg = seg[seg.index("--") + 1 :] or ["sh"]
            elif head == "lxc-attach":
                return ["sh"]
            else:
                return seg  # left to the general look for a shell further right
            changed = True
        elif head in {"docker", "podman", "nerdctl"} and len(seg) > 1 and seg[1] in {"exec", "run", "compose"}:
            rest = seg[2:]
            if seg[1] == "compose":
                if "exec" not in rest and "run" not in rest:
                    return seg
                rest = rest[rest.index("exec" if "exec" in rest else "run") + 1 :]
            takes = {"-u", "--user", "-e", "--env", "-w", "--workdir", "--env-file", "--name", "-v", "--volume",
                     "--network", "--entrypoint", "-p", "--publish", "--mount", "-h", "--hostname", "--platform",
                     "--detach-keys", "-l", "--label"}
            while rest and rest[0].startswith("-"):
                rest = rest[2:] if rest[0] in takes else rest[1:]
            seg = rest[1:]
            changed = True
        elif head in {"kubectl", "oc"} and "exec" in seg:
            if "--" not in seg:
                return seg
            seg = seg[seg.index("--") + 1 :]
            changed = True
    return seg


def _pipelines(words: list[str]) -> list[list[list[str]]]:
    """Pipelines (split at ; && || & newlines), each a list of simple commands (split at |)."""
    out: list[list[list[str]]] = [[[]]]
    for word in words:
        if word == "|":
            out[-1].append([])
        elif word in _SEP or (word and set(word) <= set(";&|()")):
            out.append([[]])
        else:
            out[-1][-1].append(word)
    return [[seg for seg in pipe if seg] for pipe in out if any(pipe)]


def _name(seg: list[str]) -> str:
    argv = _strip_wrappers(seg)
    return argv[0].rsplit("/", 1)[-1] if argv else ""


def _program_reader(argv: list[str], depth: int) -> str | None:
    """For a shell or interpreter: "script" when it reads its program from stdin (recursing into -c),
    else ""; None for any other program."""
    """script when argv is a shell or interpreter that reads its program from stdin, recursing into -c."""
    name = argv[0].rsplit("/", 1)[-1]
    args = argv[1:]
    if name in SHELLS:
        flags = [a for a in args if a.startswith("-") and not a.startswith("--")]
        if any("c" in f[1:] for f in flags):
            idx = next(i for i, a in enumerate(args) if a.startswith("-") and not a.startswith("--") and "c" in a[1:])
            if idx + 1 < len(args) and depth < 3:
                return _reader(_words(args[idx + 1]) or [], depth + 1)
            return ""
        operands, skip = [], False
        for a in args:
            if skip:
                skip = False
            elif a in {"-o", "+o", "-O", "+O"}:
                skip = True
            elif not a.startswith(("-", "+")):
                operands.append(a)
        return "script" if not operands or any("s" in f[1:] for f in flags) else ""
    if _INTERP.match(name):
        inline = {"python": "cm", "perl": "eE", "ruby": "e", "node": "ep", "nodejs": "ep", "php": "r", "lua": "e",
                  "tclsh": ""}[re.sub(r"[0-9.]", "", name)]
        if any(set(a[1:]) & set(inline) for a in args if a.startswith("-") and not a.startswith("--")):
            return ""
        operands = [a for a in args if not a.startswith("-") or a == "-"]
        return "script" if not operands or operands[0] == "-" else ""
    return None


def _seg_reader(seg: list[str], depth: int) -> str:
    """What one simple command does with the stdin it gets: script, decoder, data or ""."""
    argv = _strip_wrappers(seg)
    if not argv:
        return ""
    name = argv[0].rsplit("/", 1)[-1]
    args = argv[1:]
    found = _program_reader(argv, depth)
    if found is not None:
        return found
    if name in {"base64", "xxd", "openssl", "gunzip", "zcat", "uudecode", "gzip"}:
        return "decoder" if name == "openssl" or not [a for a in args if not a.startswith("-")] else ""
    if name in {"cat", "tee", "dd"} and (">" in seg or ">>" in seg or name in {"tee", "dd"}):
        return "data"
    # Any other program that runs a shell or interpreter further right (chroot, nsenter, xargs, an exec
    # wrapper not known here, ...) hands it stdin: when that one reads its program from stdin, so does this.
    for i in range(1, len(argv)):
        word = argv[i].rsplit("/", 1)[-1]
        if (word in SHELLS or _INTERP.match(word)) and _program_reader(argv[i:], depth) == "script":
            return "script"
    return ""


def _reader(words: list[str], depth: int) -> str:
    kind = ""
    for pipe in _pipelines(words):
        # Only the first command of a pipeline reads the ssh session's stdin.
        found = _seg_reader(pipe[0], depth)
        if found == "script":
            return "script"
        if found == "decoder" and any(_name(seg) in SHELLS or _INTERP.match(_name(seg)) for seg in pipe[1:]):
            return "script"  # stdin is decoded and run
        if found:
            kind = kind or "data"
    return kind


@dataclass
class Review:
    command: str
    stdin: bytes | None = None
    complete: bool = True
    kind: str = ""
    script: str | None = None
    lines: int = 0
    sha256: str = ""
    nested: list[tuple[str, str]] = field(default_factory=list)
    decoded: list[Decoded] = field(default_factory=list)
    undecodable: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.stdin is not None:
            out["stdin"] = {
                "kind": self.kind or "unknown",
                "bytes": len(self.stdin),
                "lines": self.lines,
                "sha256": self.sha256,
                "binary": self.script is None,
                "complete": self.complete,
            }
            out["script"] = self.script
        if self.nested:
            out["nested"] = [{"via": via, "command": inner} for via, inner in self.nested]
        if self.decoded:
            out["decoded"] = [{"encoding": d.encoding, "text": d.text} for d in self.decoded]
        if self.undecodable:
            out["undecodable"] = list(self.undecodable)
        return out


def review(command: str, stdin: bytes | None = None, complete: bool = True) -> Review:
    rev = Review(command=command, stdin=stdin, complete=complete)
    if stdin is not None:
        # "unknown": stdin came with a command that is not known to read it; shown all the same.
        rev.kind = stdin_reader(command) or "unknown"
        rev.sha256 = hashlib.sha256(stdin).hexdigest()
        try:
            rev.script = stdin.decode("utf-8")
        except UnicodeDecodeError:
            rev.script = None
        if rev.script is not None:
            rev.lines = rev.script.count("\n") + (0 if rev.script.endswith("\n") or not rev.script else 1)
    rev.nested = nested_commands(command)
    texts = [command] + ([rev.script] if rev.script else [])
    for text in texts:
        found, bad = decode_hidden(text)
        rev.decoded.extend(d for d in found if d.text not in {x.text for x in rev.decoded})
        rev.undecodable.extend(b for b in bad if b not in rev.undecodable)
    for _, inner in rev.nested:
        found, bad = decode_hidden(inner)
        rev.decoded.extend(d for d in found if d.text not in {x.text for x in rev.decoded})
        rev.undecodable.extend(b for b in bad if b not in rev.undecodable)
    return rev


# ---- the text a human reads ----------------------------------------------------------------------


def _fence(text: str) -> str:
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    ticks = "`" * max(3, longest + 1)
    return f"{ticks}\n{text.rstrip(chr(10))}\n{ticks}"


def _clip_block(text: str, max_lines: int, max_chars: int) -> tuple[str, int, bool]:
    lines = text.splitlines()
    shown = lines[:max_lines]
    out = "\n".join(shown)
    cut = len(lines) > max_lines
    if len(out) > max_chars:
        out = out[:max_chars]
        cut = True
        shown = out.splitlines()
    return out, len(shown), cut


def describe(approval: dict[str, Any], lang: str = "en", job_id: str = "",
             max_lines: int = SHOW_LINES, max_chars: int = SHOW_CHARS, fence_alone: bool = False) -> str:
    """The approval question's detail: command, script from stdin, nested commands, decoded content.

    A plain command with nothing else to show stays unfenced unless fence_alone (markdown chat)."""
    from agent_worker import i18n

    command = str(approval.get("command") or "").strip()
    info = approval.get("stdin") or None
    script = approval.get("script")
    blocks: list[str] = []
    if command:
        blocks.append(_fence(command))
    elif info:
        blocks.append(i18n.t(lang, "approval.stdin_shell"))
    else:
        blocks.append(i18n.t(lang, "approval.no_command"))
    for item in approval.get("nested") or []:
        blocks.append(i18n.t(lang, "approval.nested", via=item.get("via", "sh -c")) + "\n"
                      + _fence(str(item.get("command") or "")))
    job = job_id or "{id}"
    if info:
        sha = str(info.get("sha256") or "")
        if info.get("binary") or script is None:
            blocks.append(i18n.t(lang, "approval.binary", size=info.get("bytes", 0), sha=sha))
        else:
            key = {"script": "approval.script", "data": "approval.data"}.get(str(info.get("kind")),
                                                                              "approval.stdin_unknown")
            head = i18n.t(lang, key, lines=info.get("lines", 0), size=info.get("bytes", 0), sha=sha[:16])
            body, shown, cut = _clip_block(str(script), max_lines, max_chars)
            block = head + "\n" + _fence(body)
            if cut:
                block += "\n" + i18n.t(lang, "approval.truncated", shown=shown, lines=info.get("lines", 0),
                                       sha=sha, job=job)
            blocks.append(block)
    for item in approval.get("decoded") or []:
        body, shown, cut = _clip_block(str(item.get("text") or ""), max_lines, max_chars)
        block = i18n.t(lang, "approval.decoded", encoding=item.get("encoding", "base64")) + "\n" + _fence(body)
        if cut:
            total = str(item.get("text") or "").count("\n") + 1
            block += "\n" + i18n.t(lang, "approval.truncated", shown=shown, lines=total, sha="-", job=job)
        blocks.append(block)
    for encoding in approval.get("undecodable") or []:
        blocks.append("⚠ " + i18n.t(lang, "approval.undecodable", encoding=encoding))
    if len(blocks) == 1 and command and not fence_alone:
        return command
    return "\n\n".join(blocks)


def short_label(command: str, info: dict[str, Any] | None) -> str:
    """One line for tool events: the command and, with stdin, what came with it."""
    text = command.strip()
    if info:
        what = {"script": "script", "data": "stdin"}.get(str(info.get("kind")), "stdin (read by the command?)")
        extra = f"<< {what}: {info.get('lines', 0)} lines, {info.get('bytes', 0)} bytes, sha256 {str(info.get('sha256'))[:12]}"
        text = f"{text} {extra}" if text else extra
    return text


# ---- the read-only allowlist ---------------------------------------------------------------------

# Conservative: commands that only read. `...` takes any further arguments (each still checked against
# the never-allowed options below), <id> one number, <arg> one argument that is not an option, <cmd> a
# nested command that must itself be on the list (`sh -c '...'` is checked as a script).
DEFAULT_READONLY: tuple[str, ...] = (
    # Proxmox
    "qm list ...", "qm config <id> ...", "qm status <id> ...", "qm pending <id>",
    "qm guest exec <id> -- <cmd>", "qm guest cmd <id> info", "qm guest cmd <id> ping",
    "qm guest cmd <id> get-osinfo", "qm guest cmd <id> network-get-interfaces", "qm guest cmd <id> get-fsinfo",
    "qm guest cmd <id> get-memory-blocks", "qm guest cmd <id> get-memory-block-info",
    "qm guest cmd <id> get-host-name", "qm guest cmd <id> get-time", "qm guest cmd <id> get-timezone",
    "qm guest cmd <id> get-users", "qm guest cmd <id> get-vcpus", "qm agent <id> ping",
    "pct list", "pct config <id> ...", "pct status <id> ...", "pct exec <id> -- <cmd>",
    "pveversion ...", "pvesh get ...", "pvesm status ...", "pvesm list <arg> ...", "pvecm status", "pvecm nodes",
    "ha-manager status ...", "zpool status ...", "zpool list ...", "zfs list ...", "zfs get ...",
    "lvs ...", "vgs ...", "pvs ...",
    # containers
    "docker ps ...", "docker inspect ...", "docker logs ...", "docker images ...", "docker stats --no-stream ...",
    "docker compose ps ...", "docker compose logs ...", "docker version ...", "docker info ...",
    # files and text (read only)
    "cat ...", "ls ...", "head ...", "tail ...", "grep ...", "egrep ...", "fgrep ...", "wc ...", "stat ...",
    "echo ...", "readlink ...", "realpath ...", "md5sum ...", "sha256sum ...", "cut ...", "tr ...",
    "sort ...", "uniq ...", "jq ...", "awk ...", "gawk ...", "mawk ...", "nawk ...", "sed ...", "timeout <dur> <cmd>", "timeout -k <dur> <dur> <cmd>",
    # system state
    "df ...", "du ...", "free ...", "uptime ...", "uname ...", "whoami", "id ...", "hostname", "hostname -f",
    "hostname -I", "hostname -i", "hostnamectl", "hostnamectl status", "date", "ps ...", "lsblk ...",
    "lscpu ...", "lsusb ...", "lspci ...", "nproc", "sensors ...", "pwd", "true",
    "blkid ...", "lsmod", "modinfo ...", "dmesg ...", "lsof ...", "lshw ...", "findmnt ...", "mount",
    "top -b -n1 ...", "top -bn1 ...", "top -b -n 1 ...", "top -n1 -b ...",
    "smartctl -a ...", "smartctl -i ...", "smartctl -H ...", "smartctl -x ...", "smartctl -A ...",
    "smartctl --scan ...", "ethtool ...", "dmidecode ...", "lvdisplay ...", "vgdisplay ...", "pvdisplay ...",
    "nvidia-smi ...", "find ...", "which ...", "command -v ...", "command -V ...", "type ...", "printf ...",
    "basename ...", "dirname ...", "crontab -l", "crontab -l -u <arg>", "crontab -u <arg> -l", "pct list ...",
    "xargs ...",
    "ip a", "ip addr", "ip -br a", "ip -br addr", "ip -br link", "ip -4 a", "ip -6 a", "ip a show ...",
    "ip addr show ...", "ip r", "ip route", "ip route show ...", "ip -6 route", "ip link", "ip link show ...",
    "ip neigh", "ip neigh show ...", "ip address", "ip address show ...", "ip -br address", "ip -s link ...",
    "ip -d link ...", "ip -d addr ...", "ip -j a ...", "ip -j addr ...", "ip -j link ...", "ip -j route ...",
    "ip route list ...", "ip route get ...", "ip -4 route ...", "ip -6 neigh ...", "ip neighbour ...",
    "ip rule", "ip rule show ...",
    "bridge link", "bridge link show ...", "bridge fdb", "bridge fdb show ...", "bridge vlan",
    "bridge vlan show ...", "bridge -d link ...",
    "ss ...", "netstat ...",
    "systemctl status ...", "systemctl is-active ...", "systemctl is-enabled ...", "systemctl is-failed ...",
    "systemctl list-units ...", "systemctl list-timers ...", "systemctl show ...", "systemctl cat ...",
    "journalctl ...",
    # DNS and network checks
    "pihole -q ...", "pihole status", "pihole -v", "uci show ...", "uci get ...",
    "nslookup <arg> ...", "dig ...", "host <arg> ...", "ping -c <id> ...",
    # 0.7.9: firewall and network listings, probes (each checked by its own option parser below)
    "ip ...", "iptables ...", "ip6tables ...", "iptables-legacy ...", "ip6tables-legacy ...", "iptables-nft ...",
    "ip6tables-nft ...", "iptables-save ...", "ip6tables-save ...", "nft ...", "arp ...", "conntrack ...",
    "ping ...", "ping6 ...", "nc ...", "netcat ...", "traceroute ...", "traceroute6 ...", "tracepath ...",
    "tracepath6 ...", "pgrep ...", "pidof ...",
    # logs, also compressed
    "zcat ...", "xzcat ...", "bzcat ...", "zgrep ...", "zegrep ...", "zfgrep ...", "xzgrep ...", "bzgrep ...",
    "logread ...",
    # nested commands: qm guest exec / pct exec options, timeout variants
    "timeout -s <arg> <dur> <cmd>", "timeout --preserve-status <dur> <cmd>", "timeout -k <dur> -s <arg> <dur> <cmd>",
    # Tailscale / Headscale (read subcommands only, see _headscale_reason / _tailscale_reason)
    "headscale ...", "tailscale ...",
    # Synology DSM/SRM
    "synoservicectl --status <arg>", "synoservicectl --is-enabled <arg>", "synoservicectl --is-enable <arg>",
    "synoservicectl --list", "synoservice --status ...", "synopkg status <arg>", "synopkg list ...",
    "synopkg version <arg>", "synopkg is_onoff <arg>",
    # 0.7.10: conditions in if/while/until
    "test ...", "[ ...",
)

_NEVER_COMMANDS = frozenset({
    "tee", "dd", "rm", "mv", "cp", "ln", "chmod", "chown", "chgrp", "mkdir", "rmdir", "touch", "truncate",
    "shred", "install", "eval", "exec", "source", ".", "sudo", "su", "doas", "reboot", "shutdown",
    "poweroff", "halt", "kill", "pkill", "killall", "umount", "mkfs", "fdisk", "parted",
    "wipefs", "perl", "python", "python3", "env", "nohup", "watch", "setpci", "nice", "curl",
    "wget", "scp", "ssh", "rsync", "apt", "apt-get", "dpkg", "opkg", "yum", "dnf", "pip", "npm", "patch",
    "vi", "vim", "nano", "ed", "less", "more", "trap", "alias", "export", "unset", "read", "cd", "pushd",
})
# Subcommands / words that change state, per command (anywhere in the arguments before a nested `--`).
_NEVER_WORDS = {
    "docker": {"rm", "rmi", "kill", "stop", "start", "restart", "run", "exec", "create", "cp", "commit", "prune",
               "update", "rename", "pause", "unpause", "up", "down", "build", "pull", "push", "load", "import",
               "tag", "login", "logout", "attach", "-f", "--follow"},
    "uci": {"set", "commit", "add", "add_list", "del_list", "delete", "rename", "revert", "reorder", "import",
            "batch"},
    "qm": {"set", "start", "stop", "shutdown", "reboot", "destroy", "create", "migrate", "snapshot", "rollback",
           "delsnapshot", "resize", "move-disk", "move_disk", "unlink", "reset", "suspend", "resume", "clone",
           "template", "importdisk", "disk", "unlock", "sendkey", "monitor", "terminal", "vncproxy", "file-write",
           "set-user-password", "fsfreeze-freeze", "fsfreeze-thaw", "fstrim", "shutdown", "suspend-disk",
           "suspend-ram", "suspend-hybrid", "exec-status"},
    "pct": {"set", "start", "stop", "shutdown", "reboot", "destroy", "create", "migrate", "snapshot", "rollback",
            "delsnapshot", "resize", "move-volume", "unlock", "restore", "clone", "template", "push", "pull",
            "enter", "console", "mount", "unmount", "fsck", "fstrim"},
    "systemctl": {"start", "stop", "restart", "reload", "enable", "disable", "mask", "unmask", "kill",
                  "daemon-reload", "set-property", "edit", "isolate", "poweroff", "reboot", "halt", "reset-failed",
                  "try-restart", "reload-or-restart", "link", "preset", "revert", "set-default", "set-environment",
                  "import-environment", "suspend", "hibernate", "default", "rescue", "emergency"},
    "ip": {"add", "del", "delete", "change", "replace", "set", "flush", "append", "prepend", "restore", "exec",
           "monitor", "netns", "-b", "-batch", "-force"},
    "bridge": {"add", "del", "delete", "replace", "set", "flush", "append", "monitor", "-b", "-batch", "-force"},
    "pvesh": {"set", "create", "delete", "post", "put"},
    "pvesm": {"add", "remove", "set", "alloc", "free", "import", "export", "prune-backups"},
    "pvecm": {"add", "addnode", "delnode", "create", "expected", "updatecerts", "keygen", "qdevice", "mtunnel"},
    "ha-manager": {"add", "remove", "set", "migrate", "relocate", "crm-command", "groupadd", "groupremove",
                   "groupset"},
    "lshw": {"-dump", "--dump", "-X"},
    "find": {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0", "-fprintf", "-fls"},
    "pihole": {"-g", "-up", "-r", "enable", "disable", "restartdns", "-a", "-b", "-w", "-wild", "--regex",
               "--white-regex", "--wild", "-l", "logging", "arpflush", "reloaddns", "updateGravity", "updatePihole",
               "uninstall", "checkout", "-d", "flush"},
    "zpool": {"create", "destroy", "add", "remove", "attach", "detach", "replace", "scrub", "trim", "import",
              "export", "upgrade", "clear", "offline", "online", "set", "labelclear", "split", "reguid", "resilver"},
    "zfs": {"create", "destroy", "snapshot", "rollback", "clone", "promote", "rename", "set", "inherit", "mount",
            "unmount", "share", "unshare", "send", "receive", "recv", "upgrade", "allow", "unallow", "hold",
            "release", "load-key", "unload-key", "change-key"},
    "hostnamectl": {"set-hostname", "hostname", "set-icon-name", "icon-name", "set-chassis", "chassis",
                    "set-deployment", "deployment", "set-location", "location"},
}
# Options that write or act, per command (long options by prefix, short ones as letters in a cluster).
_NEVER_LONG = {
    "journalctl": ("--vacuum", "--rotate", "--flush", "--sync", "--relinquish-var", "--smart-relinquish-var",
                   "--setup-keys", "--update-catalog", "--follow", "--output-fields-file"),
    "ss": ("--kill",),
    "date": ("--set",),
    "ping": ("--flood",),
    "sort": ("--output", "--compress-program"),
    "tail": ("--follow",),
    "dmesg": ("--clear", "--read-clear", "--console-off", "--console-on", "--console-level", "--follow",
              "--follow-new"),
    "blkid": ("--cache-file", "--garbage-collect", "--write-cache"),
    "findmnt": ("--poll",),
    "sensors": ("--set",),
    "smartctl": ("--test", "--smart", "--abort", "--offlineauto", "--saveauto", "--set", "--captive"),
    "ethtool": ("--change", "--features", "--offload", "--pause", "--coalesce", "--set", "--reset", "--flash",
                "--negotiate", "--identify", "--test", "--config-n", "--cable-test", "--monitor", "--get-dump",
                "--per-queue"),
    "dmidecode": ("--dump-bin",),
}
_NEVER_SHORT = {"journalctl": "f", "ss": "K", "date": "s", "ping": "f", "sort": "o", "tail": "fF", "hostname": "bF",
                "dmesg": "CcDEnwW", "blkid": "cgw", "findmnt": "p", "sensors": "s", "smartctl": "tsXoSC",
                "ethtool": "sKACGLEfrptUNXWwQ", "lsof": "Dr"}
# Short options that take a value: in a cluster like `-lerr` the rest is the value, not more options.
_SHORT_VALUE = {"dmesg": "Fflns", "smartctl": "dTbrnsoSlvPtFBfqg"}


def _short_hits(name: str, arg: str, letters: str) -> str:
    """The never-allowed letters used in a short option cluster."""
    hits = ""
    for c in arg[1:]:
        if c in letters:
            hits += c
        if c in _SHORT_VALUE.get(name, ""):
            break
    return hits


def _long_hit(arg: str, never: tuple[str, ...]) -> bool:
    """--opt[=v] is never-allowed, also abbreviated (getopt takes unique prefixes: --out = --output)."""
    opt = arg[2:].split("=", 1)[0]
    if not opt:
        return False
    return any(n[2:].startswith(opt) or opt.startswith(n[2:]) for n in never)


# ---- awk and sed: read-only programs only ---------------------------------------------------------

def _awk_strip_strings(prog: str) -> str:
    out, i = [], 0
    while i < len(prog):
        c = prog[i]
        if c == '"':
            j = i + 1
            while j < len(prog) and prog[j] != '"':
                j += 2 if prog[j] == "\\" else 1
            out.append('""')
            i = j + 1
        else:
            out.append(c)
            i += 1
    return "".join(out)


_AWKS = frozenset({"awk", "gawk", "mawk", "nawk"})


def _awk_reason(argv: list[str]) -> str:
    """awk (gawk/mawk/nawk) only with -F/-v and a program that runs nothing and writes nothing: no
    system(), no getline from a command, no print/printf with > >> or |, no @include/@load, no /inet;
    no -f/-E program files, no -i inplace/-l extensions. Field references ($1) are awk's, not the shell's."""
    i, prog = 1, None
    while i < len(argv):
        a = argv[i]
        if a == "--":
            i += 1
            break
        if a in {"-F", "-v"}:
            i += 2
            continue
        if a.startswith(("-F", "-v")) and len(a) > 2:
            i += 1
            continue
        if a.startswith("-") and a != "-":
            return f"{argv[0]} {a} is not allowed (only -F and -v; no -f/-E program files, no -i inplace)"
        break
    if i >= len(argv):
        return f"{argv[0]} without a program"
    prog = argv[i]
    if "/inet" in prog or "@" in prog:
        return "awk program uses network files or @include/@load/indirect calls"
    code = _awk_strip_strings(prog)
    if re.search(r"\bsystem\b", code):
        return "awk system() runs commands"
    single_pipe = re.search(r"(?<!\|)\|(?!\|)", code)
    if single_pipe and re.search(r"\bgetline\b", code):
        return "awk getline from a command"
    first_print = re.search(r"\bprintf?\b", code)
    if first_print:
        after = code[first_print.start():]
        if re.search(r">(?!=)", after) or re.search(r"(?<!\|)\|(?!\|)", after):
            return "awk print with > or | (redirect or pipe) is not allowed"
    return ""


_SED_FLAGS = set("nErsuz")
_SED_LONG = {"--quiet", "--silent", "--regexp-extended", "--posix", "--debug", "--sandbox", "--null-data",
             "--zero-terminated", "--separate", "--unbuffered"}


def _sed_script_reason(script: str) -> str:
    """Walk a sed script; refuse w/W/e commands, s///w and s///e, and anything not understood."""
    i, n = 0, len(script)

    def regex_end(j: int, delim: str) -> int:
        while j < n and script[j] != delim:
            if script[j] == "\\":
                j += 1
            elif script[j] == "\n":
                raise ValueError("newline in a regex")
            j += 1
        if j >= n:
            raise ValueError("unterminated regex")
        return j + 1

    def address(j: int) -> int:
        if j < n and script[j] == "/":
            j = regex_end(j + 1, "/")
        elif j + 1 < n and script[j] == "\\":
            j = regex_end(j + 2, script[j + 1])
        elif j < n and script[j] == "$":
            j += 1
        else:
            m = re.match(r"\d+(~\d+)?", script[j:])
            if not m:
                return j
            j += m.end()
        while j < n and script[j] in "IM":
            j += 1
        return j

    try:
        while i < n:
            c = script[i]
            if c in " \t\n;":
                i += 1
                continue
            if c == "#":
                while i < n and script[i] != "\n":
                    i += 1
                continue
            i = address(i)
            if i < n and script[i] == ",":
                i += 1
                m = re.match(r"[+~]\d+", script[i:])
                i = i + m.end() if m else address(i)
            while i < n and script[i] in " \t!":
                i += 1
            if i >= n:
                return "sed address without a command"
            c = script[i]
            i += 1
            if c in "{}=dDgGhHnNpPxzF":
                continue
            if c in "qQlL":
                m = re.match(r"\s*\d*", script[i:])
                i += m.end()
                continue
            if c in ":btT":
                while i < n and script[i] not in ";\n}":
                    i += 1
                continue
            if c in "aic":
                while i < n and script[i] != "\n":
                    i += 2 if script[i] == "\\" else 1
                continue
            if c in "rR":
                while i < n and script[i] != "\n":
                    i += 1
                continue
            if c in "sy":
                if i >= n or script[i] in "\\\n":
                    return f"sed {c} with a bad delimiter"
                d = script[i]
                i = regex_end(i + 1, d)
                i = regex_end(i, d)
                if c == "s":
                    m = re.match(r"[gpiImM0-9]*", script[i:])
                    i += m.end()
                    if i < n and script[i] in "we":
                        return "sed s///w or s///e writes a file or runs a command"
                continue
            if c in "wWe":
                return f"sed {c} command writes a file or runs a command"
            return f"sed command {c!r} is not allowed"
    except ValueError as exc:
        return f"sed script: {exc}"
    return ""


def _sed_reason(argv: list[str]) -> str:
    """sed without -i/-f and with scripts that only print (no w, W, e, s///w, s///e)."""
    scripts: list[str] = []
    i = 1
    while i < len(argv):
        a = argv[i]
        if a == "--":
            i += 1
            break
        if a in _SED_LONG:
            i += 1
            continue
        if a.startswith("--expression"):
            if a.startswith("--expression="):
                scripts.append(a.split("=", 1)[1])
                i += 1
            elif a == "--expression" and i + 1 < len(argv):
                scripts.append(argv[i + 1])
                i += 2
            else:
                return f"sed {a} is not allowed"
            continue
        if a.startswith("--"):
            return f"sed {a} is not allowed"
        if a.startswith("-") and a != "-":
            j = 1
            while j < len(a):
                c = a[j]
                if c == "e":
                    if j + 1 < len(a):
                        scripts.append(a[j + 1 :])
                    elif i + 1 < len(argv):
                        i += 1
                        scripts.append(argv[i])
                    else:
                        return "sed -e without a script"
                    break
                if c not in _SED_FLAGS:
                    return f"sed -{c} is not allowed (no -i in-place edits, no -f script files)"
                j += 1
            i += 1
            continue
        break
    if not scripts:
        if i >= len(argv):
            return "sed without a script"
        scripts.append(argv[i])
    for script in scripts:
        why = _sed_script_reason(script)
        if why:
            return why
    return ""


def _uniq_reason(argv: list[str]) -> str:
    operands, i, after = [], 1, False
    while i < len(argv):
        a = argv[i]
        if after or a == "-" or not a.startswith("-"):
            operands.append(a)
        elif a == "--":
            after = True
        elif a in {"-f", "-s", "-w"}:
            i += 1
        i += 1
    return "uniq with an output file writes it" if len(operands) > 1 else ""


_NVIDIA_FLAGS = {"-q", "--query", "-L", "--list-gpus", "-x", "--xml-format", "-u", "--unit"}
_NVIDIA_VALUE = {"-i", "--id", "-d", "--display", "--query-gpu", "--query-compute-apps",
                 "--query-supported-clocks", "--query-retired-pages", "--format"}


def _nvidia_reason(argv: list[str]) -> str:
    """nvidia-smi only as a query (no -l loops, -f files or settings)."""
    args = argv[1:]
    if args == ["topo", "-m"]:
        return ""
    i = 0
    while i < len(args):
        a = args[i]
        opt = a.split("=", 1)[0]
        if a in _NVIDIA_FLAGS:
            i += 1
        elif opt in _NVIDIA_VALUE and "=" in a:
            i += 1
        elif a in _NVIDIA_VALUE and i + 1 < len(args):
            i += 2
        else:
            return f"nvidia-smi {a} is not allowed (only queries: -q, -L, --query-*, --format, -i, -d)"
    return ""


def _crontab_reason(argv: list[str]) -> str:
    args = argv[1:]
    if args == ["-l"]:
        return ""
    if len(args) == 3 and not args[1 if args[0] == "-u" else 2].startswith("-") and (
            (args[0] == "-u" and args[2] == "-l") or (args[0] == "-l" and args[1] == "-u")):
        return ""
    return "crontab only lists (crontab -l [-u user])"


_IPT_TABLES = {"filter", "nat", "mangle", "raw", "security"}


def _iptables_reason(argv: list[str]) -> str:
    """iptables/ip6tables only listing: -L/-S with -n -v -x --line-numbers -w, -t <table>, a chain name."""
    name, args, listing, i = argv[0], argv[1:], False, 0
    if name.endswith("-save"):
        while i < len(args):
            a = args[i]
            if a in {"-t", "--table"} and i + 1 < len(args) and args[i + 1] in _IPT_TABLES:
                i += 2
            elif a.startswith("--table=") and a.split("=", 1)[1] in _IPT_TABLES:
                i += 1
            elif a in {"-c", "--counters"}:
                i += 1
            else:
                return f"{name} {a} is not allowed (only -t <table> and -c)"
        return ""
    while i < len(args):
        a = args[i]
        if a in {"-t", "--table"}:
            if i + 1 >= len(args) or args[i + 1] not in _IPT_TABLES:
                return f"{name} -t needs a table name"
            i += 2
        elif a.startswith("--table="):
            if a.split("=", 1)[1] not in _IPT_TABLES:
                return f"{name} {a}: unknown table"
            i += 1
        elif a in {"--list", "--list-rules"}:
            listing = True
            i += 1
        elif a in {"--numeric", "--verbose", "--exact", "--line-numbers"}:
            i += 1
        elif a in {"-w", "--wait", "-W", "--wait-interval"}:
            i += 2 if i + 1 < len(args) and args[i + 1].isdigit() else 1
        elif re.fullmatch(r"-[nvxLS]+", a):
            listing = listing or bool(set(a) & set("LS"))
            i += 1
        elif not a.startswith("-") and listing and re.fullmatch(r"[A-Za-z0-9_.:-]+", a):
            i += 1  # the chain to list
        else:
            return f"{name} {a} is not a listing option (only -L/-S, -n, -v, -x, --line-numbers, -t <table>)"
    return "" if listing else f"{name} without -L or -S changes or does nothing read-only"


_NFT_FLAGS = {"-a", "--handle", "-n", "--numeric", "-nn", "-nnn", "-s", "--stateless", "-j", "--json", "-t",
              "--terse", "-y", "--numeric-priority", "-p", "--numeric-protocol", "-T", "--numeric-time", "-N",
              "--reversedns", "-S", "--service"}


def _nft_reason(argv: list[str]) -> str:
    """nft only `list …` with display flags (no -f files, no other commands)."""
    args, i = argv[1:], 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] not in _NFT_FLAGS:
            return f"nft {args[i]} is not allowed (only display flags before `list`)"
        i += 1
    rest = args[i:]
    if not rest or rest[0] != "list":
        return "nft only lists (nft list …)"
    for a in rest[1:]:
        if not re.fullmatch(r"[A-Za-z0-9_.:-]+", a):
            return f"nft list: argument {a!r} is not a plain name"
    return ""


_IP_OBJECTS = {"a", "ad", "add", "addr", "addre", "addres", "address", "l", "li", "lin", "link", "r", "ro", "rou",
               "rout", "route", "n", "ne", "nei", "neig", "neigh", "neighbor", "neighbour", "ru", "rul", "rule",
               "maddr", "maddress", "tunnel", "tun", "netconf", "ntable", "addrlabel", "mroute", "token", "nexthop",
               "nh", "stats", "vrf"}
_IP_VERBS = {"show", "sh", "list", "ls", "lst", "get"}
_IP_FLAGS = {"-4", "-6", "-0", "-s", "-stats", "-statistics", "-d", "-details", "-j", "-json", "-p", "-pretty",
             "-br", "-brief", "-o", "-oneline", "-c", "-color", "-h", "-human", "-human-readable", "-r", "-resolve",
             "-t", "-timestamp", "-ts", "-tshort", "-iec", "-a", "-all", "-N", "-Numeric"}


def _ip_reason(argv: list[str]) -> str:
    """ip only shows: [display flags] <object> [show|list|get] … (the never-words list catches add/del/flush)."""
    args, i = argv[1:], 0
    while i < len(args) and args[i].startswith("-"):
        a = args[i].split("=", 1)[0]
        if a in _IP_FLAGS or re.fullmatch(r"-[46sdjpoc]+", a) or a.startswith("-color"):
            i += 1
            continue
        if a in {"-f", "-family"} and i + 1 < len(args):
            i += 2
            continue
        return f"ip {args[i]} is not allowed (no -batch, -netns, -force)"
    if i >= len(args):
        return "ip without an object"
    if args[i] not in _IP_OBJECTS or args[i] in {"add"}:
        return f"ip {args[i]} is not a listing"
    verb = args[i + 1] if i + 1 < len(args) else ""
    if verb and not verb.startswith("-") and verb not in _IP_VERBS and verb != "dev" and not \
            re.fullmatch(r"[0-9a-fA-F.:/]+|default|all|to|from|table|via|proto|scope|up|nud|vrf", verb):
        if verb not in {"help"}:
            return f"ip {args[i]} {verb} is not a listing"
    return ""


def _arp_reason(argv: list[str]) -> str:
    args, i = argv[1:], 0
    while i < len(args):
        a = args[i]
        if a in {"-i", "--device", "-H", "--hw-type", "-t"} and i + 1 < len(args):
            i += 2
        elif a in {"--numeric", "--verbose", "--all"} or re.fullmatch(r"-[nave]+", a):
            i += 1
        elif not a.startswith("-") and re.fullmatch(r"[A-Za-z0-9_.:-]+", a):
            i += 1
        else:
            return f"arp {a} is not allowed (only -n -a -v -e -i; no -s/-d/-f)"
    return ""


_CONNTRACK_READ = {"-L", "--dump", "-S", "--stats", "-C", "--count", "-G", "--get"}
_CONNTRACK_ACT = {"-D", "--delete", "-I", "--create", "-U", "--update", "-F", "--flush", "-E", "--event", "-R",
                  "--load-file", "-A", "--add", "-i", "--id"}


def _conntrack_reason(argv: list[str]) -> str:
    args = argv[1:]
    if not args or args[0] not in _CONNTRACK_READ:
        return "conntrack only reads (-L, -S, -C, -G first)"
    bad = next((a for a in args[1:] if a in _CONNTRACK_ACT or a.split("=", 1)[0] in _CONNTRACK_ACT
                or a in _CONNTRACK_READ), "")
    return f"conntrack {bad} is not read-only" if bad else ""


def _ping_reason(argv: list[str]) -> str:
    """ping only with a count or deadline (-c N / -w N), never -f flood or -l preload."""
    args, i, bounded = argv[1:], 0, False
    values = "cwWiIlmMpQsStTF"
    while i < len(args):
        a = args[i]
        if a.startswith("--"):
            return f"{argv[0]} {a} is not allowed"
        if a.startswith("-") and len(a) > 1:
            j = 1
            while j < len(a):
                c = a[j]
                if c in "fl":
                    return f"{argv[0]} -{c} (flood/preload) is not allowed"
                if c in values:
                    value = a[j + 1 :]
                    if not value:
                        i += 1
                        value = args[i] if i < len(args) else ""
                    if c in "cw" and value.isdigit() and 0 < int(value) <= 1000:
                        bounded = True
                    break
                j += 1
        i += 1
    return "" if bounded else f"{argv[0]} needs -c <count> or -w <deadline>"


def _nc_reason(argv: list[str]) -> str:
    """nc only as a port probe: -z required; -v -n -u -4 -6 -w N allowed; no -l, -e, -c, -k, -p …"""
    args, i, probe, operands = argv[1:], 0, False, 0
    while i < len(args):
        a = args[i]
        if a.startswith("--"):
            return f"{argv[0]} {a} is not allowed"
        if a.startswith("-") and len(a) > 1:
            j = 1
            while j < len(a):
                c = a[j]
                if c == "w":
                    value = a[j + 1 :]
                    if not value:
                        i += 1
                        value = args[i] if i < len(args) else ""
                    if not value.isdigit():
                        return f"{argv[0]} -w needs seconds"
                    break
                if c not in "zvnu46":
                    return f"{argv[0]} -{c} is not allowed (only a -z port probe)"
                probe = probe or c == "z"
                j += 1
        elif re.fullmatch(r"[A-Za-z0-9_.:-]+", a):
            operands += 1
        else:
            return f"{argv[0]}: {a!r} is not a host or port"
        i += 1
    if not probe:
        return f"{argv[0]} only as a port probe (-z)"
    return "" if 1 <= operands <= 3 else f"{argv[0]} -z needs a host and port"


def _logread_reason(argv: list[str]) -> str:
    args, i = argv[1:], 0
    while i < len(args):
        a = args[i]
        if a in {"-l", "-e"} and i + 1 < len(args):
            i += 2
        elif a == "-t":
            i += 1
        else:
            return f"logread {a} is not allowed (only -l N, -e PATTERN, -t)"
    return ""


_HEADSCALE_READ = {
    "nodes": {"list", "ls"}, "node": {"list", "ls"}, "machines": {"list", "ls"}, "machine": {"list", "ls"},
    "routes": {"list", "ls"}, "route": {"list", "ls"}, "users": {"list", "ls"}, "user": {"list", "ls"},
    "namespaces": {"list", "ls"}, "namespace": {"list", "ls"}, "preauthkeys": {"list", "ls"},
    "preauthkey": {"list", "ls"}, "apikeys": {"list", "ls"}, "apikey": {"list", "ls"}, "policy": {"get"},
}
_HEADSCALE_VALUE = {"-o", "--output", "-c", "--config", "-u", "--user", "-n", "--namespace", "-i", "--identifier"}


def _headscale_reason(argv: list[str]) -> str:
    """headscale only list/get subcommands (and version)."""
    words, i, args = [], 0, argv[1:]
    while i < len(args):
        a = args[i]
        if a in _HEADSCALE_VALUE:
            i += 2
            continue
        if not a.startswith("-"):
            words.append(a)
        i += 1
    if words[:1] == ["version"] and len(words) == 1:
        return ""
    if len(words) >= 2 and words[1] in _HEADSCALE_READ.get(words[0], set()):
        return "" if len(words) == 2 else f"headscale {words[0]} {words[1]}: unexpected argument {words[2]!r}"
    return f"headscale {' '.join(words[:2])} is not a read subcommand (only … list, policy get, version)"


def _tailscale_reason(argv: list[str]) -> str:
    args = [a for a in argv[1:] if not a.startswith("--socket")]
    if not args or args[0] not in {"status", "ip", "netcheck", "version", "whois"}:
        return "tailscale only status, ip, netcheck, version, whois"
    bad = next((a for a in args[1:] if a.split("=", 1)[0] in {"--web", "--listen", "--browser"}), "")
    return f"tailscale {bad} starts a server" if bad else ""


_SPECIAL_BY_NAME: dict[str, Callable[[list[str]], str]] = {
    "ip": _ip_reason, "nft": _nft_reason, "arp": _arp_reason, "conntrack": _conntrack_reason,
    "ping": _ping_reason, "ping6": _ping_reason, "nc": _nc_reason, "netcat": _nc_reason,
    "logread": _logread_reason, "headscale": _headscale_reason, "tailscale": _tailscale_reason,
    **{n: _iptables_reason for n in ("iptables", "ip6tables", "iptables-legacy", "ip6tables-legacy",
                                     "iptables-nft", "ip6tables-nft", "iptables-save", "ip6tables-save")},
}


def _special(argv: list[str]) -> str:
    name = argv[0]
    if name in _SPECIAL_BY_NAME:
        return _SPECIAL_BY_NAME[name](argv)
    if name == "nvidia-smi":
        return _nvidia_reason(argv)
    if name == "crontab":
        return _crontab_reason(argv)
    if name in _AWKS:
        return _awk_reason(argv)
    if name == "sed":
        return _sed_reason(argv)
    if name == "uniq":
        return _uniq_reason(argv)
    if name == "mount" and len(argv) > 1:
        return "mount with arguments changes mounts (only plain `mount` lists them)"
    if name == "top" and sum(1 for a in argv[1:] if re.fullmatch(r"-[A-Za-z]*n.*", a)) > 1:
        return "top with a second -n"
    if name == "lsof" and any(a.startswith("+") and "r" in a for a in argv[1:]):
        return "lsof +r repeats forever"
    return ""


def _never(argv: list[str]) -> str:
    """Why argv is never read-only, or ""."""
    name = argv[0]
    if name in _NEVER_COMMANDS:
        return f"{name} is never read-only"
    head = argv
    if name in {"qm", "pct"} and "--" in argv:
        head = argv[: argv.index("--")]
    elif name in {"zfs", "zpool"}:
        head = argv[:2]  # the subcommand; later words are names and properties (`zfs list -t snapshot`)
    words = _NEVER_WORDS.get(name, set())
    bad = next((w for w in head[1:] if w in words), "")
    if bad:
        return f"{name} {bad} changes state"
    for arg in head[1:]:
        if arg.startswith("--") and _long_hit(arg, _NEVER_LONG.get(name, ())):
            return f"{name} {arg} is not read-only"
        letters = _NEVER_SHORT.get(name, "")
        if letters and arg.startswith("-") and not arg.startswith("--") and _short_hits(name, arg, letters):
            return f"{name} {arg} is not read-only"
    if name == "hostname" and any(not a.startswith("-") for a in argv[1:]):
        return "hostname with an argument sets the hostname"
    return _special(argv)


@lru_cache(maxsize=64)
def compile_rules(rules: tuple[str, ...]) -> tuple[tuple[str, ...], ...]:
    out = []
    for rule in rules:
        tokens = tuple(rule.split())
        if not tokens or tokens[0].startswith("<") or tokens[0] == "...":
            continue
        ok = True
        for i, token in enumerate(tokens):
            if token in {"...", "<cmd>"} and i != len(tokens) - 1:
                ok = False
            if token.startswith("<") and token not in {"<id>", "<arg>", "<cmd>", "<dur>"}:
                ok = False
        if ok:
            out.append(tokens)
        else:
            logger.warning("ignoring read-only rule %r", rule)
    return tuple(out)


class _Reject(Exception):
    pass


@dataclass
class _Word:
    text: str
    glob: bool = False
    sub: bool = False          # contains a command substitution (its output is not known here)
    sub_unquoted: bool = False  # ... outside double quotes (word splitting and globbing apply)
    sub_first: bool = False    # ... right at the start (the word could become an option)
    quoted: bool = False       # has quotes, backslashes or expansions (so it is no reserved word like `for`)
    op: bool = False           # an operator token: `)` after a case pattern, or `;;`
    vars: tuple[tuple[str, bool], ...] = ()  # ($name, inside double quotes) used in the word
    opaque_var: bool = False   # the whole word is one loop variable whose values are not known


# A command substitution stands for this in the word (never a digit, never starts an option).
SUB_MARK = "\ufffc"
# A variable reference `$name` stands for VAR_OPEN + name + VAR_CLOSE until the loop it belongs to is known.
VAR_OPEN, VAR_CLOSE = "\ufff0", "\ufff1"
_VAR_REF = re.compile(VAR_OPEN + r"([^" + VAR_CLOSE + r"]*)" + VAR_CLOSE)
_REDIR_STOP = " \t\n;&|<>(){}"


def _sub_end(text: str, i: int) -> int:
    """Index just after the `)` closing the `$(` whose content starts at i; _Reject when unclear."""
    depth, n = 1, len(text)
    while i < n:
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == "'":
            j = text.find("'", i + 1)
            if j < 0:
                raise _Reject("unterminated quote in a command substitution")
            i = j + 1
            continue
        if c == '"':
            i += 1
            while i < n and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
            i += 1
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if not depth:
                return i + 1
        i += 1
    raise _Reject("unterminated command substitution")


def lex(text: str, sub_check: Callable[[str], str] | None = None) -> list[list[_Word]]:
    """Strict shell lexer for the allowlist: simple commands joined by | ; && || and newlines.

    Allowed besides plain words: redirections that write nothing (`>/dev/null`, `2>/dev/null`, `>>/dev/null`,
    `&>/dev/null`, `</dev/null`, `2>&1`, `>&2`), which are dropped from the words, and command substitutions
    `$(...)` / backticks whose content sub_check accepts (it returns why not, or ""), and variable references
    `$name`, `${name}`, `$?` (kept as markers; script_reason allows only loop variables and `$?`). `)` and
    `;;` become operator words for case branches; `{`, `}`, `!` and `!=` standing alone become plain words
    (script_reason reads them as group/negation at a command start). Raises _Reject on anything else: other
    redirections, other parameter expansions, subshells, brace expansion, background &, heredocs, control
    characters."""
    try:
        return _lex(text, sub_check)
    except _Reject as exc:
        msg = str(exc)
        if "[in: " in msg:
            raise
        where = getattr(exc, "pos", None)
        if where is None:
            raise
        start = text.rfind("\n", 0, where) + 1
        end = text.find("\n", where)
        line = text[start : end if end >= 0 else len(text)].strip()
        raise _Reject(f"{msg} [in: {_clip_reason(line)}]") from None


def _clip_reason(text: str, limit: int = 160) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _lex(text: str, sub_check: Callable[[str], str] | None) -> list[list[_Word]]:
    segments: list[list[_Word]] = []
    cur: list[_Word] = []
    word: list[str] | None = None
    glob = False
    quoted = False  # the current word has quotes or backslashes (so `2` in `'2'>x` is no fd number)
    sub = sub_unquoted = sub_first = False
    wvars: list[tuple[str, bool]] = []
    pending_op = ""  # an operator that needs a command after it (|, &&, ||)
    i, n = 0, len(text)

    def fail(msg: str) -> _Reject:
        exc = _Reject(msg)
        exc.pos = i  # type: ignore[attr-defined]
        return exc

    def end_word() -> None:
        nonlocal word, glob, quoted, sub, sub_unquoted, sub_first, wvars
        if word is not None:
            text_ = "".join(word)
            if text_ == "[" and not quoted:
                glob = False  # the test command `[`, no bracket pattern
            cur.append(_Word(text_, glob, sub, sub_unquoted, sub_first, quoted or sub or bool(wvars),
                             vars=tuple(wvars)))
        word, glob, quoted, sub, sub_unquoted, sub_first, wvars = None, False, False, False, False, False, []

    def dollar(j: int, in_quotes: bool) -> int:
        """A `$` at j that is not `$(`: a variable reference (as a marker), a literal `$`, or _Reject."""
        nonlocal word, quoted
        nxt = text[j + 1 : j + 2]
        word = word if word is not None else []
        if nxt == "?":
            name, after = "?", j + 2
        elif nxt == "{":
            m = re.match(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", text[j + 1 :])
            if not m:
                raise fail("parameter expansion ${...}")
            name, after = m.group(1), j + 1 + m.end()
        elif re.match(r"[A-Za-z_]", nxt):
            m = re.match(r"[A-Za-z_][A-Za-z0-9_]*", text[j + 1 :])
            name, after = m.group(0), j + 1 + m.end()
        elif nxt and (nxt in "$!#@*-[" or nxt.isdigit() or (not in_quotes and nxt in "'\"")):
            raise fail(f"special parameter or quoting ${nxt}")
        else:
            word.append("$")  # `$` before a space, `)`, `|`, ... is a plain dollar sign
            return j + 1
        word.append(VAR_OPEN + name + VAR_CLOSE)
        wvars.append((name, in_quotes))
        quoted = True
        return after

    def end_segment(op: str) -> None:
        nonlocal cur, pending_op
        end_word()
        if cur:
            segments.append(cur)
            cur = []
            pending_op = op if op in {"|", "&&", "||"} else ""
        elif op in {"|", "&&", "||", ";"} or pending_op:
            raise fail(f"empty command around {op or pending_op!r}")

    def substitution(j: int, in_quotes: bool) -> int:
        """Check the substitution starting at j ($( or `); return the index after it."""
        nonlocal word, sub, sub_unquoted, sub_first
        if sub_check is None:
            raise fail("command substitution")
        if text[j] == "`":
            k = text.find("`", j + 1)
            if k < 0:
                raise fail("unterminated backticks")
            inner, after = text[j + 1 : k], k + 1
            if "\\" in inner:
                raise fail("backslash inside backticks")
        else:
            after = _sub_end(text, j + 2)
            inner = text[j + 2 : after - 1]
        if inner.startswith("("):
            raise fail("arithmetic or subshell substitution")
        why = sub_check(inner)
        if why:
            raise fail(f"command substitution that is not read-only: {why}")
        if word is None or not word:
            sub_first = sub_first or not word
        word = word if word is not None else []
        word.append(SUB_MARK)
        sub = True
        sub_unquoted = sub_unquoted or not in_quotes
        return after

    def redirection(j: int, fd: str) -> int:
        """Accept a redirection that writes nothing; return the index after it."""
        c = text[j]
        if c == "<":
            if text[j + 1 : j + 2] in {"<", ">"}:
                raise fail("heredoc or <> redirection")
            op = "<&" if text[j + 1 : j + 2] == "&" else "<"
        elif text[j + 1 : j + 2] == ">":
            op = ">>"
        elif text[j + 1 : j + 2] == "&":
            op = ">&"
        elif text[j + 1 : j + 2] == "|":
            op = ">|"
        else:
            op = ">"
        j += len(op)
        while j < n and text[j] in " \t":
            j += 1
        k = j
        while k < n and text[k] not in _REDIR_STOP:
            if text[k] in "'\"$`\\*?[":
                raise fail("redirection target must be plain /dev/null")
            k += 1
        target = text[j:k]
        if op in {">&", "<&"}:
            if target not in {"1", "2"} or fd not in {"", "1", "2"}:
                raise fail(f"redirection {fd}{op}{target}")
        elif target != "/dev/null":
            raise fail("redirection to a file (only /dev/null and 2>&1 are allowed)")
        return k

    while i < n:
        c = text[i]
        if c in " \t":
            end_word()
            i += 1
        elif c == "\n":
            if cur or word is not None:
                end_segment("")
            elif pending_op:
                pass  # `a |` newline `b` continues the pipeline
            i += 1
        elif c == "#" and word is None:
            while i < n and text[i] != "\n":
                i += 1
        elif c == "\\":
            if i + 1 >= n:
                raise fail("trailing backslash")
            if text[i + 1] == "\n":
                i += 2
                continue
            word = word if word is not None else []
            word.append(text[i + 1])
            quoted = True
            i += 2
        elif c == "'":
            j = text.find("'", i + 1)
            if j < 0:
                raise fail("unterminated quote")
            word = word if word is not None else []
            word.extend(text[i + 1 : j])
            quoted = True
            i = j + 1
        elif c == '"':
            word = word if word is not None else []
            quoted = True
            i += 1
            while True:
                if i >= n:
                    raise fail("unterminated quote")
                ch = text[i]
                if ch == '"':
                    i += 1
                    break
                if ch == "`" or (ch == "$" and text[i + 1 : i + 2] == "("):
                    i = substitution(i, True)
                    continue
                if ch == "$":
                    i = dollar(i, True)
                    continue
                if ch == "\\" and i + 1 < n and text[i + 1] in '$`"\\\n':
                    if text[i + 1] != "\n":
                        word.append(text[i + 1])
                    i += 2
                    continue
                word.append(ch)
                i += 1
        elif c == "`" or (c == "$" and text[i + 1 : i + 2] == "("):
            i = substitution(i, False)
        elif c == "$":
            i = dollar(i, False)
        elif c == "|":
            if text[i + 1 : i + 2] == "&":
                raise fail("|& redirection")
            op = "||" if text[i + 1 : i + 2] == "|" else "|"
            end_segment(op)
            i += len(op)
        elif c == "&":
            if text[i + 1 : i + 2] == ">":
                if word is not None:
                    raise fail("redirection glued to a word")
                j = i + 1
                j += 2 if text[j + 1 : j + 2] == ">" else 1
                while j < n and text[j] in " \t":
                    j += 1
                k = j
                while k < n and text[k] not in _REDIR_STOP:
                    k += 1
                if text[j:k] != "/dev/null":
                    raise fail("redirection to a file (only /dev/null and 2>&1 are allowed)")
                i = k
                continue
            if text[i + 1 : i + 2] != "&":
                raise fail("background & or redirection")
            end_segment("&&")
            i += 2
        elif c == ";":
            if text[i + 1 : i + 2] == ";":
                # The end of a case branch: an operator segment of its own (script_reason checks the place).
                end_word()
                if cur:
                    segments.append(cur)
                    cur = []
                elif pending_op:
                    raise fail(f"empty command around {pending_op!r}")
                segments.append([_Word(";;", op=True)])
                pending_op = ""
                i += 2
                continue
            end_segment(";")
            i += 1
        elif c in "<>":
            fd = ""
            if word is not None:
                fd = "".join(word)
                if quoted or sub or fd not in {"0", "1", "2"}:
                    raise fail("redirection glued to a word")
                word, glob = None, False
            i = redirection(i, fd)
        elif c == ")":
            end_word()  # after a case pattern; anywhere else script_reason refuses it
            cur.append(_Word(")", op=True))
            i += 1
        elif c == "{" and word is None and (i + 1 >= n or text[i + 1] in " \t\n"):
            cur.append(_Word("{"))  # a group `{ …; }` at a command start (script_reason checks), else a plain `{`
            i += 1
        elif c == "}" and word is None and (i + 1 >= n or text[i + 1] in " \t\n;|&)<>"):
            cur.append(_Word("}"))
            i += 1
        elif c == "!" and word is None and (i + 1 >= n or text[i + 1] in " \t\n"):
            cur.append(_Word("!"))  # negation at a command start, else an argument (`[ ! -f x ]`)
            i += 1
        elif c == "!" and word is None and text[i + 1 : i + 2] == "=" and (i + 2 >= n or text[i + 2] in " \t\n"):
            cur.append(_Word("!="))
            i += 2
        elif c in "({}":
            raise fail("subshell, group or brace expansion")
        elif c == "!":
            raise fail("! (only as a word of its own: negation or a test operator)")
        elif ord(c) < 32 or c == "\x7f":
            raise fail("control character")
        else:
            if c in "*?[":
                glob = True
            word = word if word is not None else []
            word.append(c)
            i += 1
    end_word()
    if cur:
        segments.append(cur)
    elif pending_op:
        raise fail(f"command missing after {pending_op!r}")
    return segments


def _match(rule: tuple[str, ...], argv: list[str], rules: tuple[tuple[str, ...], ...], depth: int) -> bool:
    for i, token in enumerate(rule):
        if token == "...":
            return True
        if token == "<cmd>":
            rest = argv[i:]
            return bool(rest) and not _argv_reason(rest, rules, depth + 1)
        if i >= len(argv):
            return False
        arg = argv[i]
        if token == "<id>":
            if not arg.isdigit():
                return False
        elif token == "<dur>":
            if not re.fullmatch(r"\d+(\.\d+)?[smhd]?", arg):
                return False
        elif token == "<arg>":
            if arg.startswith("-"):
                return False
        elif token != arg:
            return False
    return len(argv) == len(rule)


def _argv_reason(argv: list[str], rules: tuple[tuple[str, ...], ...], depth: int) -> str:
    """Why argv is not read-only by rules, or "" when it is."""
    if depth > 4:
        return "nested too deep"
    name = argv[0]
    if not name or "/" in name or "=" in name:
        return f"{name!r}: only plain command names (no paths, no variable assignments)"
    if name == "busybox":
        return _argv_reason(argv[1:], rules, depth + 1) if len(argv) > 1 else "busybox without an applet"
    if name in SHELLS:
        # `sh -c 'script'` is read-only when the script is.
        if len(argv) == 3 and argv[1].startswith("-") and not argv[1].startswith("--") and argv[1].endswith("c") \
                and set(argv[1][1:]) <= set("ceuxl"):
            if SUB_MARK in argv[2]:
                return (f"{name} -c with a loop variable or command substitution inside the script (its text is "
                        "not known; keep variables outside the quoted script)")
            return script_reason(argv[2], rules, depth + 1)
        return f"{name} without -c 'command'"
    if (name in _AWKS or name == "sed") and any(SUB_MARK in a for a in argv[1:]):
        return f"{name} with a command substitution or variable in its arguments (the program is not known)"
    if name == "qm" and argv[1:3] == ["guest", "exec"] or name == "pct" and argv[1:2] == ["exec"]:
        argv = _exec_normalized(argv)
    if name == "set":
        if all(re.fullmatch(r"[-+][euxo]+|pipefail|errexit|nounset|xtrace", a) for a in argv[1:]):
            return ""
        return "set with values"
    if name == "xargs":
        return _xargs_reason(argv, rules, depth)
    why = _never(argv)
    if why:
        return why
    if any(_match(rule, argv, rules, depth) for rule in rules):
        return ""
    # A wrapper rule (`pct exec <id> -- <cmd>`, `timeout <dur> <cmd>`) that fits up to the inner command:
    # name the inner command's reason, that is the part a human needs to see.
    for rule in rules:
        if rule[-1] == "<cmd>" and len(argv) > len(rule) - 1 and _match(rule[:-1] + ("...",), argv, rules, depth):
            inner = argv[len(rule) - 1 :]
            why = _argv_reason(inner, rules, depth + 1)
            if why:
                return f"{why} (inside {' '.join(argv[: len(rule) - 1])})"
    return f"not on the read-only list: {_clip_reason(' '.join(argv), 120)}"


# Commands for which any extra argument is harmless (no option writes, runs or loops): they may take
# arguments from a command substitution or from xargs.
_ANY_ARGS = frozenset({"echo", "printf", "cat", "ls", "stat", "head", "grep", "egrep", "fgrep", "wc", "readlink",
                       "realpath", "md5sum", "sha256sum", "du", "df", "which", "basename", "dirname", "true",
                       "zcat", "xzcat", "bzcat", "zgrep", "zegrep", "zfgrep", "xzgrep", "bzgrep", "test", "["})
_XARGS_FLAGS = {"-0", "--null", "-r", "--no-run-if-empty", "-t", "--verbose"}


def _exec_normalized(argv: list[str]) -> list[str]:
    """`qm guest exec <id> [--timeout N] [--synchronous 0|1] [--pass-stdin 0|1] [--] cmd…` and
    `pct exec <id> [--keep-env 0|1] [--] cmd…` as `… exec <id> -- cmd…` for the rules; the inner command is
    then checked on its own (`<cmd>`). Unknown options are left in place (so no rule matches)."""
    lead = 3 if argv[0] == "qm" else 2
    if len(argv) <= lead:
        return argv
    head, rest = argv[: lead + 1], argv[lead + 1 :]
    known = {"--timeout", "--synchronous", "--pass-stdin"} if argv[0] == "qm" else {"--keep-env"}
    while rest and rest[0] != "--" and rest[0].startswith("--"):
        opt, _, value = rest[0].partition("=")
        if opt not in known:
            return argv
        if not value:
            if len(rest) < 2 or not rest[1].isdigit():
                return argv
            rest = rest[2:]
        else:
            if not value.isdigit():
                return argv
            rest = rest[1:]
    if rest and rest[0] == "--":
        rest = rest[1:]
    return head + ["--"] + rest if rest else argv


def _xargs_reason(argv: list[str], rules: tuple[tuple[str, ...], ...], depth: int) -> str:
    """xargs only with -0/-r/-t/-n N/-L N and a command that takes any arguments safely."""
    i = 1
    while i < len(argv):
        a = argv[i]
        if a in _XARGS_FLAGS:
            i += 1
        elif a in {"-n", "-L"} and i + 1 < len(argv) and argv[i + 1].isdigit():
            i += 2
        elif re.fullmatch(r"-[nL]\d+|--max-args=\d+|--max-lines=\d+", a):
            i += 1
        elif a.startswith("-"):
            return f"xargs {a} is not allowed"
        else:
            break
    inner = argv[i:]
    if not inner or inner[0] not in _ANY_ARGS:
        return "xargs only with a reading command like cat, ls, grep, stat, wc, head"
    return _argv_reason(inner, rules, depth + 1)


def _keyword(word: _Word, *names: str) -> bool:
    return not word.quoted and not word.op and not word.glob and word.text in names


_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# A loop value that is substituted as it is: no spaces, quotes, globs or expansions, never an option.
_SAFE_VALUE = re.compile(r"[A-Za-z0-9_.:/@+,=%-]+")
_MAX_VARIANTS = 64


def _shown(words: list[_Word]) -> str:
    """The command as the human wrote it, roughly (for reasons)."""
    out = []
    for w in words:
        text = _VAR_REF.sub(lambda m: "$" + m.group(1), w.text).replace(SUB_MARK, "$(…)")
        quote = " " in text or any(q for _, q in w.vars) or (w.quoted and not text)
        out.append(f'"{text}"' if quote else text)
    return " ".join(out)


# Loop values that are not known: a glob (absolute paths, never an option) or a command substitution (any
# word, could be an option).
_GLOB_VALUES = None
_ANY_VALUES = "any"
# Conditions that never fail: `while true` and the like would never end.
_ALWAYS_OK = frozenset({"true", ":", "echo", "printf", "date", "pwd", "uptime", "whoami", "id", "nproc", "uname",
                        "hostname", "sleep"})
_CLOSERS = {"done": ("for", "while", "until"), "fi": ("if",), "}": ("{",), "esac": ("case",)}


def _endless(frame: dict[str, Any]) -> bool:
    """A while/until whose (last) condition command always succeeds (or, for until, always fails)."""
    words, negated = frame["conds"][-1]
    texts = [w.text for w in words]
    always = (not words[0].quoted and texts[0] in _ALWAYS_OK) or (
        texts[0] in {"test", "["} and len([t for t in texts[1:] if t != "]"]) == 1 and texts[1] not in {"", "]"})
    return always and (frame["kind"] == "while") != negated


def _structure(segments: list[list[_Word]]) -> Iterator[tuple[list[_Word], dict[str, Any]]]:
    """The simple commands of a script, in order, with the loop variables they see. Understood (0.7.9/0.7.10):
    `for NAME in WORDS|$(cmd); do …; done`, `case WORD in PATTERN) …;; esac`, `if …; then …; [elif …; then …;]
    [else …;] fi`, `while|until …; do …; done`, `{ …; }` and `!` before a command. Keywords only count at a
    command start, like in the shell; anything else is left to the allowlist (and so refused). A loop variable
    maps to its values when they are plain words, None for a glob, "any" for a command substitution."""
    frames: list[dict[str, Any]] = []

    def env() -> dict[str, Any]:
        return {f["name"]: f["values"] for f in frames if f["kind"] == "for" and f["state"] == "body"}

    for seg in segments:
        words = list(seg)
        where = f" [in: {_clip_reason(_shown(words))}]"
        top = frames[-1] if frames else None
        if top and top["kind"] == "case":
            close = next((k for k, w in enumerate(words) if w.op and w.text == ")"), -1)
            if close > 0 and not any(w.op for w in words[:close]):
                words = words[close + 1 :]  # the pattern only selects the branch; it runs nothing
        negated = False
        while words:
            w = words[0]
            top = frames[-1] if frames else None
            if negated and not _keyword(w, "!"):
                if _keyword(w, "do", "then", "elif", "else", "if", "while", "until", "{", "for", "case"):
                    raise _Reject("`!` only before a simple command" + where)
                break
            if _keyword(w, "do"):
                if not top or top["kind"] not in {"for", "while", "until"} or top["state"] != "head":
                    raise _Reject("`do` without `for`, `while` or `until`" + where)
                if top["kind"] != "for":
                    if not top["conds"]:
                        raise _Reject(f"`{top['kind']}` without a condition" + where)
                    if _endless(top):
                        raise _Reject(f"`{top['kind']}` loop whose condition never ends it" + where)
                top["state"] = "body"
            elif _keyword(w, "then"):
                if not top or top["kind"] != "if" or top["state"] != "head" or not top["conds"]:
                    raise _Reject("`then` without `if …;`" + where)
                top["state"] = "then"
            elif _keyword(w, "elif", "else"):
                if not top or top["kind"] != "if" or top["state"] != "then":
                    raise _Reject(f"`{w.text}` without `if … then`" + where)
                top["state"], top["conds"] = ("head" if w.text == "elif" else "else"), []
            elif _keyword(w, "if", "while", "until"):
                frames.append({"kind": w.text, "state": "head", "conds": []})
            elif _keyword(w, "{"):
                frames.append({"kind": "{", "state": "body"})
            elif _keyword(w, "!"):
                negated = not negated
            else:
                break
            words = words[1:]
        if not words:
            if negated:
                raise _Reject("`!` without a command" + where)
            continue
        top = frames[-1] if frames else None
        if top and top["kind"] == "for" and top["state"] == "head":
            raise _Reject("`do` expected after `for`" + where)
        first = words[0]
        if _keyword(first, "for"):
            if len(words) < 4 or not _keyword(words[2], "in") or words[1].quoted or \
                    not _NAME.fullmatch(words[1].text):
                raise _Reject("only `for NAME in WORDS; do …; done` loops" + where)
            values: Any = []
            for w in words[3:]:
                if w.op or w.vars:
                    raise _Reject("loop words must be plain words, absolute globs or one $(…)" + where)
                if w.sub:
                    if len(words) != 4 or w.text != SUB_MARK:
                        raise _Reject("a command substitution must be the only loop word: for NAME in $(…)" + where)
                    values = _ANY_VALUES
                    break
                if w.text.startswith("-"):
                    raise _Reject(f"loop word {w.text!r} could be an option" + where)
                if w.glob:
                    if not w.text.startswith(("/", "./", "~/")):
                        raise _Reject(f"glob {w.text!r} must be an absolute or ./ path" + where)
                    values = _GLOB_VALUES
                elif values is not None:
                    if _SAFE_VALUE.fullmatch(w.text):
                        values.append(w.text)
                    else:
                        values = _GLOB_VALUES
            frames.append({"kind": "for", "name": words[1].text, "values": values, "state": "head"})
            continue
        if any(_keyword(first, k) for k in _CLOSERS):
            if len(words) != 1 or not top or top["kind"] not in _CLOSERS[first.text] or \
                    top["state"] not in {"body", "then", "else"}:
                raise _Reject(f"`{first.text}` without its opening keyword" + where)
            frames.pop()
            continue
        if _keyword(first, "case"):
            if len(words) != 3 or not _keyword(words[2], "in") or words[1].op:
                raise _Reject("only `case WORD in`" + where)
            known = env()
            for name, _ in words[1].vars:
                if name != "?" and name not in known:
                    raise _Reject(f"variable ${name} is not a loop variable" + where)
            frames.append({"kind": "case", "state": "body"})
            continue
        if len(words) == 1 and first.op and first.text == ";;":
            if not top or top["kind"] != "case":
                raise _Reject(";; outside a case")
            continue
        if any(w.op for w in words):
            raise _Reject(f"unexpected {next(w.text for w in words if w.op)!r}" + where)
        if top and top["kind"] in {"if", "while", "until"} and top["state"] == "head":
            top["conds"].append((words, negated))
        yield words, env()
    if frames:
        raise _Reject(f"unterminated `{frames[-1]['kind']}`")


def _variants(words: list[_Word], env: dict[str, Any]) -> list[list[_Word]]:
    """The command with its variables filled in: every combination of plain loop values; glob loop values
    (never an option) and $(…) loop values (any word) as an unknown part like a command substitution; `$?`
    as a number."""
    used = list(dict.fromkeys(name for w in words for name, _ in w.vars))
    if not used:
        return [words]
    for name in used:
        if name != "?" and name not in env:
            raise _Reject(f"variable ${name} (only loop variables and $? are allowed) [in: "
                          f"{_clip_reason(_shown(words))}]")
    plain = [name for name in used if name != "?" and isinstance(env[name], list)]
    combos = 1
    for name in plain:
        combos *= len(env[name])
    if combos > _MAX_VARIANTS:
        plain = []
    combos_list: list[dict[str, str]] = [{}]
    for name in plain:
        combos_list = [{**c, name: v} for c in combos_list for v in env[name]]
    result = []
    for combo in combos_list:
        filled = []
        for w in words:
            if not w.vars:
                filled.append(w)
                continue
            opaque = [(name, q) for name, q in w.vars if name != "?" and name not in combo]
            lead = _VAR_REF.match(w.text)
            first_any = bool(lead) and lead.group(1) in env and env[lead.group(1)] == _ANY_VALUES \
                and lead.group(1) not in combo

            def value(m: re.Match[str], combo: dict[str, str] = combo) -> str:
                name = m.group(1)
                if name == "?":
                    return "0"
                return combo.get(name, SUB_MARK)

            text = _VAR_REF.sub(value, w.text)
            whole = bool(lead) and lead.end() == len(w.text) and bool(opaque)
            filled.append(replace(w, text=text, vars=(), sub=w.sub or bool(opaque),
                                  sub_unquoted=w.sub_unquoted or any(not q for _, q in opaque),
                                  sub_first=w.sub_first or first_any, opaque_var=whole))
        result.append(filled)
    return result


def _id_position(seg: list[_Word]) -> int:
    """Where `pct <sub> <id>` / `qm <sub> <id>` / `qm guest exec|cmd <id>` take the guest id, or -1."""
    if not seg or seg[0].text not in {"pct", "qm"} or seg[0].quoted:
        return -1
    return 3 if seg[0].text == "qm" and len(seg) > 1 and seg[1].text == "guest" else 2


def _command_reason(seg: list[_Word], rules: tuple[tuple[str, ...], ...], depth: int) -> str:
    pos_id = _id_position(seg)
    if 0 < pos_id < len(seg) and seg[pos_id].opaque_var:
        # A loop variable as the guest id (`for ct in $(pct list | awk …); do pct exec $ct -- …`): pct/qm refuse
        # anything but a number before running anything, the rest of the command is checked as with an id.
        head = " ".join(w.text for w in seg[:pos_id])
        seg = list(seg)
        seg[pos_id] = _Word("0")
        why = _command_reason(seg, rules, depth)
        return why.replace(f"{head} 0", f"{head} $…") if why else ""
    for pos, word in enumerate(seg):
        if word.glob and (word.text.startswith("-") or not word.text.startswith(("/", "./", "~/"))):
            return f"glob {word.text!r} must be an absolute or ./ path"
        if word.sub:
            # The output is not known here: never the command name; elsewhere only where any argument
            # is harmless, or quoted after a fixed start that is not an option (/lib/modules/"$(uname -r)").
            if pos == 0:
                return "a command substitution or variable as the command name"
            if seg[0].text not in _ANY_ARGS and (
                    word.sub_unquoted or word.sub_first or word.text.startswith("-")):
                return f"{seg[0].text}: the output of a command substitution or loop variable could become an option"
    return _argv_reason([w.text for w in seg], rules, depth)


def script_reason(text: str, rules: tuple[tuple[str, ...], ...], depth: int = 0) -> str:
    """Why the shell text is not read-only by rules, or "" when every command in it is. The reason names the
    first command (or line) that is not read-only, in the order of the text: "<why> [in: <command>]"."""
    if depth > 4:
        return "nested too deep"
    try:
        segments = lex(text, lambda inner: script_reason(inner, rules, depth + 1))
        if not segments:
            return "empty"
        for words, env in _structure(segments):
            for seg in _variants(words, env):
                why = _command_reason(seg, rules, depth)
                if why:
                    if "[in: " not in why and not why.startswith("not on the read-only list"):
                        why = f"{why} [in: {_clip_reason(_shown(words))}]"
                    return why
    except _Reject as exc:
        return str(exc)
    return ""


def _stdin_shell_prefix(argv: list[str]) -> list[str] | None:
    """The words in front of a plain shell that reads its script from stdin (`… bash -s`), with qm's
    --pass-stdin dropped; None when the command is not a single such call."""
    if any(a in _SEP or (a and set(a) <= set(";&|()<>")) for a in argv):
        return None
    for i in range(len(argv) - 1, -1, -1):
        if argv[i] in SHELLS:
            if not all(re.fullmatch(r"-[sexu]+|--", a) for a in argv[i + 1 :]):
                return None
            prefix = argv[:i]
            if prefix[:3] == ["qm", "guest", "exec"]:
                out, j = [], 0
                while j < len(prefix):
                    if prefix[j] == "--pass-stdin":
                        j += 2 if j + 1 < len(prefix) and prefix[j + 1].lower() in _TRUE else 1
                        continue
                    if not prefix[j].startswith("--pass-stdin="):
                        out.append(prefix[j])
                    j += 1
                prefix = out
            return prefix
    return None


def readonly_reason(command: str, stdin: bytes | None, complete: bool, rules: Iterable[str]) -> str:
    """Why this ssh call needs a human, or "" when it is read-only by the allowlist."""
    compiled = compile_rules(tuple(rules))
    if not compiled:
        return "no read-only rules for this host"
    if not complete:
        return "stdin was not read in full"
    if stdin is not None:
        try:
            script = stdin.decode("utf-8")
        except UnicodeDecodeError:
            return "binary stdin"
        if not command.strip():
            return script_reason(script, compiled)
        try:
            argv = shlex.split(command)
        except ValueError:
            return "command does not parse"
        if stdin_reader(command) == "script":
            # Only a plain shell reading the script (`bash -s`), alone or behind wrappers that are read-only
            # themselves (`qm guest exec <id> --pass-stdin 1 -- bash`, `pct exec <id> -- sh`), and only when
            # every line of the script is on the list.
            prefix = _stdin_shell_prefix(argv)
            if prefix is None:
                return "only shell scripts from stdin are checked (not python, perl, ...)"
            if prefix:
                why = script_reason(shlex.join(prefix + ["true"]), compiled)
                if why:
                    return f"the wrapper around the stdin shell is not read-only: {why}"
            return script_reason(script, compiled)
        # Plain data on stdin for a read-only command (grep pattern < data) is fine.
    elif not command.strip():
        return "interactive session"
    return script_reason(command, compiled)
