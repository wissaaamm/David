"""Opt-in browser smoke test. Uses temporary state and simulated providers only."""

from contextlib import closing
import os
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import uvicorn

from dashboard import server
from evaluate import evaluate_repos as evaluation
from tests.test_pipeline import READY, USAGE


@unittest.skipUnless(os.getenv("DAVID_BROWSER_TEST") == "1", "requires Playwright and Chrome")
class BrowserTests(unittest.TestCase):
    def test_local_workflow(self):
        from playwright.sync_api import sync_playwright, expect

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (root / "data").mkdir()
        (root / "data/contributers.md").write_text("alice")
        (root / "repos.md").write_text("https://github.com/org/app")
        directory = root / "workspace/evaluation"
        directory.mkdir(parents=True)
        with closing(evaluation.open_state(directory / "state.sqlite3")) as db, db:
            for name in ("org/app", "org/other"):
                evaluation.store_evaluation(db, name, True, "", [READY])
        hold = threading.Event()

        async def solve(root, args, repo, report, journal):
            folder = root / "workspace/engineering" / ("run-" + str(journal.job))
            folder.mkdir(parents=True)
            journal.artifacts(folder)
            journal.begin("engineering", 1, [repo])
            hold.wait(30)
            journal.finish({}, USAGE)
            result = folder / "changes.patch"
            result.write_text("+<img src=x onerror=alert(1)>")
            return result

        self.enterContext(patch("david.github_client"))
        self.enterContext(patch("david.eligibility", return_value=None))
        self.enterContext(patch("david.engineer", side_effect=solve))
        self.enterContext(patch("dashboard.server.models", return_value=[
            dict(family="gemini-4-hydrogen", id="gemini-4-hydrogen-low", effort="low")]))
        self.enterContext(patch("dashboard.server.diagnostics", return_value={
            "checks": {"Docker": True}, "ready": 2, "pending": 1, "images": {"python": True}}))
        sock = self.enterContext(socket.socket())
        sock.bind((server.HOST, 0))
        port = sock.getsockname()[1]
        origin = f"http://{server.HOST}:{port}"
        self.enterContext(patch.object(server, "PORT", port))
        self.enterContext(patch.object(server, "ORIGIN", origin))
        instance = uvicorn.Server(uvicorn.Config(server.application(root), log_level="error"))
        thread = threading.Thread(target=instance.run, kwargs={"sockets": [sock]})
        thread.start()
        self.addCleanup(thread.join, 10)
        self.addCleanup(setattr, instance, "should_exit", True)
        self.addCleanup(hold.set)
        for _ in range(100):
            if instance.started:
                break
            time.sleep(.05)
        self.assertTrue(instance.started)
        engine = self.enterContext(sync_playwright())
        browser = engine.chromium.launch(channel="chrome", headless=True)
        self.addCleanup(browser.close)
        page = browser.new_page(viewport={"width": 1440, "height": 950})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.set_default_timeout(8000)
        page.goto(origin)
        page.get_by_role("button", name="Run settings").click()
        page.locator("#setup").wait_for()
        page.get_by_label("Patch target").fill("10")
        expect(page.locator("#budget")).to_contain_text("2,000,000")
        for width in (1440, 390):
            page.set_viewport_size({"width": width, "height": 950})
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
            if os.getenv("DAVID_CAPTURE"):
                page.screenshot(path=f"workspace/dashboard-{width}.png", full_page=True)
        page.set_viewport_size({"width": 1440, "height": 950})
        page.get_by_label("Patch target").fill("2")
        page.get_by_label("Discover new repositories").uncheck()
        page.get_by_label("Expand the contributor list").uncheck()
        page.locator("#preview").click()
        page.locator("#checks .READY").wait_for()
        page.get_by_role("button", name="Save settings").click()
        page.get_by_role("button", name="Run", exact=True).click()
        expect(page.locator(".now")).to_have_text("Engineering", timeout=8000)
        page.reload()
        page.get_by_role("button", name="Pause", exact=True).click()
        page.get_by_text("Pausing…").wait_for()
        hold.set()
        page.get_by_role("button", name="Resume").click()
        page.locator(".batch .badge.COMPLETED").wait_for()
        for name in ("Repositories", "Pull requests", "Dashboard"):
            page.locator("nav").get_by_text(name).click()
            expect(page.locator("h1")).to_have_text(name)
        page.get_by_role("button", name="All patches", exact=False).click()
        page.get_by_text("Inspect", exact=True).first.click()
        expect(page.locator(".diff")).to_contain_text("<img")
        self.assertEqual(page.locator(".diff img").count(), 0)
        self.assertEqual(errors, [])
