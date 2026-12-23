#!/usr/bin/env python3
"""Stash plugin that controls the Reddit Stash Agent over its HTTP API.

Mode comes from argv[1] (tasks, via execArgs) or args.mode (runPluginOperation).
Logs and progress go to stderr in Stash's plugin log format, the result to stdout
as {"output": ...} or {"error": ...}.
"""

import json
import ssl
import sys
import time
import urllib.error
import urllib.request

PLUGIN_ID = "reddit-stash-agent"
POLL_SECONDS = 3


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


class Agent:
    def __init__(self, settings):
        url = str(settings.get("agent_url") or "").strip().rstrip("/")
        if not url:
            raise RuntimeError("Agent URL is not configured (Settings > Plugins > Reddit Stash Agent)")
        self.url = url
        self.token = str(settings.get("agent_token") or "").strip()

    def request(self, path, method="GET", body=None, timeout=20):
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"

        request = urllib.request.Request(self.url + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            try:
                detail = json.loads(detail).get("detail", detail)
            except ValueError:
                pass
            raise AgentError(f"Agent returned HTTP {exc.code}: {detail}", exc.code) from None
        except urllib.error.URLError as exc:
            raise AgentError(f"Could not reach agent at {self.url}: {exc.reason}") from None

        return json.loads(payload) if payload else {}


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
        result = agent.request(
            "/api/performers/link", method="POST", body={"performer_id": performer_id}, timeout=300
        )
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
        # Server-side RPC to Climax (no browser CORS restrictions). Reads the Climax Bridge URL/token
        # from Stash plugin settings and calls session_start / session_stop.
        action = str((args or {}).get("action") or "stop").strip().lower()
        cmd = "session_stop" if action in ("stop", "end") else "session_start"
        plugins = {}
        try:
            data = stash_graphql(plugin_input or {}, "query { configuration { plugins } }")
            plugins = (data.get("configuration") or {}).get("plugins") or {}
        except Exception:
            plugins = {}
        climax = plugins.get("climax-bridge") or {}
        base = str(climax.get("s3ClimaxUrl") or "http://localhost:9998").strip().rstrip("/")
        token = str(climax.get("s4ClimaxToken") or "").strip()
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-Climax-Token"] = token
        request = urllib.request.Request(
            base + "/rpc",
            data=json.dumps({"cmd": cmd, "args": {}}).encode(),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=8) as response:
                payload = response.read()
            log_info(f"Climax {cmd} via {base}")
            return json.loads(payload) if payload else {}
        except Exception as exc:
            raise RuntimeError(f"Climax RPC failed at {base}: {exc}") from None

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

    settings = get_settings(plugin_input)
    result = run_mode(mode, Agent(settings), settings, as_task, args, plugin_input)
    print(json.dumps({"output": result}))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Stash logs task errors itself ("Plugin returned error") and returns
        # operation errors to the GraphQL caller.
        print(json.dumps({"error": str(exc)}))
        sys.exit(1)
