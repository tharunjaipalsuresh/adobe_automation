"""
webapp.py — Multi-account control panel for the Adobe Stock pipeline.

One dashboard, one login (shared password). A tab per city/account, each with
its own settings, its own Run/Stop, its own live logs — and all tabs can run
in PARALLEL (one subprocess per account, each isolated via accounts.py):

    Tab "tokyo"  → main.py + upload_downloads.py   (ADOBE_ENV_FILE=accounts/tokyo.env …)
    Tab "paris"  → main.py + upload_downloads.py   (own .env, state, session, downloads)
    …

Run it on the server:
    python webapp.py            # → http://127.0.0.1:8000  (set DASHBOARD_PORT to change)
"""

from __future__ import annotations

import asyncio
import os
import secrets
import signal
import sys
from collections import deque
from dataclasses import asdict
from pathlib import Path

import httpx
import uvicorn
from dotenv import dotenv_values
from fastapi import Cookie, Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

import accounts as acct
from env_manager import ENV_PATH, FIELDS, read_form_values, write_env
from state_manager import load_state

BASE_DIR = Path(__file__).parent
STATIC_DIR = BASE_DIR / "static"

# ── Auth ──────────────────────────────────────────────────────────────────────
_DEFAULT_PASSWORD = "adobe"
DASHBOARD_PASSWORD = (
    os.getenv("DASHBOARD_PASSWORD")
    or dotenv_values(ENV_PATH).get("DASHBOARD_PASSWORD")
    or _DEFAULT_PASSWORD
)
_sessions: set[str] = set()


def _is_authed(token: str | None) -> bool:
    return bool(token) and token in _sessions


def require_auth(session: str | None = Cookie(default=None)) -> bool:
    if not _is_authed(session):
        raise HTTPException(status_code=401, detail="Not authenticated")
    return True


# ── Per-account run manager ───────────────────────────────────────────────────
class RunManager:
    """Runs main.py then upload_downloads.py for ONE account, isolated via env vars."""

    def __init__(self, slug: str) -> None:
        self.slug = slug
        self.env_file = acct.account_env_path(slug)
        self.state_file = acct.account_state_path(slug)
        self.proc: asyncio.subprocess.Process | None = None
        self.phase = "idle"   # idle | running-main | running-upload | running-logout | done | stopped | failed
        self.buffer: deque[str] = deque(maxlen=1500)
        self.clients: set[WebSocket] = set()
        self.task: asyncio.Task | None = None
        self.last_exit: int | None = None

    def is_running(self) -> bool:
        return self.phase in ("running-main", "running-upload", "running-logout")

    async def broadcast(self, line: str) -> None:
        self.buffer.append(line)
        dead = []
        for ws in list(self.clients):
            try:
                await ws.send_text(line)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.clients.discard(ws)

    async def _run_script(self, script: str, label: str) -> int:
        await self.broadcast(f"════════ starting {label} ════════")
        env = {
            **os.environ,
            "ADOBE_ENV_FILE": str(self.env_file),
            "ADOBE_STATE_FILE": str(self.state_file),
            "PYTHONUNBUFFERED": "1",
        }
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-u", script,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=str(BASE_DIR),
            env=env,
            start_new_session=True,
        )
        self.proc = proc
        assert proc.stdout is not None
        async for raw in proc.stdout:
            line = raw.decode("utf-8", errors="replace").rstrip("\n")
            # Collapse carriage-return overwrites (scorer progress bar style)
            if "\r" in line:
                line = line.split("\r")[-1]
            await self.broadcast(line)
        rc = await proc.wait()
        await self.broadcast(f"════════ {label} finished (exit {rc}) ════════")
        return rc

    async def _run_all(self) -> None:
        try:
            self.phase = "running-main"
            rc = await self._run_script("main.py", f"[{self.slug}] main.py — scrape · score · download · upload")
            self.last_exit = rc
            if self.phase == "stopped":
                return
            # main.py only exits 0 on a clean, complete run. Any other code means
            # it aborted early — rc=2 is the 5-consecutive-download-failures
            # auto-logout (scheduler should retry), rc=1 is a crash/config error.
            # In neither case should we run the final upload+report step.
            if rc != 0:
                await self.broadcast(
                    f"[dashboard] {self.slug} main.py aborted (exit {rc}) — "
                    f"skipping upload_downloads.py"
                )
                self.phase = "failed"
                await push_status()
                return
            self.phase = "running-upload"
            await push_status()
            await self._run_script("upload_downloads.py", f"[{self.slug}] upload_downloads.py — final upload + report")
            if self.phase == "stopped":
                return
            self.phase = "done"
        except asyncio.CancelledError:
            self.phase = "stopped"
            raise
        finally:
            self.proc = None
            await self.broadcast(f"[dashboard] {self.slug} run finished — phase = {self.phase}")
            await push_status()

    async def _run_single(self, script: str, label: str) -> None:
        """Run ONE standalone script (e.g. upload_downloads.py / logout.py)."""
        try:
            rc = await self._run_script(script, f"[{self.slug}] {label}")
            self.last_exit = rc
            if self.phase == "stopped":
                return
            self.phase = "done" if rc == 0 else "failed"
        except asyncio.CancelledError:
            self.phase = "stopped"
            raise
        finally:
            self.proc = None
            await self.broadcast(f"[dashboard] {self.slug} {script} finished — phase = {self.phase}")
            await push_status()

    def start(self) -> None:
        if self.is_running():
            raise HTTPException(status_code=409, detail=f"{self.slug} is already running")
        self.buffer.clear()
        self.last_exit = None
        self.phase = "running-main"
        self.task = asyncio.create_task(self._run_all())
        asyncio.create_task(push_status())

    def start_single(self, script: str, label: str, phase: str) -> None:
        """Start a one-off standalone script for this account."""
        if self.is_running():
            raise HTTPException(status_code=409, detail=f"{self.slug} is already running")
        self.buffer.clear()
        self.last_exit = None
        self.phase = phase
        self.task = asyncio.create_task(self._run_single(script, label))

    async def stop(self) -> None:
        if not self.is_running():
            return
        self.phase = "stopped"
        proc = self.proc
        if proc and proc.returncode is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass
        await self.broadcast(f"[dashboard] ⛔ {self.slug} stopped by user")
        await push_status()


_managers: dict[str, RunManager] = {}

# ── Global status push ────────────────────────────────────────────────────────
_status_clients: set[WebSocket] = set()


async def push_status() -> None:
    """Push the full account list to every connected status WebSocket client."""
    if not _status_clients:
        return
    import json
    payload = json.dumps({"accounts": _account_summary()})
    dead = []
    for ws in list(_status_clients):
        try:
            await ws.send_text(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        _status_clients.discard(ws)


def get_manager(slug: str) -> RunManager:
    if slug not in _managers:
        _managers[slug] = RunManager(slug)
    return _managers[slug]


app = FastAPI(title="Adobe Stock Dashboard (multi-account)")


# ── Login / logout ──────────────────────────────────────────────────────────
_LOGIN_HTML = """<!doctype html><html><head><meta charset="utf-8">
<title>Login · Adobe Stock Dashboard</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  body{font-family:system-ui,sans-serif;background:#0f172a;color:#e2e8f0;display:flex;
       align-items:center;justify-content:center;height:100vh;margin:0}
  .card{background:#1e293b;padding:2rem 2.5rem;border-radius:12px;width:320px;box-shadow:0 10px 40px rgba(0,0,0,.4)}
  h1{font-size:1.1rem;margin:0 0 1.2rem}
  input{width:100%;padding:.7rem;border-radius:8px;border:1px solid #334155;background:#0f172a;
        color:#e2e8f0;box-sizing:border-box;margin-bottom:1rem}
  button{width:100%;padding:.7rem;border:0;border-radius:8px;background:#3b82f6;color:#fff;font-weight:600;cursor:pointer}
  .err{color:#f87171;font-size:.85rem;min-height:1.2rem}
</style></head><body>
<div class="card">
  <h1>🔒 Adobe Stock Dashboard</h1>
  <input id="pw" type="password" placeholder="Password" autofocus>
  <div class="err" id="err"></div>
  <button onclick="login()">Sign in</button>
</div>
<script>
async function login(){
  const r = await fetch('/login',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({password:document.getElementById('pw').value})});
  if(r.ok){location.href='/';} else {document.getElementById('err').textContent='Wrong password';}
}
document.getElementById('pw').addEventListener('keydown',e=>{if(e.key==='Enter')login();});
</script></body></html>"""


@app.get("/login", response_class=HTMLResponse)
async def login_page() -> HTMLResponse:
    return HTMLResponse(_LOGIN_HTML)


@app.post("/login")
async def login(request: Request) -> JSONResponse:
    body = await request.json()
    if not secrets.compare_digest(str(body.get("password", "")), str(DASHBOARD_PASSWORD)):
        raise HTTPException(status_code=401, detail="Wrong password")
    token = secrets.token_urlsafe(32)
    _sessions.add(token)
    resp = JSONResponse({"ok": True})
    resp.set_cookie("session", token, httponly=True, samesite="lax")
    return resp


@app.get("/api/ws-token")
async def ws_token(session: str | None = Cookie(default=None)) -> JSONResponse:
    """Return the session token so the frontend can auth WebSocket connections (needed through HTTPS proxies like localtunnel that strip cookies on upgrade)."""
    if not _is_authed(session):
        raise HTTPException(status_code=401, detail="Not authenticated")
    return JSONResponse({"token": session})


@app.post("/logout")
async def logout(session: str | None = Cookie(default=None)) -> JSONResponse:
    _sessions.discard(session or "")
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("session")
    return resp


@app.get("/")
async def index(session: str | None = Cookie(default=None)):
    if not _is_authed(session):
        return RedirectResponse("/login")
    return FileResponse(STATIC_DIR / "index.html")


# ── Accounts ──────────────────────────────────────────────────────────────────
def _account_summary() -> list[dict]:
    out = []
    for a in acct.list_accounts():
        mgr = _managers.get(a["name"])
        out.append({
            "name": a["name"],
            "label": a["label"],
            "phase": mgr.phase if mgr else "idle",
            "running": mgr.is_running() if mgr else False,
        })
    return out


@app.get("/api/accounts")
async def get_accounts(_: bool = Depends(require_auth)) -> dict:
    return {"accounts": _account_summary()}


@app.post("/api/accounts")
async def create_account(request: Request, _: bool = Depends(require_auth)) -> dict:
    body = await request.json()
    label = str(body.get("label", "")).strip()
    if not label:
        raise HTTPException(status_code=400, detail="A name is required")
    acct.create_account(label)
    return {"accounts": _account_summary()}


@app.delete("/api/accounts/{slug}")
async def remove_account(slug: str, _: bool = Depends(require_auth)) -> dict:
    mgr = _managers.get(slug)
    if mgr and mgr.is_running():
        await mgr.stop()
    _managers.pop(slug, None)
    acct.delete_account(slug)
    return {"accounts": _account_summary()}


def _require_account(slug: str) -> Path:
    path = acct.account_env_path(slug)
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"No such account: {slug}")
    return path


# ── Per-account settings ──────────────────────────────────────────────────────
@app.get("/api/env")
async def get_env(account: str, _: bool = Depends(require_auth)) -> dict:
    path = _require_account(account)
    return {"fields": FIELDS, "values": read_form_values(path)}


@app.post("/api/env")
async def post_env(account: str, request: Request, _: bool = Depends(require_auth)) -> dict:
    path = _require_account(account)
    data = await request.json()
    write_env(data, path)
    return {"ok": True, "values": read_form_values(path)}


# ── Shared API-key test (same key for all accounts; reads base .env) ──────────
@app.post("/api/test-apikey")
async def test_apikey(_: bool = Depends(require_auth)) -> dict:
    key = (os.getenv("OPEN_API_KEY") or dotenv_values(ENV_PATH).get("OPEN_API_KEY") or "").strip()
    if not key:
        return {"ok": False, "status": "missing", "message": "OPEN_API_KEY is not set in .env."}
    payload = {"model": "gpt-5", "input": [{"role": "user", "content": [{"type": "input_text", "text": "ping"}]}]}
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.post(
                "https://api.openai.com/v1/responses",
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json=payload,
            )
    except Exception as exc:
        return {"ok": False, "status": "network", "message": f"Could not reach OpenAI: {exc}"}
    if r.status_code == 200:
        return {"ok": True, "status": "valid", "message": "API key valid — model gpt-5 reachable."}
    if r.status_code in (401, 403):
        return {"ok": False, "status": "invalid", "message": f"Invalid / unauthorized API key (HTTP {r.status_code})."}
    if r.status_code == 404:
        return {"ok": False, "status": "model", "message": "Key works, but model 'gpt-5' is not accessible (HTTP 404)."}
    return {"ok": False, "status": "other", "message": f"Unexpected response HTTP {r.status_code}: {r.text[:200]}"}


# ── Run control ────────────────────────────────────────────────────────────────
@app.post("/api/run")
async def run(account: str, request: Request, _: bool = Depends(require_auth)) -> dict:
    path = _require_account(account)
    mgr = get_manager(account)
    if mgr.is_running():
        raise HTTPException(status_code=409, detail=f"{account} is already running")
    try:
        body = await request.json()
    except Exception:
        body = {}
    values = body.get("values") if isinstance(body, dict) else None
    if values:
        write_env(values, path)
    mgr.start()
    return {"ok": True, "phase": mgr.phase}


@app.post("/api/upload-downloads")
async def upload_downloads_route(account: str, _: bool = Depends(require_auth)) -> dict:
    """Run only upload_downloads.py for this account (upload downloads folder + report)."""
    _require_account(account)
    mgr = get_manager(account)
    if mgr.is_running():
        raise HTTPException(status_code=409, detail=f"{account} is already running")
    mgr.start_single("upload_downloads.py", "upload_downloads.py — upload downloads + report", "running-upload")
    return {"ok": True, "phase": mgr.phase}


@app.post("/api/logout-adobe")
async def logout_adobe_route(account: str, _: bool = Depends(require_auth)) -> dict:
    """Run only logout.py for this account (sign out of Adobe Stock, keep session file)."""
    _require_account(account)
    mgr = get_manager(account)
    if mgr.is_running():
        raise HTTPException(status_code=409, detail=f"{account} is already running")
    mgr.start_single("logout.py", "logout.py — sign out of Adobe Stock", "running-logout")
    return {"ok": True, "phase": mgr.phase}


@app.post("/api/run-all")
async def run_all(_: bool = Depends(require_auth)) -> dict:
    started = []
    for a in acct.list_accounts():
        mgr = get_manager(a["name"])
        if not mgr.is_running():
            mgr.start()
            started.append(a["name"])
    return {"ok": True, "started": started}


@app.post("/api/stop")
async def stop(account: str, _: bool = Depends(require_auth)) -> dict:
    mgr = get_manager(account)
    await mgr.stop()
    return {"ok": True, "phase": mgr.phase}


@app.get("/api/status")
async def status(account: str, _: bool = Depends(require_auth)) -> dict:
    mgr = get_manager(account)
    return {
        "account": account,
        "phase": mgr.phase,
        "running": mgr.is_running(),
        "last_exit": mgr.last_exit,
        "state": asdict(load_state(acct.account_state_path(account))),
    }


# ── Live logs (per account) ─────────────────────────────────────────────────
@app.websocket("/ws/status")
async def ws_status(ws: WebSocket) -> None:
    token = ws.cookies.get("session") or ws.query_params.get("token")
    if not _is_authed(token):
        await ws.close(code=1008)
        return
    await ws.accept()
    import json
    await ws.send_text(json.dumps({"accounts": _account_summary()}))
    _status_clients.add(ws)
    try:
        while True:
            msg = await ws.receive_text()
            if msg == "ping":
                await ws.send_text("pong")
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        _status_clients.discard(ws)


@app.websocket("/ws/logs")
async def ws_logs(ws: WebSocket) -> None:
    # Accept token from cookie (normal) or query param (localtunnel / proxies that strip cookies).
    token = ws.cookies.get("session") or ws.query_params.get("token")
    if not _is_authed(token):
        await ws.close(code=1008)
        return
    account = ws.query_params.get("account", "")
    if not account or not acct.account_env_path(account).exists():
        await ws.close(code=1008)
        return
    mgr = get_manager(account)
    await ws.accept()
    for line in list(mgr.buffer):
        await ws.send_text(line)
    mgr.clients.add(ws)
    try:
        while True:
            msg = await ws.receive_text()
            if msg == "ping":
                await ws.send_text("pong")
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        mgr.clients.discard(ws)


if __name__ == "__main__":
    import threading
    import webbrowser

    host = os.getenv("DASHBOARD_HOST", "127.0.0.1")
    port = int(os.getenv("DASHBOARD_PORT", "8000"))
    url = f"http://{host}:{port}"

    # Seed a first account from the base .env if none exist yet.
    if not acct.list_accounts():
        seed = (dotenv_values(ENV_PATH).get("SEARCH_QUERY") or "account 1").split(",")[0].strip() or "account 1"
        acct.create_account(seed)

    if DASHBOARD_PASSWORD == _DEFAULT_PASSWORD:
        print("⚠️  Using default dashboard password 'adobe'. Set DASHBOARD_PASSWORD in .env.")
    print(f"Adobe Stock Dashboard (multi-account) → {url}")

    if os.getenv("NO_BROWSER", "") not in ("1", "true", "yes"):
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()

    uvicorn.run(app, host=host, port=port)
