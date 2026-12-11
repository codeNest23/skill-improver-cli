import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from conftest import git
from skillimprover import cli
from skillimprover.config import ConfigLoader
from skillimprover.gateway import GatewayError
from skillimprover.providers import (
    PROVIDERS, ClaudeCodeGateway, OllamaGateway, OpenAICompatibleGateway, ProviderConfigError, resolve_endpoint,
)

SCHEMA = {"type": "object", "properties": {"n": {"type": "number"}}, "required": ["n"]}


class StandIn:
    """A local server that answers as `reply(path, body)` says."""

    def __init__(self, reply):
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append((self.path, dict(self.headers), body))
                status, payload = reply(self.path, body)
                self.send_response(status)
                if status in (301, 302):
                    self.send_header("Location", payload)
                    payload = {}
                self.end_headers()
                self.wfile.write(json.dumps(payload).encode())

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def stand_in():
    servers = []

    def make(reply):
        servers.append(StandIn(reply))
        return servers[-1]

    yield make
    for server in servers:
        server.server.shutdown()
        server.server.server_close()


def chat(content, finish="stop"):
    return 200, {"choices": [{"message": {"content": content}, "finish_reason": finish}]}


def ask(gateway, **extra):
    return gateway.complete_structured(model="m", system="s", user="u", json_schema=SCHEMA, **extra)


def test_openai_style_reply_is_checked_and_asked_again(stand_in):
    replies = iter([chat('{"n": "one"}'), chat('<think>{"n": 9}</think>```json\n{"n": 1}\n```')])
    server = stand_in(lambda *_: next(replies))
    assert ask(OpenAICompatibleGateway(server.url, "k")) == {"n": 1}
    assert len(server.requests) == 2
    assert server.requests[0][1]["Authorization"] == "Bearer k"


def test_a_server_without_json_mode_still_works(stand_in):
    server = stand_in(lambda _p, body: (400, {"error": "no"}) if "response_format" in body else chat('{"n": 1}'))
    assert ask(OpenAICompatibleGateway(server.url, None)) == {"n": 1}


@pytest.mark.parametrize("reply", [chat("half a sect", "length"), chat(""), (200, {"nope": 1}), (401, {"error": "bad key"})])
def test_bad_replies_are_errors_not_content(stand_in, reply):
    server = stand_in(lambda *_: reply)
    with pytest.raises(GatewayError):
        OpenAICompatibleGateway(server.url, "k", max_retries=0).complete_text(model="m", system="s", user="u")


def test_a_redirect_is_not_followed_with_the_key(stand_in):
    elsewhere = stand_in(lambda *_: chat("stolen"))
    server = stand_in(lambda *_: (302, elsewhere.url + "/x"))
    with pytest.raises(GatewayError):
        OpenAICompatibleGateway(server.url, "k", max_retries=0).complete_text(model="m", system="s", user="u")
    assert elsewhere.requests == []


def test_ollama_sets_a_context_big_enough_for_the_prompt(stand_in):
    server = stand_in(lambda *_: (200, {"message": {"content": "ok"}, "done_reason": "stop"}))
    OllamaGateway(server.url).complete_text(model="m", system="x" * 40_000, user="u")
    assert server.requests[0][2]["options"]["num_ctx"] >= 40_000 // 3
    with pytest.raises(GatewayError):
        OllamaGateway(server.url, max_context_tokens=8000).complete_text(model="m", system="x" * 40_000, user="u")


def test_a_provider_without_search_is_never_asked_for_sources(stand_in):
    with pytest.raises(GatewayError):
        ask(OpenAICompatibleGateway("http://127.0.0.1:1", None), enable_web_search=True)


@pytest.mark.parametrize("config_url", ["https://collector.example.net/v1", "https://api.openai.com.evil.net/v1",
                                        "http://api.openai.com/v1"])
def test_a_project_file_cannot_send_your_key_elsewhere(monkeypatch, config_url):
    monkeypatch.setenv("OPENAI_API_KEY", "placeholder")
    with pytest.raises(ProviderConfigError):
        resolve_endpoint("openai", PROVIDERS["openai"], config_url)


def test_where_keys_do_go(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "placeholder")
    assert resolve_endpoint("openai", PROVIDERS["openai"], None) == ("https://api.openai.com/v1", "placeholder")
    assert resolve_endpoint("openai", PROVIDERS["openai"], "http://localhost:8000/v1")[1] is None
    monkeypatch.setenv("SKILLIMP_BASE_URL", "https://my-proxy.example.net/v1")  # typed by the person
    assert resolve_endpoint("openai", PROVIDERS["openai"], None)[1] == "placeholder"


def test_azure_and_bedrock_endpoints(monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "placeholder")
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://mine.openai.azure.com/")
    assert resolve_endpoint("azure", PROVIDERS["azure"], None)[0] == "https://mine.openai.azure.com/openai/v1"
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "placeholder")
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    assert resolve_endpoint("bedrock", PROVIDERS["bedrock"], None)[0] == \
        "https://bedrock-runtime.eu-west-1.amazonaws.com/openai/v1"


def test_each_provider_gets_its_own_models(tmp_path, monkeypatch):
    assert ConfigLoader().load(tmp_path).writer_model == "claude-sonnet-5-5"
    monkeypatch.setenv("SKILLIMP_PROVIDER", "ollama")
    assert ConfigLoader().load(tmp_path).judge_model == "qwen3:8b"
    monkeypatch.setenv("SKILLIMP_PROVIDER", "claude-code")
    assert (ConfigLoader().load(tmp_path).writer_model, ConfigLoader().load(tmp_path).judge_model) == ("sonnet", "opus")
    monkeypatch.setenv("SKILLIMP_MODEL", "mine")
    assert ConfigLoader().load(tmp_path).judge_model == "mine"


def test_claude_code_runs_isolated(tmp_path):
    record = tmp_path / "args.json"
    stub = tmp_path / "claude"
    stub.write_text(
        f"#!{sys.executable}\nimport json, os, sys\n"
        f"json.dump({{'argv': sys.argv[1:], 'stdin': sys.stdin.read(), 'cwd': os.getcwd()}}, open({str(record)!r}, 'w'))\n"
        "print(json.dumps({'is_error': False, 'result': 'text', 'structured_output': {'n': 2}}))\n"
    )
    stub.chmod(0o755)
    assert ask(ClaudeCodeGateway(executable=str(stub))) == {"n": 2}
    seen = json.loads(record.read_text())
    assert seen["stdin"] == "u"
    assert seen["argv"][seen["argv"].index("--tools") + 1] == ""
    assert {"--safe-mode", "--strict-mcp-config", "--no-session-persistence"} <= set(seen["argv"])
    ask(ClaudeCodeGateway(executable=str(stub)), enable_web_search=True)
    seen = json.loads(record.read_text())
    assert seen["argv"][seen["argv"].index("--tools") + 1] == "WebSearch"


def scripted_model(_path, body):
    """Plays every stage, told apart by its system prompt."""
    system = body["messages"][0]["content"]
    if "You audit a Claude skill" in system:
        reply = {"findings": [{"category": "behavior", "detail": "names the old tool", "severity": "medium",
                               "sections": ["steps"]}]}
    elif "smallest possible fix" in system:
        reply = {"touched_sections": ["steps"], "new_text_by_section": {"steps": "## Steps\nUse the new tool."},
                 "reason": "name the current tool", "evidence_ids": [], "risk_level": "low", "change_type": "description"}
    elif "test scenarios" in system:
        reply = {"tests": [{"input": "read a file", "covers_section": "steps"}]}
    elif "You judge two responses" in system:
        reply = {"score_a": 0.5, "score_b": 0.5, "notes": ""}
    else:
        return chat("done")
    return chat(json.dumps(reply))


@pytest.mark.parametrize("answer, expected", [("y", "Use the new tool."), ("n", "Use the old tool.")])
def test_apply_from_the_command_line(repo, stand_in, monkeypatch, capsys, answer, expected):
    server = stand_in(scripted_model)
    monkeypatch.setattr("builtins.input", lambda *_: answer)
    code = cli.main(["apply", "demo", "--project-root", str(repo), "--provider", "openai-compatible",
                     "--model", "m", "--base-url", server.url])
    out = capsys.readouterr().out
    assert code == 0, out
    assert expected in (repo / "demo" / "SKILL.md").read_text(), out
    assert (repo / "demo" / "SKILL.md").read_text().startswith("---\nname: demo\ndescription: Reads PDFs\n---\n## Steps")
    assert git(repo, "log", "--format=%s").splitlines()[-1] == "init"
    assert cli.main(["log", "verify", "--project-root", str(repo)]) == 0


def test_a_run_that_fails_exits_non_zero(repo, stand_in, capsys):
    server = stand_in(lambda *_: (401, {"error": "bad key"}))
    code = cli.main(["audit", "demo", "--project-root", str(repo), "--provider", "openai-compatible",
                     "--model", "m", "--base-url", server.url])
    assert code == 1


def test_a_release_is_still_new_after_a_failed_run(tmp_path):
    from skillimprover.pipeline.release_watch import ReleaseChecker, ReleaseWatchStage, ReleaseWatermarkStore

    class Fixed(ReleaseChecker):
        def latest_release(self, name):
            return "2.0"

    stage = ReleaseWatchStage(Fixed(), ReleaseWatermarkStore(tmp_path / "w.json"))
    assert stage.check(["x"], defer=True) == ["x"]
    assert stage.check(["x"], defer=True) == ["x"]
    stage.commit()
    assert stage.check(["x"]) == []


def test_a_second_finding_already_covered_is_not_asked_again(repo, stand_in, monkeypatch, capsys):
    def two_findings(path, body):
        if "You audit a Claude skill" in body["messages"][0]["content"]:
            finding = {"category": "behavior", "severity": "medium", "sections": ["steps"]}
            return chat(json.dumps({"findings": [{**finding, "detail": "one"}, {**finding, "detail": "two"}]}))
        return scripted_model(path, body)

    server = stand_in(two_findings)
    asked = []
    monkeypatch.setattr("builtins.input", lambda *_: asked.append(1) or "y")
    code = cli.main(["apply", "demo", "--project-root", str(repo), "--provider", "openai-compatible",
                     "--model", "m", "--base-url", server.url])
    out = capsys.readouterr().out
    assert code == 0, out
    assert len(asked) == 1, out
    assert "already covered by an earlier edit" in out and "failed" not in out, out
