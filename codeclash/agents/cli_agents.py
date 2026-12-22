"""Players driven by a coding-agent CLI (Claude Code, Codex) that runs inside the player's container.

Each round is one fresh, headless CLI session (`claude --print` / `codex exec`) started with `docker exec`,
with the round's prompt on stdin, in the same container and working directory that mini-SWE-agent uses. The
CLI's JSON events are converted to a mini-SWE-agent-style trajectory (`players/<name>/<name>_r<N>.traj.json`,
which the viewer reads); the raw events, stderr, egress log, and the CLI's own session files are kept in
`players/<name>/r<N>_<agent>/`.

Setup (see configs/cli/default.yaml for the per-player keys):
- The CLI binary is copied from this machine into the container once (`binary`, default: the one on PATH).
  It must be a Linux executable (the native Claude Code build, or Codex's release binary).
- Credentials: host environment variables listed in `pass_env` (default ANTHROPIC_API_KEY / OPENAI_API_KEY)
  are passed to the CLI; `env` sets more variables, `files` copies host files into the container, and `setup`
  is a shell snippet run before the CLI starts. Nothing else on this machine is visible to the agent.
- Network: with `no_internet` (the default, as for mini), the container is offline during the turn except
  for an allowlisting proxy on this machine (utils/egress_proxy.py), so the CLI reaches `allowed_hosts`
  (its model API) and nothing else.
- Limits: `time_limit` (seconds of wall clock per round) for every CLI; `max_turns` for Claude Code.
- Machine-specific setup (e.g. a company model gateway) can live outside the repo: if CODECLASH_AGENT_PROFILES
  names a directory, `<dir>/<agent>.yaml` (e.g. claude.yaml) is layered over every such player's config.
"""

import json
import os
import shlex
import shutil
import subprocess
import threading
import time
import traceback
from pathlib import Path

import yaml
from jinja2 import Template
from minisweagent.environments.docker import DockerEnvironment

from codeclash.agents.player import Player
from codeclash.agents.utils import GameContext
from codeclash.utils.egress_proxy import EgressProxy
from codeclash.utils.environment import copy_to_container
from codeclash.utils.internet_control import turn_off_internet, turn_on_internet
from codeclash.utils.yaml_utils import resolve_includes

INSTALL_DIR = "/opt/codeclash-cli"  # in the container: the CLI binary and its home directory
SHELL_ENV = {"PAGER": "cat", "MANPAGER": "cat", "PIP_PROGRESS_BAR": "off", "TQDM_DISABLE": "1"}
SAVE_EVERY = 5.0  # seconds between trajectory saves while the CLI runs


def _host_path(path: str) -> str:
    """A path from a config, with ~ and $VARIABLES (e.g. $USER) expanded."""
    return str(Path(os.path.expandvars(path)).expanduser())


class Transcript:
    """A CLI session as a mini-SWE-agent-style trajectory. Subclasses implement feed()."""

    def __init__(self, prompt: str, on_message=None):
        self.messages: list[dict] = [{"role": "user", "content": prompt, "extra": {"timestamp": time.time()}}]
        self.steps = 0  # tool calls
        self.cost: float | None = None
        self.tokens = {"in": 0, "cached": 0, "cache_write": 0, "out": 0}
        self.limit_hit = False  # the CLI stopped because of its own limit (e.g. Claude's max_turns)
        self._on_message = on_message

    def _add(self, message: dict, index: int | None = None) -> None:
        message["extra"]["timestamp"] = time.time()
        if index is None:
            self.messages.append(message)
        else:
            self.messages.insert(index, message)
        if self._on_message:
            self._on_message(message)

    def say(self, role: str, content: str, **extra) -> None:
        self._add({"role": role, "content": content, "extra": extra})

    def act(self, text: str, command: str, call_id: str | None = None, **extra) -> None:
        """An assistant step that runs `command` (shown in the viewer as the step's command)."""
        self.steps += 1
        self.say("assistant", text, actions=[{"command": command}], call_id=call_id, **extra)

    def result(self, call_id: str | None, content: str, **extra) -> None:
        """A step's output. CLIs can run commands in the background and carry on, so an output may arrive
        after later steps: it goes right after its own step, where the viewer looks for it."""
        message = {"role": "tool", "content": content, "extra": {**extra, "call_id": call_id}}
        for i in range(len(self.messages) - 1, 0, -1):
            if call_id is not None and self.messages[i]["extra"].get("call_id") == call_id:
                while (
                    i + 1 < len(self.messages)
                    and self.messages[i + 1]["role"] == "tool"
                    and self.messages[i + 1]["extra"].get("call_id") == call_id
                ):
                    i += 1
                self._add(message, i + 1)
                return
        self._add(message)

    def feed(self, event: dict) -> None:
        raise NotImplementedError

    def finish(self, state: Path) -> None:
        """Called once the session is over, with the CLI's session files (copied out of the container)."""

    def data(self, **info) -> dict:
        return {
            "info": {
                "model_stats": {"instance_cost": self.cost or 0.0, "api_calls": self.steps},
                "tokens": self.tokens,
                **info,
            },
            "messages": self.messages,
            "trajectory_format": "mini-swe-agent-1.1",
        }


class CLIAgent(Player):
    """A player whose edits are made by a coding-agent CLI running in its container. Subclasses define
    the CLI's command line, defaults, and how its JSON events become a transcript."""

    agent: str  # the `agent:` value in configs, and the profile file name
    executable: str  # the CLI's binary name
    defaults: dict  # per-player config defaults
    state_dir: str  # in the container: the CLI's session files, cleared before each round
    transcript_class: type[Transcript]

    def __init__(self, config: dict, environment: DockerEnvironment, game_context: GameContext):
        super().__init__(config, environment=environment, game_context=game_context)
        self.cli, self._profile = self._load_config(config.get("config") or {})
        self._metadata["cli_profile"] = self._profile
        missing = [k for k in ("model", "instance_template") if not self.cli.get(k)]
        if missing:
            raise ValueError(f"{self.agent} player {self.name}: config needs {', '.join(missing)}")
        self._install()

    # --- setup ---

    def _load_config(self, config: dict) -> tuple[dict, str | None]:
        """Defaults < the player's config < the machine profile ($CODECLASH_AGENT_PROFILES/<agent>.yaml).
        `env` dictionaries are merged rather than replaced."""
        layers = [self.defaults, config]
        profile = None
        if profile_dir := os.getenv("CODECLASH_AGENT_PROFILES"):
            path = Path(profile_dir).expanduser() / f"{self.agent}.yaml"
            if path.exists():
                layers.append(yaml.safe_load(resolve_includes(path.read_text(), base_dir=path.parent)) or {})
                profile = str(path)
        merged: dict = {}
        for layer in layers:
            env = {**merged.get("env", {}), **(layer.get("env") or {})}
            merged.update(layer)
            merged["env"] = env
        return merged, profile

    def _host_binary(self) -> tuple[Path, bool]:
        """The CLI binary on this machine: a Linux executable, or a DotSlash file that fetches one. Also says
        whether to copy the whole folder it is in (a DotSlash archive can hold helpers the binary needs)."""
        configured = self.cli.get("binary")
        found = _host_path(configured) if configured else shutil.which(self.executable)
        if not found or not Path(found).exists():
            raise ValueError(
                f"{self.agent} player {self.name}: no {self.executable} binary found "
                f"({'binary: ' + configured if configured else 'not on PATH'}). Set `binary:` in the player config "
                "to a Linux build of the CLI."
            )
        path = Path(found).resolve()
        head = path.read_bytes()[:64] if path.is_file() else b""
        whole_folder = head.startswith(b"#!/usr/bin/env dotslash")
        if whole_folder:
            path = self._dotslash(path)
            head = path.read_bytes()[:4]
        if not head.startswith(b"\x7fELF"):
            raise ValueError(
                f"{self.agent} player {self.name}: {path} is not a Linux executable (an npm-installed script or a "
                "macOS binary can't run in the container). Point `binary:` at a Linux build: the native Claude "
                "Code binary, or the Codex release binary (codex-<arch>-unknown-linux-musl)."
            )
        return path, whole_folder

    def _dotslash(self, path: Path) -> Path:
        """Resolve a DotSlash file (https://dotslash-cli.com) to the executable it fetches."""
        if shutil.which("dotslash") is None:
            raise ValueError(f"{path} is a DotSlash file, but dotslash is not installed")
        subprocess.run(["dotslash", "--", "download-only", str(path)], capture_output=True, text=True)
        found = subprocess.run(
            ["dotslash", "--", "get-extracted-cache-path", str(path)], capture_output=True, text=True
        )
        if found.returncode or not found.stdout.strip():
            raise ValueError(f"DotSlash could not fetch {path}: {found.stderr.strip()}")
        return Path(found.stdout.strip()).resolve()

    def _install(self) -> None:
        """Copy the CLI and the configured files into the container. Done once: the container lives for the
        whole tournament."""
        binary, whole_folder = self._host_binary()
        self._binary = f"{INSTALL_DIR}/bin/{binary.name}"
        if whole_folder:
            copy_to_container(self.environment, binary.parent, f"{INSTALL_DIR}/bin")
        else:
            copy_to_container(self.environment, binary, self._binary)
        for host, target in (self.cli.get("files") or {}).items():
            host_path = Path(_host_path(host))
            if not host_path.exists():
                raise ValueError(f"{self.agent} player {self.name}: file {host_path} (in `files:`) does not exist")
            copy_to_container(self.environment, host_path, os.path.expandvars(target))
        if self._pass_env() is None:
            names = ", ".join(self.cli.get("pass_env") or [])
            raise ValueError(
                f"{self.agent} player {self.name}: set one of {names} in the environment (or .env) for the "
                f"{self.executable} CLI to authenticate with"
            )
        self.logger.info(f"Installed {binary} in the container as {self._binary}")

    def _pass_env(self) -> dict[str, str] | None:
        """The host variables named in `pass_env` that are set (None if none of a non-empty list is)."""
        names = self.cli.get("pass_env") or []
        found = {n: os.environ[n] for n in names if os.environ.get(n)}
        return found if found or not names else None

    def env(self) -> dict[str, str]:
        """The CLI's environment: shell settings, `env`, and the passed-through host variables."""
        return {**SHELL_ENV, **{k: str(v) for k, v in self.cli["env"].items()}, **(self._pass_env() or {})}

    def command(self) -> list[str]:
        """The CLI's argv in the container (reads the prompt from stdin)."""
        raise NotImplementedError

    def render_prompt(self) -> str:
        variables = {
            **self.game_context.to_template_vars(),
            "time_limit_minutes": int(self.cli["time_limit"]) // 60,
            "max_turns": self.cli.get("max_turns"),
        }
        return Template(self.cli["instance_template"]).render(**variables)

    # --- one round ---

    def run(self) -> None:
        r = self.game_context.round
        player_dir = self.game_context.log_local / "players" / self.name
        out = player_dir / f"r{r}_{self.agent}"
        out.mkdir(parents=True, exist_ok=True)
        traj_path = player_dir / f"{self.name}_r{r}.traj.json"
        prompt = self.render_prompt()
        transcript = self.transcript_class(
            prompt, on_message=lambda m: self.logger.debug(f"[{m['role']}] {m['content']}", extra={"highlighter": None})
        )
        info = {"agent": self.agent, "model": self.cli["model"], "effort": self.cli.get("effort"), "exit_status": ""}

        def save() -> None:
            tmp = traj_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(transcript.data(**info), indent=2))
            tmp.replace(traj_path)

        self.environment.execute(f"rm -rf {self.state_dir}")  # each round starts fresh
        env = self.env()
        proxy = None
        no_internet = self.config.get("no_internet", True)
        if no_internet:
            try:
                bridge = self._bridge_ip()
                proxy = EgressProxy(bridge, self.cli.get("allowed_hosts") or [], out / "egress.log")
                env.update(
                    {
                        name: value
                        for names, value in (
                            (("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"), proxy.url),
                            (("NO_PROXY", "no_proxy"), "localhost,127.0.0.1"),
                        )
                        for name in names
                    }
                )
                turn_off_internet(self.environment, allow=[(bridge, proxy.port)])
            except Exception as e:
                self.logger.critical(f"FAILED to disable internet — agent runs WITH network: {e}")
                no_internet = False

        setup = "\n".join(filter(None, [f'mkdir -p "{INSTALL_DIR}"', self.cli.get("setup"), 'exec "$@"']))
        argv = [
            self.environment.config.executable,
            "exec",
            "-i",
            "-w",
            self.environment.config.cwd,
            *[f"--env={k}" for k in env],  # values come from this process's environment, not the command line
            self.environment.container_id,
            "timeout",
            "-s",
            "KILL",
            str(int(self.cli["time_limit"])),
            "sh",
            "-c",
            setup,
            "cli-setup",
            *self.command(),
        ]
        code, started = None, time.time()
        try:
            with open(out / "events.jsonl", "w") as events, open(out / "stderr.log", "w") as err:
                process = subprocess.Popen(
                    argv,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=err,
                    text=True,
                    errors="replace",
                    bufsize=1,
                    env={**os.environ, **env},
                )
                # The in-container `timeout` is the limit; this is a backstop if docker exec itself hangs.
                watchdog = threading.Timer(int(self.cli["time_limit"]) + 120, process.kill)
                watchdog.start()
                process.stdin.write(prompt)
                process.stdin.close()
                save()
                last_save = time.time()
                for line in process.stdout:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        err.write(line)
                        continue
                    events.write(line if line.endswith("\n") else line + "\n")
                    transcript.feed(event)
                    if time.time() - last_save > SAVE_EVERY:
                        save()
                        last_save = time.time()
                code = process.wait()
                watchdog.cancel()
        except Exception:
            (out / "error.txt").write_text(traceback.format_exc())
            self.logger.critical(traceback.format_exc())
        finally:
            elapsed = time.time() - started
            # Nothing the agent started may outlive its turn (e.g. a background job still editing files).
            self.environment.execute("kill -9 -1 2>/dev/null; true")
            if no_internet:
                try:
                    turn_on_internet(self.environment)
                except Exception as e:
                    self.logger.error(f"Failed to restore internet after agent turn: {e}")
            if proxy is not None:
                proxy.stop()
            subprocess.run(
                [
                    self.environment.config.executable,
                    "cp",
                    f"{self.environment.container_id}:{self.state_dir}",
                    str(out / "state"),
                ],
                capture_output=True,
            )
            try:
                transcript.finish(out / "state")
            except Exception:
                self.logger.error(f"Could not read {self.agent} session files: {traceback.format_exc()}")

            if code == 0 and not transcript.limit_hit:
                exit_status, text = "Submitted", f"The {self.agent} session ended."
            elif transcript.limit_hit or elapsed >= int(self.cli["time_limit"]) - 1:
                exit_status, text = "LimitsExceeded", f"The {self.agent} session hit its limit."
            else:
                exit_status = "AgentError"
                stderr = (out / "stderr.log").read_text(errors="replace")[-3000:]
                text = f"The {self.agent} CLI failed (exit status {code}).\n{stderr}"
                self.logger.error(text)
            info["exit_status"] = exit_status
            info["elapsed_seconds"] = round(elapsed, 1)
            transcript.say("exit", text, exit_status=exit_status)
            save()
            copy_to_container(self.environment, traj_path, self.game_context.log_env / "edits" / traj_path.name)
            self._metadata["agent_stats"][r] = {
                "exit_status": exit_status,
                "cost": transcript.cost or 0.0,
                "api_calls": transcript.steps,
                "tokens": transcript.tokens,
                "elapsed_seconds": round(elapsed, 1),
            }

    def _bridge_ip(self) -> str:
        """This machine's address on the container's Docker network, where the egress proxy listens."""
        result = subprocess.run(
            [
                self.environment.config.executable,
                "inspect",
                "-f",
                "{{range .NetworkSettings.Networks}}{{.Gateway}} {{end}}",
                self.environment.container_id,
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        gateways = result.stdout.split()
        if not gateways:
            raise RuntimeError("the container has no Docker network gateway (host networking?)")
        return gateways[0]


# --- Claude Code ---


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") if isinstance(b, dict) else str(b) for b in content)
    return json.dumps(content)


class ClaudeTranscript(Transcript):
    """Claude Code's `--output-format stream-json` events."""

    def __init__(self, prompt: str, on_message=None):
        super().__init__(prompt, on_message)
        self.usage: dict[str, dict] = {}  # message id -> usage (a message streams once per content block)
        self.ended = False  # Claude ended the session itself (and reported its totals)

    def feed(self, event: dict) -> None:
        kind, message = event.get("type"), event.get("message") or {}
        if kind == "assistant":
            for block in message.get("content") or []:
                if block.get("type") == "text":
                    self.say("assistant", block.get("text", ""))
                elif block.get("type") == "thinking" and block.get("thinking"):
                    self.say("assistant", f"(reasoning) {block['thinking']}")
                elif block.get("type") == "tool_use":
                    name, tool_input = block.get("name", ""), block.get("input") or {}
                    command = tool_input["command"] if name == "Bash" and "command" in tool_input else None
                    self.act("", command or f"{name}: {json.dumps(tool_input)}", call_id=block.get("id"))
            if message.get("id") and message.get("usage"):
                self.usage[message["id"]] = message["usage"]
                self._tokens(self.usage.values())
        elif kind == "user":
            for block in message.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    self.result(
                        block.get("tool_use_id"), _text_of(block.get("content")), is_error=block.get("is_error", False)
                    )
        elif kind == "result":  # only when Claude ends the session itself: totals and cost
            self.ended = True
            if event.get("usage"):
                self._tokens([event["usage"]])
            if event.get("total_cost_usd") is not None:
                self.cost = event["total_cost_usd"]
            if event.get("subtype") == "error_max_turns":
                self.limit_hit = True
            elif event.get("is_error"):
                self.say("tool", f"error: {event.get('result') or event.get('subtype', '')}")

    def finish(self, state: Path) -> None:
        """Token totals from the session files when the session was stopped: a streamed message's usage is a
        snapshot from when it began (output barely counted); the session files have the final usage."""
        if self.ended:
            return
        usage = {}
        for path in sorted(state.rglob("*.jsonl")):  # the session, and any subagents'
            for line in path.read_text(errors="replace").splitlines():
                try:
                    message = json.loads(line).get("message")
                except (ValueError, AttributeError):
                    continue
                if isinstance(message, dict) and message.get("id") and message.get("usage"):
                    usage[message["id"]] = message["usage"]
        if usage:
            self._tokens(usage.values())

    def _tokens(self, usages) -> None:
        usages = list(usages)
        cached = sum(u.get("cache_read_input_tokens") or 0 for u in usages)
        write = sum(u.get("cache_creation_input_tokens") or 0 for u in usages)
        self.tokens = {
            "in": sum(u.get("input_tokens") or 0 for u in usages) + cached + write,
            "cached": cached,
            "cache_write": write,
            "out": sum(u.get("output_tokens") or 0 for u in usages),
        }


class ClaudeCode(CLIAgent):
    """Claude Code (`claude --print --output-format stream-json`)."""

    agent = "claude"
    executable = "claude"
    state_dir = f"{INSTALL_DIR}/claude-home/projects"
    transcript_class = ClaudeTranscript
    defaults = {
        "pass_env": ["ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"],
        "allowed_hosts": ["api.anthropic.com:443"],
        "env": {
            "CLAUDE_CONFIG_DIR": f"{INSTALL_DIR}/claude-home",
            "IS_SANDBOX": "1",  # allows bypassing permission prompts as root: the container is the sandbox
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",  # no telemetry or update checks
            # Otherwise its Bash tool refuses plain `sleep` and wants background tasks + notifications.
            "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
        },
        # No web (WebSearch runs on Anthropic's side, so the proxy can't stop it); no scheduling, since a
        # headless session ends with its turn, so a wakeup would never come.
        "disallowed_tools": ["WebSearch", "WebFetch", "CronCreate", "CronDelete", "CronList", "ScheduleWakeup"],
    }

    def command(self) -> list[str]:
        argv = [
            self._binary,
            "--print",
            "--output-format",
            "stream-json",
            "--verbose",
            "--model",
            self.cli["model"],
            "--permission-mode",
            "bypassPermissions",
        ]
        if self.cli.get("effort"):
            argv += ["--effort", str(self.cli["effort"])]
        if self.cli.get("max_turns"):
            argv += ["--max-turns", str(self.cli["max_turns"])]
        if self.cli.get("disallowed_tools"):
            argv += ["--disallowedTools", ",".join(self.cli["disallowed_tools"])]
        return argv


# --- Codex ---


def _shell_command(command: str) -> str:
    """Codex reports commands as `/bin/bash -lc '<command>'`; show just the command."""
    try:
        argv = shlex.split(command)
    except ValueError:
        return command
    if len(argv) == 3 and argv[0].endswith("sh") and argv[1] in ("-lc", "-c"):
        return argv[2]
    return command


class CodexTranscript(Transcript):
    """Codex's `codex exec --json` events."""

    def feed(self, event: dict) -> None:
        kind, item = event.get("type"), event.get("item") or {}
        itype = item.get("type")
        if kind == "item.started" and itype == "command_execution":
            self.act("", _shell_command(item.get("command", "")), call_id=item.get("id"))
        elif kind == "item.completed":
            if itype == "command_execution":
                self.result(item.get("id"), item.get("aggregated_output", ""), exit_code=item.get("exit_code"))
            elif itype == "agent_message":
                self.say("assistant", item.get("text", ""))
            elif itype == "reasoning":
                self.say("assistant", f"(reasoning) {item.get('text', '')}")
            elif itype == "file_change":
                changes = item.get("changes") or []
                summary = " ".join(f"{c.get('kind', '')}:{c.get('path', '')}" for c in changes)
                self.act("", f"apply_patch {summary}", call_id=item.get("id"))
                self.result(item.get("id"), item.get("status", ""))
            elif itype == "error":
                self.say("tool", f"error: {item.get('message', '')}")
            elif itype is not None:  # e.g. mcp_tool_call, web_search, todo_list
                self.act("", f"{itype}: {json.dumps(item)}", call_id=item.get("id"))
        elif kind == "turn.completed":
            self._usage(event.get("usage") or {})
        elif kind in ("error", "turn.failed"):
            message = event.get("message") or (event.get("error") or {}).get("message", "")
            self.say("tool", f"error: {message}")

    def _usage(self, usage: dict) -> None:
        self.tokens = {
            "in": usage.get("input_tokens", 0),
            "cached": usage.get("cached_input_tokens", 0),
            "cache_write": usage.get("cache_write_input_tokens", 0),
            "out": usage.get("output_tokens", 0),
        }

    def finish(self, state: Path) -> None:
        """Token totals from the session file: `turn.completed` (with usage) never comes when the session is
        stopped mid-turn, but the session file records running totals after every model call."""
        totals = None
        for rollout in sorted(state.rglob("rollout-*.jsonl")):
            for line in rollout.read_text(errors="replace").splitlines():
                try:
                    payload = json.loads(line).get("payload") or {}
                except (ValueError, AttributeError):
                    continue
                if payload.get("type") == "token_count" and (payload.get("info") or {}).get("total_token_usage"):
                    totals = payload["info"]["total_token_usage"]
        if totals:
            self._usage(totals)


class Codex(CLIAgent):
    """OpenAI's Codex CLI (`codex exec --json`)."""

    agent = "codex"
    executable = "codex"
    state_dir = f"{INSTALL_DIR}/codex-home/sessions"
    transcript_class = CodexTranscript
    defaults = {
        "pass_env": ["OPENAI_API_KEY", "CODEX_API_KEY"],
        "allowed_hosts": ["api.openai.com:443"],
        "env": {"CODEX_HOME": f"{INSTALL_DIR}/codex-home"},
    }

    def env(self) -> dict[str, str]:
        env = super().env()
        # `codex exec` authenticates with CODEX_API_KEY; accept the usual OPENAI_API_KEY for it too.
        if "CODEX_API_KEY" in (self.cli.get("pass_env") or []) and "OPENAI_API_KEY" in env:
            env.setdefault("CODEX_API_KEY", env["OPENAI_API_KEY"])
        return env

    def command(self) -> list[str]:
        argv = [
            "sh",
            "-c",
            'mkdir -p "$CODEX_HOME" && exec "$@"',
            "codex",
            self._binary,
            "exec",
            "--json",
            "--color",
            "never",
            "--skip-git-repo-check",
            "--dangerously-bypass-approvals-and-sandbox",
            "-C",
            self.environment.config.cwd,
            "--model",
            self.cli["model"],
            # Web search runs on OpenAI's side, so the egress proxy can't stop it.
            "--config",
            'web_search="disabled"',
        ]
        if self.cli.get("effort"):
            argv += ["--config", f'model_reasoning_effort="{self.cli["effort"]}"']
        return [*argv, "-"]
