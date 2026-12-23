#!/usr/bin/env python3
"""Stash plugin that controls the Reddit Stash Agent over its HTTP API.

Mode comes from argv[1] (tasks, via execArgs) or args.mode (runPluginOperation).
Logs and progress go to stderr in Stash's plugin log format, the result to stdout
as {"output": ...} or {"error": ...}.
"""

import base64
import http.client
import json
import os
import socket
import ssl
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

PLUGIN_ID = "reddit-stash-agent"
POLL_SECONDS = 1


# Stash plugin log protocol: SOH + level + STX + message on stderr.
def _log(level, message):
    for line in str(message).splitlines() or [""]:
        sys.stderr.write(f"\x01{level}\x02{line}\n")
    sys.stderr.flush()


def log_info(message):
    _log("i", message)


def log_warning(message):
    _log("w", message)


def log_error(message):
    _log("e", message)


def log_progress(value):
    _log("p", f"{min(max(float(value), 0.0), 1.0):.3f}")


class AgentError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def read_input():
    try:
        return json.load(sys.stdin)
    except Exception:
        return {}


def stash_graphql(plugin_input, query):
    connection = plugin_input.get("server_connection") or {}
    scheme = connection.get("Scheme") or "http"
    host = connection.get("Host") or "localhost"
    if host in ("0.0.0.0", "::", ""):
        host = "localhost"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = connection.get("Port") or 9999

    headers = {"Content-Type": "application/json"}
    cookie = connection.get("SessionCookie") or {}
    if cookie.get("Name") and cookie.get("Value"):
        headers["Cookie"] = f"{cookie['Name']}={cookie['Value']}"

    request = urllib.request.Request(
        f"{scheme}://{host}:{port}/graphql",
        data=json.dumps({"query": query}).encode(),
        headers=headers,
        method="POST",
    )

    # Stash talks to itself here; a self-signed certificate is expected.
    context = ssl._create_unverified_context() if scheme == "https" else None
    with urllib.request.urlopen(request, timeout=10, context=context) as response:
        result = json.load(response)

    if result.get("errors"):
        raise RuntimeError(f"Stash GraphQL error: {result['errors']}")
    return result["data"]


def get_settings(plugin_input):
    data = stash_graphql(plugin_input, "query { configuration { plugins } }")
    return (data.get("configuration", {}).get("plugins") or {}).get(PLUGIN_ID) or {}


def climax_config(plugin_input):
    plugins = {}
    try:
        data = stash_graphql(plugin_input or {}, "query { configuration { plugins } }")
        plugins = (data.get("configuration") or {}).get("plugins") or {}
    except Exception:
        plugins = {}
    climax = plugins.get("climax-bridge") or {}
    base = str(climax.get("s3ClimaxUrl") or "http://localhost:9998").strip().rstrip("/")
    token = str(climax.get("s4ClimaxToken") or "").strip()
    return base, token


def climax_http_json(url, token, payload, timeout=8):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Climax-Token"] = token
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    context = ssl._create_unverified_context() if url.lower().startswith("https://") else None
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
            raw = response.read()
        return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Climax HTTP {exc.code} at {url}: {detail[:300]}") from None
    except Exception as exc:
        raise RuntimeError(f"Climax request failed at {url}: {exc}") from None


def climax_rpc(base, token, cmd, args=None):
    return climax_http_json(base + "/rpc", token, {"cmd": cmd, "args": args or {}})


def climax_heartbeat(base, token, payload):
    return climax_http_json(base + "/heartbeat", token, payload)


def _ws_recv_exact(sock, count):
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise RuntimeError("Climax WebSocket closed unexpectedly")
        buf.extend(chunk)
    return bytes(buf)


def _ws_read_frame(sock):
    first, second = _ws_recv_exact(sock, 2)
    opcode = first & 0x0F
    masked = bool(second & 0x80)
    length = second & 0x7F
    if length == 126:
        length = struct.unpack("!H", _ws_recv_exact(sock, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _ws_recv_exact(sock, 8))[0]
    mask = _ws_recv_exact(sock, 4) if masked else None
    payload = _ws_recv_exact(sock, length) if length else b""
    if mask:
        payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
    return opcode, payload


def _ws_send_text(sock, text):
    data = text.encode("utf-8")
    header = bytearray([0x81])
    length = len(data)
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    mask = os.urandom(4)
    header.extend(mask)
    masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(data))
    sock.sendall(bytes(header) + masked)


def climax_ws_o_event(base, token, scene_id, occurred_at):
    parsed = urllib.parse.urlparse(base)
    scheme = "wss" if parsed.scheme.lower() in ("https", "wss") else "ws"
    host = parsed.hostname or "localhost"
    port = parsed.port or (443 if scheme == "wss" else 80)
    path = "/ws"
    if token:
        path += "?token=" + urllib.parse.quote(token, safe="")
    host_header = parsed.netloc or f"{host}:{port}"

    sock = socket.create_connection((host, port), timeout=5)
    sock.settimeout(5)
    if scheme == "wss":
        sock = ssl._create_unverified_context().wrap_socket(sock, server_hostname=host)
    try:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host_header}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(handshake.encode("ascii"))
        head = b""
        while not head.endswith(b"\r\n\r\n"):
            chunk = sock.recv(4096)
            if not chunk:
                raise RuntimeError("Climax WebSocket handshake failed: connection closed")
            head += chunk
            if len(head) > 16384:
                raise RuntimeError("Climax WebSocket handshake response too large")
        status_line = head.split(b"\r\n", 1)[0].decode("latin1", errors="replace")
        if " 101 " not in status_line:
            raise RuntimeError(f"Climax WebSocket rejected handshake: {status_line}")

        _ws_send_text(
            sock,
            json.dumps(
                {
                    "type": "o_event",
                    "source": "stash",
                    "scene_id": str(scene_id),
                    "occurred_at": int(occurred_at),
                }
            ),
        )
        deadline = time.time() + 5
        while time.time() < deadline:
            opcode, data = _ws_read_frame(sock)
            if opcode == 0x8:
                raise RuntimeError("Climax WebSocket closed before acknowledging O event")
            if opcode != 0x1:
                continue
            message = json.loads(data.decode("utf-8", errors="replace"))
            if message.get("type") == "o_ack":
                return True
            if message.get("type") == "error":
                raise RuntimeError(f"Climax O event failed: {message.get('message')}")
        raise RuntimeError("Climax did not acknowledge the O event in time")
    finally:
        try:
            sock.close()
        except Exception:
            pass


class Agent:
    def __init__(self, settings):
        url = str(settings.get("agent_url") or "").strip().rstrip("/")
        if not url:
            raise RuntimeError("Agent URL is not configured (Settings > Plugins > Reddit Stash Agent)")
        self.url = url
        self.token = str(settings.get("agent_token") or "").strip()
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise RuntimeError(f"Invalid Agent URL: {url}")
        self._scheme = parsed.scheme
        self._host = parsed.hostname
        self._port = parsed.port or (443 if parsed.scheme == "https" else 80)
        self._base_path = parsed.path.rstrip("/")
        self._conn = None

    def _connection(self, timeout):
        if self._conn is None:
            if self._scheme == "https":
                self._conn = http.client.HTTPSConnection(
                    self._host, self._port, timeout=timeout, context=ssl._create_unverified_context()
                )
            else:
                self._conn = http.client.HTTPConnection(self._host, self._port, timeout=timeout)
        else:
            self._conn.timeout = timeout
            if self._conn.sock is not None:
                try:
                    self._conn.sock.settimeout(timeout)
                except OSError:
                    pass
        return self._conn

    def close(self):
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def request(self, path, method="GET", body=None, timeout=20):
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        target = self._base_path + path

        last_error = None
        for attempt in range(2):
            try:
                connection = self._connection(timeout)
                connection.request(method, target, body=data, headers=headers)
                response = connection.getresponse()
                payload = response.read()
                status = response.status
                if response.getheader("Connection", "").lower() == "close":
                    self.close()
                if status >= 400:
                    detail = payload.decode("utf-8", errors="replace")
                    try:
                        detail = json.loads(detail).get("detail", detail)
                    except ValueError:
                        pass
                    raise AgentError(f"Agent returned HTTP {status}: {detail}", status)
                return json.loads(payload) if payload else {}
            except AgentError:
                raise
            except (http.client.HTTPException, OSError) as exc:
                last_error = exc
                self.close()
                if attempt == 0:
                    continue
                break
        raise AgentError(f"Could not reach agent at {self.url}: {last_error}") from None


def push_scheduler_settings(agent, settings):
    interval = settings.get("interval_hours")
    try:
        interval = float(interval)
    except (TypeError, ValueError):
        interval = 0
    body = {"enabled": bool(settings.get("enabled", False)), "interval_hours": interval if interval > 0 else 6.0}
    return agent.request("/api/config", method="PUT", body=body)


def format_summary(summary):
    return ", ".join(f"{key}={value}" for key, value in (summary or {}).items()) or "-"


def follow_sync(agent):
    """Poll the agent until the running sync ends, reporting progress and steps to Stash."""
    last_step = None
    status = agent.request("/api/status")

    while status.get("running"):
        step = status.get("step")
        if step and step != last_step:
            last_step = step
            log_info(f"Step {step}/{status.get('step_count')}: {status.get('step_label')}")
        log_progress(status.get("progress") or 0)

        time.sleep(POLL_SECONDS)
        try:
            status = agent.request("/api/status")
        except AgentError as exc:
            log_warning(f"Status poll failed, retrying: {exc}")
            time.sleep(POLL_SECONDS)

    result = status.get("last_result")
    if result == "success":
        log_progress(1)
        log_info(f"Sync finished: {format_summary(status.get('summary'))}")
    elif result == "cancelled":
        log_warning("Sync was cancelled")
    else:
        try:
            tail = agent.request("/api/logs?lines=30").get("lines") or []
            if tail:
                log_error("Last log lines:\n" + "\n".join(tail))
        except AgentError:
            pass
        raise RuntimeError(f"Sync {result or 'failed'}: {status.get('last_error') or 'see agent log'}")

    return status


def follow_download(agent, job):
    """Poll a post download until it ends, copying its log and progress to Stash. Returns the job."""
    logged = 0
    last_step = None

    while True:
        lines = job.get("log") or []
        for line in lines[logged:]:
            log_info(line)
        logged = len(lines)

        step = job.get("step")
        if step and step != last_step:
            last_step = step
            log_info(f"Step {step}/{job.get('step_count')}: {job.get('step_label')}")
        log_progress(job.get("progress") or 0)

        if job.get("status") not in ("queued", "running"):
            break

        time.sleep(POLL_SECONDS)
        try:
            job = agent.request(f"/api/download/{job['id']}")
        except AgentError as exc:
            log_warning(f"Status poll failed, retrying: {exc}")

    if job.get("status") != "success":
        raise RuntimeError(f"Download failed ({job.get('error_code') or job.get('status')}): {job.get('error')}")

    result = job.get("result") or {}
    log_progress(1)
    log_info(
        f"Download finished: scenes {result.get('scene_ids')}, images {len(result.get('image_ids') or [])}, "
        f"gallery {result.get('gallery_id')}" + (" (already downloaded)" if result.get("already_downloaded") else "")
    )
    return job


def run_mode(mode, agent, settings, as_task=False, args=None, plugin_input=None):
    """as_task: started from the Stash task queue. Only then write results to the Stash log,
    so UI and Stashfeed polling via runPluginOperation do not flood it."""
    if mode == "health":
        result = agent.request("/api/health")
        if as_task:
            log_info(f"Agent {result.get('version')} reachable at {agent.url}")
        return result

    if mode == "status":
        result = agent.request("/api/status")
        if as_task:
            scheduler = result.get("scheduler") or {}
            log_info(
                f"Running: {result.get('running')}, last result: {result.get('last_result')}, "
                f"last finished: {result.get('last_finished_at')}, summary: {format_summary(result.get('summary'))}, "
                f"auto-sync: {scheduler.get('enabled')} every {scheduler.get('interval_hours')} h, "
                f"next: {scheduler.get('next_run_at')}"
            )
        return result

    if mode == "dashboard":
        return agent.request("/api/dashboard")

    if mode == "config":
        result = push_scheduler_settings(agent, settings)
        log_info(
            f"Scheduler: enabled={result.get('enabled')}, every {result.get('interval_hours')} h, "
            f"next {result.get('next_run_at')}"
        )
        return result

    if mode == "start":
        return agent.request("/api/sync", method="POST")

    if mode == "sync":
        # Task mode: start (or attach to a running sync) and block until it ends.
        try:
            agent.request("/api/sync", method="POST")
            log_info("Reddit sync started")
        except AgentError as exc:
            if exc.status != 409:
                raise
            log_info("A sync is already running; following it")
        return follow_sync(agent)

    if mode == "cancel":
        result = agent.request("/api/sync/cancel", method="POST")
        log_info("Cancel requested")
        return result

    if mode == "logs":
        result = agent.request("/api/logs?lines=200")
        if as_task:
            log_info("\n".join(result.get("lines") or ["(no log)"]))
        return result

    if mode == "download_post":
        # args: url, optional wait (default true). Without waiting the queued job is returned.
        args = args or {}
        url = str(args.get("url") or "").strip()
        if not url:
            raise RuntimeError("download_post needs the argument url")
        job = agent.request("/api/download", method="POST", body={"url": url})
        log_info(f"Reddit post download queued: {url}")
        if str(args.get("wait", True)).lower() in ("false", "0", "no"):
            return job
        return follow_download(agent, job)

    if mode == "set_cookies":
        # args: cookies (Cookie-Editor JSON export or Netscape cookies.txt). Never logged.
        cookies = str((args or {}).get("cookies") or "")
        if not cookies.strip():
            raise RuntimeError("set_cookies needs the argument cookies")
        result = agent.request("/api/cookies", method="PUT", body={"cookies": cookies})
        log_info(f"Reddit cookies updated, valid until {result.get('expires_at') or 'end of session'}")
        return result

    if mode == "download_status":
        job_id = str((args or {}).get("id") or "").strip()
        if not job_id:
            return agent.request("/api/downloads")
        return agent.request(f"/api/download/{job_id}")

    if mode == "clear_logs":
        result = agent.request("/api/logs/clear", method="POST", body={})
        log_info(f"Sync logs cleared ({result.get('cleared', 0)} files)")
        return result

    if mode == "clear_downloads":
        # args: optional status (e.g. "failed"); omitted clears all finished jobs
        status = str((args or {}).get("status") or "").strip() or None
        result = agent.request("/api/downloads/clear", method="POST", body={"status": status})
        log_info(f"Download history cleared ({result.get('removed', 0)} jobs)")
        return result

    if mode == "prune_posts":
        result = agent.request("/api/retention/run", method="POST", body={}, timeout=600)
        log_info(
            f"Old-post cleanup: deleted {result.get('posts_deleted', 0)}, "
            f"kept {result.get('posts_kept_marked', 0)} marked old post(s)"
        )
        return result

    if mode == "link_performer":
        performer_id = str((args or {}).get("performer_id") or "").strip()
        if not performer_id:
            raise RuntimeError("link_performer needs the argument performer_id")
        result = agent.request("/api/performers/link", method="POST", body={"performer_id": performer_id}, timeout=300)
        log_info(
            f"Performer {performer_id} linked: scenes={result.get('scenes_linked', 0)}, "
            f"images={result.get('images_linked', 0)}, galleries={result.get('galleries_linked', 0)}"
        )
        return result

    if mode == "unlink_performer":
        # args: performer_id for one performer, or all=true for every performer
        performer_id = str((args or {}).get("performer_id") or "").strip()
        unlink_all = bool((args or {}).get("all", False))
        if not performer_id and not unlink_all:
            raise RuntimeError("unlink_performer needs performer_id or all=true")
        result = agent.request(
            "/api/performers/unlink",
            method="POST",
            body={"performer_id": performer_id or None, "all": unlink_all},
            timeout=300,
        )
        if unlink_all:
            log_info(
                f"All performers unlinked from Reddit downloads: {result.get('objects_unlinked', 0)} objects, "
                f"{result.get('links_removed', 0)} links"
            )
        else:
            log_info(
                f"Performer {performer_id} unlinked: scenes={result.get('scenes_unlinked', 0)}, "
                f"images={result.get('images_unlinked', 0)}, galleries={result.get('galleries_unlinked', 0)}"
            )
        return result

    if mode == "climax_session":
        # Server-side transport to Climax (avoids browser CORS/Local Network Access restrictions).
        # Actions: start, stop, heartbeat, o_event. Reads Climax Bridge URL/token from Stash settings.
        args = args or {}
        action = str(args.get("action") or "stop").strip().lower()
        base = str(args.get("climax_url") or "").strip().rstrip("/")
        token = str(args.get("climax_token") or "").strip()
        if not base:
            base, token = climax_config(plugin_input)
        try:
            if action in ("start", "stop", "end"):
                cmd = "session_stop" if action in ("stop", "end") else "session_start"
                result = climax_rpc(base, token, cmd)
                log_info(f"Climax {cmd} via {base}")
                return result

            scene_id = str(args.get("scene_id") or "").strip()
            if not scene_id:
                raise RuntimeError(f"climax_session action {action} needs scene_id")
            tab_id = str(args.get("tab_id") or "gallery_mixed_player")
            source = str(args.get("source") or "stash")
            state = str(args.get("state") or "playing")
            try:
                current_time = float(args.get("current_time") or 0)
            except (TypeError, ValueError):
                current_time = 0.0
            payload = {
                "source": source,
                "tab_id": tab_id,
                "scene_id": scene_id,
                "video": {"state": state, "current_time": current_time},
                "sent_at": int(time.time() * 1000),
            }

            if action in ("heartbeat", "track"):
                result = climax_heartbeat(base, token, payload)
                if not result.get("session_active"):
                    try:
                        climax_rpc(base, token, "session_start")
                    except Exception:
                        pass
                    result = climax_heartbeat(base, token, payload)
                return result

            if action in ("o_event", "o"):
                result = climax_heartbeat(base, token, payload)
                if not result.get("session_active"):
                    try:
                        climax_rpc(base, token, "session_start")
                    except Exception:
                        pass
                    result = climax_heartbeat(base, token, payload)
                occurred_at = int(args.get("occurred_at") or int(time.time() * 1000))
                climax_ws_o_event(base, token, scene_id, occurred_at)
                log_info(f"Climax O recorded for scene {scene_id}")
                return {"heartbeat": result, "o_event": True}

            raise RuntimeError(f"Unknown climax_session action: {action}")
        except Exception as exc:
            raise RuntimeError(f"Climax {action} failed at {base}: {exc}") from None

    if mode == "options":
        return agent.request("/api/options")

    if mode == "save_options":
        options = (args or {}).get("options")
        if not isinstance(options, dict):
            raise RuntimeError("save_options needs the argument options")
        result = agent.request("/api/options", method="PUT", body=options)
        log_info(f"Reddit agent options saved: {result}")
        return result

    if mode == "weights":
        return agent.request("/api/weights")

    if mode == "save_weights":
        weights_config = (args or {}).get("config")
        if not isinstance(weights_config, dict):
            raise RuntimeError("save_weights needs the argument config")
        result = agent.request("/api/weights", method="PUT", body={"config": weights_config})
        log_info(
            f"Subreddit weights saved: preset={result.get('active_preset')}, "
            f"presets={list((result.get('presets') or {}).keys())}"
        )
        return result

    if mode == "sources":
        return agent.request("/api/sources")

    if mode == "add_source":
        # args: url (subreddit/user/multireddit name, prefix or Reddit URL)
        url = str((args or {}).get("url") or "").strip()
        if not url:
            raise RuntimeError("add_source needs the argument url")
        result = agent.request("/api/sources", method="POST", body={"url": url})
        log_info(f"Reddit source saved: {(result.get('source') or {}).get('label') or url}")
        return result

    if mode == "remove_source":
        source_id = str((args or {}).get("id") or "").strip()
        if not source_id:
            raise RuntimeError("remove_source needs the argument id")
        result = agent.request(f"/api/sources/{source_id}", method="DELETE")
        log_info(f"Reddit source removed: {result.get('label') or source_id}")
        return result

    if mode == "check_sources":
        # args: optional all (default false: only manually added subreddits/users)
        result = agent.request(
            "/api/sources/check",
            method="POST",
            body={"all": bool((args or {}).get("all", False))},
            timeout=600,
        )
        log_info(
            f"Reddit sources checked: {result.get('sources_scanned')} scanned, "
            f"{result.get('posts_new')} new posts, {result.get('queued')} queued"
        )
        return result

    raise RuntimeError(f"Unknown mode: {mode}")


def main():
    plugin_input = read_input()
    args = plugin_input.get("args") or {}
    as_task = len(sys.argv) > 1
    mode = sys.argv[1] if as_task else args.get("mode") or "health"

    if mode == "climax_session":
        # Climax transport does not need the agent settings unless args omit climax_url/token.
        result = run_mode(mode, None, {}, as_task, args, plugin_input)
    else:
        settings = get_settings(plugin_input)
        agent = Agent(settings)
        try:
            result = run_mode(mode, agent, settings, as_task, args, plugin_input)
        finally:
            agent.close()
    print(json.dumps({"output": result}))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Stash logs task errors itself ("Plugin returned error") and returns
        # operation errors to the GraphQL caller.
        print(json.dumps({"error": str(exc)}))
        sys.exit(1)
