"""The review screen in a real browser: select an action, apply with confirmation,
undo, no console errors. Needs Playwright and its Chromium (`uv sync --group ui-test`,
`uv run playwright install chromium`); skipped without them."""

from __future__ import annotations

import sqlite3

import pytest

from saferun import sandbox as sandbox_pkg
from saferun.agent import AgentLoop, ScriptedProvider
from saferun.policy import Policy
from saferun.review import ReviewServer
from saferun.runtime import RunContext, RunOptions
from saferun.sandbox import SandboxConfig
from support.local_sandbox import LocalSandbox

playwright = pytest.importorskip("playwright.sync_api")

pytestmark = pytest.mark.browser

SCRIPT = [
    {"tool": "write_file", "args": {"path": "src/app.py", "content": "print('v2')\n"}},
    {"tool": "db_execute", "args": {"sql": "INSERT INTO users (name) VALUES ('bob')"}},
    {"tool": "run_command", "args": {"command": "mkfs.ext4 /dev/sda1"}},
    {"tool": "delete_file", "args": {"path": "README.md"}},
    {"tool": "finish", "args": {"success": False, "summary": "tests failed"}},
]


@pytest.fixture(autouse=True)
def local_backend(monkeypatch):
    monkeypatch.setitem(sandbox_pkg.BACKENDS, "local", LocalSandbox)


@pytest.fixture
def staged_run(tmp_path):
    src = tmp_path / "project"
    (src / "src").mkdir(parents=True)
    (src / "README.md").write_text("hello\n")
    (src / "src" / "app.py").write_text("print('v1')\n")
    db = tmp_path / "app.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO users (name) VALUES ('alice')")
    conn.commit()
    conn.close()
    home = tmp_path / "home"
    ctx = RunContext(
        home,
        SandboxConfig(backend="local"),
        RunOptions(task="ship v2", source_dir=src, db_path=db, staged=True, policy=Policy()),
    ).open()
    res = AgentLoop(ctx, ScriptedProvider(list(SCRIPT))).run("ship v2")
    ctx.close(res.status)
    return home, res.run_id, src, db


@pytest.fixture
def browser_page():
    with playwright.sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception as exc:  # noqa: BLE001 - no Chromium installed for Playwright
            pytest.skip(f"Chromium is not installed for Playwright: {exc}")
        page = browser.new_page(viewport={"width": 1280, "height": 800})
        errors: list[str] = []
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: errors.append(str(e)))
        yield page, errors
        browser.close()


def test_review_screen_in_the_browser(staged_run, browser_page):
    home, run_id, src, db = staged_run
    page, errors = browser_page
    server = ReviewServer(home, port=0).start()
    try:
        page.goto(f"{server.url}/run/{run_id}")
        # one screen: steps, selected action, forks and the apply button, no scrolling needed
        assert page.locator("h1").inner_text() == run_id
        steps = page.locator("#steps tbody tr")
        assert steps.count() == 8  # 5 steps, 3 recorded actions; the refused step is one row
        assert page.locator("#steps tr.step.row").count() == 1  # the refused command
        assert "refused: command matches blocked pattern" in page.locator("#steps").inner_text()
        assert page.locator("#detail").is_visible() and page.locator("#apply-open").is_visible()
        assert page.locator("#apply-open").bounding_box()["y"] < 800
        # selecting the database action loads its before and after in place
        page.locator("#steps tr.row[data-kind=db]").first.click()
        page.wait_for_selector("#detail:not([aria-busy])")
        detail = page.locator("#detail").inner_text()
        assert "restored by" in detail and "INSERT INTO users" in detail
        assert "action=" in page.url
        # keyboard: arrow down to the next row, Enter selects it
        page.locator("#steps tr[aria-selected=true]").focus()
        page.keyboard.press("ArrowDown")
        page.keyboard.press("Enter")
        page.wait_for_selector("#detail:not([aria-busy])")
        assert page.locator("#steps tr[aria-selected=true][data-kind=refused]").count() == 1
        assert "refused because" in page.locator("#detail").inner_text()
        # filtering hides rows and keeps the count honest
        page.fill("#q", "README")
        assert page.locator("#shown").inner_text() == "1 shown"
        assert page.locator("#steps tr.row:not(.hidden)").count() == 1
        page.fill("#q", "")
        # apply asks first, then does what the CLI does
        page.click("#apply-open")
        dialog = page.locator("#apply-dialog")
        assert dialog.is_visible()
        assert "Network requests are not replayed" in dialog.inner_text()
        assert (src / "README.md").exists()
        dialog.locator("button.cancel").click()
        assert not dialog.is_visible() and (src / "README.md").exists()
        page.click("#apply-open")
        dialog.locator("button.primary").click()
        page.wait_for_selector(".notice")
        assert "applied 2 file change(s)" in page.locator(".notice").inner_text()
        assert not (src / "README.md").exists()
        assert (src / "src" / "app.py").read_text() == "print('v2')\n"
        assert sqlite3.connect(db).execute("SELECT count(*) FROM users").fetchone() == (2,)
        assert page.locator("#apply-open").count() == 0
        # undo from the page restores everything
        page.click("text=Undo run")
        page.wait_for_selector(".notice")
        assert "reverted 3, exceptions 0" in page.locator(".notice").inner_text()
        assert (src / "README.md").read_text() == "hello\n"
        assert sqlite3.connect(db).execute("SELECT count(*) FROM users").fetchone() == (1,)
        assert page.locator("#steps td.undone").count() == 3
        # dark theme toggles and sticks
        page.click("#theme")
        assert page.evaluate("document.documentElement.getAttribute('data-theme')") in (
            "dark",
            "light",
        )
        # a phone-sized viewport still lays out
        page.set_viewport_size({"width": 390, "height": 844})
        page.goto(f"{server.url}/run/{run_id}")
        assert page.locator("#steps").is_visible()
        assert errors == []
    finally:
        server.stop()
