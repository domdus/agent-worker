"""Worker configuration. Everything comes from the container environment."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path

from agent_worker.ssh_review import DEFAULT_READONLY

logger = logging.getLogger(__name__)

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

# Tool profiles, most permissive first. A request can only pick the same or a narrower one
# than TOOL_PROFILE on the container.
TOOL_PROFILES = ("full", "local", "offline", "mcp", "none")
# Agent engines a job can run on.
ENGINES = ("cursor", "claude", "codex")
DEFAULT_CLAUDE_MODEL = "claude-sonnet-5-5"
# How Codex jobs are confined: "container" (the container is the sandbox, Codex runs with full access)
# or "codex" (Codex's own bubblewrap sandbox; needs user namespaces in the container).
CODEX_SANDBOXES = ("container", "codex")


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def _int(name: str, default: int, minimum: int = 0) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def _patterns(raw: str) -> tuple[str, ...]:
    return tuple(item.strip().lower() for item in raw.replace("\n", ",").split(",") if item.strip())


def _rule_list(raw: str) -> list[str]:
    """Read-only rules from text: one per line or separated by ";"."""
    return [item.strip() for item in raw.replace("\n", ";").split(";") if item.strip()]


def _expand(rules: list[str], base: tuple[str, ...]) -> tuple[str, ...]:
    out: list[str] = []
    for rule in rules:
        if rule.lower() in {"@default", "@defaults"}:
            out.extend(base)
        elif rule.lower() not in {"@none", "none"}:
            out.append(" ".join(rule.split()))
    return tuple(dict.fromkeys(out))


def readonly_commands(raw: str | None) -> tuple[str, ...]:
    """SSH_READONLY_COMMANDS: unset or empty = the built-in list; "@default" inside it = the built-in list."""
    if raw is None or not raw.strip():
        return DEFAULT_READONLY
    return _expand(_rule_list(raw), DEFAULT_READONLY)


def readonly_hosts(raw: str | None, base: tuple[str, ...]) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """SSH_READONLY_HOSTS: a JSON object {host pattern: [rules] or "rule; rule"}, inline or a path to a file.

    "@default" in a host's list stands for the global list (SSH_READONLY_COMMANDS); [] = nothing is
    auto-approved on that host. Patterns are fnmatch on the ssh alias or HostName, first match wins."""
    text = (raw or "").strip()
    if not text:
        return ()
    if not text.startswith("{"):
        try:
            text = Path(text).expanduser().read_text(encoding="utf-8")
        except OSError as exc:
            logger.warning("SSH_READONLY_HOSTS: cannot read %s (%s); no per-host rules", raw, exc)
            return ()
    try:
        data = json.loads(text)
    except ValueError as exc:
        logger.warning("SSH_READONLY_HOSTS is not valid JSON (%s); no per-host rules", exc)
        return ()
    if not isinstance(data, dict):
        logger.warning("SSH_READONLY_HOSTS must be a JSON object; no per-host rules")
        return ()
    out = []
    for pattern, value in data.items():
        items = _rule_list(value) if isinstance(value, str) else [str(v) for v in value or [] if str(v).strip()]
        out.append((str(pattern).strip().lower(), _expand(items, base)))
    return tuple(out)


def _modern(raw: str) -> str:
    """MCP_PROTOCOL_MODERN: auto (default) or off (also false/0/no/disabled)."""
    value = (raw or "").strip().lower()
    return "off" if value in {"off", "false", "0", "no", "disabled", "legacy"} else "auto"


def _engine(raw: str) -> str:
    value = (raw or "").strip().lower()
    return value if value in ENGINES else ""


def _codex_sandbox(raw: str) -> str:
    value = (raw or "").strip().lower()
    return value if value in CODEX_SANDBOXES else "container"


def _status_names(raw: str) -> str:
    return "legacy" if (raw or "").strip().lower() == "legacy" else "mcp"


def _profile(raw: str) -> str:
    value = (raw or "").strip().lower()
    return value if value in TOOL_PROFILES else "full"


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    workspaces_dir: Path
    default_workspace: str
    default_workspace_dir: Path | None
    state_dir: Path
    mcp_config_path: Path
    cursor_api_key: str
    model: str
    host: str
    port: int
    token: str = ""
    tool_profile: str = "full"
    allow_request_mcp: bool = True
    create_workspaces: bool = True
    max_concurrent_jobs: int = 2
    # Watchdogs. job_timeout: longest a job may run (JOB_MAX_RUNTIME_SECONDS). job_idle_timeout: longest
    # a running job may go without engine output or progress (0 = off). approval_timeout: longest a job
    # waits in needs_approval before it is cancelled ("approval timed out").
    job_timeout: int = 3600
    job_idle_timeout: int = 900
    approval_timeout: int = 1800
    mcp_wait_seconds: int = 20
    # Upper bound for every MCP wait (agent_run, agent_job, ...), kept below the usual client tool
    # timeouts (often 30 s), so an answer with the job_id arrives before the client gives up.
    mcp_max_wait: int = 25
    # MCP cancellation: a tools/call agent_run that the client cancels (notifications/cancelled) or abandons
    # by disconnecting cancels the job it started, unless the job was started with background=true.
    mcp_cancel_on_cancelled: bool = True
    mcp_cancel_on_disconnect: bool = True
    # agent_run with _meta.progressToken: keep the call open until the job ends and send
    # notifications/progress (every step, and at least every mcp_progress_interval seconds as keepalive)
    # instead of returning after MCP_WAIT_SECONDS. false: the old behaviour for every client.
    mcp_wait_with_progress: bool = True
    mcp_progress_interval: int = 10
    # MCP 2026-07-28 multi-round-trip (InputRequiredResult): at most this many approval rounds per tools/call
    # chain (one per approval, never re-asked). Clients give up after their own cap (SDK default 10); past
    # this budget the call ends with the normal result (status input_required + approval) instead.
    mcp_input_rounds_max: int = 8
    # MCP 2026-07-28 ("modern", per-request envelope, no initialize/session): "auto" serves it next to the
    # initialize-era versions (and repairs routing headers a proxy dropped), "off" answers every
    # 2026-07-28 request with UNSUPPORTED_PROTOCOL_VERSION naming the handshake versions, so clients fall
    # back to initialize + Mcp-Session-Id.
    mcp_protocol_modern: str = "auto"
    # What `status` reports: "mcp" (MCP Task vocabulary: queued, working, input_required, completed, failed,
    # cancelled) or "legacy" (names before 0.5.0: queued, running, needs_approval, succeeded, failed,
    # cancelled). legacy_status always carries the old name, filters accept both.
    job_status_names: str = "mcp"
    # MCP Tasks view of a job (agent_job "task", GET /jobs/{id}): suggested poll interval and retention (ms).
    task_poll_interval_ms: int = 5000
    max_call_depth: int = 1
    keep_jobs: int = 200
    instructions: str = ""
    # Hosts (fnmatch patterns on the ssh alias or its HostName) where a job pauses for a human first.
    ssh_approval_hosts: tuple[str, ...] = ()
    # Read-only allowlist (agent_worker.ssh_review): ssh commands on approval hosts that only read run
    # without asking. ssh_readonly=False turns it off; per-host lists override the global one.
    ssh_readonly: bool = True
    ssh_readonly_commands: tuple[str, ...] = DEFAULT_READONLY
    ssh_readonly_hosts: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # Let MCP callers approve with the agent_approve tool. Off: the calling model could approve itself.
    approval_tool: bool = False
    # Claude Code (claude-agent-sdk): a Claude Plan token (sk-ant-oat…, `claude setup-token`) or an
    # Anthropic API key. Without either, a token from "Sign in with Claude" in DATA_DIR is used.
    claude_oauth_token: str = ""
    anthropic_api_key: str = ""
    claude_model: str = DEFAULT_CLAUDE_MODEL
    # Engine for jobs that do not name one. Empty: cursor, or the first other engine that is set up.
    default_engine: str = ""
    # OpenAI Codex (openai-codex SDK): "Sign in with ChatGPT" (auth.json in CODEX_HOME) first, then an
    # OpenAI API key. Empty model: Codex's own default for the account.
    openai_api_key: str = ""
    codex_model: str = ""
    codex_home_dir: Path | None = None
    # An auth.json to seed CODEX_HOME with (path to a mounted file, or the JSON itself).
    codex_auth_json: str = ""
    codex_sandbox: str = "container"
    # Extra `--config key=value` lines for Codex (TOML values), e.g. a custom model provider.
    codex_config: tuple[str, ...] = ()
    # /v1 streams: where agent steps (tool calls, status) go. "reasoning_content" (Open WebUI, Hermes show
    # it as thinking), "reasoning" (OpenRouter-style field) or "none" (only the answer). X-Agent-Steps overrides.
    openai_steps: str = "reasoning_content"
    # Engine fallback chain (agent_worker.fallback): ordered (engine, model) pairs; empty = off.
    fallback_engines: tuple[tuple[str, str], ...] = ()
    # When a session goes back up to its preferred engine: turn, reset or off.
    fallback_promote: str = "turn"
    # Backoff steps (seconds) for an engine that failed without a known reset time.
    fallback_backoff: tuple[int, ...] = (300, 900, 3600)
    # Shortest block after a failure, and how long a session stays put after it switched engines.
    fallback_lock_seconds: int = 120

    @property
    def claude_token_path(self) -> Path:
        """Where "Sign in with Claude" keeps the Plan token (owner-only file in the data volume)."""
        return self.data_dir / "claude" / "oauth-token"

    @property
    def claude_config_dir(self) -> Path:
        """Claude Code's own state (sessions for resume). Never the user's ~/.claude."""
        return self.data_dir / "claude" / "config"

    @property
    def codex_home(self) -> Path:
        """CODEX_HOME: auth.json, sessions for resume and Codex's own state. In the data volume."""
        return self.codex_home_dir or self.data_dir / "codex"

    @property
    def codex_auth_path(self) -> Path:
        return self.codex_home / "auth.json"

    def needs_approval(self, *names: str) -> bool:
        from fnmatch import fnmatchcase

        for name in names:
            value = (name or "").strip().lower()
            if value and any(fnmatchcase(value, pattern) for pattern in self.ssh_approval_hosts):
                return True
        return False

    def readonly_rules(self, *names: str) -> tuple[str, ...]:
        """The read-only rules for a host (its first matching SSH_READONLY_HOSTS entry, else the global list)."""
        from fnmatch import fnmatchcase

        if not self.ssh_readonly:
            return ()
        values = [(name or "").strip().lower() for name in names if (name or "").strip()]
        for pattern, rules in self.ssh_readonly_hosts:
            if any(fnmatchcase(value, pattern) for value in values):
                return rules
        return self.ssh_readonly_commands

    def open_without_token(self) -> bool:
        """Only a worker bound to loopback may answer without WORKER_TOKEN."""
        return self.host in LOOPBACK_HOSTS

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.workspaces_dir.mkdir(parents=True, exist_ok=True)
        self.state_dir.mkdir(parents=True, exist_ok=True)

    @classmethod
    def from_env(cls) -> Settings:
        from agent_worker.fallback import parse_backoff, parse_chain, promote_mode

        data_dir = Path(os.environ.get("DATA_DIR", "./data")).resolve()
        workspaces_dir = Path(os.environ.get("WORKSPACES_DIR", str(data_dir / "workspaces"))).resolve()
        # WORKSPACE_DIR binds the default workspace to one host folder, like the HA runtime did.
        single = os.environ.get("WORKSPACE_DIR", "").strip()
        configured = os.environ.get("MCP_CONFIG_PATH", "").strip()
        codex_home = os.environ.get("CODEX_HOME", "").strip()
        readonly = readonly_commands(os.environ.get("SSH_READONLY_COMMANDS"))
        return cls(
            data_dir=data_dir,
            workspaces_dir=workspaces_dir,
            default_workspace=(os.environ.get("DEFAULT_WORKSPACE", "").strip() or "default").lower(),
            default_workspace_dir=Path(single).resolve() if single else None,
            state_dir=Path(os.environ.get("CURSOR_STATE_DIR", str(data_dir / "cursor-state"))).resolve(),
            mcp_config_path=Path(configured).resolve() if configured else data_dir / "mcp.json",
            cursor_api_key=os.environ.get("CURSOR_API_KEY", "").strip(),
            model=os.environ.get("CURSOR_MODEL", "").strip() or "composer-2.5",
            host=os.environ.get("HOST", "0.0.0.0").strip() or "0.0.0.0",
            port=_int("PORT", 8787, 1),
            token=os.environ.get("WORKER_TOKEN", "").strip(),
            tool_profile=_profile(os.environ.get("TOOL_PROFILE", "full")),
            allow_request_mcp=_bool("ALLOW_REQUEST_MCP", True),
            create_workspaces=_bool("CREATE_WORKSPACES", True),
            max_concurrent_jobs=_int("MAX_CONCURRENT_JOBS", 2, 1),
            # JOB_TIMEOUT_SECONDS is the name before 0.5.0.
            job_timeout=_int("JOB_MAX_RUNTIME_SECONDS", _int("JOB_TIMEOUT_SECONDS", 3600, 30), 30),
            job_idle_timeout=_int("JOB_IDLE_TIMEOUT_SECONDS", 900, 0),
            # SSH_APPROVAL_TIMEOUT is the name before 0.5.0.
            approval_timeout=_int("APPROVAL_TIMEOUT_SECONDS", _int("SSH_APPROVAL_TIMEOUT", 1800, 10), 10),
            mcp_wait_seconds=_int("MCP_WAIT_SECONDS", 20, 0),
            mcp_max_wait=_int("MCP_MAX_WAIT_SECONDS", 25, 1),
            mcp_cancel_on_cancelled=_bool("MCP_CANCEL_ON_CANCELLED", True),
            mcp_cancel_on_disconnect=_bool("MCP_CANCEL_ON_DISCONNECT", True),
            mcp_wait_with_progress=_bool("MCP_WAIT_WITH_PROGRESS", True),
            mcp_progress_interval=_int("MCP_PROGRESS_INTERVAL_SECONDS", 10, 1),
            mcp_input_rounds_max=_int("MCP_INPUT_ROUNDS_MAX", 8, 0),
            mcp_protocol_modern=_modern(os.environ.get("MCP_PROTOCOL_MODERN", "")),
            job_status_names=_status_names(os.environ.get("JOB_STATUS_NAMES", "")),
            task_poll_interval_ms=_int("TASK_POLL_INTERVAL_MS", 5000, 500),
            max_call_depth=_int("MAX_CALL_DEPTH", 1, 1),
            keep_jobs=_int("KEEP_JOBS", 200, 10),
            instructions=os.environ.get("WORKER_INSTRUCTIONS", "").strip(),
            ssh_approval_hosts=_patterns(os.environ.get("SSH_APPROVAL_HOSTS", "")),
            approval_tool=_bool("APPROVAL_TOOL", False),
            ssh_readonly=_bool("SSH_READONLY_ENABLED", True),
            ssh_readonly_commands=readonly,
            ssh_readonly_hosts=readonly_hosts(os.environ.get("SSH_READONLY_HOSTS"), readonly),
            claude_oauth_token=os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip(),
            anthropic_api_key=os.environ.get("ANTHROPIC_API_KEY", "").strip(),
            claude_model=os.environ.get("CLAUDE_MODEL", "").strip() or DEFAULT_CLAUDE_MODEL,
            default_engine=_engine(os.environ.get("DEFAULT_ENGINE", "")),
            openai_api_key=(os.environ.get("OPENAI_API_KEY", "").strip() or os.environ.get("CODEX_API_KEY", "").strip()),
            codex_model=os.environ.get("CODEX_MODEL", "").strip(),
            codex_home_dir=Path(codex_home).resolve() if codex_home else None,
            codex_auth_json=os.environ.get("CODEX_AUTH_JSON", "").strip(),
            codex_sandbox=_codex_sandbox(os.environ.get("CODEX_SANDBOX", "")),
            codex_config=tuple(
                line.strip() for line in os.environ.get("CODEX_CONFIG", "").splitlines() if "=" in line and line.strip()
            ),
            openai_steps=steps_mode(os.environ.get("OPENAI_STEPS", "")) or "reasoning_content",
            fallback_engines=parse_chain(os.environ.get("FALLBACK_ENGINES", ""), ENGINES),
            fallback_promote=promote_mode(os.environ.get("FALLBACK_PROMOTE", "")),
            fallback_backoff=parse_backoff(os.environ.get("FALLBACK_BACKOFF", "")),
            fallback_lock_seconds=_int("FALLBACK_LOCK_SECONDS", 120, 0),
        )


STEP_MODES = ("reasoning_content", "reasoning", "none")


def steps_mode(value: str | None) -> str:
    """A known OPENAI_STEPS / X-Agent-Steps value, else ""."""
    want = (value or "").strip().lower()
    if want in {"off", "false", "0", "no"}:
        return "none"
    return want if want in STEP_MODES else ""


def narrow_profile(requested: str | None, ceiling: str) -> str:
    """The narrower of the requested profile and the container's ceiling. Unknown values keep the ceiling."""
    want = (requested or "").strip().lower()
    if want not in TOOL_PROFILES:
        return ceiling
    return want if TOOL_PROFILES.index(want) >= TOOL_PROFILES.index(ceiling) else ceiling


def profile_tools(profile: str) -> tuple[list[str] | None, list[str] | None]:
    """(tools, disallowed_tools) for AgentOptions."""
    if profile == "none":
        return [], None
    if profile == "mcp":
        return ["mcp"], None
    if profile == "offline":
        # Shell goes too: curl or python would reach the web anyway.
        return None, ["webSearch", "webFetch", "shell"]
    if profile == "local":
        return None, ["webSearch", "webFetch"]
    return None, None


def touches_files(profile: str) -> bool:
    return profile in {"full", "local", "offline"}
