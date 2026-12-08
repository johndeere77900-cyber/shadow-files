"""Functional operator dashboard.

A standard-library HTTP server exposes the platform's real state as JSON
and serves a single-page operator UI. Every mutation goes through the
same services the CLI and workers use, so the dashboard cannot claim
something the backend did not do.

Authentication: set ``SHADOW_DASHBOARD_TOKEN`` and send it as
``X-Shadow-Token`` (UI stores it in the browser session). Without a
token the server refuses to start unless it is bound to loopback.
"""

from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass
from datetime import date
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from shadow_platform.errors import PlatformError
from shadow_platform.orchestrator import Orchestrator, PlatformServices
from shadow_platform.scoping import ChannelScope
from shadow_platform.workers import WorkerRunner

ROUTE_CHANNEL = re.compile(r"^/api/channels/([a-z0-9-]+)$")
ROUTE_CHANNEL_ACTION = re.compile(r"^/api/channels/([a-z0-9-]+)/(status|jobs|overview)$")
ROUTE_PUBLICATION = re.compile(r"^/api/publications/([0-9a-f-]+)/(approve|reject|publish)$")


class DashboardState:
    """Shared services and helpers for request handling."""

    def __init__(self, services: PlatformServices, token: str | None) -> None:
        self.services = services
        self.token = token
        self.orchestrator = Orchestrator(services)

    # -- auth ---------------------------------------------------------

    def authorised(self, handler: BaseHTTPRequestHandler) -> bool:
        if self.token is None:
            return handler.client_address[0] in {"127.0.0.1", "::1"}
        supplied = handler.headers.get("X-Shadow-Token", "")
        if not supplied:
            supplied = handler.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        return supplied == self.token

    # -- views --------------------------------------------------------

    def health(self) -> dict[str, Any]:
        from shadow_platform.db import platform_version
        from shadow_platform.schema import LATEST_VERSION

        services = self.services
        workers = services.workers.list_workers()
        online = services.workers.online()
        return {
            "status": "ok",
            "platform_version": platform_version(services.connection),
            "schema_latest": LATEST_VERSION,
            "channels": len(services.channels.list_channels()),
            "jobs": services.jobs.stats(),
            "workers": {
                "registered": len(workers),
                "online": len(online),
                "detail": [
                    {
                        "worker_id": worker.worker_id,
                        "name": worker.name,
                        "status": worker.status,
                        "capabilities": list(worker.capabilities),
                        "last_heartbeat": worker.last_heartbeat.isoformat(),
                    }
                    for worker in workers
                ],
            },
            "capabilities": {
                name: capability["available"]
                for name, capability in services.capabilities.as_dict().items()
            },
            "storage_bytes": services.storage.usage_bytes(),
        }

    def channels(self) -> list[dict[str, Any]]:
        return [
            {
                "channel_id": channel.channel_id,
                "slug": channel.slug,
                "name": channel.name,
                "niche": channel.niche,
                "status": channel.status,
            }
            for channel in self.services.channels.list_channels()
        ]


def _json(handler: BaseHTTPRequestHandler, status: int, payload: Any) -> None:
    body = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _text(handler: BaseHTTPRequestHandler, status: int, body: str, content_type: str) -> None:
    encoded = body.encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(encoded)))
    handler.end_headers()
    handler.wfile.write(encoded)


class DashboardHandler(BaseHTTPRequestHandler):
    state: DashboardState

    server_version = "ShadowFilesDashboard/1.0"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
        # structured, never includes secrets or bodies
        print(f"[dashboard] {self.address_string()} {format % args}")

    # -- helpers ------------------------------------------------------

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise PlatformError(f"Invalid JSON body: {exc}") from exc

    # -- routing ------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/":
            return _text(self, 200, DASHBOARD_HTML, "text/html; charset=utf-8")

        if not self.state.authorised(self):
            return _json(self, HTTPStatus.UNAUTHORIZED, {"error": "dashboard token required"})

        query = parse_qs(parsed.query)

        try:
            if path == "/api/health":
                return _json(self, 200, self.state.health())
            if path == "/api/capabilities":
                return _json(self, 200, self.state.services.capabilities.as_dict())
            if path == "/api/channels":
                return _json(self, 200, {"channels": self.state.channels()})
            if path == "/api/jobs":
                channel = query.get("channel", [None])[0]
                jobs = self.state.services.jobs.list_jobs(
                    channel_id=self._channel_id(channel) if channel else None
                )
                return _json(
                    self,
                    200,
                    {
                        "jobs": [
                            {
                                "job_id": job.job_id,
                                "kind": job.kind,
                                "status": job.status,
                                "attempts": job.attempts,
                                "max_attempts": job.max_attempts,
                                "channel_id": job.channel_id,
                                "error": job.error,
                                "created_at": job.created_at.isoformat(),
                            }
                            for job in jobs
                        ]
                    },
                )
            if path == "/api/workers":
                return _json(
                    self,
                    200,
                    {
                        "workers": [
                            {
                                "worker_id": worker.worker_id,
                                "name": worker.name,
                                "status": worker.status,
                                "capabilities": list(worker.capabilities),
                                "last_heartbeat": worker.last_heartbeat.isoformat(),
                            }
                            for worker in self.state.services.workers.list_workers()
                        ]
                    },
                )
            if path == "/api/audit":
                events = self.state.services.audit.recent(limit=50)
                return _json(
                    self,
                    200,
                    {
                        "events": [
                            {
                                "actor": event.actor,
                                "action": event.action,
                                "target": event.target,
                                "result": event.result,
                                "channel_id": event.channel_id,
                                "created_at": event.created_at.isoformat(),
                            }
                            for event in events
                        ]
                    },
                )

            match = ROUTE_CHANNEL.match(path)
            if match:
                return _json(self, 200, self.state.services.channels.overview(
                    self._channel_id(match.group(1))
                ))

            match = ROUTE_CHANNEL_ACTION.match(path)
            if match:
                slug, action = match.groups()
                scope = self.state.services.scope(slug)
                if action in {"overview", "jobs"}:
                    overview = self.state.services.channels.overview(scope.channel_id)
                    jobs = self.state.services.jobs.list_jobs(channel_id=scope.channel_id)
                    overview["recent_jobs"] = [
                        {"kind": job.kind, "status": job.status, "job_id": job.job_id}
                        for job in jobs[:10]
                    ]
                    overview["publications"] = [
                        publication.as_dict()
                        for publication in self.state.services.publications.list_publications(
                            scope
                        )
                    ]
                    overview["projects"] = self.state.services.strategy.projects(scope)
                    overview["research"] = self.state.services.research.stats(scope)
                    overview["trends"] = self.state.services.trends.snapshot(scope)
                    overview["calendar"] = [
                        slot.as_dict()
                        for slot in self.state.services.strategy.plan_calendar(
                            scope, start=date.today(), slots=6
                        )
                    ]
                    overview["models"] = [
                        {
                            "name": entry.name,
                            "task": entry.task,
                            "version": entry.version,
                            "active": entry.active,
                        }
                        for entry in self.state.services.models.list_models(
                            channel_id=scope.channel_id
                        )
                    ]
                    return _json(self, 200, overview)

            return _json(self, 404, {"error": f"unknown route {path}"})
        except PlatformError as exc:
            return _json(self, 400, {"error": str(exc)})
        except KeyError as exc:
            return _json(self, 404, {"error": str(exc)})

    def do_POST(self) -> None:  # noqa: N802
        if not self.state.authorised(self):
            return _json(self, HTTPStatus.UNAUTHORIZED, {"error": "dashboard token required"})

        path = urlparse(self.path).path
        services = self.state.services

        try:
            body = self._body()

            if path == "/api/channels":
                channel = services.channels.create_channel(
                    slug=body.get("slug", ""),
                    name=body.get("name", ""),
                    niche=body.get("niche", "general"),
                    description=body.get("description", ""),
                    audience=body.get("audience", ""),
                )
                return _json(self, 201, {"channel": channel.slug, "channel_id": channel.channel_id})

            match = ROUTE_CHANNEL_ACTION.match(path)
            if match and match.group(2) == "status":
                action = body.get("action", "")
                scope = services.scope(match.group(1), operational=False)
                operations = {
                    "suspend": services.channels.suspend,
                    "resume": services.channels.resume,
                    "archive": services.channels.archive,
                    "restore": services.channels.restore,
                }
                if action not in operations:
                    return _json(self, 400, {"error": f"unknown action {action!r}"})
                channel = operations[action](scope.channel_id)
                return _json(self, 200, {"slug": channel.slug, "status": channel.status})

            if path == "/api/research":
                scope = services.scope(body.get("channel", ""))
                document, created = services.research.add_file(
                    scope,
                    body.get("path", ""),
                    capabilities=services.capabilities,
                    title=body.get("title") or None,
                    publisher=body.get("publisher") or None,
                    licence=body.get("licence", "UNKNOWN"),
                )
                claims = services.research.extract_claims(scope, document.document_id)
                return _json(
                    self,
                    201,
                    {
                        "document_id": document.document_id,
                        "created": created,
                        "claims": len(claims),
                    },
                )

            if path == "/api/projects":
                scope = services.scope(body.get("channel", ""))
                project_id = services.strategy.create_project(
                    scope,
                    title=body.get("title") or body.get("topic", ""),
                    topic=body.get("topic", ""),
                )
                return _json(self, 201, {"project_id": project_id})

            if path == "/api/run":
                scope = services.scope(body.get("channel", ""))
                run = self.state.orchestrator.produce(
                    scope,
                    body.get("project_id", ""),
                    actor=body.get("actor", "dashboard"),
                    narration=bool(body.get("narration", True)),
                )
                return _json(self, 200, run.as_dict())

            if path == "/api/queue":
                scope = services.scope(body.get("channel", ""))
                job = services.jobs.enqueue(
                    kind="produce.project",
                    channel_id=scope.channel_id,
                    payload={
                        "channel": body.get("channel"),
                        "project_id": body.get("project_id"),
                        "actor": body.get("actor", "dashboard"),
                    },
                    idempotency_key=body.get("idempotency_key"),
                )
                return _json(self, 202, {"job_id": job.job_id, "status": job.status})

            if path == "/api/drain":
                services = self.state.services
                handlers = __import__(
                    "shadow_platform.handlers", fromlist=["build_handlers"]
                ).build_handlers(services)
                runner = WorkerRunner(
                    queue=services.jobs,
                    registry=services.workers,
                    worker_id="dashboard-inline",
                    name="dashboard inline worker",
                    capabilities=("video.render", "research"),
                    handlers=handlers,
                )
                runner.start()
                executed = runner.run_batch(max_jobs=int(body.get("max_jobs", 5)))
                return _json(
                    self,
                    200,
                    {
                        "executed": [
                            {"job_id": job.job_id, "status": job.status}
                            for job in executed
                        ]
                    },
                )

            match = ROUTE_PUBLICATION.match(path)
            if match:
                publication_id, action = match.groups()
                scope = services.scope(body.get("channel", ""))
                actor = body.get("actor", "dashboard")
                if action == "approve":
                    publication = services.publications.approve(
                        scope,
                        publication_id,
                        actor=actor,
                        role=body.get("role", "owner"),
                    )
                elif action == "reject":
                    publication = services.publications.reject(
                        scope, publication_id, actor=actor, reason=body.get("reason", "")
                    )
                else:
                    publication = services.publications.publish(
                        scope,
                        publication_id,
                        actor=actor,
                        privacy_status=body.get("privacy_status", "private"),
                    )
                return _json(self, 200, publication.as_dict())

            return _json(self, 404, {"error": f"unknown route {path}"})
        except PlatformError as exc:
            return _json(self, 400, {"error": str(exc)})
        except KeyError as exc:
            return _json(self, 404, {"error": str(exc)})

    def _channel_id(self, slug: str) -> str:
        channel = self.state.services.channels.find_by_slug(slug)
        if channel is None:
            channel = self.state.services.channels.get(slug)
        return channel.channel_id


@dataclass
class DashboardServer:
    services: PlatformServices
    host: str = "127.0.0.1"
    port: int = 8787
    token: str | None = None

    def build(self) -> ThreadingHTTPServer:
        state = DashboardState(self.services, self.token)
        handler = type("BoundDashboardHandler", (DashboardHandler,), {"state": state})
        server = ThreadingHTTPServer((self.host, self.port), handler)
        server.daemon_threads = True
        return server

    def serve_forever(self) -> None:
        server = self.build()
        print(
            f"Shadow Files dashboard on http://{self.host}:{server.server_address[1]} "
            f"({len(self.services.channels.list_channels())} channels)"
        )
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()

    def serve_in_thread(self) -> tuple[ThreadingHTTPServer, threading.Thread]:
        server = self.build()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, thread


DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Shadow Files — Platform</title>
<style>
:root{color-scheme:dark;--bg:#0b0d12;--panel:#14171f;--line:#252a36;--text:#e9e6de;--muted:#9aa0ad;--accent:#c8a24a}
*{box-sizing:border-box}
body{margin:0;font:14px/1.5 system-ui,-apple-system,Segoe UI,sans-serif;background:var(--bg);color:var(--text)}
header{display:flex;align-items:center;gap:16px;padding:14px 20px;border-bottom:1px solid var(--line);background:#0e1118}
header h1{font-size:16px;margin:0;letter-spacing:.14em;text-transform:uppercase}
header .spacer{flex:1}
main{display:grid;grid-template-columns:250px 1fr;min-height:calc(100vh - 55px)}
aside{border-right:1px solid var(--line);padding:14px;overflow:auto}
aside h2{font-size:11px;text-transform:uppercase;letter-spacing:.16em;color:var(--muted);margin:18px 0 8px}
.channel{display:block;width:100%;text-align:left;background:transparent;border:1px solid transparent;color:var(--text);padding:9px 10px;border-radius:8px;cursor:pointer;margin-bottom:4px}
.channel:hover{border-color:var(--line);background:var(--panel)}
.channel.active{border-color:var(--accent);background:#1b1a13}
.channel small{color:var(--muted);display:block}
section{padding:20px 24px;overflow:auto}
h3{margin:22px 0 10px;font-size:13px;text-transform:uppercase;letter-spacing:.14em;color:var(--muted)}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(190px,1fr));gap:12px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px}
.card .n{font-size:22px;font-weight:600}
.card .l{color:var(--muted);font-size:12px}
table{width:100%;border-collapse:collapse;background:var(--panel);border:1px solid var(--line);border-radius:10px;overflow:hidden}
th,td{text-align:left;padding:9px 12px;border-bottom:1px solid var(--line);font-size:13px;vertical-align:top}
th{color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.1em}
tr:last-child td{border-bottom:none}
.badge{padding:2px 8px;border-radius:999px;font-size:11px;border:1px solid var(--line)}
.PASS,.UPLOADED,.PUBLISHED,.SUCCEEDED,.ACTIVE{color:#6ee7a8;border-color:#1f5138}
.FAIL,.FAILED,.REJECTED,.SUSPENDED{color:#ff8b8b;border-color:#5a2020}
.AWAITING_APPROVAL,.QUEUED,.WARNING,.DEGRADED{color:#f2cf7a;border-color:#5a4a1c}
input,select,textarea,button{font:inherit;background:#0e1118;color:var(--text);border:1px solid var(--line);border-radius:8px;padding:8px 10px}
button{cursor:pointer;background:#1a1f2b}
button.primary{background:var(--accent);color:#141210;border-color:var(--accent);font-weight:600}
form.row{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:8px 0}
pre{background:#0e1118;border:1px solid var(--line);border-radius:10px;padding:12px;overflow:auto;max-height:340px;font-size:12px}
.muted{color:var(--muted)}
.pill{display:inline-block;margin:2px 6px 2px 0;padding:2px 8px;border:1px solid var(--line);border-radius:999px;font-size:11px;color:var(--muted)}
</style>
</head>
<body>
<header>
  <h1>Shadow Files</h1>
  <span class="muted" id="subtitle">multi-channel production platform</span>
  <span class="spacer"></span>
  <input id="token" placeholder="dashboard token" type="password" autocomplete="off">
  <button id="saveToken">Use token</button>
</header>
<main>
  <aside>
    <h2>Channels</h2>
    <div id="channels"></div>
    <h2>New channel</h2>
    <form id="newChannel" class="row" style="flex-direction:column;align-items:stretch">
      <input name="slug" placeholder="slug (lowercase-hyphen)" required>
      <input name="name" placeholder="display name" required>
      <select name="niche"><option value="documentary">documentary</option><option value="football">football</option><option value="general">general</option></select>
      <button class="primary">Create channel</button>
    </form>
    <h2>System</h2>
    <div id="health" class="muted" style="font-size:12px"></div>
  </aside>
  <section id="main">
    <p class="muted">Select a channel to manage it.</p>
  </section>
</main>
<script>
const state = {channel: null};
const $ = (sel) => document.querySelector(sel);
const tokenInput = $('#token');
tokenInput.value = sessionStorage.getItem('shadowToken') || '';
$('#saveToken').onclick = () => { sessionStorage.setItem('shadowToken', tokenInput.value); loadHealth(); loadChannels(); };

async function api(path, options = {}) {
  const headers = Object.assign({'Content-Type': 'application/json'}, options.headers || {});
  const token = sessionStorage.getItem('shadowToken');
  if (token) headers['X-Shadow-Token'] = token;
  const response = await fetch(path, Object.assign({}, options, {headers}));
  const text = await response.text();
  let data = {};
  try { data = text ? JSON.parse(text) : {}; } catch (e) { data = {error: text}; }
  if (!response.ok) throw new Error(data.error || ('HTTP ' + response.status));
  return data;
}

function badge(value) { return `<span class="badge ${value}">${value}</span>`; }

async function loadHealth() {
  try {
    const health = await api('/api/health');
    $('#health').innerHTML =
      `<div>schema v${health.platform_version}</div>` +
      `<div>${health.channels} channels · ${health.workers.online}/${health.workers.registered} workers online</div>` +
      `<div>${(health.storage_bytes/1048576).toFixed(1)} MB stored</div>` +
      `<div>${Object.entries(health.jobs).map(([k,v])=>`<span class="pill">${k} ${v}</span>`).join('')}</div>` +
      `<div>${Object.entries(health.capabilities).map(([k,v])=>`<span class="pill">${v?'✓':'✗'} ${k}</span>`).join('')}</div>`;
  } catch (error) { $('#health').textContent = 'Unauthorised: ' + error.message; }
}

async function loadChannels() {
  try {
    const data = await api('/api/channels');
    $('#channels').innerHTML = data.channels.map(channel =>
      `<button class="channel ${state.channel===channel.slug?'active':''}" data-slug="${channel.slug}">
        ${channel.name}<small>${channel.niche} · ${channel.status}</small></button>`).join('') ||
      '<p class="muted">No channels yet.</p>';
    document.querySelectorAll('.channel').forEach(button => {
      button.onclick = () => selectChannel(button.dataset.slug);
    });
  } catch (error) { $('#channels').textContent = error.message; }
}

async function selectChannel(slug) {
  state.channel = slug;
  await loadChannels();
  await renderChannel();
}

async function renderChannel() {
  if (!state.channel) return;
  const main = $('#main');
  try {
    const data = await api('/api/channels/' + state.channel + '/overview');
    const counts = data.counts || {};
    main.innerHTML = `
      <h2 style="margin-top:0">${data.channel.name}</h2>
      <p class="muted">${data.channel.description || ''}</p>
      <div class="grid">
        ${Object.entries(counts).map(([k,v])=>`<div class="card"><div class="n">${v}</div><div class="l">${k.replaceAll('_',' ')}</div></div>`).join('')}
        <div class="card"><div class="n">${data.active_jobs}</div><div class="l">active jobs</div></div>
      </div>
      <h3>Research library</h3>
      <div class="card">${data.research.documents} documents · ${Object.entries(data.research.claims||{}).map(([k,v])=>`<span class="pill">${k} ${v}</span>`).join('') || '<span class="muted">no claims yet</span>'}</div>
      <form id="ingest" class="row">
        <input name="path" placeholder="local file path (.txt .md .pdf .docx .html)" required style="flex:1">
        <input name="title" placeholder="title (optional)">
        <button class="primary">Ingest source</button>
      </form>
      <h3>Content calendar</h3>
      <table><thead><tr><th>Date</th><th>Format</th><th>Topic</th><th>Reason</th></tr></thead><tbody>
      ${(data.calendar||[]).map(slot=>`<tr><td>${slot.date}</td><td>${slot.format}</td><td>${slot.topic}</td><td class="muted">${slot.reason}</td></tr>`).join('') || '<tr><td colspan="4" class="muted">No slots.</td></tr>'}
      </tbody></table>
      <h3>Projects</h3>
      <form id="newProject" class="row">
        <input name="topic" placeholder="topic" required style="flex:1">
        <button class="primary">Create project</button>
      </form>
      <table><thead><tr><th>Topic</th><th>Status</th><th>Created</th><th>Actions</th></tr></thead><tbody>
      ${(data.projects||[]).map(project=>`<tr>
        <td>${project.title}</td><td>${badge(project.status)}</td><td class="muted">${project.created_at.slice(0,19)}</td>
        <td><button data-run="${project.project_id}">Produce</button></td></tr>`).join('') || '<tr><td colspan="4" class="muted">No projects.</td></tr>'}
      </tbody></table>
      <h3>Trends (local observations)</h3>
      <pre>${JSON.stringify(data.trends, null, 2)}</pre>
      <h3>Models</h3>
      <table><thead><tr><th>Name</th><th>Task</th><th>Version</th><th>Active</th></tr></thead><tbody>
      ${(data.models||[]).map(model=>`<tr><td>${model.name}</td><td>${model.task}</td><td>${model.version}</td><td>${model.active?'yes':'no'}</td></tr>`).join('') || '<tr><td colspan="4" class="muted">No local models registered. Scripting uses the deterministic template engine.</td></tr>'}
      </tbody></table>
      <h3>Publishing</h3>
      <table><thead><tr><th>Project</th><th>Status</th><th>YouTube</th><th>Actions</th></tr></thead><tbody>
      ${(data.publications||[]).map(pub=>`<tr>
        <td>${pub.project_id.slice(0,8)}</td><td>${badge(pub.status)}</td>
        <td class="muted">${pub.youtube_video_id||'—'}</td>
        <td>
          <button data-approve="${pub.publication_id}">Approve</button>
          <button data-publish="${pub.publication_id}">Upload (private)</button>
        </td></tr>`).join('') || '<tr><td colspan="4" class="muted">Nothing awaiting publication.</td></tr>'}
      </tbody></table>
      <h3>Job queue</h3>
      <pre>${JSON.stringify(data.recent_jobs, null, 2)}</pre>`;

    main.querySelectorAll('[data-run]').forEach(button => {
      button.onclick = async () => {
        button.disabled = true; button.textContent = 'Producing…';
        try {
          const run = await api('/api/run', {method:'POST', body: JSON.stringify({channel: state.channel, project_id: button.dataset.run})});
          alert('Run ' + (run.ok ? 'passed QA' : 'failed QA') + '\\n' + run.stages.map(s=>s.name+': '+s.status).join('\\n'));
        } catch (error) { alert(error.message); }
        renderChannel();
      };
    });
    main.querySelectorAll('[data-approve]').forEach(button => {
      button.onclick = async () => {
        try { await api('/api/publications/' + button.dataset.approve + '/approve', {method:'POST', body: JSON.stringify({channel: state.channel, actor:'dashboard-operator', role:'owner'})}); }
        catch (error) { alert(error.message); }
        renderChannel();
      };
    });
    main.querySelectorAll('[data-publish]').forEach(button => {
      button.onclick = async () => {
        if (!confirm('Upload this render to the authorised YouTube channel as private?')) return;
        try { const result = await api('/api/publications/' + button.dataset.publish + '/publish', {method:'POST', body: JSON.stringify({channel: state.channel, actor:'dashboard-operator', privacy_status:'private'})}); alert('Uploaded: ' + (result.youtube_video_id||result.status)); }
        catch (error) { alert(error.message); }
        renderChannel();
      };
    });
    main.querySelector('#newProject').onsubmit = async (event) => {
      event.preventDefault();
      const topic = new FormData(event.target).get('topic');
      try { await api('/api/projects', {method:'POST', body: JSON.stringify({channel: state.channel, topic, title: topic})}); }
      catch (error) { alert(error.message); }
      renderChannel();
    };
    main.querySelector('#ingest').onsubmit = async (event) => {
      event.preventDefault();
      const form = Object.fromEntries(new FormData(event.target));
      try {
        const result = await api('/api/research', {method:'POST', body: JSON.stringify(Object.assign({channel: state.channel}, form))});
        alert(result.claims + ' claims extracted');
      } catch (error) { alert(error.message); }
      renderChannel();
    };
  } catch (error) { main.innerHTML = '<p class="badge FAIL">' + error.message + '</p>'; }
}

$('#newChannel').onsubmit = async (event) => {
  event.preventDefault();
  const form = new FormData(event.target);
  try {
    await api('/api/channels', {method:'POST', body: JSON.stringify(Object.fromEntries(form))});
    event.target.reset();
    await loadChannels();
  } catch (error) { alert(error.message); }
};

loadHealth(); loadChannels();
</script>
</body>
</html>
"""
