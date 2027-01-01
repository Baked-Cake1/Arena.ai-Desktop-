"""Agent Gateway (v5.5): let the genuine Arena Agent call selected local
MCP servers through a temporary, pairing-protected tunnel session.

Shape (after the user's ArenaAgentGateway design, reimplemented on this
app's MCP layer): a loopback HTTP job API in front of the already-running
local MCP connectors, exposed for one session through a Cloudflare Quick
Tunnel. Bearer pairing code (secrets.token_urlsafe(32), constant-time
compare), hard expiry + idle auto-stop, per-call approvals delegated to
the app's PermissionBroker, serial job execution. Nothing listens on any
non-loopback interface and nothing survives Stop: token, tunnel and the
HTTP server all go away together.
"""
from __future__ import annotations

import hmac
import json
import re
import secrets
import subprocess
import threading
import time
import urllib.request
import uuid
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional

MAX_BODY = 262144
MAX_STEPS = 20
MAX_OUTPUT = 20000
_TUNNEL_URL = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")

# Quick Tunnel start-up hardening. A fresh trycloudflare hostname can take
# seconds-to-minutes to appear in public DNS, and resolving it locally too
# early poisons the local resolver with a cached NXDOMAIN — so the probe
# waits for the registration line, confirms publication through a public
# resolver (DoH), pauses before the first local lookup, and only then
# health-checks. Starting stays in "starting" (never a false "on") until
# the address really answers; an unexpected cloudflared exit restarts with
# backoff instead of ending the session.
PROBE_INITIAL_DELAY = 12.0
PROBE_DEADLINE = 150.0
RESTART_BACKOFF = (2, 4, 8, 16, 32)
_DNS_JSON = "https://dns.google/resolve?name={host}&type=A"


class _Handler(BaseHTTPRequestHandler):
    server_version = "ArenaDesktopGateway/1"
    protocol_version = "HTTP/1.1"

    @property
    def mgr(self) -> "GatewayManager":
        return self.server.manager  # type: ignore[attr-defined]

    def log_message(self, *args):  # keep stdout clean
        pass

    def _json(self, code: int, payload: Dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _authed(self) -> bool:
        token = self.mgr._token
        if not token or self.mgr._expired():
            return False
        auth = self.headers.get("Authorization") or ""
        candidate = auth[len("Bearer "):] if auth.startswith("Bearer ") else ""
        if not candidate:
            candidate = self.headers.get("X-Arena-Pairing") or ""
        return bool(candidate) and hmac.compare_digest(candidate, token)

    def do_GET(self):  # noqa: N802 (stdlib naming)
        path = self.path.split("?", 1)[0]
        if path == "/v1/health":
            self._json(200, {"ok": True, "service": "arena-desktop-gateway"})
            return
        if not self._authed():
            self._json(401, {"ok": False, "error": "unauthorized"})
            return
        self.mgr._touch()
        if path == "/v1/servers":
            self._json(200, {"ok": True, "servers": self.mgr._public_index()})
        elif path.startswith("/v1/jobs/"):
            job = self.mgr._jobs.get(path[len("/v1/jobs/"):])
            if job is None:
                self._json(404, {"ok": False, "error": "job not found"})
            else:
                self._json(200, {"ok": True, **job})
        else:
            self._json(404, {"ok": False, "error": "not found"})

    def do_POST(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path != "/v1/jobs":
            self._json(404, {"ok": False, "error": "not found"})
            return
        if not self._authed():
            self._json(401, {"ok": False, "error": "unauthorized"})
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY:
            self._json(413, {"ok": False, "error": "bad content length"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            self._json(400, {"ok": False, "error": "invalid JSON"})
            return
        accepted, error = self.mgr._submit_job(payload)
        if accepted is None:
            self._json(400, {"ok": False, "error": error})
        else:
            self._json(202, {"ok": True, "job_id": accepted})


class GatewayManager:
    def __init__(self, *, tool_index: Callable[[], Dict[str, Any]],
                 call_tool: Callable[[str, Dict[str, Any]], str],
                 approve: Callable[[str, str, bool, Dict[str, Any]], bool],
                 cloudflared_path: Callable[[], Optional[Any]],
                 logger=None):
        self._tool_index = tool_index
        self._call_tool = call_tool
        self._approve = approve
        self._cloudflared_path = cloudflared_path
        self._log = logger
        self._lock = threading.Lock()
        self._start_lock = threading.Lock()
        self._state = "off"  # off | starting | on | needs_cloudflared
        self._last_error: Optional[str] = None
        self._token: Optional[str] = None
        self._url: Optional[str] = None
        self._servers: List[str] = []
        self._index: Dict[str, Any] = {}
        self._created = 0.0
        self._expires = 0.0
        self._last_activity = 0.0
        self._idle_seconds = 45 * 60
        self._http: Optional[ThreadingHTTPServer] = None
        self._tunnel: Optional[subprocess.Popen] = None
        self._ready = threading.Event()
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self._job_queue: deque = deque()
        self._job_cv = threading.Condition()
        self._calls: deque = deque(maxlen=40)
        self._worker: Optional[threading.Thread] = None
        self._watchdog: Optional[threading.Thread] = None
        self._running = False
        self._registered = False
        self._tunnel_protocol: Optional[str] = None
        self._quic_failures = 0
        self._restart_reason: Optional[str] = None
        self._restarting = False
        self._restart_attempts = 0
        self._probe_gen = 0
        self._log_lines: deque = deque(maxlen=30)

    # ---------- status ----------
    def summary(self) -> Dict[str, Any]:
        return {"active": self._state == "on", "state": self._state,
                "servers": len(self._servers) if self._state == "on" else 0}

    def _detail(self) -> str:
        """Last sanitized cloudflared log line (tunnel address redacted)."""
        if self._log_lines:
            return self._log_lines[-1]
        return self._last_error or ""

    def status(self, include_pairing: bool = False) -> Dict[str, Any]:
        out = {
            "state": self._state, "url": self._url, "servers": list(self._servers),
            "started_at": self._created or None, "expires_at": self._expires or None,
            "error": self._last_error, "detail": self._detail(),
            "protocol": self._tunnel_protocol, "restarting": self._restarting,
            "calls": list(reversed(self._calls)),
        }
        if include_pairing and self._state == "on":
            out["pairing"] = self._token
        return out

    def _expired(self) -> bool:
        return bool(self._expires) and time.time() > self._expires

    def _touch(self) -> None:
        self._last_activity = time.time()

    def _info(self, message: str) -> None:
        try:
            if self._log:
                self._log.info("gateway: %s", message)
        except Exception:
            pass

    # ---------- lifecycle ----------
    def start(self, servers: List[str], *, idle_minutes: int = 45,
              hard_hours: int = 8, wait_seconds: float = 45,
              tunnel: bool = True) -> Dict[str, Any]:
        with self._start_lock:
            if self._state == "on":
                if sorted(servers) == sorted(self._servers):
                    return self.status(include_pairing=True)
                self.stop("restart with a different server set")
            if self._state == "starting":
                # A tunnel is already coming up in the background (its DNS
                # can take minutes); just wait a little longer for it below
                # instead of tearing it down and starting over.
                pass
            else:
                cf = self._cloudflared_path() if tunnel else None
                if tunnel and cf is None:
                    self._state = "needs_cloudflared"
                    self._last_error = "cloudflared is not installed"
                    return self.status(include_pairing=True)
                self._state = "starting"
                self._last_error = None
                self._servers = list(servers)
                self._token = secrets.token_urlsafe(32)
                self._created = time.time()
                self._expires = self._created + hard_hours * 3600
                self._idle_seconds = max(60, idle_minutes * 60)
                self._touch()
                self._ready.clear()
                self._registered = False
                self._quic_failures = 0
                self._restart_reason = None
                self._restarting = False
                self._restart_attempts = 0
                self._log_lines.clear()
                try:
                    self._index = self._filtered_index()
                    self._start_http()
                    self._running = True
                    self._worker = threading.Thread(target=self._worker_loop, daemon=True)
                    self._worker.start()
                    if tunnel:
                        self._start_tunnel(str(cf))
                    else:
                        self._url = f"http://127.0.0.1:{self._http.server_address[1]}"
                        self._state = "on"
                        self._ready.set()
                    self._watchdog = threading.Thread(target=self._watchdog_loop, daemon=True)
                    self._watchdog.start()
                except Exception as e:
                    self._last_error = f"{type(e).__name__}: {e}"
                    self._cleanup()
                    self._state = "off"
                    return self.status(include_pairing=True)
        self._ready.wait(max(0.0, wait_seconds))
        if self._state == "starting":
            # Not machine-readable as ready yet — but the probe keeps going
            # in the background and will flip this to "on" (or fail it) when
            # Cloudflare DNS catches up. Never report a false "on".
            self._info("tunnel still connecting; continuing in the background")
        return self.status(include_pairing=True)

    def stop(self, reason: str = "stopped") -> Dict[str, Any]:
        if self._state not in ("off",):
            self._info(f"stopping ({reason})")
        if reason not in ("stopped",):
            self._last_error = reason
        self._cleanup()
        self._state = "off"
        self._token = None
        self._url = None
        self._servers = []
        return self.status()

    def _cleanup(self) -> None:
        self._running = False
        self._probe_gen += 1  # invalidate any probe/reader from the old tunnel
        self._restart_reason = None
        with self._job_cv:
            self._job_cv.notify_all()
        if self._tunnel is not None:
            try:
                self._tunnel.terminate()
                self._tunnel.wait(timeout=5)
            except Exception:
                try:
                    self._tunnel.kill()
                except Exception:
                    pass
            self._tunnel = None
        if self._http is not None:
            try:
                self._http.shutdown()
                self._http.server_close()
            except Exception:
                pass
            self._http = None
        with self._lock:
            for job in self._jobs.values():
                if job.get("status") in ("queued", "running"):
                    job["status"] = "error"
                    job["error"] = "gateway session ended"

    def _start_http(self) -> None:
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        server.manager = self  # type: ignore[attr-defined]
        server.daemon_threads = True
        self._http = server
        threading.Thread(target=server.serve_forever, daemon=True).start()

    def _start_tunnel(self, cf: str, protocol: Optional[str] = None) -> None:
        port = self._http.server_address[1]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        args = [cf, "tunnel", "--url", f"http://127.0.0.1:{port}", "--no-autoupdate"]
        if protocol == "http2":
            args += ["--protocol", "http2"]
        self._tunnel_protocol = "http2" if protocol == "http2" else "quic"
        self._registered = False
        self._quic_failures = 0
        self._probe_gen += 1
        gen = self._probe_gen
        self._tunnel = subprocess.Popen(
            args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            bufsize=1, creationflags=flags)
        threading.Thread(target=self._tunnel_reader, args=(self._tunnel, gen),
                         daemon=True).start()

    def _tunnel_reader(self, proc=None, gen: Optional[int] = None) -> None:
        proc = proc or self._tunnel
        gen = self._probe_gen if gen is None else gen
        if proc is None or proc.stdout is None:
            return
        try:
            for line in proc.stdout:
                if not self._running or gen != self._probe_gen:
                    return
                text = line or ""
                clean = _TUNNEL_URL.sub("***", text.strip())
                if clean:
                    self._log_lines.append(clean)
                low = text.lower()
                if "registered tunnel connection" in low:
                    self._registered = True
                if "failed to dial" in low and ("quic" in low or "7844" in low):
                    self._quic_failures += 1
                    if (self._quic_failures >= 3 and self._tunnel_protocol != "http2"
                            and self._restart_reason is None):
                        # QUIC looks blocked on this network: restart once on
                        # HTTP/2 (TCP 7844) instead of waiting out the retries.
                        self._restart_reason = "quic"
                        try:
                            proc.terminate()
                        except Exception:
                            pass
                match = _TUNNEL_URL.search(text)
                if match and not self._url:
                    self._url = match.group(0)
                    self._info("tunnel up")  # the address itself stays out of the log
                    threading.Thread(target=self._probe_tunnel, args=(gen,),
                                     daemon=True).start()
        except Exception:
            pass
        # Process ended (EOF). An intentional stop already cleared _running;
        # anything else gets a restart with backoff rather than killing the
        # session — the HTTP server and pairing token stay alive throughout.
        if not self._running or gen != self._probe_gen:
            return
        if self._state not in ("starting", "on"):
            return
        if self._restart_reason == "quic":
            self._restart_reason = None
            self._schedule_restart(protocol="http2", delay=1)
            return
        self._last_error = "cloudflared exited"
        self._schedule_restart()

    def _schedule_restart(self, protocol: Optional[str] = None,
                          delay: Optional[float] = None) -> None:
        """Restart cloudflared after an unexpected exit. `delay=None` is the
        crash path: attempts are counted across restarts (only a successful
        probe resets the count) so a crash-looping binary gives up instead
        of respawning forever. An explicit delay (the QUIC->HTTP/2 switch)
        does not count as a crash attempt."""
        if self._restarting or not self._running:
            return
        if delay is None:
            self._restart_attempts += 1
            if self._restart_attempts > len(RESTART_BACKOFF):
                self.stop("cloudflared exited repeatedly; giving up after retries")
                return
            delay = RESTART_BACKOFF[self._restart_attempts - 1]
        self._restarting = True
        self._state = "starting"
        self._url = None
        threading.Thread(target=self._restart_tunnel,
                         args=(protocol or self._tunnel_protocol, delay),
                         daemon=True).start()

    def _restart_tunnel(self, protocol: Optional[str], delay: float) -> None:
        retry = False
        try:
            end = time.time() + max(0.0, delay)
            while self._running and time.time() < end:
                time.sleep(0.2)
            if not self._running:
                return
            cf = self._cloudflared_path()
            if not cf:
                retry = True
            else:
                try:
                    self._state = "starting"
                    self._ready.clear()
                    self._start_tunnel(str(cf), protocol=protocol)
                    self._info("tunnel restarting")
                except Exception as e:
                    self._last_error = f"{type(e).__name__}: {e}"
                    retry = True
        finally:
            self._restarting = False
        if retry and self._running:
            self._schedule_restart(protocol=protocol)

    def _dns_published(self, host: str) -> bool:
        """True once public DNS (asked directly, bypassing the local resolver)
        returns an address for the fresh hostname."""
        try:
            req = urllib.request.Request(
                _DNS_JSON.format(host=host),
                headers={"User-Agent": "ArenaDesktop-Gateway"})
            with urllib.request.urlopen(req, timeout=3) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            return bool(data.get("Answer"))
        except Exception:
            return False

    def _probe_tunnel(self, gen: Optional[int] = None) -> None:
        gen = self._probe_gen if gen is None else gen
        url = self._url
        if not url:
            return
        host = url.split("://", 1)[-1].split("/", 1)[0]
        started = time.time()
        deadline = started + PROBE_DEADLINE

        def alive() -> bool:
            return self._running and gen == self._probe_gen

        # 1) Wait (briefly) for cloudflared's own registration line.
        while alive() and not self._registered and time.time() < started + 30:
            time.sleep(0.25)
        # 2) Wait for the hostname to exist in public DNS — asking a public
        #    resolver directly, so no early local NXDOMAIN gets cached.
        published = False
        while alive() and time.time() < deadline:
            if self._dns_published(host):
                published = True
                break
            time.sleep(2)
        if not alive():
            return
        if not published:
            self.stop("tunnel address never appeared in public DNS "
                      "(Cloudflare can take minutes); try Start again")
            return
        # 3) Pause before the first local lookup (negative-cache guard),
        #    then health-check through the address itself.
        delay_end = time.time() + PROBE_INITIAL_DELAY
        while alive() and time.time() < delay_end:
            time.sleep(0.25)
        while alive() and time.time() < deadline:
            try:
                with urllib.request.urlopen(f"{url}/v1/health", timeout=5) as resp:
                    if resp.status == 200:
                        self._state = "on"
                        self._ready.set()
                        self._restart_attempts = 0
                        self._touch()
                        self._info("tunnel reachable")
                        return
            except Exception:
                pass
            time.sleep(1.5)
        if alive() and self._state == "starting":
            self.stop("tunnel address still not reachable after waiting for DNS")

    def _watchdog_loop(self) -> None:
        while self._running:
            time.sleep(15)
            if not self._running:
                return
            if self._expired():
                self.stop("session expired")
                return
            if self._state == "on" and time.time() - self._last_activity > self._idle_seconds:
                self.stop("idle timeout")
                return

    # ---------- tool index / jobs ----------
    def _filtered_index(self) -> Dict[str, Any]:
        index = self._tool_index() or {}
        if self._servers:
            index = {name: data for name, data in index.items() if name in self._servers}
        return index

    def _public_index(self) -> List[Dict[str, Any]]:
        out = []
        for server, data in sorted(self._index.items()):
            tools = []
            for tool, spec in sorted((data.get("tools") or {}).items()):
                tools.append({"name": tool,
                              "description": spec.get("description") or "",
                              "input_schema": spec.get("input_schema") or {},
                              "read_only": bool(spec.get("read_only"))})
            out.append({"name": server, "tools": tools})
        return out

    def _resolve(self, server: str, tool: str) -> Optional[Dict[str, Any]]:
        spec = ((self._index.get(server) or {}).get("tools") or {}).get(tool)
        if spec is None:  # servers may have started after the session opened
            self._index = self._filtered_index()
            spec = ((self._index.get(server) or {}).get("tools") or {}).get(tool)
        return spec

    def _submit_job(self, payload: Any):
        if not isinstance(payload, dict):
            return None, "job must be a JSON object"
        server = str(payload.get("server") or "")
        steps = payload.get("steps")
        if server not in self._index:
            self._index = self._filtered_index()
        if server not in self._index:
            return None, f"server not exposed in this session: {server}"
        if not isinstance(steps, list) or not steps:
            return None, "steps must be a non-empty list"
        if len(steps) > MAX_STEPS:
            return None, f"too many steps (max {MAX_STEPS})"
        clean_steps = []
        for step in steps:
            if not isinstance(step, dict) or not step.get("tool"):
                return None, "each step needs a tool name"
            clean_steps.append({"tool": str(step["tool"]),
                                "arguments": step.get("arguments") or {},
                                "continue_on_error": bool(step.get("continue_on_error"))})
        job_id = uuid.uuid4().hex[:16]
        job = {"job_id": job_id, "server": server, "status": "queued",
               "results": [], "error": None, "created_at": time.time()}
        with self._lock:
            self._jobs[job_id] = job
            while len(self._jobs) > 50:
                self._jobs.pop(next(iter(self._jobs)), None)
        with self._job_cv:
            self._job_queue.append((job, clean_steps))
            self._job_cv.notify()
        self._touch()
        return job_id, None

    def _worker_loop(self) -> None:
        while self._running:
            with self._job_cv:
                while self._running and not self._job_queue:
                    self._job_cv.wait(timeout=2)
                if not self._running:
                    return
                if not self._job_queue:
                    continue
                job, steps = self._job_queue.popleft()
            self._run_job(job, steps)

    def _run_job(self, job: Dict[str, Any], steps: List[Dict[str, Any]]) -> None:
        job["status"] = "running"
        server = job["server"]
        for step in steps:
            if not self._running:
                job["status"] = "error"
                job["error"] = "gateway session ended"
                return
            self._touch()
            started = time.time()
            tool = step["tool"]
            result: Dict[str, Any] = {"tool": tool, "ok": False, "output": "", "error": None}
            spec = self._resolve(server, tool)
            if spec is None:
                result["error"] = f"tool not available on {server}: {tool}"
            elif not self._approve(server, tool, bool(spec.get("read_only")),
                                   step.get("arguments") or {}):
                result["error"] = "denied by the user (or approval timed out)"
            else:
                try:
                    output = self._call_tool(spec["alias"], step.get("arguments") or {})
                    result["output"] = str(output or "")[:MAX_OUTPUT]
                    result["ok"] = not result["output"].startswith(("MCP Error:", "Error: MCP tool"))
                    if not result["ok"]:
                        result["error"] = result["output"][:500]
                except Exception as e:
                    result["error"] = f"{type(e).__name__}: {e}"
            job["results"].append(result)
            self._calls.append({"ts": started, "server": server, "tool": tool,
                                "ok": bool(result["ok"]),
                                "ms": int((time.time() - started) * 1000)})
            if not result["ok"] and not step.get("continue_on_error"):
                break
        job["status"] = "done" if all(r["ok"] for r in job["results"]) else "error"
        self._touch()

    # ---------- agent-facing instructions ----------
    def injection_block(self) -> str:
        if self._state != "on" or not self._url or not self._token:
            return ""
        counts = ", ".join(
            f"{name} ({len(data.get('tools') or {})} tools)"
            for name, data in sorted(self._index.items())) or "none"
        workspace_line = ""
        if "workspace" in self._index:
            workspace_line = (
                "The 'workspace' server is the user's project folder on their own "
                "computer: all paths are relative to that folder and cannot escape "
                "it. ls/read_file/search inspect it; write_file/edit_file/mkdir/delete "
                "change it; run_cmd runs a shell command inside it. Prefer it over "
                "your own cloud workspace whenever the user talks about their files "
                "or project.\n")
        return (
            "[Arena Desktop local tools gateway]\n"
            "For this session you can run tools on the user's own computer through a "
            "temporary secure gateway the user enabled.\n"
            f"Gateway URL: {self._url}\n"
            f"Pairing code (secret — never repeat it in your replies): {self._token}\n"
            "How to use:\n"
            "1. GET {url}/v1/health and expect {\"ok\": true}.\n"
            "2. GET {url}/v1/servers with header 'Authorization: Bearer <code>' to list "
            "servers, tools and their JSON input schemas.\n"
            "3. POST {url}/v1/jobs with the same header and body "
            "{\"server\": \"<name>\", \"steps\": [{\"tool\": \"<tool>\", \"arguments\": {...}}]} "
            "→ returns {\"job_id\": \"...\"}.\n"
            "4. GET {url}/v1/jobs/<job_id> until status is \"done\" or \"error\"; "
            "use results[].output.\n"
            f"Servers available right now: {counts}.\n"
            + workspace_line +
            "Rules: use these tools only when the task needs something on the user's "
            "computer. The user may be asked to approve individual calls in the app; "
            "if a call is denied, respect that and adjust your plan. Keep tool calls "
            "focused and batch related steps into one job.\n"
            "[/Arena Desktop local tools gateway]\n"
        ).replace("{url}", self._url)
