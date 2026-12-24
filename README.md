# Reddit Stash Suite

> Fork of [carport727/reddit-stash-agent](https://github.com/carport727/reddit-stash-agent) with extra features:
>
> - Made mostly by deepseek flash
> - Single-post download UI with progress, logs, recent history and clear controls
> - Manual subreddit, user and multireddit sources with JSON listing scans
> - Weighted subreddit scans with named weight presets and a configurable post limit
> - Placeholder galleries with external media (Reddit images and redgifs preview MP4s) while downloads run
> - External-media-only mode with manual Download buttons
> - Reddit username as Stash Photographer metadata
> - Climax plugin compatibility
> - Link/unlink performers on downloaded Reddit content, plus performer-page actions
> - Retention limit (default 500) keeping posts marked with Stash O Count
> - Companion `plugins/gallery-mixed-player`: fullscreen gallery player for images and linked video scenes with URL/localStorage progress, O Count and Favorite tag actions

Downloads new Reddit posts of your [Stash](https://stashapp.cc) performers and files them in Stash:
scenes and images linked to the performer, and one gallery per Reddit post.

It has two parts:

- **Agent** – a Docker container that does the work and runs the schedule. It has a small HTTP API on port 8787.
- **Stash plugin** – a "Reddit Agent" page and tasks in Stash, which start syncs and show progress through the agent API.

```
Stash UI / Stashfeed ──GraphQL──▶ Stash ──plugin──▶ Agent API :8787 ──▶ sync pipeline
                                    ▲                                       │
                                    └──────────── GraphQL (API key) ────────┘
```

> **Alpha.** The database schema, commands and config can still change between minor versions.

> **Reddit shut down its RSS feeds in November 2026.** The sync discovers new posts from the logged-in Reddit
> JSON listings instead (`/new.json` for users and multireddits, `.json?sort=new` for subreddits; Reddit ignores
> `?sort=new` on `.json` for users/multireddits and would return Hot). The old RSS scan is skipped unless
> `reddit.rss_scan: true` is set in `config/config.yaml`.

## How a sync works

A Reddit source is a Reddit URL on a Stash performer, e.g. `https://www.reddit.com/user/NAME` or
`https://www.reddit.com/r/NAME`. Each sync runs these steps:

1. **Sources** - read the Reddit URLs of all performers. Removing a URL in Stash stops that source.
2. **Scan Reddit sources** - read newest-first listings for every active source; new posts are stored and
   placeholder galleries are flushed to Stash **during the scan** (every 100 new/changed posts and at the end
   of each source), before downloads begin. Users and multireddits use `/new.json`; subreddits use
   `.json?sort=new`.
3. **Download** - download posts that are still pending (for example after a failed attempt) with gallery-dl. A failing
   post is retried, up to `max_attempts` times.
4. **Import** - start a Stash scan of the download folder, wait for it, and remember the new scene and image IDs.
   Covers and previews are generated for new scenes.
5. **Reconcile** - recover files Stash found that gallery-dl did not report.
6. **Galleries** - one gallery per post with images, titled after the post, with the post URL. Downloaded scenes and
   images replace the external placeholder scenes in the same gallery.
7. **Performers** - add the performer to every new scene, image and gallery. Existing performers are kept.
8. **Prune old Reddit posts** - retention (default 500 kept, marked O Count kept).

Only with `reddit.rss_scan: true` an **RSS scan** runs after step 1 (Reddit no longer serves these feeds).
Automatic sync is configurable in the plugin settings (`enabled`, `interval_hours`); the default interval is
**1 hour**.

Every step is idempotent: running a sync again only does what is still missing.

## Install the agent

You need Docker with Compose v2, and a folder inside a Stash library for the downloads.

```bash
mkdir -p reddit-stash-agent/config && cd reddit-stash-agent
curl -fLO https://raw.githubusercontent.com/carport727/reddit-stash-agent/main/docker-compose.yml
```

Open `docker-compose.yml` and fill in the values marked **Required**:

| Setting | |
|---|---|
| `STASH_URL` | how the container reaches Stash, e.g. `http://192.168.1.10:9999` |
| `STASH_API_KEY` | Stash → Settings → Security → API Key |
| `AGENT_TOKEN` | any long random string (`openssl rand -hex 32`); the same value goes into the plugin settings |
| `STASH_LIBRARY_HOST` / `STASH_LIBRARY_PATH` | your library folder on this host, and the path under which Stash sees it |
| `DOWNLOADS_ROOT` | download folder below `STASH_LIBRARY_PATH`, e.g. `/Stash/Download/Reddit` |

Write each value after the `:-`, e.g. `STASH_URL: ${STASH_URL:-http://192.168.1.10:9999}`. Alternatively put them
into a `.env` file next to the compose file (template: [`.env.example`](.env.example)), which keeps secrets out of it.

Put your Reddit cookies into `config/reddit-cookies.json` (see [Reddit login](#reddit-login)); without them Reddit
blocks the downloads. Then:

```bash
docker compose up -d
docker compose run --rm reddit-stash-agent doctor
```

`doctor` checks the Stash connection and API key, the download folder, gallery-dl, the Reddit cookies and the token.

Further settings (RSS delay, retry limit, dry run) can go into `config/config.yaml`; see
[`config/config.example.yaml`](config/config.example.yaml). Environment variables take precedence over that file.

### Reddit login

Reddit blocks anonymous downloads ("You've been blocked by network security" or "Too Many Requests"). The agent
therefore uses the cookies of a logged-in Reddit session for RSS and gallery-dl, and lets gallery-dl imitate Firefox
(`downloads.gallery_dl_browser`).

1. Log in to reddit.com in your browser and export the cookies with an extension such as Cookie-Editor
   (Export → JSON or Netscape).
2. Hand them to the agent, either way:
   - **In Stash:** Reddit Agent page → **Update cookies** → paste the export → **Save cookies**. The agent checks the
     export (a `reddit_session` cookie that has not expired), keeps only the reddit.com cookies and stores them in its
     own `config` folder. They are not stored in Stash.
   - **As a file:** save the JSON export as `config/reddit-cookies.json`, or a Netscape export as
     `config/reddit-cookies.txt` (then set `reddit.cookies: /config/reddit-cookies.txt`).
3. Check it: `docker compose run --rm reddit-stash-agent test_gallerydl https://www.reddit.com/r/pics/`

The `reddit_session` cookie stays valid for months. The plugin page shows its expiry date (yellow two weeks before,
red when expired). When downloads get blocked again, export fresh cookies.
While Reddit blocks, the agent keeps the posts queued, stops the download step early and does not count these
as failed attempts.

Optional: a `config/gallery-dl.conf` is passed to gallery-dl as well, e.g. for an OAuth `refresh-token`
(`gallery-dl oauth:reddit`) if you have a Reddit API app.

Images are published at `ghcr.io/carport727/reddit-stash-agent` (`latest`, `X.Y`, `X.Y.Z`; amd64 and arm64).
To build locally instead, replace `image:` with `build: .` in `docker-compose.yml`.

### Update

```bash
docker compose pull && docker compose up -d
```

The database is migrated automatically on start.

## Send posts from the browser

A userscript adds a **→ Stash** button to every post on reddit.com (new and old layout) and a small panel with
**Send N new**, which sends all posts on the page you are looking at that the agent does not have yet. Posts already
downloaded show **✓ in Stash**. The script only works on the page you have open; it never opens other Reddit pages by itself.
The agent then downloads each post with your Reddit cookies, imports it into Stash and links the performer whose
Reddit URL matches the author or subreddit, exactly like "Download Reddit Post".

1. Install a userscript manager in your browser: [Violentmonkey](https://violentmonkey.github.io/) or
   [Tampermonkey](https://www.tampermonkey.net/).
2. Open `http://AGENT-HOST:8787/reddit-stash-agent.user.js` (your agent's address) and confirm the installation.
   The script comes with that address filled in and updates itself from there.
3. On reddit.com, open the userscript menu → **Reddit → Stash: settings** and enter the `AGENT_TOKEN`.

Typical use: open a performer's Reddit profile or subreddit, sort by new, and click **Send N new**.

**Auto mode** (checkbox in the panel, or userscript menu → **Reddit → Stash: auto on/off**): when you open a
profile or subreddit, the script switches it to **Hot** (unless you picked a sort yourself), scrolls down until
about 30 posts are loaded (change the number in the settings), scrolls back up and sends the posts the agent does
not have yet. Posts already in Stash are skipped. It works only on the page you opened and never opens other
Reddit pages. On old.reddit.com it uses the posts of the current page (no endless scrolling there).

## Install the Stash plugin

**From the plugin source (recommended):** Stash → Settings → Plugins → Available Plugins → **Add Source**

- Name: `Reddit Stash Agent`
- Source URL: `https://carport727.github.io/reddit-stash-agent/stable/index.yml`

Then install "Reddit Stash Agent" from that source. Updates appear under Installed Plugins.

**Manually:** copy `plugins/reddit-stash-agent/` into Stash's `plugins` folder and reload plugins.

The plugin needs `python3` on the Stash host; the official Stash Docker image has it. It uses only the standard library.

### Plugin settings

| Setting | Key | Meaning |
|---|---|---|
| Agent URL | `agent_url` | e.g. `http://192.168.1.10:8787` (as seen from the Stash server) |
| Agent API token | `agent_token` | the `AGENT_TOKEN` of the agent |
| Automatic sync enabled | `enabled` | turn the agent's schedule on or off |
| Sync interval in hours | `interval_hours` | default 1 (every hour) |

After changing `enabled` or `interval_hours`, run the task **Apply Scheduler Settings**, or click
"Apply scheduler settings" on the plugin page. The schedule lives in the agent, so it also runs while Stash is closed.

The **Reddit Agent** button in the navigation bar opens a page with the status, live progress, the last summary and log,
and buttons to start, cancel and refresh.

## Plugin interface (for Stash clients such as Stashfeed)

Plugin ID: `reddit-stash-agent`

### Tasks – `runPluginTask(plugin_id: "reddit-stash-agent", task_name: "…")`

These run in the Stash job queue. Only `Download Reddit Post` takes an argument (`args_map: {url: "…"}`).

| Task name | What it does |
|---|---|
| `Start Reddit Sync` | starts a sync (or attaches to a running one) and **waits until it ends**. Job progress follows the pipeline; each step is logged to the Stash log. Fails when the sync fails. |
| `Download Reddit Post` | downloads one post (argument `url`, see [Single post download](#single-post-download)) and waits for it, with progress in the Stash log |
| `Cancel Reddit Sync` | cancels the running sync |
| `Apply Scheduler Settings` | sends `enabled` / `interval_hours` to the agent |
| `Get Agent Status` | writes the status to the Stash log |
| `Show Last Sync Log` | writes the last 200 lines of the sync log to the Stash log |
| `Test Agent Connection` | checks that Stash reaches the agent |

Stash itself marks a plugin job as *finished* even when the plugin fails, and only logs the error. To get the result,
read the Stash log (the plugin logs `Sync finished: …` or the error) or use the `status` operation below.
Cancelling the Stash job stops waiting but not the sync; use `Cancel Reddit Sync` for that.
The created IDs of `Download Reddit Post` are in `status.last_download.result` and in the `download_status` operation.

### Operations – `runPluginOperation(plugin_id: "reddit-stash-agent", args: {mode: "…"})`

These run immediately, outside the job queue, and return JSON. Errors come back as GraphQL errors.
They are safe to poll; `status` is read-only.

| `mode` | Returns |
|---|---|
| `health` | `{status, service, version, auth_required}` |
| `status` | see below |
| `start` | starts a sync without waiting: `{accepted, pid, message}`. Error "HTTP 409" if one is already running. |
| `cancel` | `{accepted, message}`. Error "HTTP 409" if nothing is running. |
| `config` | pushes the plugin settings: `{enabled, interval_hours, next_run_at}` |
| `logs` | `{log_file, lines: [...]}` (last 200 lines of the current or last run) |
| `sync` | like the task: starts and blocks until the sync ends. Prefer `start` + polling `status` in clients. |
| `download_post` | args `{url, wait}`: downloads one post. Blocks until done and returns the finished job (see below); with `wait: false` it returns the queued job at once. Fails with `Download failed (<error_code>): …` |
| `set_cookies` | args `{cookies}`: replace the Reddit cookies (Cookie-Editor JSON or Netscape text); returns the cookie status. Error if there is no valid `reddit_session` cookie. |
| `download_status` | args `{id}`: one download job; without `id` the last 20 (`{downloads: [...]}`) |

`status`:

```json
{
  "running": true,
  "last_result": "running",           // null | running | success | failed | cancelled | interrupted
  "last_trigger": "api",              // cli | api | scheduler
  "last_started_at": "2026-10-24T20:00:00+00:00",
  "last_finished_at": null,
  "last_error": null,
  "step": 3, "step_count": 7, "step_label": "Download",
  "progress": 0.286,                  // 0..1
  "summary": {"sources": 12, "posts_new": 4},
  "log_file": "/logs/runs/20261024T200000Z-api.log",
  "scheduler": {"enabled": true, "interval_hours": 1.0, "next_run_at": "2026-10-25T02:00:00+00:00"},
  "reddit_cookies": {"file": "/config/reddit-cookies.json", "present": true,
                     "expires_at": "2027-01-21T10:00:00+00:00", "expired": false, "days_left": 88},
  "last_download": {"id": "3f2a9c1b7d4e", "status": "success", "...": "job as below, without log"},
  "version": "0.8.0"
}
```

### Single post download

Downloads one Reddit post (single image, video or gallery) with the agent's Reddit cookies and the same pipeline as the
sync: gallery-dl, Stash scan of the new files, one Stash gallery per post with images, and the performer whose Reddit
URL (`reddit.com/user/NAME` or `reddit.com/r/NAME`) matches the post's author or subreddit. The post is recorded in the
agent database, so the regular sync never downloads it again. Asking for a post that is already in the database
downloads nothing and returns the existing IDs (`already_downloaded: true`).

Accepted links: `reddit.com/r/SUB/comments/ID/…`, `reddit.com/user/NAME/comments/ID/…`, `reddit.com/comments/ID`,
`reddit.com/gallery/ID`, `redd.it/ID` (any subdomain such as `old.` or `m.`) and app share links
`reddit.com/r/SUB/s/CODE`. Direct media links (`i.redd.it`, `v.redd.it`) are rejected; send the post link.

Downloads run one at a time, independent of the sync. A second request for a link that is still queued or running
returns the same job. The last 50 jobs are kept in `data/post-downloads.json`.

Job:

```json
{
  "id": "3f2a9c1b7d4e",
  "url": "https://www.reddit.com/r/pics/comments/abc123/title/",
  "status": "success",                // queued | running | success | failed | interrupted
  "created_at": "…", "started_at": "…", "finished_at": "…",
  "step": 5, "step_count": 5, "step_label": null, "progress": 1.0,
  "error": null,
  "error_code": null,                 // see below
  "result": {
    "reddit_id": "t3_abc123",
    "post_url": "https://www.reddit.com/r/pics/comments/abc123/title/",
    "title": "…",
    "source": "someone",
    "already_downloaded": false,
    "scene_ids": [],
    "image_ids": ["101", "102"],
    "gallery_id": "55",               // null when the post has no images
    "performer_id": "7",              // null when no performer has a matching Reddit URL
    "files": 2,
    "not_imported": 0                 // files Stash had not indexed yet; the next sync retries them
  },
  "log": ["--- 1/5 Check link ---", "…"]
}
```

`error_code`:

| Code | Meaning |
|---|---|
| `invalid_url` | not a Reddit post link (the API answers HTTP 400 before queueing) |
| `cookies_expired` | the `reddit_session` cookie is past its expiry date; export fresh cookies |
| `cookies_missing` | Reddit refused the request and no login cookies are configured |
| `reddit_blocked` | Reddit refused the request (HTTP 403/429, network block) although cookies are set; often expired cookies |
| `not_found` | the post does not exist, was deleted, or a share link does not lead to a post |
| `no_media` | the post has nothing gallery-dl can download (e.g. text post) |
| `download_failed` | gallery-dl failed or timed out |
| `stash_error` | Stash was not reachable or rejected a request |
| `internal` | unexpected error, see the agent log |

## Performance and resource use

See [OPTIMIZATIONS.md](OPTIMIZATIONS.md) for the short story behind the biggest optimizations,
the choices made and the gotchas found on the way.

- **Agent scans skip expensive Stash generation.** `metadataScan` requests disable previews, sprites,
  image previews and phashes (covers/thumbnails stay on); `metadataGenerate` creates covers only.
  Previews can still be generated manually in Stash when wanted.
- **Batched Stash GraphQL.** Gallery create/update, image updates, performer links, placeholder scenes,
  retention deletions and O Count / performer reads use aliased GraphQL batches instead of one HTTP
  request per item. Only the fields each step needs are selected.
- **Incremental newest-first source scans.** User and multireddit listings use explicit `/new.json`
  endpoints (Reddit ignores `?sort=new` on `.json` for those and returns Hot); subreddits use
  `.json?sort=new`. Paging stops once a known post is reached (full candidate window is kept only for
  weighted multireddits). Placeholder galleries are flushed progressively every 100 new/changed posts
  and after each source, so they appear while the scan is still running and before Download starts.
- **Short database work.** Gallery sync no longer holds one long ORM transaction across Stash calls;
  targeted `UPDATE`s tolerate rows removed by a parallel post download/retention. SQLite uses WAL,
  `synchronous=NORMAL` and indexes on the hot lookup columns.
- **Downloads.** Default `download_workers` is 6 (clamped 1-8; override with `DOWNLOAD_WORKERS` in
  `.env`). Permanent gallery-dl failures (`NotFoundError`, 404, deleted/no media) are not retried five
  times.
- **Download jobs** live in a small SQLite database (`post-downloads.db`, legacy
  `post-downloads.json` migrated automatically) with append-only log rows, instead of rewriting one
  JSON file for every printed line.
- **External video media cache.** Gallery Mixed Player asks the agent to prefetch next/previous
  webm/mp4 placeholders (`/gmp-proxy?url=...&prefetch=1`) into a bounded on-disk LRU cache
  (`MEDIA_CACHE_MB`, default 1024). Cached clips are remuxed faststart if needed and served to the
  browser either by the agent with HTTP Range or, with `MEDIA_CACHE_STATIC_PREFIX=/gmp-cache/`,
  directly by nginx `sendfile`/Range; the proxy first redirects to that static path. A normal
  uncached full GET tees into the cache. Gecko MSE starts after init + 2 segments per track;
  remaining segments/loops are appended paced while playing.
- **Plugin page / player.** The page polls one `/api/dashboard` operation, slows down when idle and
  pauses while the tab is hidden. The Python plugin reuses a keep-alive HTTP connection to the agent
  and skips agent settings for Climax-only operations. Gallery Mixed Player fetches a gallery and its
  images in one GraphQL query, bounds video/image/blob caches, uses thumbnails for upcoming items and
  lazily decompresses MP4Box.js only when external video MSE playback starts.
- **Mobile navigation.** Phones cap prefetch to one previous + one next gallery with one worker,
  keep full adjacent/boundary images decoded, preview target thumb/poster for button navigation too,
  and hide the peek only after `img.decode()` + two painted frames (no black transition frames).
  Swipe transitions are non-blocking, batch transforms in `requestAnimationFrame` and freeze the
  current video while dragging. Blink/Chrome phones stream external videos via same-origin
  `/gmp-proxy` with a paused hidden-slot proxy prewarm (detached preloaders only for local videos;
  background warming waits for the active video's first frame + idle) so adoption on swipe starts
  immediately. Gecko/Iceraven phones keep buffered MSE playback for all local clips (96 MB cap,
  128 MB buffer cache, covering the largest 60 s clips); MSE uses `sequence`-mode segment reuse,
  source-scaled ~0.85 s segments paced at 180 ms, and a loop lead computed from segment count ×
  pace. On Gecko the audio `SourceBuffer` is created/appended only after video playback starts
  (`playing` handler), avoiding a ~0.5 s startup clock stall; video-only clips use the same
  video-only start path. Local video keys persist across clips, MSE starts decoding directly from
  `onReady` (before the play effect), and fast flicks commit on `touchmove`. Only next-clip bytes
  are prefetched during Gecko playback; MP4Box parse happens on swipe. Blink/Chrome phones use
  native `<video loop>` with no hidden standby swap, one persistent local video element,
  `visibility:hidden` pending slides, and a Gecko-only backdrop hide to avoid black flickers.
  The More panel overlays the
  stage instead of reflowing it, third-party floating buttons are hidden while the player is open,
  a dim stretched thumb/poster backdrop fills letterbox areas (no CSS blur/transform layer; hidden
  while a video is playing), and last frame restored while loading. Local scene peek/backdrop/poster
  images use cached first-frame JPEGs from the agent (`/api/scene-poster/<scene_id>`, exposed as
  `/gmp-thumb/<scene_id>` via nginx); this fixes Stash covers taken at a later timestamp (visible
  jump from thumbnail to motion) and coverless scenes whose Stash screenshot is a giant SVG play
  icon. The agent warms missing posters for all local Stash scenes in the background on startup
  (newest galleries first, 3 workers), so peek images are ready before a swipe; the fallback poster
  check still rejects SVG/tiny placeholder screenshots. Paused next/prev local-video preloaders run
  on Chrome phones only; Gecko prefetches bytes without creating extra decoders (external clips use
  server prefetch + hidden-slot prewarm on Blink and MSE byte-prefetch on Gecko). The ambient
  backdrop is hidden only after a video is actually revealed (never while a transition peek is
  still visible). Short local videos mount a standby element on Chrome only; Gecko uses the
  continuous MSE loop instead. Periodic Climax heartbeats are skipped while a video plays and
  duplicate loop-boundary `playing` heartbeats are suppressed. Opt-in diagnostics:
  `?gmp-debug=1` (or localStorage `gallery-mixed-player-debug=1`) logs frame gaps >1.6x the clip
  baseline with nearby events and shows a small stats overlay via `window.__gmpDebug`.

## Agent HTTP API

Everything except `/api/health` needs `Authorization: Bearer <AGENT_TOKEN>` when a token is set.

| Method | Path | |
|---|---|---|
| GET | `/api/health` | liveness, version |
| GET | `/api/scene-poster/{scene_id}` | cached first-frame JPEG for a local scene (no token; nginx exposes it as `/gmp-thumb/<scene_id>`) |
| GET | `/api/status` | status as above |
| GET | `/api/dashboard?downloads=20` | `status` + recent download jobs in one request (used by the Stash plugin page) |
| GET / PUT | `/api/config` | schedule, body `{enabled, interval_hours}` |
| POST | `/api/sync` | start a sync (202; 409 if one is running) |
| POST | `/api/sync/cancel` | cancel it (202; 409 if none) |
| GET | `/api/logs?lines=200` | tail of the current or last run log |
| PUT | `/api/cookies` | replace the Reddit cookies, body `{cookies: "<export>"}` (400 if unusable) |
| POST | `/api/download` | download one post, body `{"url": "…", "wait": false}`. 202 with the queued job; with `wait: true` it blocks until the job ends (200, max. 30 min). 400 for a link that is not a Reddit post. |
| GET | `/api/download/{id}` | one download job (404 if unknown) |
| GET | `/api/downloads?limit=20` | the last download jobs, newest first |
| POST | `/api/posts/lookup` | body `{"urls": [...]}` (1–200 post links): state of each, `downloaded` / `queued` / `new` / `unknown` (share link) / `invalid` |
| POST | `/api/posts/download` | body `{"urls": [...]}`: queue every post that is not downloaded or queued yet (one job each, run one after another); returns the states and `counts` |
| GET | `/reddit-stash-agent.user.js` | the browser userscript, pre-filled with this agent's address (no token needed, holds no secrets) |

```bash
curl -H "Authorization: Bearer $AGENT_TOKEN" -H "Content-Type: application/json" \
  -d '{"url": "https://www.reddit.com/r/pics/comments/abc123/", "wait": true}' http://localhost:8787/api/download
```

Each run writes its own log to `logs/runs/` (the last 30 are kept).

## Command line

```bash
docker compose run --rm reddit-stash-agent COMMAND
```

| Command | |
|---|---|
| `sync` | the whole pipeline (locks against parallel runs, updates the status) |
| `doctor` | check configuration and connections |
| `sync_reddit_sources`, `rss_scan`, `download`, `import_reddit`, `reconcile_reddit_files`, `gallery_sync`, `link_reddit_performers` | single steps |
| `stash_scan` | start a Stash scan of the download folder |
| `stash_stats` | counts from the agent database |
| `test_rss user NAME` / `test_rss subreddit NAME` | show the first posts of a feed |
| `download_post URL` | download one post and import it into Stash (same as `/api/download`, prints the result) |
| `test_gallerydl URL` | download one URL |
| `fix_gallery_order [--dry-run] [--limit N]` | renames gallery files downloaded before 0.10.1 so Stash shows them in Reddit's order (one Reddit request per gallery post, then a Stash rescan; images, tags and performers are kept) |

Since 0.10.1 files of gallery posts are saved as `{id} {num} {filename}`, so Stash shows them in Reddit's order.

Set `dry_run: true` to print the gallery and performer changes instead of writing them.

## Security

- Keep `AGENT_TOKEN` set. Without it, anyone who reaches port 8787 can start syncs and change the schedule.
  If Stash runs on the same host, publish the port only on the needed interface.
- The Stash API key and Reddit cookies stay in `.env` / `config/` and are git-ignored. Never commit them.
- The plugin authenticates to Stash with the session Stash gives it; it stores no Stash credentials.

## Development

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
ruff check . && ruff format --check . && pytest
```

CI runs the same checks. Pushes to `main` publish the Docker image and the plugin source (GitHub Pages).

## License

[MIT](LICENSE)
