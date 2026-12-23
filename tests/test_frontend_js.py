import os
import shutil
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(__file__))
NODE = shutil.which("node")


@pytest.mark.skipif(not NODE, reason="node is not installed")
def test_javascript_syntax():
    files = [
        os.path.join(ROOT, "plugins", "gallery-mixed-player", "gallery-mixed-player.js"),
        os.path.join(ROOT, "plugins", "reddit-stash-agent", "reddit-stash-agent.js"),
        os.path.join(ROOT, "plugins", "embeddedScenePlayer", "embeddedScenePlayer.js"),
    ]
    for path in files:
        result = subprocess.run([NODE, "--check", path], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr


@pytest.mark.skipif(not NODE, reason="node is not installed")
def test_embedded_scene_player_skips_config_for_file_scenes(tmp_path):
    script = r"""
const fs = require("fs");
const vm = require("vm");
const path = process.argv[2];
let insteadHandler = null;
let configCalls = 0;
const created = [];
const React = {
  Fragment: "Fragment",
  createElement(type, props, ...children) {
    if (typeof type === "function") return type(props || {});
    created.push({ type, props, children });
    return { type, props, children };
  },
  useMemo(fn) { return fn(); },
};
const window = {
  PluginApi: {
    React,
    patch: { instead(name, fn) { if (name === "ScenePlayer") insteadHandler = fn; } },
    utils: {
      StashService: {
        useConfiguration() {
          configCalls++;
          return {
            data: {
              configuration: {
                plugins: {
                  embeddedScenePlayer: { urls: JSON.stringify(["redgifs.com/ifr"]) },
                },
              },
            },
            error: null,
            loading: false,
          };
        },
      },
    },
  },
};
const context = vm.createContext({ window, console, JSON });
vm.runInContext(fs.readFileSync(path, "utf8"), context);
function Original(props) { return React.createElement("original", props); }
const fileResult = insteadHandler({ scene: { files: [{ id: 1 }], urls: [] } }, {}, Original);
if (configCalls !== 0) throw new Error("configuration hook called for file scene");
if (fileResult.type !== "original") throw new Error("Original not returned");
const embedded = insteadHandler({ scene: { files: [], urls: ["https://redgifs.com/ifr/abc"] } }, {}, Original);
if (configCalls !== 1) throw new Error("configuration hook not called for file-less scene");
const iframe = created.find((node) => node.type === "iframe");
if (!iframe || iframe.props.src !== "https://redgifs.com/ifr/abc") throw new Error("iframe not rendered");
if (!iframe.props.allowFullScreen) throw new Error("iframe fullscreen missing");
const fallback = insteadHandler({ scene: { files: [], urls: ["https://example.com/x"] } }, {}, Original);
if (fallback.type !== "original") throw new Error("fallback Original not returned");
if (fallback.props.Original !== undefined) throw new Error("internal Original prop leaked");
console.log("ok");
"""
    test_file = tmp_path / "embedded_test.js"
    test_file.write_text(script)
    result = subprocess.run(
        [NODE, str(test_file), os.path.join(ROOT, "plugins", "embeddedScenePlayer", "embeddedScenePlayer.js")],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert result.stdout.strip() == "ok"


def test_gallery_mixed_player_resource_guards_present():
    path = os.path.join(ROOT, "plugins", "gallery-mixed-player", "gallery-mixed-player.js")
    text = open(path, encoding="utf-8").read()
    assert "value: [$galleryId]" in text
    assert "window.fetch = function" not in text
    assert "}, 15000);" in text
    assert "const imageCacheLimit = constrained ? 16 : 24;" in text
    assert "cache.size > 24" in text
    assert "maxBlobUrls = isConstrainedViewport() ? 1 : 2" in text
    assert "videoBufferBytesLimit" in text
    assert "function ensureMp4Box()" in text
    assert "return ensureMp4Box()" in text
    assert "const effectivePreload = constrained ? Math.min(preloadCount, 1) : preloadCount;" in text
    assert "const workers = constrained ? 1 : Math.min(3, targets.length);" in text
    yml_path = os.path.join(ROOT, "plugins", "gallery-mixed-player", "gallery-mixed-player.yml")
    yml = open(yml_path, encoding="utf-8").read()
    assert "mp4box.gzip.js" in yml and "mp4box.all.iife.js" not in yml


def test_gallery_mixed_player_mobile_navigation_guards_present():
    js_path = os.path.join(ROOT, "plugins", "gallery-mixed-player", "gallery-mixed-player.js")
    text = open(js_path, encoding="utf-8").read()
    css_path = os.path.join(ROOT, "plugins", "gallery-mixed-player", "gallery-mixed-player.css")
    css = open(css_path, encoding="utf-8").read()

    # Persistent preview + decode/paint gating before hiding the peek layer.
    assert "const revealImage = React.useCallback(" in text
    assert "img.decode().then(finish, finish)" in text
    assert "requestAnimationFrame(function () {" in text
    assert ".gallery-mixed-player-slide-pending {\n  opacity: 0;\n}" in css
    # Button navigation previews + previous-gallery peek.
    assert "const previewForDirection = React.useCallback(" in text
    assert "const previewPrevGallery = React.useCallback(" in text
    assert "previewForDirectionRef.current = previewForDirection;" in text
    # Mobile prefetch clamp, both directions, LRU refresh, poster preloading for local videos.
    assert "const existing = imageCache.get(src);" in text
    assert "for (let index = galleryIndex - 1; index >= start; index--)" in text
    assert '} else if (item.type === "video") {' in text
    assert "candidates.push(item)" not in text
    assert "if (item.external) videoCandidates.push(item);" in text
    assert "function preloadFullImage(item)" in text
    assert "image.decode().catch(function () {});" in text
    # Non-blocking swipe + cached descriptors.
    assert "const fallbackTimer = window.setTimeout(proceed, 60);" in text
    assert "Explicit refresh paths delete the key themselves." in text
    # Freeze current video during drag and rAF-batched transform updates.
    assert "gesture.pausedVideo = true;" in text
    assert "const resumePausedVideo = function () {" in text
    assert "gesture.styleRaf = requestAnimationFrame(function () {" in text
    assert "transform 180ms cubic-bezier(0.22, 0.61, 0.36, 1)" in text
    # Mobile external video: Blink phones use same-origin Range proxy with proxy prewarm;
    # Gecko keeps buffered MSE playback for smooth decode.
    assert "const useNativeProxy = isConstrainedViewport() && !isGeckoBrowser();" in text
    assert "if (useNativeProxy) {" in text
    assert "const mobileProxyPrewarm = isConstrainedViewport() && !isGeckoBrowser();" in text
    assert "Blink phones: buffer the next external clip through /gmp-proxy" in text
    assert "const mobileProxy = constrained && !isGeckoBrowser();" in text
    assert "const candidate = prewarmRef.current;" in text
    # Active-slot ref callback uses the live ref: switching slot 1->0 used to let the old
    # slot's ref detach clear videoRef, leaving the new video paused until refresh.
    assert "if (index === activeSlotRef.current) {" in text
    assert "leaving the new MSE video with no play() caller until refresh." in text
    assert "const preloadMediaVideo = React.useCallback(" in text
    assert "const disposeVideoPreloader = React.useCallback(" in text
    assert "videoPreloadersRef.current" in text
    # Local next/prev preloaders run on Gecko too (not skipped like external clips).
    assert 'if (!item || item.type !== "video" || !item.src) return;' in text
    assert "if (gestureRef.current) return;\n        if (item.external) {" in text
    # Backdrop stays visible while a transition peek is on screen (hidden once revealed).
    assert '(videoPlaying && !peek ? " gallery-mixed-player-video-playing" : "")' in text
    assert "Unhide the ambient backdrop before the new slide's first paint" in text
    assert "revealRaf1 = requestAnimationFrame(function () {" in text
    assert "revealRaf2 = requestAnimationFrame(revealCurrent);" in text
    # Hidden prewarm/preloaders stay paused (never play()) and background warming waits for the
    # active video's first presented frame + idle.
    assert "function afterPlaybackIdle(video, callback, timeoutMs)" in text
    assert 'video.addEventListener("loadedmetadata", nudgeFirstFrame' in text
    assert 'videoEl.addEventListener("loadedmetadata", nudgeFirstFrame' in text
    assert "const playPromise = videoEl.play();" not in text
    assert "const playPromise = video.play();" not in text
    assert "window.setTimeout(startPrepare, 180);" in text
    assert "if (gestureRef.current) return;" in text
    # Server-side cache prefetch + cached static Range fast path + faster MSE warmup.
    assert "function proxyMediaUrl(src)" in text
    assert "function requestServerPrefetch(src)" in text
    assert 'proxyMediaUrl(src) + "&prefetch=1"' in text
    assert 'proxyMediaUrl(src) + "&wait=1"' in text
    assert "External clips are covered by the server prefetch" in text
    assert "fetch(mediaFetchUrl(mediaSrc)" in text
    assert "const WARM_LOOPS = 1;" in text
    # Gecko prewarm only fetches/caches bytes; MP4Box parse stays off the current playback path.
    assert 'debugEvent("prewarm-buffer", {' in text
    assert "parsing now happens on the swipe path from the cached buffer." in text
    # Coverless Stash scenes return a tiny SVG screenshot: validate once before using as poster/backdrop.
    assert "function validatePosterUrl(src)" in text
    assert 'headers: { Range: "bytes=0-2047" }' in text
    assert 'if (type.indexOf("image/") !== 0 || type.indexOf("svg") >= 0) return false;' in text
    assert "if (!item.poster || !isLocalScenePoster(item.poster)) return null;" in text
    assert 'isLocalScenePoster(stored) ? "" : stored' in text
    # Local scene videos use the agent's cached first-frame thumbnail for peek/backdrop/poster;
    # the empty peek fallback never prints "Scene #..." over black.
    assert 'return "/gmp-thumb/" + encodeURIComponent(String(item.stashId));' in text
    assert "posterFor(peek.item)" in text
    assert 'h("div", { className: "gallery-mixed-player-peek-fallback" })' in text
    # Gecko MSE: sequence-mode re-appends, small paced segments, near-end loop extension.
    assert 'sb.mode = "sequence";' in text
    assert "sequenceMode: sequenceMode," in text
    assert "const SEGMENT_SAMPLES = constrainedGecko ? 30 : 120;" in text
    assert "paced: constrainedGecko && loopIndex > 0," in text
    assert "const firstDelay = Math.min(1200, Math.max(200, (clipDuration || 1) * 300));" in text
    assert "const ahead = loopsQueued * clipDuration - current;" in text
    assert "if (ahead < lead && loopsQueued < want) queueLoop(loopsQueued);" in text
    assert "const PRUNE_BATCH_LOOPS = constrainedGecko ? 8 : 1;" in text
    assert "playingSession.startMonitor();" in text
    # Gecko hides the ambient backdrop while a video is playing.
    assert ".gallery-mixed-player-video-playing .gallery-mixed-player-backdrop {" in css
    # Climax periodic heartbeat skipped while an active video plays; duplicate loop-boundary
    # "playing" heartbeats and natural-end pause events are suppressed; opt-in debug diagnostics.
    assert "Skip periodic transport while an active video is playing" in text
    assert 'if (state === "playing" && climax.lastSentPlayingKey === stateKey) return;' in text
    assert "if (event && event.currentTarget && event.currentTarget.ended) return;" in text
    assert "function debugEvent(name, data)" in text
    assert "window.__gmpDebug" in text
    assert 'debugEvent("frame-gap", entry);' in text
    # Local short-video standby mounts after first frames + idle, not at metadata time; natural
    # end is not treated as paused; the standby is not seeked at the boundary.
    assert "const localLoopCandidateRef = React.useRef(null);" in text
    assert "const localStandbyTimerRef = React.useRef(null);" in text
    assert "localStandbyTimerRef.current = window.setTimeout(arm, 350);" in text
    assert 'debugEvent("local-metadata", { key: media.key, duration: duration });' in text
    assert "Do not seek the standby at the boundary" in text
    # More panel overlay + hidden third-party floaters + safe area caption.
    assert ".gallery-mixed-player-backdrop {" in css
    assert "filter: blur(" not in css and "filter: brightness(" not in css
    assert "background: transparent;" in css
    assert "body.gallery-mixed-player-active #df-button" in css
    assert "body.gallery-mixed-player-active #sm-button" in css
    assert "position: absolute;\n    top: 100%;" in css
    assert 'const LAST_FRAME_KEY = "gallery-mixed-player-last-frame";' in text
    assert "window.localStorage.getItem(LAST_FRAME_KEY)" in text
    assert "window.localStorage.setItem(LAST_FRAME_KEY, src);" in text
    # Local short-video standby loop swap.
    assert "const localStandbyRef = React.useRef(null);" in text
    assert "const [localStandbyFor, setLocalStandbyFor] = React.useState(null);" in text
    assert "const localDualLoop = !!(" in text
    assert "handleLocalMetadata" in text
    assert 'standby.classList.remove("gallery-mixed-player-slot-hidden");' in text
    assert 'video.classList.add("gallery-mixed-player-slot-hidden");' in text


@pytest.mark.skipif(not NODE, reason="node is not installed")
def test_mp4box_gzip_bundle_decompresses_and_defines_mp4box(tmp_path):
    script = r"""
const fs = require("fs"), vm = require("vm");
const ctx = { window: {}, atob, Blob, Response, DecompressionStream, Uint8Array, console, TextDecoder };
ctx.window = ctx;
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[2], "utf8"), ctx);
const encoded = ctx.__GMP_MP4BOX_GZIP_B64;
(async () => {
  const binary = atob(encoded);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
  const code = await new Response(new Blob([bytes]).stream().pipeThrough(new DecompressionStream("gzip"))).text();
  if (!code.includes("MP4Box") || code.length < 100000) throw new Error("bad bundle");
  vm.runInContext(code, ctx);
  if (typeof ctx.MP4Box !== "object" && typeof ctx.MP4Box !== "function") throw new Error("MP4Box missing");
  console.log("ok");
})().catch((e) => { console.error(e); process.exit(1); });
"""
    test_file = tmp_path / "mp4box_test.js"
    test_file.write_text(script)
    bundle = os.path.join(ROOT, "plugins", "gallery-mixed-player", "mp4box.gzip.js")
    result = subprocess.run([NODE, str(test_file), bundle], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr + result.stdout
    assert result.stdout.strip() == "ok"


def test_plugin_page_uses_dashboard_and_visibility_polling():
    path = os.path.join(ROOT, "plugins", "reddit-stash-agent", "reddit-stash-agent.js")
    text = open(path, encoding="utf-8").read()
    assert 'call("dashboard")' in text
    assert "visibilitychange" in text
    assert "IDLE_POLL_MS = 15000" in text
    assert "document.hidden" in text
    assert "const POLL_MS" not in text
