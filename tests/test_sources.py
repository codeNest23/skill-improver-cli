"""The tool opens cited pages itself: what an edit introduces has to be on one of them."""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from test_hardening import blockers
from conftest import FakeGateway
from skillimprover import sources
from skillimprover.adapters.skill_md import SkillMdAdapter
from skillimprover.config import ConfigLoader
from skillimprover.models import Evidence, Finding, FindingCategory, MemoryContext
from skillimprover.pipeline.policy import policy_hash
from skillimprover.pipeline.propose import ProposeStage
from skillimprover.redaction import redact

GUIDE = "<html><script>x='@beta'</script><p>Run <span>npx @scope/codemod</span><span>@latest</span> v1-to-v2 . Use pypdf 4.0.2 and --json.</p></html>"


def edit(tmp_path, old, new, page=GUIDE, kind="technique_update"):
    (tmp_path / "s").mkdir(exist_ok=True)
    (tmp_path / "s" / "SKILL.md").write_text(
        f"---\nname: s\ndescription: d\ndependencies:\n  libraries: [{{name: pypdf}}]\n---\n## A\n{old}\n")
    reply = {"touched_sections": ["a"], "new_text_by_section": {"a": f"## A\n{new}"}, "reason": "r",
             "evidence_ids": [0], "risk_level": "low", "change_type": kind}
    reader = (lambda url: None) if page is None else (lambda url: sources.visible_text(page))
    stage = ProposeStage(FakeGateway(lambda **kw: reply), model="m", max_diff_lines=40,
                         max_diff_lines_structural=150, section_scope_slack_lines=2, page_reader=reader)
    return stage.propose(SkillMdAdapter().read(tmp_path / "s"), Finding(FindingCategory.DRIFT, "d", "low", ["a"]),
                         [Evidence("https://a.example/guide", "t", "the guide says so", "official_docs", "h")],
                         memory=MemoryContext.empty())


def test_the_wrong_tag_from_the_field_test_is_caught(tmp_path):
    diff = edit(tmp_path, "Run `npx @scope/codemod@latest v1-to-v2 .`", "Run `npx @scope/codemod@beta v1-to-v2 .`")
    assert diff.source_check == "missing"
    assert any("@scope/codemod@beta" in flag and "none of the cited pages" in flag for flag in diff.risk_flags)


def test_what_the_page_does_say_passes(tmp_path):
    diff = edit(tmp_path, "List with `--format`.", "List with `--json`.")
    assert diff.source_check == "confirmed"
    assert not any("cited pages" in flag for flag in diff.risk_flags)


def test_a_version_is_only_applied_unattended_if_a_page_has_it(tmp_path):
    good = edit(tmp_path, "Needs pypdf>=3.1 here.", "Needs pypdf>=4.0.2 here.", kind="dependency_version")
    assert blockers(good) == []
    for diff in (
        edit(tmp_path, "Needs pypdf>=3.1 here.", "Needs pypdf>=9.9.9 here.", kind="dependency_version"),
        edit(tmp_path, "Needs pypdf>=3.1 here.", "Needs pypdf>=4.0.2 here.", page=None, kind="dependency_version"),
    ):
        assert blockers(diff)


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/x", "http://localhost/x", "http://10.0.0.5/x", "http://169.254.169.254/latest/",
    "http://[::1]/x", "http://[::ffff:127.0.0.1]/x", "file:///etc/hosts", "ftp://a.example/x",
    "https://user@a.example/x", "https://a.example/x?data=private", "https://a.example:8443/x",
    "https://a.example/" + "x" * 400,
])
def test_the_fetcher_refuses_what_a_page_url_should_not_be(url):
    assert sources.read_page(url) is None


class Page(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(302 if self.path == "/away" else 200)
        if self.path == "/away":
            self.send_header("Location", "http://10.0.0.1/secret")
        self.send_header("Content-Type", "image/png" if self.path == "/img" else "text/html")
        self.end_headers()
        self.wfile.write(b"<p>hello</p>")

    def log_message(self, *_):
        pass


def test_fetching_reads_text_and_rechecks_redirects(monkeypatch):
    server = ThreadingHTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    # Only this test may reach the stand-in on its own port.
    monkeypatch.setattr(sources, "_allowed_address", lambda ip: ip == "127.0.0.1")
    monkeypatch.setattr(sources, "_PORTS", {"http": server.server_port, "https": 443})
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        assert "hello" in sources.read_page(f"{base}/ok")
        assert sources.read_page(f"{base}/away") is None
        assert sources.read_page(f"{base}/img") is None
    finally:
        server.shutdown()
        server.server_close()


def test_an_endpoint_typed_for_one_run_counts_as_policy_drift(tmp_path, monkeypatch):
    before = policy_hash(ConfigLoader().load(tmp_path).raw)
    monkeypatch.setenv("SKILLIMP_BASE_URL", "https://elsewhere.example/v1")
    assert policy_hash(ConfigLoader().load(tmp_path).raw) != before


@pytest.mark.parametrize("text", ["secret=os.environ['X']", "token: ${MY_TOKEN_NAME}", "api_key=process.env.API_KEY"])
def test_reading_a_secret_from_the_environment_is_not_a_secret(text):
    assert redact(text) == text
