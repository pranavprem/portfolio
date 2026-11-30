"""The static export used for GitHub Pages: complete, relative, and still locked down."""

import re
import subprocess
import sys
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest
from playwright.sync_api import expect

from app.content import build_asset_inventory


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *_args):
        pass


def run_export(project_root, destination):
    # A subprocess keeps the exporter's environment changes out of the test process.
    return subprocess.run(  # noqa: S603
        [sys.executable, str(project_root / "tools/export_static.py"), str(destination)],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


@pytest.fixture(scope="module")
def exported(tmp_path_factory, project_root):
    site = tmp_path_factory.mktemp("pages")
    result = run_export(project_root, site / "portfolio")
    assert result.returncode == 0, result.stderr
    return site


def test_export_contains_only_the_page_and_the_approved_assets(exported, client):
    root = exported / "portfolio"
    files = {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}
    assert files == {"index.html", ".nojekyll"} | {
        "static/" + name for name in build_asset_inventory()
    }
    assert not any(name.lower().endswith((".pdf", ".env", ".py", ".json")) for name in files)
    html = (root / "index.html").read_text(encoding="utf-8")
    # Works under a sub-path: nothing points at the host root.
    assert not re.search(r'\b(?:href|src)="/', html)
    assert len(re.findall(r'\b(?:href|src)="static/', html)) >= 15
    assert 'href="https://pranavprem.com/"' in html
    # Same prose as the app serves, apart from the two documented adjustments.
    served = client.get("/").get_data(as_text=True)
    restored = re.sub(r'\b(href|src)="static/', r'\1="/static/', html)
    restored = re.sub(r'\n    <meta http-equiv="Content-Security-Policy"[^>]*/>', "", restored)
    assert restored == served


def test_export_carries_the_policy_in_a_meta_tag(exported, client):
    html = (exported / "portfolio/index.html").read_text(encoding="utf-8")
    tag = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]*)" />', html)
    assert tag is not None
    header = client.get("/").headers["Content-Security-Policy"]
    expected = [part for part in header.split("; ") if not part.startswith("frame-ancestors")]
    assert tag[1].split("; ") == expected
    assert "script-src 'self'" in tag[1] and "default-src 'none'" in tag[1]
    assert html.index("Content-Security-Policy") < html.index("<script")


def test_export_refuses_to_overwrite_a_populated_directory(tmp_path, project_root):
    (tmp_path / "keep.txt").write_text("mine", encoding="utf-8")
    result = run_export(project_root, tmp_path)
    assert result.returncode != 0
    assert "not an empty directory" in result.stderr
    assert (tmp_path / "keep.txt").read_text(encoding="utf-8") == "mine"
    assert not (tmp_path / "index.html").exists()


@pytest.mark.browser
def test_exported_site_runs_under_a_sub_path(page, exported):
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(exported)))
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    problems, requests = [], []
    page.on("pageerror", lambda error: problems.append(str(error)))
    page.on(
        "console",
        lambda message: problems.append(message.text) if message.type == "error" else None,
    )
    page.on("response", lambda response: requests.append((response.status, response.url)))
    page.add_init_script("""window.testCspViolations = [];
      document.addEventListener('securitypolicyviolation', event => {
        window.testCspViolations.push(event.violatedDirective);
      });""")
    try:
        base = f"http://127.0.0.1:{server.server_port}/portfolio/"
        page.goto(base)
        expect(page.locator("html")).to_have_class("is-world")
        page.evaluate("document.getElementById('moment-college-unlocked').scrollIntoView()")
        expect(page.locator("#stage")).to_have_attribute("data-stop", "college-unlocked")
        page.evaluate("document.fonts.ready")
        assert page.evaluate("document.fonts.check('600 24px Pixelify Sans')")
        # The meta policy is enforced: an injected inline script must not run.
        page.evaluate("""() => {
          const script = document.createElement('script');
          script.textContent = 'window.injected = true';
          document.head.append(script);
        }""")
        assert page.evaluate("window.injected") is None
        assert page.evaluate("window.testCspViolations") == ["script-src-elem"]
        assert all(status == 200 and url.startswith(base) for status, url in requests), requests
        # The only complaint allowed is each engine reporting that deliberate block.
        blocked = re.compile(r"Content[ -]Security[ -]Policy")
        assert [text for text in problems if not blocked.search(text)] == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
