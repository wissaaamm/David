"""Loopback-only dashboard for a single, durable David worker."""

import asyncio
from contextlib import asynccontextmanager
from http.client import HTTPConnection, HTTPException as HTTPProtocolError
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import threading
from typing import Literal
import webbrowser

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
import uvicorn

import david
from dashboard import actions, data
from discovery.find_repos import exclusive_update, github_login
from engineering import agent, offline, postgres, sandbox
from engineering.providers import select_model
from orchestration.runs import Options
from orchestration.state import state


UNIVERSAL = os.name == "nt"
HOST = "127.0.0.1"
PORT = 8765
ORIGIN = f"http://{HOST}:{PORT}"
STATIC = Path(__file__).with_name("static")


def succeeds(*command):
    try:
        return subprocess.run(command, capture_output=True, timeout=12, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def environment(root, options):
    checks = {}
    try:
        checks["GitHub"] = bool(os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
                                or github_login("gh"))
    except OSError:
        checks["GitHub CLI or connection"] = False
    checks["Git"] = bool(shutil.which("git"))
    checks["Codex login"] = succeeds("codex", "login", "status")
    catalog = data.catalog()
    for role in ("evaluation", "review"):
        name = getattr(options, role + "_model") or catalog["default"]
        checks[role.capitalize() + " model"] = bool(name and (not catalog["models"] or name in catalog["models"]))
    if UNIVERSAL:
        runtimes = david.offline_runtimes.selected(options.runtime)
        images = {}
        for name in sorted(runtimes):
            reason = offline.preflight_error(name)
            images[name] = not reason
            label = f"Universal runner · {name}"
            checks[f"{label} · {reason}" if reason else label] = not reason
    else:
        try:
            tags = subprocess.check_output(["docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}"],
                                           text=True, stderr=subprocess.DEVNULL, timeout=12).splitlines()
            checks["Docker"] = True
        except (OSError, subprocess.SubprocessError):
            checks["Docker"], tags = False, []
        images = {runtime: tag in tags for runtime, tag in sandbox.IMAGES.items()}
        images["postgres"] = postgres.IMAGE in tags
        checks["Runtime image"] = (any(images[k] for k in ("python", "php")) if options.runtime == "auto"
                                   else options.runtime in ("python", "php") and images[options.runtime])
        if options.postgres:
            checks["PostgreSQL"] = images["postgres"]
    with state(data.database(root), readonly=True) as db:
        queue = data.discovery(root, db, options.retry_blocked, runtimes if UNIVERSAL else options.runtime)
    pending = sum(not r["processed"] for r in queue["repos"])
    checks["Queue"] = bool(queue["ready"] or options.max_repos and (
        pending or options.discover_repos and (UNIVERSAL or queue["contributors"] or
                                              options.discover_contributors and queue["repos"])))
    return dict(checks=checks, images=images, ready=queue["ready"], pending=pending)


async def models(provider, options=None):
    async with asyncio.timeout(35), agent.connection(provider) as connection:
        choices = await connection.list_models()
        if options:
            chosen = select_model(choices, options.model, options.effort)
            await connection.check_model(chosen)
        return [dict(id=m.id, family=m.family, effort=m.effort, name=m.name) for m in choices]


async def diagnostics(root, options):
    result = await asyncio.to_thread(environment, root, options)
    if UNIVERSAL:
        return result
    try:
        await models(options.provider, options)
    except Exception:
        result["checks"]["Engineering login and model"] = False
    else:
        result["checks"]["Engineering login and model"] = True
    return result


def save(root, options):
    path = data.database(root).with_name("defaults.json")
    temp = path.with_suffix(".tmp")
    temp.write_text(options.model_copy(update={"retry_blocked": False}).model_dump_json(), encoding="utf-8")
    temp.replace(path)


class Worker:
    def __init__(self, root):
        self.root = root
        self.lock = threading.Lock()
        self.thread = self.active = None
        self.request = ""
        self.search = None

    def find(self, kind, options, login):
        with self.lock:
            if self.thread and self.thread.is_alive():
                raise HTTPException(409, "A batch or search is already active")

            def update(message, status="running"):
                self.search = dict(kind=kind, status=status, message=message)

            def work():
                try:
                    with exclusive_update(data.database(self.root)):
                        result = actions.discover(self.root, kind, options, login, update)
                except (ValueError, OSError, RuntimeError, KeyError) as exc:
                    update(str(exc)[:250], "failed")
                except Exception:
                    update("Discovery failed. Check the local server.", "failed")
                else:
                    update(result, "done")

            update("Connecting to GitHub…")
            self.thread = threading.Thread(target=work, name="david-discovery")
            self.thread.start()
            return self.search

    def start(self, options, resume=None):
        with self.lock:
            if self.thread and self.thread.is_alive():
                raise HTTPException(409, "A run is already active")
            self.request = ""
            ready = threading.Event()
            result = {}

            def started(run):
                self.active = result["run"] = run
                ready.set()

            def work():
                try:
                    with state(data.database(self.root)) as db:
                        asyncio.run(david.run_target(self.root, db, options, resume=resume, universal=UNIVERSAL,
                                                     control=lambda: self.request, started=started))
                except Exception as exc:
                    result["error"] = str(exc)
                finally:
                    self.active = None
                    ready.set()

            self.thread = threading.Thread(target=work, name="david-worker")
            self.thread.start()
            if not ready.wait(10):
                self.request = "stop"
                raise HTTPException(503, "Worker startup timed out")
            if "run" not in result:
                raise HTTPException(409, result.get("error", "Could not start worker"))
            return result["run"]

    def signal(self, run, action):
        with self.lock:
            if self.active != run:
                raise HTTPException(409, "This run is no longer active")
            if self.request != "stop":
                self.request = action


def application(root):
    worker = Worker(root)
    syncing = threading.Lock()
    token = secrets.token_hex(32)

    @asynccontextmanager
    async def lifespan(app):
        with state(data.database(root)):
            pass
        yield
        if worker.thread and worker.thread.is_alive():
            worker.request = "pause"
            await asyncio.to_thread(worker.thread.join)

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.closing = False

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        headers = request.headers
        if (headers.get("host") != f"{HOST}:{PORT}" or headers.get("origin", ORIGIN) != ORIGIN
                or headers.get("sec-fetch-site", "none") not in ("none", "same-origin")
                or request.method != "GET" and (
                    headers.get("origin") != ORIGIN or
                    not secrets.compare_digest(headers.get("x-david-token", ""), token))):
            return JSONResponse({"detail": "Local access required"}, status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'self'")
        return response

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html", headers={"X-David-Dashboard": "1"})

    @app.get("/static/{filename}")
    def asset(filename: Literal["app.js", "style.css", "mark.svg"]):
        return FileResponse(STATIC / filename)

    @app.get("/api/state")
    def current():
        # A worker only clears active after committing the final outcome. Observe
        # it first so a slow snapshot cannot advertise an idle, unfinished run.
        active, request = worker.active, worker.request
        return dict(**data.snapshot(root), token=token, active=active, search=worker.search, universal=UNIVERSAL,
                    request=request if active else "")

    @app.post("/api/discovery/{kind}")
    def discover(kind: Literal["contributors", "repositories", "compatible"], login: str = ""):
        if len(login) > 39:
            raise HTTPException(422, "Invalid GitHub login")
        options = Options.model_validate(data.snapshot(root)["defaults"])
        return worker.find(kind, options, login.strip())

    @app.get("/api/history")
    def history():
        return actions.history(root)

    @app.post("/api/history")
    def sync():
        if not syncing.acquire(blocking=False):
            raise HTTPException(409, "History refresh already in progress")
        try:
            return actions.sync_history(root)
        except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError):
            raise HTTPException(503, "Could not refresh pull requests. Check GitHub access and retry.")
        finally:
            syncing.release()

    @app.get("/api/models/{provider}")
    async def model_list(provider: Literal["agy", "copilot"]):
        try:
            return await models(provider)
        except Exception:
            raise HTTPException(503, "Could not load models. Check the provider login and installed CLI.")

    @app.post("/api/settings")
    def settings(options: Options):
        with worker.lock:
            save(root, options)
        return {"saved": True}

    @app.post("/api/preview")
    async def preview(options: Options):
        return dict(**await diagnostics(root, options), config=options)

    async def launch(options, run=None):
        checks = (await diagnostics(root, options))["checks"]
        failed = [name for name, valid in checks.items() if not valid]
        if failed:
            raise HTTPException(409, "Check " + ", ".join(failed))
        rid = await asyncio.to_thread(worker.start, options, run)
        if not run:
            settings(options)
        return dict(id=rid)

    @app.post("/api/runs")
    async def start(options: Options):
        return await launch(options)

    @app.post("/api/runs/{run}/{action}")
    async def control(run: int, action: Literal["pause", "resume", "stop"]):
        if action == "resume":
            with state(data.database(root), readonly=True) as db:
                row = db.execute("SELECT config FROM runs WHERE id=?", (run,)).fetchone()
            if not row:
                raise HTTPException(404, "Unknown run")
            return await launch(Options.model_validate_json(row[0]), run)
        worker.signal(run, action)
        return {"requested": action}

    @app.get("/api/patch/{job}")
    def patch(job: int, run: int = 0):
        try:
            return data.patch(root, job, run)
        except (OSError, ValueError):
            raise HTTPException(404, "No readable patch for this job")

    @app.get("/api/events")
    async def events():
        return StreamingResponse(updates(root, worker, app), media_type="text/event-stream")

    return app


async def updates(root, worker, app):
    last = None
    tick = 0
    with state(data.database(root), readonly=True) as db:
        while not app.state.closing:
            key = (db.execute("PRAGMA data_version").fetchone()[0], worker.active, worker.request, worker.search)
            if last != key:
                row = db.execute("SELECT * FROM events ORDER BY id DESC LIMIT 1").fetchone()
                yield "data: " + json.dumps(dict(row) if row else {}) + "\n\n"
                last = key
            elif tick % 15 == 0:
                yield ": connected\n\n"
            tick += 1
            await asyncio.sleep(1)


def dashboard_running():
    # Probe loopback directly, without proxies, redirects or reading session data.
    connection = HTTPConnection(HOST, PORT, timeout=2)
    try:
        connection.request("GET", "/")
        with connection.getresponse() as response:
            if response.status != 200:
                return False
            if response.getheader("X-David-Dashboard") == "1":
                return True
            # Recognize dashboards launched before the header was introduced.
            page = response.read(4096)
            return (b"<title>David \xc2\xb7 Local workspace</title>" in page
                    and b'<script defer src="/static/app.js">' in page)
    except (OSError, HTTPProtocolError):
        return False
    finally:
        connection.close()


def serve(root, browser=True):
    if dashboard_running():
        print(f"David is already running at {ORIGIN}")
        if browser:
            webbrowser.open(ORIGIN)
        return 0

    app = application(root)

    class Server(uvicorn.Server):
        async def shutdown(self, sockets=None):
            # End live streams before Uvicorn waits for outstanding requests.
            app.state.closing = True
            await super().shutdown(sockets)

        async def startup(self, sockets=None):
            await super().startup(sockets)
            if browser and self.started:
                await asyncio.to_thread(webbrowser.open, ORIGIN)

    Server(uvicorn.Config(app, host=HOST, port=PORT, access_log=False, proxy_headers=False)).run()
    return 0
