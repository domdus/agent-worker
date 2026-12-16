# Changelog

## 0.7.10 (2026-12-16)

Read-only diagnostics with `if`/loops/groups no longer ask; the reason points at the first blocking command.

### Added

- Read-only: `if … then … [elif …] [else …] fi`, `while`/`until` (not with an always-true condition), `!` before a command, `{ …; }` groups, `test`/`[ … ]`, single- and multi-line.
- Read-only: `for v in $(read-only cmd)`; `$v` only as an argument (never the command name, never inside `sh -c`, `awk`, `sed`, never in redirections) and as the guest id of `pct exec|config|status`/`qm guest exec|config …`.
- Read-only: `gawk`, `mawk`, `nawk` with the same program checks as `awk` (no `system()`, no command `getline`, no `print >`/`>>`/`|`, no `-f`/`-E`/`-i inplace`/`-l`).
- Agent instructions: prefer straight-line read-only commands over if/else fallbacks and loops; no loop variables inside `sh -c` strings.

### Changed

- `readonly_reason` names the first blocking command in text order (0.7.9 could report a later structure error, e.g. "`do` without `for`").

### Upgrade notes

- Image: `ghcr.io/domdus/agent-worker:0.7.10` (or `:latest`). Recreating the container stops running jobs.

## 0.7.9 (2026-12-14)

Read-only diagnostics on routers and Proxmox guests no longer ask; when a call asks, the approval says why.

### Added

- `readonly_reason` on an approval (job status, `agent_job`, `agent_jobs`, elicitation `_meta`): the first command that is not read-only and why.
- Read-only: `for NAME in WORDS; do …; done` and `case … esac` in scripts; loop variables and `$?`; a `$` before `)`/space is a plain character.
- Read-only: `iptables`/`ip6tables` listings (`-L`/`-S`, `-nvL`, `-t <table>`), `iptables-save`, `nft list`, `arp -n`, `conntrack -L`, `nc -z` probes, `ping -c/-w`, `traceroute`, `tracepath`, `pgrep`, `pidof`.
- Read-only: `zcat`/`xzcat`/`bzcat`/`zgrep`/`xzgrep`, `logread`, `headscale … list`, `tailscale status|ip|netcheck`, Synology `synoservicectl --status`, `synopkg status|list`.
- Read-only: `qm guest exec` options (`--timeout`, `--synchronous`, `--pass-stdin`), `pct exec <id> cmd` without `--`, `timeout -s`, `busybox <applet>`.

### Changed

- Wrapper reasons name the inner command (`rm is never read-only … (inside pct exec 105 --)`).
- `sh -c`, `awk`, `sed` with a command substitution in their script or program always ask (its text is not known).

### Upgrade notes

- Image: `ghcr.io/domdus/agent-worker:0.7.9` (or `:latest`). Recreating the container stops running jobs.

## 0.7.8 (2026-12-13)

Fewer approvals for read-only inspection; replaced approvals are linked.

### Added

- Read-only: compound lines (`;`, `&&`, `||`, `|`, newlines) pass when every command does.
- Read-only: `>/dev/null`, `2>/dev/null`, `&>/dev/null`, `2>&1`, `>&2` allowed; redirections to files still ask.
- Read-only: `$(…)`/backticks allowed when the inner command is read-only (never as command name or option).
- Read-only list: `dmidecode`, `nvidia-smi` (queries), `lvdisplay`/`vgdisplay`/`pvdisplay`, `find` (no `-delete`/`-exec`), `which`, `command -v`, `type`, `printf`, `crontab -l`, `xargs` with reading commands.
- `replaces_digest`/`replaces_id` on an approval that follows a withdrawn one (job status, `agent_jobs`, events, elicitation `_meta`).
- Elicitation `_meta["io.github.domdus/approval"]`: digest, approval id, `grant` → `job_host` mapping.
- `agent_approve`: every parameter documented, `scope: job_host` explained.

### Changed

- A pending approval is withdrawn when its ssh call goes away (`approval_withdrawn` event).
- Agent instructions: bundle read-only checks into one call and changes into one reviewed script.
- `zfs`/`zpool`: only the subcommand is checked for changes (`zfs list -t snapshot` is read-only).

### Upgrade notes

- Image: `ghcr.io/domdus/agent-worker:0.7.8` (or `:latest`). Recreating the container stops running jobs.

## 0.7.7 (2026-12-05)

2026-07-28 MCP clients no longer abort on jobs with many approvals; opt-in job grants per host.

### Fixed

- **"Multi-round-trip request 'tools/call' still required input after 10 rounds (inputRequired.maxRounds)".** Clients on the 2026-07-28 protocol (Claude Agent SDK / Claude Code CLI behind the AI Workspace runtime proxy) count `InputRequiredResult` rounds per tool call and abort the call past their cap (SDK default 10). The worker answered every approval of a job with a new round in the same call (and asked a dismissed question again), so a job with many approvals made `agent_run`/`agent_job` abort; afterwards no call was open, the agent was cancelled with the call or its next approvals showed nowhere and expired. Now each approval is asked at most once per call (the round number and the approvals already asked travel in the sealed `requestState`), keepalives are only progress notifications, and a call uses at most `MCP_INPUT_ROUNDS_MAX` (8) rounds. When it cannot ask (budget used up, question dismissed, client without elicitation) the call ends cleanly with `status: "input_required"` and the approval (command, script, `review`, `digest`); the job keeps waiting and the approval stays answerable with `agent_approve`, `POST /jobs/<id>/approve`, or a new `agent_job` call, which asks again with a fresh budget.
- `agent_approve` retried by a 2026-07-28 client (for the job's next approval) no longer applies its arguments a second time (which was refused for a digest mismatch).
- An elicitation answer delivered as a raw JSON object (proxies) is understood; answers from `requestState` are bound to the approval's digest.

### Added

- **Job grants: "Allow for this job on this host"** (opt-in; "Allow once" stays the default). Scoped to the job, the host (alias and `HostName`) and the user; cleared when the job ends; never other hosts, users or jobs. Further commands there run without asking but each is recorded as a `tool` event "auto-approved (job grant): <command + script summary>" (`auto_approved: "job grant"`, with `script` and `digest`) in job events, MCP progress and `/v1` chat, and logged. Script capture and digest binding are unchanged. Where: elicitation field `grant` (boolean, localized in all 15 languages), `POST /jobs/<id>/approve` `"scope": "once" | "job_host"` (422 for anything else), `agent_approve(scope=..., digest=...)`, `/v1` chat **approve all** / **freigeben für Auftrag**. Jobs show `grants` in `GET /jobs/<id>` and `agent_jobs`.
- `MCP_INPUT_ROUNDS_MAX` (default 8).

### Changed

- **An approval allows one command.** Before, approving a host also let every later command of the job on that host run without asking (`approved_hosts`). Now that needs the explicit job grant; `approved_hosts` is kept as information only.
- `agent_run` with a `progressToken` and a client without elicitation (or a dismissed question) now ends the call with `input_required` and the approval instead of keeping it open until someone answers elsewhere.

### Upgrade notes

- Image: `ghcr.io/domdus/agent-worker:0.7.7` (or `:latest`): `docker compose pull && docker compose up -d --no-build` with the existing `.env`. Recreating the container stops running jobs; do it when none are open.
- Users who relied on "approve once per host" answer with the job grant (elicitation checkbox, `scope: "job_host"`, **approve all**).

## 0.7.6 (2026-12-04)

Security fix for SSH approval transparency: a script on stdin behind a wrapper was not shown.

### Security

- **Scripts on stdin behind wrappers were passed unseen.** An approval for `ssh root@proxmox: qm guest exec 101 --pass-stdin 1 -- bash` showed only the command (`stdin: null` in the job API): the guard did not recognise that the command runs code from stdin, so the script was neither captured, shown nor bound to the digest. The guard and the review now look through wrappers that hand stdin to a shell or interpreter: `qm guest exec <id> --pass-stdin 1|true|=1 -- bash|sh -s|python3 -|…`, `pct exec <id> -- sh`, `pct enter`, `lxc-attach`, `docker|podman|nerdctl exec -i|run -i`, `docker compose exec`, `kubectl|oc exec -i … --`, nested `ssh host2 [bash]`, `sudo -s|-i|bash`, `doas -s`, `su [-c …]`, `runuser`, `timeout`, `nice`, `ionice`, `stdbuf`, `setsid`, `busybox`, `env` options; and generally any command whose program further right is a shell or interpreter without `-c` or a script file (`chroot /mnt bash`, `nsenter … bash`). More shells (`fish`, `csh`, `tcsh`, `yash`, `posh`) and interpreters (`lua`, `tclsh`, `nodejs`) are known.
- **No stdin reaches a host unseen.** stdin with a command not known to read it is now captured too, shown with the label "stdin (read by the command?)" (German "stdin (vom Befehl gelesen?)", all 15 languages) and bound to the digest. When nothing arrives within 2 s, the remote command gets an empty stdin instead of a stream that could deliver later. Only the protocol streams of rsync, git, scp and sftp (`rsync --server`, `git-upload-pack`/`-receive-pack`, `scp -t/-f`, `sftp-server`) and `ssh -W`/`-s` pass through unread (`ssh -W` without a command was wrongly captured as a login-shell script before).
- **Read-only allowlist:** a stdin script behind a wrapper is auto-approved only when the wrapper itself is on the list (checked as `<wrapper> true`, `--pass-stdin` dropped) and every script line is; `sudo`, `su`, `docker exec`, nested `ssh`, interpreters and shells given by path always ask.

### Upgrade notes

- Image: `ghcr.io/domdus/agent-worker:0.7.6` (or `:latest`): `docker compose pull && docker compose up -d --no-build` with the existing `.env`. Recreating the container stops running jobs; do it when none are open.
- An ssh call whose stdin is an open pipe that stays silent now waits up to 2 s for a first byte, then gets an empty stdin; use `ssh -n` when no stdin is meant.

## 0.7.5 (2026-12-02)

Job lists have a stable order; the release that ships the 0.7.4 features as an image.

### Fixed

- **Deterministic job order.** Jobs created in the same millisecond sorted randomly (only `created_at` was compared). Every job now carries a submission sequence as tie-breaker (restored jobs keep their stored order via SQLite `rowid`): overview (`agent_jobs`, `GET /jobs/overview`), `GET /jobs`, cancelling a workspace or conversation, history and resume of a session, pending approvals, pruning and the job store. This made `test_overview_shows_open_jobs_blockers_and_no_full_prompt` flaky, so no image was built for 0.7.4.

### Upgrade notes

- 0.7.4 has no image; 0.7.5 contains all 0.7.4 changes (read-only diagnostics on the SSH allowlist). Image: `ghcr.io/domdus/agent-worker:0.7.5` (or `:latest`): `docker compose pull && docker compose up -d --no-build` with the existing `.env`. Recreating the container stops running jobs; do it when none are open.

## 0.7.4 (2026-12-02)

The built-in SSH read-only allowlist covers common diagnostics; writing variants still ask.

### Added

- **Read-only diagnostics on the built-in list:** `lspci`, `lsusb`, `lsblk`, `blkid`, `lsmod`, `modinfo`, `dmesg` (reading only), `lsof`, `lscpu`, `lshw`, `findmnt`, `mount` (no arguments), `top -b -n1`, `sensors`, `smartctl -a|-i|-H|-x|-A|--scan`, `ethtool` (show options), `ip … show/addr/link/route/neigh/rule` (also `-s/-d/-j`, `route get`), `bridge link|fdb|vlan show`, `pvesh get`, `pvesm status|list`, `pvecm status|nodes`, `ha-manager status`, `qm guest cmd <id> info|ping|get-osinfo|network-get-interfaces|get-fsinfo|get-memory-blocks|…` (read commands only), `qm agent <id> ping`, `zfs get`, `lvs`/`vgs`/`pvs`, `sort`, `uniq`, `jq`, `readlink`, `realpath`.
- **`awk` and `sed` with read-only programs:** awk only with `-F`/`-v` and a program without `system()`, `getline` from a command, `print`/`printf` redirects or pipes, `@include`/`@load` or `/inet`; sed only with `-n -E -r -s -u -z -e` and scripts without `w`/`W`/`e` commands or `s///w`/`s///e` flags (no `-i`, no `-f`). Scripts are parsed, not pattern-matched.
- **`timeout <n> <cmd>`** (also `-k <n>`): allowed when the inner command is itself on the list.
- New rule placeholder `<dur>` (a duration like `5`, `10s`, `1.5m`).

### Changed

- Writing and never-ending options are refused per command: `dmesg -C/-c/-D/-E/-n/--console-*/-w`, `smartctl -t/-s/-X/-o/-S/--set`, `ethtool -s/-K/-A/-C/-G/-L/-E/-f/-r/-p/-t/-U/-N/-X/-W/-w/-Q/--set-*`, `sensors -s`, `blkid -c/-g/-w`, `lshw -dump`, `findmnt --poll`, `lsof -r/+r/-D`, `uniq IN OUT`, `sort --compress-program`, `ip … monitor/netns/-batch`, `bridge … add/del/set/flush`, `pvesh set/create/delete`, `qm guest cmd fsfreeze-*/suspend-*`, `mount` with arguments.
- Long options are refused also when abbreviated (getopt accepts unique prefixes: `sort --out=f`, `tail --fol`, `journalctl --vac=1M` asked nothing before).
- Short option clusters with a value (`dmesg -lerr`, `smartctl -dsat`) are read like getopt reads them.

### Upgrade notes

- Image: `ghcr.io/domdus/agent-worker:0.7.4` (or `:latest`): `docker compose pull && docker compose up -d --no-build` with the existing `.env`. Recreating the container stops running jobs; do it when none are open. Hosts with their own `SSH_READONLY_COMMANDS`/`SSH_READONLY_HOSTS` without `@default` keep their lists.

## 0.7.3 (2026-12-02)

SSH approvals show what really runs, and read-only commands no longer need one.

### Added

- **The script in the approval.** When the remote command runs code from stdin (`bash -s`, `sh`, `bash`, `zsh -s`, `python3 -`, `perl -`, a heredoc to the login shell, `base64 -d | sh`, also behind `sudo`/`env`/`pct exec`/`docker exec`) or writes stdin to a file (`cat > f`, `tee f`), the guard reads stdin before contacting the host (up to 64 KiB) and the approval shows the full script with line count, size and sha256. The MCP elicitation, the `/v1` chat reply, `GET /jobs/{id}` (`approval.script`, `approval.stdin`, `approval.review`) and the job's `approval` event carry it; long scripts are cut in the question (60 lines / 4000 characters) with a pointer to the full text.
- Nested commands are shown readable on their own: `sh -c '…'`, also inside `qm guest exec <id> -- sh -c '…'`, `pct exec` and `docker exec`.
- base64 (also gzip inside), `xxd -r` hex and `printf '\x..'` escapes are decoded for display ("decoded from base64"), nested ones too; content that is decoded at runtime from somewhere the worker cannot see gets a warning in the approval.
- **Digest binding:** the guard sends a sha256 digest of tool, host, user, command and stdin; the worker checks it, stores it with the approval (`approval.digest`) and returns it, and the guard runs only on a matching answer, feeding ssh exactly the captured bytes. `POST /jobs/{id}/approve` accepts an optional `digest` (409 if another call waits); MCP elicitation answers are bound to the call they showed.
- **Read-only allowlist** (`SSH_READONLY_ENABLED`, default `true`; `SSH_READONLY_COMMANDS`; per host `SSH_READONLY_HOSTS`, inline JSON or a JSON file): read-only commands on approval hosts run without asking and are logged as "auto-approved read-only: …". Conservative built-in list (`qm list/config/status`, `qm guest exec <id> -- <listed cmd>`, `pct list/config`, `docker ps/inspect/logs`, `cat`, `ls`, `head`, `tail`, `grep`, `df`, `free`, `uptime`, `ip a`, `ss`, `systemctl status`, `journalctl`, `pihole -q`, `uci show/get`, `nslookup`, `dig`, `ping -c`, …). Strict matching: shell-like tokenizing, no redirections, substitutions, variables, subshells, braces, background jobs or assignments; `|`, `;`, `&&`, `||` only between listed commands; `bash -s` scripts only when every line is listed; writing options and subcommands (`sed -i`, `tee`, `docker rm`, `uci set/commit`, `systemctl restart`, `journalctl --vacuum`, `ss -K`, …) are never allowed.
- Built-in instructions for all engines: keep SSH commands human-readable (plain `ssh host "cmd"` or one plain-text heredoc), never base64/hex-encode commands, keep approvals small and clear.

### Changed

- On an approval host, stdin over 64 KiB (or that does not end within 30 s) for a script-reading command is refused with a clear message; nothing runs. Other hosts stream it through unchanged.
- The remote command may be up to 16 000 characters (was cut at 2000 in the record); longer ones are refused, as they could not be shown in full.
- With the allowlist on (the default), read-only commands on approval hosts no longer pause the job. Set `SSH_READONLY_ENABLED=false` for the old behaviour.

### Upgrade notes

- Image: `ghcr.io/domdus/agent-worker:0.7.3` (or `:latest`): `docker compose pull && docker compose up -d --no-build` with the existing `.env`. Recreating the container stops running jobs; do it when none are open.

## 0.7.2 (2026-11-22)

MCP tool annotations, `isError`, a real `outputSchema`, and a 2026-07-28 HTTP path that survives proxies.

### Added

- Tool annotations (MCP 2025-11-25) and a `title` on every tool: `readOnlyHint` for `agent_jobs`, `agent_job`, `agent_workspaces`, `auth_status`; `destructiveHint` for `agent_run`, `agent_cancel`, `agent_approve`; `idempotentHint` and `openWorldHint` on all (`agent_run`/`agent_approve` open-world, `agent_cancel` idempotent).
- `agent_run`, `agent_job`, `agent_approve`: a real `outputSchema` (`JobResult`: `status` required, `job_id`, `status_message`, `task`, `approval`, `result`, `error`, `changes`, `usage`, `engines_used`, `fallback`, live fields; extra fields allowed) instead of the generic object schema; `structuredContent` is validated against it.
- `MCP_PROTOCOL_MODERN` (`auto` | `off`, default `auto`): `off` answers every 2026-07-28 request with `-32022` naming only the handshake versions, so clients fall back to `initialize` + `Mcp-Session-Id`.
- The server announces `title` "Agent Worker" and its version in `serverInfo`.

### Changed

- `isError: true` for a job that `failed` or was `cancelled`, a refused call (`status: "rejected"`, e.g. a bad workspace) and an unknown `job_id`; `structuredContent` stays. An `agent_cancel` that cancelled something is not an error.

### Fixed

- 2026-07-28 over HTTP behind a proxy (e.g. Claude Code / Claude Agent SDK through the AI Workspace runtime MCP proxy, `SdkHttpError … CLIENT_HTTP_NOT_IMPLEMENTED`): the MCP SDK routes by the `MCP-Protocol-Version` header alone, so a request whose header a proxy dropped landed on the session transport and got `400 Bad Request: Missing session ID`; a dropped `Mcp-Method`/`Mcp-Name` gave `400` (`-32020`); an `initialize` with a stale 2026-07-28 header gave `400` (`-32602`). Missing headers are now filled in from the body's envelope and such an `initialize` is served on the handshake path. Contradicting headers are still refused.
- 2026-07-28 approvals (`InputRequiredResult`): the sealed `requestState` expired after the SDK's 600 s while `APPROVAL_TIMEOUT_SECONDS` is 1800, so a late answer got `400 Invalid or expired requestState`. It now lives `APPROVAL_TIMEOUT_SECONDS` + 300 s (still per process: after a restart the question is asked again).

### Upgrade notes

- Image: `ghcr.io/domdus/agent-worker:0.7.2` (or `:latest`): `docker compose pull && docker compose up -d --no-build` with the existing `.env`. Recreating the container stops running jobs; do it when none are open.
- Clients that check `outputSchema` now see the job fields; clients that treated `structuredContent.status == "failed"` as success-with-error now also get `isError: true`.

## 0.7.1 (2026-11-22)

User-facing texts in the user's language (`Accept-Language`).

### Added

- The worker picks the language of a request from its standard `Accept-Language` header (q-values honoured, `zh-CN`/`zh-TW` and the like mapped to `zh-Hans`/`zh-Hant`) and falls back to English. The 15 languages of AI Workspace: `en`, `de`, `nl`, `fr`, `es`, `it`, `pl`, `cs`, `sv`, `ru`, `ko`, `zh-Hans`, `zh-Hant`, `az`, `eo`.
- MCP: the approval question by elicitation (message, form titles and descriptions of `approve`/`note`, also in the 2026-07-28 `InputRequiredResult`), the progress messages (steps, what a job waits for, asking the user, the final status with the worker's reason for a stop, e.g. `abgebrochen (cancelled): Vom MCP-Client abgebrochen …`).
- `/v1/chat/completions`: the approval question and its `approve`/`deny` hint, the thinking lines (steps, engine switches, waiting), the error text of a job the worker stopped (cancel, `JOB_IDLE_TIMEOUT_SECONDS`, `JOB_MAX_RUNTIME_SECONDS`, `APPROVAL_TIMEOUT_SECONDS`). Plain yes/no words of these languages answer an approval too (`oui`, `да`, `是`, `nej`, …).
- `agent_worker/i18n.py`: the message catalogue; a test checks that every key exists in every language with the same placeholders.

### Changed

- Stored step texts and reasons are English throughout: the engine-fallback lines of 0.6.0 were German (`claude am Limit (Reset 18:30) – cursor übernimmt`) and are now `claude at its usage limit (reset 18:30) – cursor takes over` in events, `status_message`, `fallback[].reason` and `GET /health`; German readers still see the old wording. Status events carry an additional `i18n` field (key and parameters).

### Unchanged

- Commands, hosts, job ids, engine and setting names, status names, JSON keys, tool results, `status_message`/`error` in the job API, tool descriptions and instructions for the model: English / as they are. Without `Accept-Language` every text is as in 0.7.0 (apart from the fallback lines above).

### Upgrade notes

- Image: `ghcr.io/domdus/agent-worker:0.7.1` (or `:latest`): `docker compose pull && docker compose up -d --no-build` in the compose project dir with the existing `.env`. Recreating the container stops running jobs; do it when none are open.
- Clients that want localized texts send `Accept-Language` on their MCP HTTP / `/v1` requests; a client that sends none gets English, as before.

## 0.7.0 (2026-11-22)

MCP progress for long `agent_run` calls: a client that sends a `progressToken` simply waits for the result.

### Added

- `agent_run` with `_meta.progressToken` keeps the call open until the job is `completed`, `failed` or `cancelled` (no `MCP_WAIT_SECONDS`/`MCP_MAX_WAIT_SECONDS` cap) and returns the same payload as `agent_job`. Job watchdogs (`JOB_MAX_RUNTIME_SECONDS`, `JOB_IDLE_TIMEOUT_SECONDS`, `APPROVAL_TIMEOUT_SECONDS`) still apply.
- `notifications/progress` on every change of status or last step (`job <id>: Calling Bash…`) and at least every `MCP_PROGRESS_INTERVAL_SECONDS` (10) as keepalive; `progress` always grows, the last notification has `total == progress` and the final status.
- Approvals during such a call: asked once by elicitation (`elicitation/create`) when the client declared the capability, with keepalive progress while the question is open; withdrawn when the approval is answered another way. Without elicitation (or when dismissed) a progress message says what the job waits for, and `POST /jobs/<id>/approve` / `agent_approve` work as before.
- `notifications/cancelled` for such a call cancels its job (unless `background=true`), as for the capped wait.
- `MCP_WAIT_WITH_PROGRESS` (default `true`): `false` restores the old behaviour for every client.

### Changed

- Progress values during the capped wait now always increase (spec), and a pending elicitation is withdrawn when its approval is answered elsewhere.

### Unchanged

- Without a `progressToken`, `agent_run` answers after `wait_seconds`/`MCP_WAIT_SECONDS` with `job_id` and status, as before.
- MCP Tasks (`tasks/*`) are still not served: mcp 2.3.0 (newest release) has the 2025-11-25 Task types but routes none of the methods; the job↔Task mapping stays.

### Upgrade notes

- Image: `ghcr.io/domdus/agent-worker:0.7.0` (or `:latest`): `docker compose pull && docker compose up -d --no-build` in the compose project dir with the existing `.env`. Recreating the container stops running jobs; do it when none are open.
- Clients that send a `progressToken` (many SDKs do whenever a progress callback is set) now wait until the job ends: they should reset their call timeout on progress. If one cannot, set `MCP_WAIT_WITH_PROGRESS=false`.

## 0.6.0 (2026-11-20)

Engine fallback chain. Also the first published release with the JSON mode of 0.5.1 (0.5.1 was not released on its own).

### Added

- `FALLBACK_ENGINES` (e.g. `claude,cursor,codex:gpt-5.5`): on a provider-side failure (plan/usage limit, 429, expired or missing sign-in, timeout, connection error, 5xx/overloaded) the job goes on with the next engine of the chain under the same `job_id`, with a handoff (original task, the session's conversation, a journal of executed tool calls with results, the workspace state, and the instruction not to repeat side effects). Never on a cancel, watchdog, refused approval, refusal, tool error or invalid input. Engines that are not signed in are skipped. Empty = off, nothing changes.
- An explicit `engine` stays the starting point; the chain goes on below it.
- Switches are steps (`claude am Limit (Reset 18:30) – cursor übernimmt`), also in `/v1` streams as thinking; results carry `engines_used` and `fallback`; `GET /health` → `fallback`.
- No engine left: the job waits as `queued` (`waiting_for: "engine"`), gives its slot back and resumes at the known reset time or when an engine is signed in.
- Promotion back up only at a job's start: `FALLBACK_PROMOTE` (`turn` default, `reset`, `off`), `FALLBACK_BACKOFF` (5m,15m,60m) for failures without a reset time, `FALLBACK_LOCK_SECONDS` (120) against flapping; the probe is the sign-in status, no model prompt. Blocks persist in `/data/fallback-state.json`.
- Engines report structured error codes (`Outcome.error_kind`, `EngineError.kind`) and tool details/output for the in-memory handoff journal (never stored with the events).

### Upgrade notes

- Image: `ghcr.io/domdus/agent-worker:0.6.0` (or `:latest`): `docker compose pull && docker compose up -d --no-build` in the compose project dir with the existing `.env`.
- Nothing changes without `FALLBACK_ENGINES`. To turn the chain on, set e.g. `FALLBACK_ENGINES=claude,cursor,codex` in `.env` (optional: `FALLBACK_PROMOTE`, `FALLBACK_BACKOFF`, `FALLBACK_LOCK_SECONDS`) and recreate the container. Every engine in the chain needs its own sign-in.

## 0.5.1 (2026-11-19)

OpenAI-compatible endpoint: JSON mode for `response_format`.

### Added

- `/v1/chat/completions` honours `response_format` `{"type": "json_schema", ...}` and `{"type": "json_object"}`:
  - the job runs with tool profile `none`, whatever `TOOL_PROFILE` is; `X-Agent-Tools` cannot widen it;
  - the agent is told (system level, with the schema) to answer with only the JSON, no prose and no code fences; with a session id the rule is also added to the task, since a resumed agent does not see the instructions again;
  - the answer is cleaned up: surrounding whitespace and `` ``` ``/`` ```json `` fences are stripped; if it still is not JSON, the first balanced JSON object or array in it is used (`json_object`: objects only);
  - no valid JSON, a failed or cancelled job is an OpenAI error object with HTTP 502 (`code` `invalid_json`, or the job's status), never prose;
  - `stream: true` holds back the answer's text (steps still stream as reasoning) and sends the JSON as one chunk, or an error chunk.
- Requests without `response_format` (or with `{"type": "text"}`) behave as before. The schema is not validated against the answer.

## 0.5.0 (2026-11-16)

Job visibility, cancel that frees the workspace, watchdogs; job handling aligned with MCP (cancellation, Task statuses, conversation id in `_meta`).

### Added

- MCP cancellation: `notifications/cancelled` for an open `agent_run` call, or a client disconnect the worker can see (2026-07-28 HTTP: a closed request stream), cancels the job it started: engine stopped, process tree killed, workspace freed, status `cancelled` with the reason. `agent_run(background=true)` keeps the job independent of the call. Settings `MCP_CANCEL_ON_CANCELLED` and `MCP_CANCEL_ON_DISCONNECT` (both `true`). Waits in `agent_job` are never bound to the job.
- MCP Task view of a job: `task` (`taskId`, `status`, `statusMessage`, `createdAt`, `lastUpdatedAt`, `ttl`, `pollInterval`) in `agent_run`/`agent_job` and `GET /jobs/<id>`; `status_message` and `updated_at` everywhere. `TASK_POLL_INTERVAL_MS` (5000). `tasks/*` themselves are not served: mcp 2.3.0 has no server-side Tasks (README lists what is missing).
- Conversation id: read from `_meta` (`io.github.domdus/conversation_id`, preferred; also `contextId`, `conversationId`, `conversation_id`), from `agent_run(conversation_id=…)` or `POST /jobs` `conversation_id`. Shown in every job answer; `agent_jobs`/`GET /jobs`/`GET /jobs/overview` filter by it; `agent_cancel(conversation_id=…)` and `POST /conversations/<id>/cancel` cancel by it. Values that look like credentials are dropped.
- README section "Jobs, cancellation and standards".

- `agent_jobs` MCP tool and `GET /jobs/overview`: every queued, working and `input_required` job plus the last 20 that ended (filters: `workspace`, `status`). Each row shows the effective model, times, runtime, last step and last output, what an approval waits for, and which job blocks a queued one. Only a 120-character task preview, never the full prompt.
- `agent_cancel(workspace=...)` and `POST /workspaces/<name>/cancel`: cancel every queued and running job in a workspace.
- Watchdogs: `JOB_MAX_RUNTIME_SECONDS` (3600), `JOB_IDLE_TIMEOUT_SECONDS` (900, no engine output for that long; 0 = off), `APPROVAL_TIMEOUT_SECONDS` (1800: an unanswered approval cancels the job with "approval timed out").
- `MCP_MAX_WAIT_SECONDS` (25): no MCP call waits longer, so the answer with the `job_id` arrives before a typical 30 s client timeout. The `job_id` is also in the log and in every MCP progress message.
- `model` (the effective model: the requested one or the engine's default) in the `agent_run`/`agent_job` answer; `default_model` per engine in `auth_status`/`GET /auth`; `default_models` in `agent_workspaces`/`GET /workspaces`.
- `GET /jobs/<id>` on an open job has `runtime_seconds`, `last_step`, `last_event_at` and `blocked_by`.
- README: what runs in parallel, as the code does it.

### Changed

- **Job statuses use the MCP Task vocabulary:** `running` → `working`, `needs_approval` → `input_required`, `succeeded` → `completed`; `queued`, `failed`, `cancelled` stay (`queued` is `working` as a Task). Backwards compatible: `legacy_status` carries the old name in every answer, every status filter takes both, jobs saved by older workers are read with the new names, and `JOB_STATUS_NAMES=legacy` makes `status` report the old names again.

- Cancel stops the engine (10 s grace), then kills every process the job left behind (tagged `AGENT_WORKER_JOB` for Claude Code and Codex; for Cursor the workspace's bridge and its children), and frees the workspace even when the engine does not react. Queued jobs behind it start.
- A job takes its workspace lock before a concurrency slot: a job that only waits for its workspace no longer keeps jobs in other workspaces from running.
- Defaults: max runtime 1800 → 3600 s, approval timeout 900 → 1800 s. An approval timeout now cancels the job (before: only the one command was refused).
- `agent_job` waits at most `MCP_MAX_WAIT_SECONDS` (was 600); call it again while the job runs.
- Renamed settings (old names still work): `JOB_TIMEOUT_SECONDS` → `JOB_MAX_RUNTIME_SECONDS`, `SSH_APPROVAL_TIMEOUT` → `APPROVAL_TIMEOUT_SECONDS`.
- `docker-compose.yml` pins the image to `ghcr.io/domdus/agent-worker:0.5.0` (was `:latest`).

### Upgrade notes

- Image: `ghcr.io/domdus/agent-worker:0.5.0` (pull and `docker compose up -d --no-build` in your compose project dir with the existing `.env`).
- **Data volume:** the compose project is `agent-worker` with the volume `agent-worker-data` (on the host: `agent-worker_agent-worker-data`). A container still started from the old cursor-worker compose uses `cursor-worker_data`; that volume is **not** reused. The new container starts empty: jobs, sessions, workspaces and stored sign-ins (`/data/claude`, `/data/codex`, `/data/cursor`) are not carried over. Sign in again, and let `GIT_REPO`/`GIT_TOKEN` clone the default workspace again. The old volume stays on the host until you remove it.
- Clients that compare `status` strings: the new names are `working`, `input_required` and `completed`. Read `legacy_status` or set `JOB_STATUS_NAMES=legacy`.
- Defaults changed: max runtime 3600 s, approval timeout 1800 s, and an unanswered approval now cancels the job. No MCP call waits longer than `MCP_MAX_WAIT_SECONDS` (25); poll `agent_job` with the `job_id`.

Earlier versions: see the [GitHub releases](https://github.com/domdus/agent-worker/releases).
