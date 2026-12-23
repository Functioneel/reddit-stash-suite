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
    assert "const imageCacheLimit = constrained ? 12 : 24;" in text
    assert "cache.size > 24" in text
    assert "maxBlobUrls = isConstrainedViewport() ? 1 : 2" in text
    assert "videoBufferBytesLimit" in text
    assert "function ensureMp4Box()" in text
    assert "await ensureMp4Box()" in text
    yml_path = os.path.join(ROOT, "plugins", "gallery-mixed-player", "gallery-mixed-player.yml")
    yml = open(yml_path, encoding="utf-8").read()
    assert "mp4box.gzip.js" in yml and "mp4box.all.iife.js" not in yml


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
