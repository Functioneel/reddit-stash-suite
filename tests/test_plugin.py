import importlib.util
import io
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

PLUGIN = os.path.join(os.path.dirname(__file__), "..", "plugins", "reddit-stash-agent", "reddit-stash-agent.py")
spec = importlib.util.spec_from_file_location("rsa_plugin", PLUGIN)
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)
plugin.POLL_SECONDS = 0


class FakeAgent:
    url = "http://agent"

    def __init__(self, statuses, start_error=None):
        self.statuses = list(statuses)
        self.start_error = start_error
        self.calls = []

    def request(self, path, method="GET", body=None, timeout=20):
        self.calls.append((method, path, body))
        if path == "/api/sync":
            if self.start_error:
                raise self.start_error
            return {"accepted": True}
        if path == "/api/status":
            return self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        if path.startswith("/api/logs"):
            return {"lines": ["boom"]}
        if path == "/api/config":
            return dict(body, next_run_at=None)
        if path == "/api/dashboard":
            return {"status": {"running": False}, "downloads": {"downloads": []}}
        if path == "/api/download":
            return self.statuses[0]
        if path.startswith("/api/download/"):
            return self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        raise AssertionError(path)


def running(step):
    return {"running": True, "step": step, "step_count": 7, "step_label": f"s{step}", "progress": (step - 1) / 7}


def test_sync_task_follows_until_success(capsys):
    agent = FakeAgent([running(1), running(2), {"running": False, "last_result": "success", "summary": {"a": 1}}])
    result = plugin.run_mode("sync", agent, {}, as_task=True)

    assert result["last_result"] == "success"
    err = capsys.readouterr().err
    assert "\x01i\x02Step 2/7: s2" in err
    assert "\x01p\x021.000" in err


def test_sync_task_attaches_to_running_sync():
    agent = FakeAgent(
        [running(3), {"running": False, "last_result": "success"}],
        start_error=plugin.AgentError("busy", 409),
    )
    assert plugin.run_mode("sync", agent, {}, as_task=True)["last_result"] == "success"


def test_sync_task_fails_on_failed_sync():
    agent = FakeAgent([{"running": False, "last_result": "failed", "last_error": "Stash down"}])
    with pytest.raises(RuntimeError, match="Stash down"):
        plugin.run_mode("sync", agent, {})


def test_status_is_read_only():
    agent = FakeAgent([{"running": False}])
    plugin.run_mode("status", agent, {"enabled": False})
    assert agent.calls == [("GET", "/api/status", None)]


def test_config_defaults_interval():
    agent = FakeAgent([{}])
    result = plugin.run_mode("config", agent, {"enabled": True, "interval_hours": 0})
    assert result["interval_hours"] == 6.0


def test_agent_requires_url():
    with pytest.raises(RuntimeError, match="Agent URL"):
        plugin.Agent({})


def test_download_post_follows_job(capsys):
    queued = {"id": "j1", "status": "queued", "log": []}
    running_job = {"id": "j1", "status": "running", "step": 3, "step_count": 5, "step_label": "Download",
                   "progress": 0.4, "log": ["Downloading: x"]}  # fmt: skip
    done = dict(running_job, status="success", log=["Downloading: x", "Done"], result={"image_ids": ["1"]})
    agent = FakeAgent([queued, running_job, done])

    result = plugin.run_mode("download_post", agent, {}, args={"url": "https://redd.it/abc"})
    assert result["result"]["image_ids"] == ["1"]
    assert agent.calls[0] == ("POST", "/api/download", {"url": "https://redd.it/abc"})
    err = capsys.readouterr().err
    assert err.count("Downloading: x") == 1
    assert "\x01i\x02Step 3/5: Download" in err


def test_download_post_reports_error_code():
    failed = {"id": "j1", "status": "failed", "error_code": "cookies_expired", "error": "expired", "log": []}
    with pytest.raises(RuntimeError, match=r"\(cookies_expired\): expired"):
        plugin.run_mode("download_post", FakeAgent([failed]), {}, args={"url": "https://redd.it/abc"})


def test_download_post_needs_url():
    with pytest.raises(RuntimeError, match="url"):
        plugin.run_mode("download_post", FakeAgent([{}]), {}, args={})


def test_set_cookies_mode():
    class CookieAgent(FakeAgent):
        def request(self, path, method="GET", body=None, timeout=20):
            self.calls.append((method, path, body))
            return {"present": True, "expires_at": "2027-01-21T00:00:00+00:00"}

    agent = CookieAgent([{}])
    result = plugin.run_mode("set_cookies", agent, {}, args={"cookies": "[...]"})
    assert result["present"] is True
    assert agent.calls == [("PUT", "/api/cookies", {"cookies": "[...]"})]

    with pytest.raises(RuntimeError, match="cookies"):
        plugin.run_mode("set_cookies", agent, {}, args={})


def test_dashboard_mode():
    agent = FakeAgent([{}])
    result = plugin.run_mode("dashboard", agent, {})
    assert agent.calls == [("GET", "/api/dashboard", None)]
    assert result["status"]["running"] is False


def test_climax_mode_skips_agent_settings(monkeypatch, capsys):
    monkeypatch.setattr(plugin, "get_settings", lambda plugin_input: (_ for _ in ()).throw(AssertionError("queried")))
    calls = []
    monkeypatch.setattr(
        plugin,
        "run_mode",
        lambda mode, agent, settings, as_task, args, plugin_input: (
            calls.append((mode, agent, settings)) or {"ok": True}
        ),
    )
    monkeypatch.setattr(plugin.sys, "argv", ["plugin.py"])
    monkeypatch.setattr(
        plugin.sys,
        "stdin",
        io.StringIO(json.dumps({"args": {"mode": "climax_session", "action": "start", "climax_url": "http://x"}})),
    )
    plugin.main()
    assert calls == [("climax_session", None, {})]
    assert json.loads(capsys.readouterr().out) == {"output": {"ok": True}}


class _KeepAliveHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    client_ports = []
    close_after = set()
    requests_seen = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        type(self).client_ports.append(self.client_address[1])
        type(self).requests_seen.append(self.path)
        if self.path.endswith("/api/error"):
            payload = json.dumps({"detail": "missing"}).encode()
            self.send_response(404)
        else:
            payload = json.dumps({"path": self.path}).encode()
            self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        if any(self.path.endswith(path) for path in type(self).close_after):
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)


def test_agent_reuses_http_connection_and_reconnects():
    _KeepAliveHandler.client_ports = []
    _KeepAliveHandler.requests_seen = []
    _KeepAliveHandler.close_after = {"/api/close"}
    server = ThreadingHTTPServer(("127.0.0.1", 0), _KeepAliveHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    agent = plugin.Agent({"agent_url": f"http://127.0.0.1:{server.server_port}/base", "agent_token": "t"})
    try:
        assert agent.request("/api/health")["path"] == "/base/api/health"
        assert agent.request("/api/status")["path"] == "/base/api/status"
        assert len(set(_KeepAliveHandler.client_ports)) == 1

        with pytest.raises(plugin.AgentError) as error:
            agent.request("/api/error")
        assert error.value.status == 404 and "missing" in str(error.value)
        # HTTP error keeps the keep-alive connection usable for the next request.
        assert agent.request("/api/health")["path"] == "/base/api/health"
        assert len(set(_KeepAliveHandler.client_ports)) == 1

        # Server announced Connection: close; client reconnects on the next call.
        assert agent.request("/api/close")["path"] == "/base/api/close"
        assert agent.request("/api/health")["path"] == "/base/api/health"
        assert len(_KeepAliveHandler.client_ports) == 6
        assert _KeepAliveHandler.client_ports[-1] != _KeepAliveHandler.client_ports[-2]
    finally:
        agent.close()
        server.shutdown()
        server.server_close()


def test_agent_reconnects_after_socket_closed():
    _KeepAliveHandler.client_ports = []
    _KeepAliveHandler.requests_seen = []
    _KeepAliveHandler.close_after = set()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _KeepAliveHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    agent = plugin.Agent({"agent_url": f"http://127.0.0.1:{server.server_port}", "agent_token": ""})
    try:
        assert agent.request("/api/status")["path"] == "/api/status"
        # Simulate a dead idle socket; the request helper retries once and reconnects.
        agent._conn.close()
        assert agent.request("/api/health")["path"] == "/api/health"
    finally:
        agent.close()
        server.shutdown()
        server.server_close()


def test_agent_rejects_bad_url_and_unreachable():
    with pytest.raises(RuntimeError, match="Invalid Agent URL"):
        plugin.Agent({"agent_url": "ftp://x"})
    agent = plugin.Agent({"agent_url": "http://127.0.0.1:1", "agent_token": ""})
    try:
        with pytest.raises(plugin.AgentError, match="Could not reach agent"):
            agent.request("/api/health", timeout=0.2)
    finally:
        agent.close()
