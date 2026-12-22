"""
Unit tests for the CLI agents (codeclash/agents/cli_agents.py), their egress proxy, and the internet
allow rules. No Docker, CLI binaries, or API keys needed.

The events below are trimmed copies of real `claude --print --output-format stream-json` and
`codex exec --json` output.
"""

import asyncio
import json
import socket
import threading
from types import SimpleNamespace

import pytest
import yaml
from jinja2 import Template

from codeclash import CONFIG_DIR
from codeclash.agents.cli_agents import ClaudeCode, ClaudeTranscript, Codex, CodexTranscript
from codeclash.utils import internet_control
from codeclash.utils.egress_proxy import EgressProxy
from codeclash.utils.yaml_utils import resolve_includes


def make_agent(cls, cli: dict | None = None):
    """A CLI agent without a container (skips Player.__init__)."""
    agent = cls.__new__(cls)
    agent.cli = {**cls.defaults, **(cli or {})}
    agent.cli["env"] = {**cls.defaults.get("env", {}), **((cli or {}).get("env") or {})}
    agent._binary = f"/opt/codeclash-cli/bin/{cls.executable}"
    agent.environment = SimpleNamespace(config=SimpleNamespace(cwd="/workspace", executable="docker"))
    return agent


# --- Claude Code events ---


def claude_assistant(msg_id: str, blocks: list[dict], output_tokens: int = 10) -> dict:
    usage = {"input_tokens": 2, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 50}
    return {
        "type": "assistant",
        "message": {
            "id": msg_id,
            "role": "assistant",
            "content": blocks,
            "usage": {**usage, "output_tokens": output_tokens},
        },
    }


def claude_tool_result(tool_use_id: str, content, is_error: bool = False) -> dict:
    return {
        "type": "user",
        "message": {
            "role": "user",
            "content": [{"tool_use_id": tool_use_id, "type": "tool_result", "content": content, "is_error": is_error}],
        },
    }


CLAUDE_SESSION = [
    {"type": "system", "subtype": "init", "cwd": "/workspace", "model": "claude-sonnet-5-5"},
    claude_assistant("msg_1", [{"type": "thinking", "thinking": "Look at the bot first."}]),
    claude_assistant(
        "msg_1", [{"type": "tool_use", "id": "tu_1", "name": "Bash", "input": {"command": "wc -l main.py"}}]
    ),
    claude_tool_result("tu_1", "99 main.py"),
    claude_assistant("msg_2", [{"type": "text", "text": "I'll write a flood-fill bot."}]),
    claude_assistant(
        "msg_2",
        [{"type": "tool_use", "id": "tu_2", "name": "Edit", "input": {"file_path": "main.py", "old_string": "a"}}],
    ),
    claude_tool_result("tu_2", [{"type": "text", "text": "The file main.py has been updated."}]),
    {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "total_cost_usd": 0.104,
        "usage": {
            "input_tokens": 8,
            "cache_creation_input_tokens": 33452,
            "cache_read_input_tokens": 32114,
            "output_tokens": 1717,
        },
    },
]


class TestClaudeTranscript:
    def test_session_becomes_trajectory(self):
        t = ClaudeTranscript("the prompt")
        for event in CLAUDE_SESSION:
            t.feed(event)
        roles = [m["role"] for m in t.messages]
        assert roles == ["user", "assistant", "assistant", "tool", "assistant", "assistant", "tool"]
        assert t.messages[0]["content"] == "the prompt"
        assert t.messages[1]["content"] == "(reasoning) Look at the bot first."
        # Bash steps show their command; other tools show name + input
        assert t.messages[2]["extra"]["actions"] == [{"command": "wc -l main.py"}]
        assert t.messages[5]["extra"]["actions"][0]["command"].startswith("Edit: {")
        assert t.messages[3]["content"] == "99 main.py"
        assert t.messages[6]["content"] == "The file main.py has been updated."
        assert t.steps == 2
        # The result event has the session totals
        assert t.ended and not t.limit_hit
        assert t.cost == pytest.approx(0.104)
        assert t.tokens == {"in": 8 + 33452 + 32114, "cached": 32114, "cache_write": 33452, "out": 1717}

    def test_streamed_usage_counts_each_message_once(self):
        """A message streams once per content block, each event repeating its usage."""
        t = ClaudeTranscript("p")
        for event in CLAUDE_SESSION[1:5]:
            t.feed(event)
        assert t.tokens == {"in": 2 * 152, "cached": 100, "cache_write": 200, "out": 20}

    def test_max_turns_is_a_limit(self):
        t = ClaudeTranscript("p")
        t.feed({"type": "result", "subtype": "error_max_turns", "is_error": True})
        assert t.limit_hit

    def test_error_result_is_recorded(self):
        t = ClaudeTranscript("p")
        t.feed({"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "API Error: 401"})
        assert t.messages[-1] == {"role": "tool", "content": "error: API Error: 401", "extra": t.messages[-1]["extra"]}
        assert not t.limit_hit

    def test_finish_reads_final_usage_from_session_files(self, tmp_path):
        """When the session is stopped there is no result event: totals come from the session transcript."""
        t = ClaudeTranscript("p")
        t.feed(CLAUDE_SESSION[1])
        session = tmp_path / "-workspace" / "abc.jsonl"
        session.parent.mkdir()
        lines = [
            {"type": "user", "message": {"role": "user", "content": "p"}},
            {
                "message": {
                    "id": "msg_1",
                    "usage": {"input_tokens": 2, "cache_read_input_tokens": 50, "output_tokens": 300},
                }
            },
            {
                "message": {
                    "id": "msg_2",
                    "usage": {"input_tokens": 3, "cache_read_input_tokens": 60, "output_tokens": 400},
                }
            },
        ]
        session.write_text("\n".join(json.dumps(line) for line in lines) + "\nnot json\n")
        t.finish(tmp_path)
        assert t.tokens == {"in": 115, "cached": 110, "cache_write": 0, "out": 700}

    def test_finish_keeps_result_totals(self, tmp_path):
        t = ClaudeTranscript("p")
        for event in CLAUDE_SESSION:
            t.feed(event)
        before = dict(t.tokens)
        t.finish(tmp_path)
        assert t.tokens == before


# --- Codex events ---


def codex_command(item_id: str, command: str, output: str | None = None, exit_code: int = 0) -> dict:
    item = {"id": item_id, "type": "command_execution", "command": command}
    if output is None:
        return {"type": "item.started", "item": {**item, "aggregated_output": "", "status": "in_progress"}}
    return {"type": "item.completed", "item": {**item, "aggregated_output": output, "exit_code": exit_code}}


CODEX_SESSION = [
    {"type": "thread.started", "thread_id": "t1"},
    {"type": "turn.started"},
    {"type": "item.completed", "item": {"id": "item_0", "type": "agent_message", "text": "I'll inspect the bot."}},
    codex_command("item_1", "/bin/bash -lc 'ls -la'"),
    codex_command("item_2", '/bin/bash -lc "python -m unittest tools.test_bot"'),
    # Outputs can arrive out of order: codex runs long commands in the background
    codex_command("item_2", '/bin/bash -lc "python -m unittest tools.test_bot"', "OK", 0),
    codex_command("item_1", "/bin/bash -lc 'ls -la'", "total 44", 0),
    {"type": "item.started", "item": {"id": "item_3", "type": "file_change", "changes": [], "status": "in_progress"}},
    {
        "type": "item.completed",
        "item": {
            "id": "item_3",
            "type": "file_change",
            "changes": [{"path": "/workspace/main.py", "kind": "update"}],
            "status": "completed",
        },
    },
    {"type": "item.completed", "item": {"id": "item_4", "type": "reasoning", "text": "Done."}},
    {
        "type": "turn.completed",
        "usage": {
            "input_tokens": 1000,
            "cached_input_tokens": 900,
            "cache_write_input_tokens": 50,
            "output_tokens": 70,
        },
    },
]


class TestCodexTranscript:
    def test_session_becomes_trajectory(self):
        t = CodexTranscript("the prompt")
        for event in CODEX_SESSION:
            t.feed(event)
        summary = [(m["role"], m["content"], (m["extra"].get("actions") or [{}])[0].get("command")) for m in t.messages]
        assert summary == [
            ("user", "the prompt", None),
            ("assistant", "I'll inspect the bot.", None),
            ("assistant", "", "ls -la"),  # the bash -lc wrapper is removed
            ("tool", "total 44", None),  # each output right after its own step
            ("assistant", "", "python -m unittest tools.test_bot"),
            ("tool", "OK", None),
            ("assistant", "", "apply_patch update:/workspace/main.py"),
            ("tool", "completed", None),
            ("assistant", "(reasoning) Done.", None),
        ]
        assert t.steps == 3
        assert t.cost is None
        assert t.tokens == {"in": 1000, "cached": 900, "cache_write": 50, "out": 70}

    def test_errors_are_recorded(self):
        t = CodexTranscript("p")
        t.feed({"type": "turn.failed", "error": {"message": "stream disconnected"}})
        t.feed({"type": "error", "message": "unexpected status 401"})
        assert [m["content"] for m in t.messages[1:]] == ["error: stream disconnected", "error: unexpected status 401"]

    def test_finish_reads_running_totals_from_rollout(self, tmp_path):
        """`turn.completed` never arrives when codex is stopped mid-turn; the rollout file has running totals."""
        rollout = tmp_path / "2026" / "12" / "15" / "rollout-2026-12-15T07-52-47-t1.jsonl"
        rollout.parent.mkdir(parents=True)
        totals = [
            {"input_tokens": 10, "cached_input_tokens": 5, "output_tokens": 1},
            {"input_tokens": 30, "cached_input_tokens": 20, "output_tokens": 4},
        ]
        lines = [{"type": "session_meta", "payload": {"id": "t1"}}] + [
            {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": u}}} for u in totals
        ]
        rollout.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
        t = CodexTranscript("p")
        t.finish(tmp_path)
        assert t.tokens == {"in": 30, "cached": 20, "cache_write": 0, "out": 4}


# --- config, credentials, command lines ---


class TestConfig:
    def test_layers_defaults_config_and_profile(self, tmp_path, monkeypatch):
        profile = tmp_path / "claude.yaml"
        profile.write_text("pass_env: []\nallowed_hosts: ['*.gateway.example.com:443']\nenv: {GATEWAY: 'on'}\n")
        monkeypatch.setenv("CODECLASH_AGENT_PROFILES", str(tmp_path))
        agent = ClaudeCode.__new__(ClaudeCode)
        merged, used = agent._load_config({"model": "claude-x", "env": {"EXTRA": "1"}})
        assert used == str(profile)
        assert merged["model"] == "claude-x"
        assert merged["pass_env"] == []
        assert merged["allowed_hosts"] == ["*.gateway.example.com:443"]
        assert merged["disallowed_tools"] == ClaudeCode.defaults["disallowed_tools"]
        # env dictionaries are merged across all layers
        assert merged["env"]["IS_SANDBOX"] == "1"
        assert merged["env"]["EXTRA"] == "1"
        assert merged["env"]["GATEWAY"] == "on"

    def test_no_profile(self, monkeypatch):
        monkeypatch.delenv("CODECLASH_AGENT_PROFILES", raising=False)
        merged, used = Codex.__new__(Codex)._load_config({"model": "gpt-x"})
        assert used is None
        assert merged["allowed_hosts"] == ["api.openai.com:443"]

    def test_pass_env(self, monkeypatch):
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
        agent = make_agent(ClaudeCode)
        assert agent._pass_env() is None  # none of the keys is set: refuse to start
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
        assert agent._pass_env() == {"ANTHROPIC_API_KEY": "sk-test"}
        assert agent.env()["ANTHROPIC_API_KEY"] == "sk-test"
        assert agent.env()["CLAUDE_CONFIG_DIR"] == "/opt/codeclash-cli/claude-home"
        assert make_agent(ClaudeCode, {"pass_env": []})._pass_env() == {}  # e.g. certificate auth via a profile

    def test_codex_accepts_openai_api_key(self, monkeypatch):
        monkeypatch.delenv("CODEX_API_KEY", raising=False)
        monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
        env = make_agent(Codex).env()
        assert env["OPENAI_API_KEY"] == env["CODEX_API_KEY"] == "sk-openai"
        assert "CODEX_API_KEY" not in make_agent(Codex, {"pass_env": [], "env": {"OPENAI_API_KEY": "x"}}).env()

    def test_claude_command(self):
        argv = make_agent(ClaudeCode, {"model": "claude-x", "effort": "high", "max_turns": 40}).command()
        assert argv[0] == "/opt/codeclash-cli/bin/claude"
        assert argv[argv.index("--model") + 1] == "claude-x"
        assert argv[argv.index("--effort") + 1] == "high"
        assert argv[argv.index("--max-turns") + 1] == "40"
        assert "WebSearch" in argv[argv.index("--disallowedTools") + 1]
        assert "--effort" not in make_agent(ClaudeCode, {"model": "claude-x"}).command()

    def test_codex_command(self):
        argv = make_agent(Codex, {"model": "gpt-x", "effort": "medium"}).command()
        assert "/opt/codeclash-cli/bin/codex" in argv
        assert argv[argv.index("--model") + 1] == "gpt-x"
        assert 'web_search="disabled"' in argv
        assert 'model_reasoning_effort="medium"' in argv
        assert argv[-1] == "-"  # prompt on stdin


class TestPromptConfig:
    def test_default_prompt_renders(self):
        cli = yaml.safe_load((CONFIG_DIR / "cli" / "default.yaml").read_text())
        prompt = Template(cli["instance_template"]).render(
            game_description="Play BattleSnake.", working_dir="/workspace", time_limit_minutes=30, max_turns=None
        )
        assert "Play BattleSnake." in prompt
        assert "limit of 30 minutes." in prompt
        assert "no internet access" in prompt
        assert "COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT" not in prompt  # mini's submit command

    def test_example_config_resolves(self):
        """Regression: an include tag in a comment of cli/default.yaml once made include resolution loop forever."""
        text = (CONFIG_DIR / "test" / "battlesnake_cli_agents.yaml").read_text()
        config = yaml.safe_load(resolve_includes(text, base_dir=CONFIG_DIR))
        assert [p["agent"] for p in config["players"]] == ["claude", "codex"]
        assert all(p["config"]["instance_template"] for p in config["players"])


# --- egress proxy ---


def connect_via(proxy: EgressProxy, target: str) -> tuple[str, socket.socket]:
    s = socket.create_connection((proxy.host, proxy.port), timeout=5)
    s.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
    return s.recv(200).split(b"\r\n")[0].decode(), s


@pytest.fixture
def echo_server():
    """A local TCP server that echoes what it receives (stands in for the model API)."""
    loop = asyncio.new_event_loop()
    ready = threading.Event()
    port = {}

    async def echo(reader, writer):
        while data := await reader.read(1024):
            writer.write(data)
            await writer.drain()
        writer.close()

    def serve():
        asyncio.set_event_loop(loop)
        server = loop.run_until_complete(asyncio.start_server(echo, "127.0.0.1", 0))
        port["port"] = server.sockets[0].getsockname()[1]
        ready.set()
        loop.run_forever()

    threading.Thread(target=serve, daemon=True).start()
    ready.wait(5)
    yield port["port"]
    loop.call_soon_threadsafe(loop.stop)


class TestEgressProxy:
    def test_allows(self, tmp_path):
        proxy = EgressProxy("127.0.0.1", ["api.anthropic.com:443", "*.gateway.example.com:443"], tmp_path / "log")
        try:
            assert proxy.allows("api.anthropic.com:443")
            assert proxy.allows("API.Anthropic.com:443")
            assert proxy.allows("model-a.gateway.example.com:443")
            assert not proxy.allows("api.anthropic.com:80")
            assert not proxy.allows("github.com:443")
            assert not proxy.allows("gateway.example.com.evil.com:443")
            assert not proxy.allows("api.anthropic.com@evil.com:443")
        finally:
            proxy.stop()

    def test_tunnels_allowed_and_refuses_others(self, tmp_path, echo_server):
        log = tmp_path / "egress.log"
        proxy = EgressProxy("127.0.0.1", [f"127.0.0.1:{echo_server}"], log)
        try:
            status, s = connect_via(proxy, "github.com:443")
            assert status == "HTTP/1.1 403 Forbidden"
            s.close()
            status, s = connect_via(proxy, f"127.0.0.1:{echo_server}")
            assert status == "HTTP/1.1 200 Connection Established"
            s.sendall(b"ping")
            assert s.recv(10) == b"ping"
            s.close()
        finally:
            proxy.stop()
        text = log.read_text()
        assert "refused CONNECT github.com:443" in text
        assert f"opened 127.0.0.1:{echo_server}" in text

    def test_plain_http_is_refused(self, tmp_path):
        proxy = EgressProxy("127.0.0.1", ["example.com:80"], tmp_path / "log")
        try:
            s = socket.create_connection((proxy.host, proxy.port), timeout=5)
            s.sendall(b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n")
            assert s.recv(200).startswith(b"HTTP/1.1 403")
            s.close()
        finally:
            proxy.stop()


# --- internet allow rules ---


class TestInternetAllowRules:
    def test_allow_rules_added_and_removed(self, monkeypatch):
        calls: list[list[str]] = []
        monkeypatch.setattr(internet_control, "_iptables", lambda env, args: calls.append(args))
        monkeypatch.setattr(internet_control, "_dns_servers", lambda env: {"10.0.0.2"})
        env = SimpleNamespace(container_id="abc123def456")

        internet_control.turn_off_internet(env, allow=[("172.17.0.1", 40000)])
        added = list(calls)
        assert ["-I", "OUTPUT", "-d", "172.17.0.1", "-p", "tcp", "--dport", "40000", "-j", "ACCEPT"] in added
        assert ["-I", "INPUT", "-s", "172.17.0.1", "-p", "tcp", "--sport", "40000", "-j", "ACCEPT"] in added

        calls.clear()
        internet_control.turn_on_internet(env)
        # every inserted rule is deleted again
        assert sorted(["-D", *a[1:]] for a in added) == sorted(calls)

    def test_without_allow_is_unchanged(self, monkeypatch):
        calls: list[list[str]] = []
        monkeypatch.setattr(internet_control, "_iptables", lambda env, args: calls.append(args))
        monkeypatch.setattr(internet_control, "_dns_servers", lambda env: set())
        internet_control.turn_off_internet(SimpleNamespace(container_id="abc123def456"))
        assert all("tcp" not in a or "53" in a for a in calls)
        assert len(calls) == 4  # two DROPs, two loopback ACCEPTs
        internet_control.turn_on_internet(SimpleNamespace(container_id="abc123def456"))


@pytest.mark.parametrize(("name", "attr"), [("claude", "ClaudeCode"), ("codex", "Codex")])
def test_cli_agents_are_registered(monkeypatch, name, attr):
    import codeclash.agents as agents

    class Stub:
        def __init__(self, config, environment, game_context):
            self.config = config

    monkeypatch.setattr(agents, attr, Stub)
    assert isinstance(agents.get_agent({"agent": name}, None, None), Stub)
