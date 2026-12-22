# Claude Code and Codex Agents

Besides `mini` (mini-SWE-agent), a player can be driven by a coding-agent CLI:
`agent: claude` ([Claude Code](https://docs.anthropic.com/en/docs/claude-code)) or `agent: codex` ([Codex CLI](https://github.com/openai/codex)).
Each round, the CLI runs headless (`claude --print` / `codex exec`) inside the player's container, in the same codebase mini would edit, and works until it ends its turn or hits the round's time limit.
Everything else (committing, playing the round, logs, the viewer) works as for mini.

## Setup

1. **API key.** Put `ANTHROPIC_API_KEY` (Claude Code) and/or `OPENAI_API_KEY` (Codex) in `.env`.
   Claude Code also accepts `CLAUDE_CODE_OAUTH_TOKEN`, and Codex `CODEX_API_KEY`.
2. **A Linux build of the CLI.** The binary is copied from your machine into the player's container, so it must be a Linux executable:
    - Claude Code: the native build (`curl -fsSL https://claude.ai/install.sh | bash`), not the npm package (a Node script).
    - Codex: the release binary, e.g. `codex-x86_64-unknown-linux-musl` from [the releases page](https://github.com/openai/codex/releases).

    By default the `claude` / `codex` on your `PATH` is used. On macOS, or to pin a version, download a Linux build and set `binary:` in the player config.
3. **Linux host with passwordless `sudo`**, as for mini: internet is switched off during each agent turn with `iptables` (see [Network](#network)).

## Config

```yaml
players:
- agent: claude
  name: claude-opus-5-5
  config:
    <<: !include cli/default.yaml
    model: claude-opus-5-5
    effort: high
- agent: codex
  name: gpt-5.5
  config:
    <<: !include cli/default.yaml
    model: gpt-5.5
```

`configs/cli/default.yaml` holds the prompt template and the time limit; `configs/test/battlesnake_cli_agents.yaml` is a complete example.

```bash
uv run codeclash run configs/test/battlesnake_cli_agents.yaml
```

| Key | Default | Meaning |
|---|---|---|
| `model` | (required) | The CLI's own model id (`claude-opus-5-5`, `gpt-5.5`, ...) |
| `effort` | CLI default | `--effort` (Claude Code) / `model_reasoning_effort` (Codex) |
| `time_limit` | `1800` | Seconds of wall clock per round; the CLI is stopped when it runs out |
| `max_turns` | none | Claude Code only: `--max-turns` |
| `instance_template` | in `default.yaml` | The round's prompt (Jinja, same variables as mini's, plus `time_limit_minutes`, `max_turns`) |
| `binary` | `claude` / `codex` on `PATH` | Linux executable to copy into the container (a [DotSlash](https://dotslash-cli.com) file also works) |
| `pass_env` | the API key variables | Host environment variables passed to the CLI (those that are set); if none of a non-empty list is set, the run refuses to start |
| `env` | see `cli_agents.py` | Extra environment variables for the CLI (merged with the defaults) |
| `files` | none | `{host path: container path}` copied into the container once (e.g. certificates); `~` and `$VARS` are expanded |
| `setup` | none | Shell snippet run before the CLI starts |
| `allowed_hosts` | `api.anthropic.com:443` / `api.openai.com:443` | Where the CLI may connect during its turn (`*` matches any part of a host name) |
| `disallowed_tools` | web + scheduling tools | Claude Code only: `--disallowedTools` |

As for mini, `no_internet: false` on the player turns off the network restriction.

## Network

During a turn the container is offline, as for mini, except for one way out: an HTTPS proxy that CodeClash runs on the host (on the Docker bridge address) for the length of the turn.
The proxy only tunnels to `allowed_hosts` and refuses everything else, and the firewall rules (`iptables`, set from the host, so the agent can't undo them) only let the container reach the proxy.
TLS runs end to end, so the proxy never sees the traffic.
The model's hosted web search runs on the provider's side, where the proxy can't see it, so it is disabled (`WebSearch`/`WebFetch` are disallowed for Claude Code; Codex runs with `web_search="disabled"`).

Every connection, allowed or refused, is logged to `egress.log` (see below).
Codex's own startup requests (e.g. to `github.com` and `chatgpt.com`) show up there as refused; it carries on without them.

Note that the CLI, and so the agent's shell commands, can read the API key from their environment.
The proxy limits where it could be sent to the model API itself.

## Output

Per player and round, next to the usual files:

- `players/<name>/<name>_r<N>.traj.json`: the session as a mini-SWE-agent-style trajectory (what the viewer shows), with `info.tokens`, `info.exit_status`, `info.elapsed_seconds`.
- `players/<name>/r<N>_claude/` or `r<N>_codex/`: `events.jsonl` (the CLI's raw JSON events), `stderr.log`, `egress.log`, and `state/` (the CLI's own session files).
- `metadata.json` `agent_stats`: `exit_status`, `api_calls` (tool calls), `cost` (USD as reported by Claude Code; Codex reports none, so `0.0`), `tokens`, `elapsed_seconds`.

Exit statuses: `Submitted` (the CLI ended its turn), `LimitsExceeded` (time limit or `max_turns`), `AgentError` (the CLI failed, e.g. bad credentials; details in the player log and `stderr.log`).
Each round is a fresh session: as with mini, notes for later rounds go in the codebase (`README_agent.md`).
Background processes the agent started are stopped when its turn ends.

## Machine profiles

Settings that belong to a machine rather than an experiment (a company model gateway, certificates, a custom binary path) can live outside the repo.
If `CODECLASH_AGENT_PROFILES` names a directory, `<dir>/claude.yaml` and `<dir>/codex.yaml` are layered over every Claude Code / Codex player's config, so the same tournament configs run unchanged:

```bash
CODECLASH_AGENT_PROFILES=~/my-profiles uv run codeclash run configs/test/battlesnake_cli_agents.yaml
```

```yaml
# ~/my-profiles/claude.yaml: e.g. Claude Code through an Anthropic-compatible gateway
pass_env: [ANTHROPIC_AUTH_TOKEN]  # the gateway's token, from your environment
allowed_hosts: ["llm-gateway.example.com:443"]
env:
  ANTHROPIC_BASE_URL: https://llm-gateway.example.com
```

The profile wins over the player config (`env` is merged), and the profile used is recorded in `metadata.json` (`cli_profile`).

--8<-- "docs/_footer.md"
