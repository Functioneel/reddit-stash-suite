(function () {
  "use strict";

  const PluginApi = window.PluginApi;
  if (!PluginApi) {
    console.error("[Gallery Mixed Player] PluginApi unavailable");
    return;
  }

  const React = PluginApi.React;
  const h = React.createElement;
  const { Button, Spinner } = PluginApi.libraries.Bootstrap;

  const HOME_URL = "/?gallery-mixed-player=1";
  const PROGRESS_KEY = "gallery-mixed-player-progress";
  const PRELOAD_KEY = "gallery-mixed-player-preload-galleries";
  const LAST_FRAME_KEY = "gallery-mixed-player-last-frame";

  function backdropUrl(src) {
    return String(src || "").replace(/["\\]/g, encodeURIComponent);
  }

  // Opt-in diagnostics: append ?gmp-debug=1 or set localStorage gallery-mixed-player-debug=1.
  // Records >40ms presentation gaps with nearby events (MSE append/remove, prefetch, heartbeat,
  // loop boundaries) plus getVideoPlaybackQuality dropped frames in window.__gmpDebug.
  const DEBUG_ENABLED = (function () {
    try {
      const params = new URLSearchParams(window.location.search);
      if (params.get("gmp-debug") === "1") return true;
      return window.localStorage.getItem("gallery-mixed-player-debug") === "1";
    } catch (err) {
      return false;
    }
  })();
  function debugEvent(name, data) {
    if (!DEBUG_ENABLED) return;
    try {
      if (!window.__gmpDebug) window.__gmpDebug = { events: [], stats: {} };
      const entry = { t: Math.round(performance.now()), name: name };
      if (data) entry.data = data;
      window.__gmpDebug.events.push(entry);
      if (window.__gmpDebug.events.length > 500) window.__gmpDebug.events.shift();
      console.log("[GMP-DEBUG]", JSON.stringify(entry));
    } catch (err) {}
  }

  // Defer background warming until the current video has actually presented its first frame
  // (then an idle slot), so hidden preload/decode never competes with the swipe transition.
  function afterPlaybackIdle(video, callback, timeoutMs) {
    let finished = false;
    let frameId = null;
    let timeoutId = null;
    let idleId = null;
    let idleMode = null;
    const run = function () {
      if (finished) return;
      finished = true;
      if (timeoutId) clearTimeout(timeoutId);
      if (frameId != null && video && typeof video.cancelVideoFrameCallback === "function") {
        try {
          video.cancelVideoFrameCallback(frameId);
        } catch (err) {}
      }
      if (typeof window.requestIdleCallback === "function") {
        try {
          idleMode = "idle";
          idleId = window.requestIdleCallback(
            function () {
              idleId = null;
              callback();
            },
            { timeout: 600 }
          );
          return;
        } catch (err) {}
      }
      idleMode = "timeout";
      idleId = window.setTimeout(function () {
        idleId = null;
        callback();
      }, 120);
    };
    if (video && typeof video.requestVideoFrameCallback === "function") {
      try {
        frameId = video.requestVideoFrameCallback(function () {
          frameId = null;
          run();
        });
      } catch (err) {}
    }
    if (timeoutMs > 0) timeoutId = window.setTimeout(run, timeoutMs || 900);
    return function () {
      finished = true;
      if (timeoutId) clearTimeout(timeoutId);
      if (frameId != null && video && typeof video.cancelVideoFrameCallback === "function") {
        try {
          video.cancelVideoFrameCallback(frameId);
        } catch (err) {}
      }
      if (idleId != null) {
        if (idleMode === "idle" && typeof window.cancelIdleCallback === "function") {
          try {
            window.cancelIdleCallback(idleId);
          } catch (err) {}
        } else {
          clearTimeout(idleId);
        }
      }
    };
  }

  const serverPrefetchRequests = new Map();
  function proxyMediaUrl(src) {
    return "/gmp-proxy?url=" + encodeURIComponent(src);
  }
  function mediaFetchUrl(src) {
    return isConstrainedViewport() ? proxyMediaUrl(src) : src;
  }
  // Ask the agent to pull a clip into its bounded on-disk cache. /gmp-proxy then serves it as a
  // same-origin static file (Range/sendfile) instead of streaming from the remote host.
  function requestServerPrefetch(src) {
    if (!src) return;
    const now = Date.now();
    const last = serverPrefetchRequests.get(src);
    if (last && now - last < 30000) return;
    serverPrefetchRequests.set(src, now);
    while (serverPrefetchRequests.size > 64) {
      const oldest = serverPrefetchRequests.keys().next().value;
      serverPrefetchRequests.delete(oldest);
    }
    debugEvent("server-prefetch", { src: src });
    try {
      fetch(proxyMediaUrl(src) + "&prefetch=1", {
        method: "GET",
        cache: "no-store",
        credentials: "same-origin",
      }).catch(function () {});
    } catch (err) {}
  }

  async function fetchBlobUrl(src) {
    const response = await fetch(src);
    if (!response.ok) throw new Error("HTTP " + response.status);
    const blob = await response.blob();
    return URL.createObjectURL(blob);
  }

  // MP4Box.js is shipped gzip-compressed in mp4box.gzip.js and only decoded/evaluated when an
  // external clip actually needs MSE playback. Saves ~145 KB of script parse on every Stash page.
  let mp4BoxPromise = null;
  function ensureMp4Box() {
    const existing = window.MP4Box || (typeof MP4Box !== "undefined" ? MP4Box : null);
    if (existing) return Promise.resolve(existing);
    if (mp4BoxPromise) return mp4BoxPromise;
    const encoded = window.__GMP_MP4BOX_GZIP_B64 || "";
    if (!encoded || typeof DecompressionStream === "undefined") {
      return Promise.reject(new Error("MP4Box unavailable"));
    }
    mp4BoxPromise = Promise.resolve()
      .then(async function () {
        const binary = atob(encoded);
        const bytes = new Uint8Array(binary.length);
        for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
        const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream("gzip"));
        const code = await new Response(stream).text();
        // CSP allows 'unsafe-eval'; evaluate only when external video playback starts.
        (0, eval)(code);
        const lib = window.MP4Box || (typeof MP4Box !== "undefined" ? MP4Box : null);
        if (!lib) throw new Error("MP4Box failed to initialize");
        return lib;
      })
      .catch(function (err) {
        mp4BoxPromise = null;
        throw err;
      });
    return mp4BoxPromise;
  }

  // Remux an external MP4 into a continuously-extended MediaSource timeline using MP4Box.js.
  // Concatenating multiple timestamp-shifted copies avoids the native loop seek stutter.
  function startMsePlayback(session, buffer, onReady, onError) {
    const mp4boxLib = window.MP4Box || (typeof MP4Box !== "undefined" ? MP4Box : null);
    if (!mp4boxLib) {
      onError("MP4Box unavailable");
      return;
    }
    const mediaSource = session.mediaSource;
    const video = session.video;
    if (!video) {
      onError("Video element unavailable");
      return;
    }
    debugEvent("mse-open", { bytes: buffer && buffer.byteLength });
    const mp4 = mp4boxLib.createFile();
    const tracks = {};
    const WARM_LOOPS = 1;
    const constrainedGecko = isConstrainedViewport();
    const KEEP_BEHIND_LOOPS = constrainedGecko ? 12 : 6;
    const PRUNE_BATCH_LOOPS = constrainedGecko ? 8 : 1;
    const AHEAD_LOOPS = constrainedGecko ? 4 : 3;
    // Small MSE segments (~0.85s on phones): a single 1000-sample segment made one appendBuffer
    // copy/parse a multi-MB block on the main thread, causing a 70-300ms frame gap mid-playback.
    // On phones the sample count is derived from each track's own sample rate in onReady so 20/30/50/60 fps
    // clips all use similarly sized segments instead of 30 samples (0.5-1.5s depending on fps).
    const SEGMENT_SAMPLES = constrainedGecko ? 30 : 120;
    // Yield between follow-up loop segments so MSE append work never lands as one burst; a 6ms
    // burst of ~30-60 appends dropped a frame at every loop extension on IceRaven.
    const APPEND_PACE_MS = constrainedGecko ? 180 : 6;
    let tracksExpected = 0;
    let tracksDone = 0;
    let clipDuration = 0;
    let loopsQueued = 0;
    let started = false;
    session.mp4 = mp4;
    session.seamless = true;
    session.tracks = tracks;

    function getBoxType(dv, off) {
      return String.fromCharCode(
        dv.getUint8(off),
        dv.getUint8(off + 1),
        dv.getUint8(off + 2),
        dv.getUint8(off + 3)
      );
    }

    function patchSegment(segBuffer, offsetTicks, seqAdd) {
      const copy = segBuffer.slice(0);
      const dv = new DataView(copy);
      let off = 0;
      while (off + 8 <= copy.byteLength) {
        let size = dv.getUint32(off);
        const typ = getBoxType(dv, off + 4);
        if (size === 1) size = Number(dv.getBigUint64(off + 8));
        if (size < 8) break;
        if (typ === "moof") {
          let p = off + 8;
          while (p + 8 <= off + size) {
            let sz = dv.getUint32(p);
            const t = getBoxType(dv, p + 4);
            if (sz === 1) sz = Number(dv.getBigUint64(p + 8));
            if (sz === 0) sz = off + size - p;
            if (t === "mfhd" && seqAdd) {
              dv.setUint32(p + 12, dv.getUint32(p + 12) + seqAdd);
            } else if (t === "traf") {
              let q = p + 8;
              while (q + 8 <= p + sz) {
                let s2 = dv.getUint32(q);
                const t2 = getBoxType(dv, q + 4);
                if (s2 === 1) s2 = Number(dv.getBigUint64(q + 8));
                if (s2 === 0) s2 = p + sz - q;
                if (t2 === "tfdt") {
                  const ver = dv.getUint8(q + 8);
                  if (ver === 1) {
                    dv.setBigUint64(q + 12, dv.getBigUint64(q + 12) + BigInt(offsetTicks));
                  } else {
                    dv.setUint32(q + 12, dv.getUint32(q + 12) + offsetTicks);
                  }
                }
                q += s2;
              }
            }
            p += sz;
          }
        }
        off += size;
      }
      return copy;
    }

    function trySetDuration() {
      if (!clipDuration) return;
      const list = Object.values(tracks);
      if (!list.length) return;
      if (list.some((t) => t.updating || t.queue.length)) return;
      const target = Math.max(clipDuration * WARM_LOOPS, clipDuration * loopsQueued);
      try {
        if (!isFinite(mediaSource.duration) || Math.abs(mediaSource.duration - target) > 0.01) {
          mediaSource.duration = target;
        }
      } catch (err) {}
    }

    function pump(id) {
      if (session.cancelled) return;
      const info = tracks[id];
      if (!info || !info.sb || info.updating || !info.queue.length) return;
      // Deferred audio SourceBuffer is created only after video playback starts (see unlockAudio).
      if (info.deferredAudio) return;
      const item = info.queue.shift();
      info.updating = true;
      const operationStarted = DEBUG_ENABLED ? performance.now() : 0;
      info.sb.addEventListener(
        "updateend",
        function () {
          info.updating = false;
          if (session.cancelled) return;
          if (DEBUG_ENABLED) {
            const elapsed = Math.round((performance.now() - operationStarted) * 10) / 10;
            if (item.remove) {
              debugEvent("mse-remove-done", { ms: elapsed, range: item.remove.map((v) => Math.round(v * 100) / 100) });
            } else {
              debugEvent("mse-append-done", {
                ms: elapsed,
                loop: item.loop,
                last: !!item.last,
                sequence: !!info.sequenceMode,
                bytes: item.buffer && item.buffer.byteLength,
                mode: item.mode || "append",
              });
            }
          }
          if (item.remove) {
            info.removedUntil = item.remove[1];
            info.pendingRemoveUntil = null;
          } else if (item.init) {
            info.initDone = true;
          } else {
            info.appendedSegments = (info.appendedSegments || 0) + 1;
          }
          if (item.last) {
            info.appendedLoop = Math.max(info.appendedLoop || 0, item.loop + 1);
          }
          if (item.paced) {
            // Yield between follow-up loop segments so MSE append bursts never block frames.
            window.setTimeout(function () {
              if (session.cancelled) return;
              pump(id);
              maybeStart();
              trySetDuration();
            }, APPEND_PACE_MS);
          } else {
            pump(id);
            maybeStart();
            trySetDuration();
          }
        },
        { once: true }
      );
      try {
        if (item.remove) info.sb.remove(item.remove[0], item.remove[1]);
        else info.sb.appendBuffer(item.buffer);
      } catch (err) {
        info.updating = false;
        onError("MSE append failed: " + errorMessage(err));
      }
    }

    function queueLoop(loopIndex) {
      if (session.cancelled) return;
      for (const info of Object.values(tracks)) {
        if (loopIndex === 0 && info.init) {
          info.queue.push({ buffer: info.init, loop: null, last: false, init: true });
        }
        info.base.forEach(function (segBuffer, index) {
          let outgoing = segBuffer;
          if (loopIndex > 0 && !info.sequenceMode) {
            outgoing = patchSegment(segBuffer, loopIndex * info.loopTicks, loopIndex * info.base.length);
          }
          info.queue.push({
            buffer: outgoing,
            loop: loopIndex,
            last: index === info.base.length - 1,
            init: false,
            mode: loopIndex > 0 && info.sequenceMode ? "sequence-reuse" : "plain",
            // On phones start playback after the first few segments and pace the rest of the
            // initial loop (and all later loops) so swipes reveal quickly without append bursts.
            paced: constrainedGecko && (loopIndex > 0 || index >= 2),
          });
        });
        pump(info.track.id);
      }
      loopsQueued++;
    }

    function monitor() {
      if (session.cancelled || !clipDuration) return;
      const current = Number(video.currentTime) || 0;
      const currentLoop = Math.max(0, Math.floor(current / clipDuration));
      // Extend only near the end of the already-buffered timeline: a 28-60s clip needs no
      // follow-up loop appends during its first half, so playback stays quiet after startup.
      // Queue the next loop early enough that paced appends finish before the loop boundary.
      let loopSegments = 0;
      for (const info of Object.values(tracks)) loopSegments += info.base.length + (info.init ? 1 : 0);
      const appendLead = (loopSegments * APPEND_PACE_MS) / 1000 * 1.25 + 0.5;
      const lead = Math.min(clipDuration * 0.8, Math.max(clipDuration * 0.2, appendLead, 1));
      const ahead = loopsQueued * clipDuration - current;
      const want = currentLoop + AHEAD_LOOPS;
      if (ahead < lead && loopsQueued < want) queueLoop(loopsQueued);
      const removeUntil = Math.max(0, (currentLoop - KEEP_BEHIND_LOOPS) * clipDuration);
      const pruneBatch = PRUNE_BATCH_LOOPS * clipDuration;
      for (const info of Object.values(tracks)) {
        const accounted = Math.max(info.removedUntil || 0, info.pendingRemoveUntil || 0);
        if (removeUntil - accounted > pruneBatch - 0.05) {
          info.pendingRemoveUntil = removeUntil;
          info.queue.push({ remove: [accounted, removeUntil], loop: null, last: false });
          pump(info.track.id);
        }
      }
      trySetDuration();
    }

    function startMonitor() {
      if (session.monitorStarted || session.cancelled) return;
      session.monitorStarted = true;
      if (DEBUG_ENABLED) {
        const modes = {};
        for (const info of Object.values(tracks)) modes[info.track.type] = !!info.sequenceMode;
        debugEvent("mse-start", { duration: clipDuration, modes: modes, ahead: AHEAD_LOOPS });
      }
      // Let the first loop's initial frames paint before any follow-up append/prune work runs.
      const firstDelay = Math.min(1200, Math.max(200, (clipDuration || 1) * 300));
      const interval = Math.min(500, Math.max(250, (clipDuration || 1) * 200));
      const begin = function () {
        if (session.cancelled) return;
        session.monitorFirstTimer = null;
        monitor();
        session.monitorTimer = setInterval(monitor, interval);
      };
      session.monitorFirstTimer = window.setTimeout(begin, firstDelay);
    }
    session.startMonitor = startMonitor;

    function maybeStart() {
      if (started || session.cancelled) return;
      const list = Object.values(tracks);
      if (!list.length) return;
      const videoTracks = list.filter(function (t) {
        return t.track && t.track.type === "video";
      });
      const readyTracks = videoTracks.length ? videoTracks : list;
      const ready = constrainedGecko
        ? readyTracks.every(function (t) {
            return t.initDone && (t.appendedSegments || 0) >= 2;
          })
        : list.every((t) => (t.appendedLoop || 0) >= WARM_LOOPS);
      if (!ready) return;
      started = true;
      session.ready = true;
      trySetDuration();
      onReady();
      // Start the periodic loop monitor from the actual "playing" event (handleVideoPlay),
      // not from buffer-ready, so follow-up appends never land in the startup frames.
      if (!session.deferMonitor && video && !video.paused) startMonitor();
    }

    // Gecko/Android MSE stalls the playback clock ~0.5 s if an audio SourceBuffer is created
    // before video.play() starts. Start video-only first; add/append audio after playback begins.
    session.unlockAudio = function () {
      if (session.audioUnlocked) return;
      session.audioUnlocked = true;
      for (const info of Object.values(tracks)) {
        if (!info || !info.track || info.track.type !== "audio") continue;
        if (info.deferredAudio) {
          try {
            const sb = mediaSource.addSourceBuffer(info.mime);
            try {
              sb.mode = "sequence";
              info.sequenceMode = sb.mode === "sequence";
            } catch (modeErr) {}
            info.sb = sb;
            info.deferredAudio = false;
          } catch (err) {
            continue;
          }
        }
        pump(info.track.id);
      }
    };

    function beginLoops() {
      if (session.cancelled) return;
      try {
        mp4.stop();
      } catch (err) {}
      for (let k = 0; k < WARM_LOOPS; k++) queueLoop(k);
    }

    mp4.onReady = function (info) {
      if (session.cancelled) return;
      clipDuration = info.duration / info.timescale;
      // MP4Box requires every track to share the same nbSamples value. Derive one shared count
      // from the video track's frame rate so segments stay ~0.85s for 20/30/50/60 fps clips.
      let sharedSegmentSamples = SEGMENT_SAMPLES;
      if (constrainedGecko) {
        const primaryTrack =
          (info.tracks || []).find(function (t) {
            return t && t.type === "video";
          }) ||
          (info.tracks || []).find(function (t) {
            return t && t.type === "audio";
          }) ||
          null;
        if (primaryTrack) {
          const primaryScale = Number(primaryTrack.timescale || info.timescale || 1) || 1;
          const primaryDuration = Number(primaryTrack.duration || info.duration || 0) / primaryScale;
          const primarySamples = Number(primaryTrack.nb_samples) || 0;
          const samplesPerSecond =
            primaryDuration > 0 && primarySamples > 0 ? primarySamples / primaryDuration : 0;
          if (samplesPerSecond > 0) {
            sharedSegmentSamples = Math.max(12, Math.min(120, Math.round(samplesPerSecond * 0.85)));
          }
        }
      }
      for (const track of info.tracks) {
        if (track.type !== "video" && track.type !== "audio") continue;
        const mime =
          (track.type === "video" ? "video/mp4" : "audio/mp4") + '; codecs="' + track.codec + '"';
        if (!window.MediaSource || !window.MediaSource.isTypeSupported(mime)) continue;
        try {
          const deferAudio = constrainedGecko && track.type === "audio";
          let sb;
          let sequenceMode = false;
          if (!deferAudio) {
            sb = mediaSource.addSourceBuffer(mime);
            // "sequence" mode places repeated timestamp-shifted appends in order by itself, so the
            // parsed segments can be re-appended untouched (no per-loop copy/parse on the main thread).
            try {
              sb.mode = "sequence";
              sequenceMode = sb.mode === "sequence";
            } catch (modeErr) {}
          } else {
            sb = {};
          }
          tracks[track.id] = {
            track: track,
            sb: sb,
            mime: mime,
            deferredAudio: deferAudio,
            queue: [],
            updating: false,
            base: [],
            init: null,
            loopTicks: Math.round(clipDuration * track.timescale),
            removedUntil: 0,
            pendingRemoveUntil: 0,
            appendedLoop: 0,
            appendedSegments: 0,
            initDone: false,
            sequenceMode: sequenceMode,
          };
          mp4.setSegmentOptions(track.id, sb, { nbSamples: sharedSegmentSamples });
          tracksExpected++;
        } catch (err) {}
      }
      if (!tracksExpected) {
        debugEvent("mse-no-tracks", { duration: clipDuration });
        onError("No supported video/audio tracks for MSE");
        return;
      }
      debugEvent("mse-ready", {
        duration: clipDuration,
        expected: tracksExpected,
        tracks: Object.keys(tracks).length,
      });
      const initSegs = mp4.initializeSegmentation("per-track");
      for (const seg of initSegs) {
        if (tracks[seg.id]) tracks[seg.id].init = seg.buffer;
      }
      debugEvent("mse-init", { segments: initSegs.length });
      mp4.start();
      debugEvent("mse-parse-start");
    };

    mp4.onSegment = function (id, user, segmentBuffer, sampleNum, isLast) {
      if (session.cancelled) return;
      const info = tracks[id];
      if (!info) return;
      if (!info.firstSegmentLogged) {
        info.firstSegmentLogged = true;
        debugEvent("mse-segment", { id: id, bytes: segmentBuffer && segmentBuffer.byteLength });
      }
      info.base.push(segmentBuffer);
      if (isLast) {
        tracksDone++;
        debugEvent("mse-seg-last", { id: id, done: tracksDone, expected: tracksExpected });
        if (tracksDone >= tracksExpected) beginLoops();
      }
    };
    mp4.onError = function (err) {
      debugEvent("mse-error", { error: String(err) });
      onError("MP4 parse error: " + err);
    };

    try {
      const parseStarted = DEBUG_ENABLED ? performance.now() : 0;
      buffer.fileStart = 0;
      mp4.appendBuffer(buffer);
      mp4.flush();
      session.buffer = null;
      if (DEBUG_ENABLED) {
        const parseMs = Math.round((performance.now() - parseStarted) * 10) / 10;
        if (window.__gmpDebug) {
          if (!window.__gmpDebug.parseTimes) window.__gmpDebug.parseTimes = [];
          window.__gmpDebug.parseTimes.push(Math.round(parseMs));
          if (window.__gmpDebug.parseTimes.length > 8) window.__gmpDebug.parseTimes.shift();
        }
        debugEvent("mse-parse-" + Math.round(parseMs) + "ms", { ms: parseMs, bytes: buffer.byteLength });
      }
    } catch (err) {
      debugEvent("mse-open-error", { error: errorMessage(err) });
      onError("MP4 open failed: " + errorMessage(err));
    }
  }

  function attachMseVideo(session, videoEl, buffer, onReady, onError) {
    if (!videoEl || !buffer) throw new Error("MSE video unavailable");
    const mediaSource = new window.MediaSource();
    const url = URL.createObjectURL(mediaSource);
    session.mediaSource = mediaSource;
    session.url = url;
    session.objectUrl = url;
    session.video = videoEl;
    session.seamless = true;
    mediaSource.addEventListener(
      "sourceopen",
      function () {
        if (session.cancelled) return;
        startMsePlayback(session, buffer, onReady, onError);
      },
      { once: true }
    );
    videoEl.src = url;
  }

  function sleep(ms) {
    return new Promise(function (resolve) {
      setTimeout(resolve, ms);
    });
  }

  function isConstrainedViewport() {
    try {
      return (
        (window.matchMedia && window.matchMedia("(pointer: coarse)").matches) ||
        (window.innerWidth || 0) <= 820
      );
    } catch (err) {
      return false;
    }
  }

  function isGeckoBrowser() {
    try {
      return (
        /firefox|iceraven/i.test(navigator.userAgent || "") ||
        typeof window.mozInnerScreenX !== "undefined" ||
        (window.CSS && window.CSS.supports && window.CSS.supports("-moz-appearance", "none"))
      );
    } catch (err) {
      return false;
    }
  }

  // Gecko/Android (IceRaven) starts a separate hardware MediaCodec session for every live
  // <video> element, even muted/detached preloaders. Extra sessions make the active decoder drop
  // frames, so decoder-heavy work is limited to one active clip there.
  function isGeckoConstrained() {
    return isGeckoBrowser() && isConstrainedViewport();
  }

  // HEVC/AV1/4K/high-fps local clips may decode in software on Android Gecko. Do not bring up a
  // second decoder (standby/preloader) for them; serve them through the host's safe path instead.
  function isHeavyDecodeFile(file) {
    if (!file) return false;
    const codec = String(file.video_codec || "").toLowerCase();
    const width = Number(file.width) || 0;
    const height = Number(file.height) || 0;
    const fps = Number(file.frame_rate) || 0;
    const pixels = width * height;
    // 1080x1938/1974 portrait clips are still 1080p-class; only real >1080p/4K content is heavy.
    return (
      (!!codec && codec !== "h264" && codec !== "avc1") ||
      Math.max(width, height) > 2048 ||
      pixels > 1920 * 1080 * 1.5 ||
      fps > 60
    );
  }

  // Short local H.264 clips are played through the same continuous MSE timeline as external
  // clips on Gecko/Android. One decoder, no second standby element, and no native loop seek gap.
  const LOCAL_MSE_MAX_BYTES = 96 * 1024 * 1024;
  function isLocalMseEligible(item) {
    if (!item || item.type !== "video" || item.external || !item.src) return false;
    if (!isGeckoConstrained() || item.heavyDecode) return false;
    const size = Number(item.size) || 0;
    if (size > LOCAL_MSE_MAX_BYTES) return false;
    return true;
  }

  async function runPluginOperation(pluginId, args) {
    const data = await graphql(
      "mutation($pluginId: ID!, $args: Map) { runPluginOperation(plugin_id: $pluginId, args: $args) }",
      { pluginId: pluginId, args: args }
    );
    return data.runPluginOperation;
  }

  async function runClimaxOperation(args) {
    let lastError = null;
    for (const pluginId of ["reddit-stash-agent-custom", "reddit-stash-agent"]) {
      try {
        return await runPluginOperation(pluginId, Object.assign({ mode: "climax_session" }, args));
      } catch (err) {
        lastError = err;
      }
    }
    throw lastError || new Error("Climax backend plugin unavailable");
  }

  function matchingLocalItemIndex(placeholderIndex, oldItems, newItems) {
    const placeholder = oldItems[placeholderIndex];
    if (!placeholder || !newItems.length) return 0;
    if (placeholder.type === "image") {
      let imageNumber = 0;
      for (let i = 0; i < placeholderIndex; i++) {
        if (oldItems[i].type === "image" && oldItems[i].external) imageNumber++;
      }
      const positions = newItems
        .map(function (item, index) {
          return item.type === "image" ? index : -1;
        })
        .filter(function (index) {
          return index >= 0;
        });
      if (positions.length) return positions[Math.min(imageNumber, positions.length - 1)];
    }
    let videoNumber = 0;
    for (let i = 0; i < placeholderIndex; i++) {
      if (oldItems[i].type === "video" || oldItems[i].type === "embed") videoNumber++;
    }
    const videoPositions = newItems
      .map(function (item, index) {
        return item.type === "video" ? index : -1;
      })
      .filter(function (index) {
        return index >= 0;
      });
    if (videoPositions.length) return videoPositions[Math.min(videoNumber, videoPositions.length - 1)];
    return 0;
  }

  function loadProgress() {
    const params = new URLSearchParams(window.location.search);
    if (params.get("gallery")) {
      const item = Number(params.get("item"));
      return { galleryId: params.get("gallery"), itemIndex: Number.isFinite(item) ? Math.max(0, Math.floor(item)) : 0 };
    }
    try {
      const saved = JSON.parse(window.localStorage.getItem(PROGRESS_KEY) || "null");
      if (saved && saved.galleryId) {
        return {
          galleryId: String(saved.galleryId),
          itemIndex: Number.isFinite(Number(saved.itemIndex)) ? Math.max(0, Math.floor(Number(saved.itemIndex))) : 0,
        };
      }
    } catch (err) {}
    return null;
  }

  function clearUrlProgress() {
    try {
      const url = new URL(window.location.href);
      url.searchParams.delete("gallery");
      url.searchParams.delete("item");
      window.history.replaceState(null, "", url.pathname + url.search);
      window.localStorage.removeItem(PROGRESS_KEY);
    } catch (err) {}
  }

  const GALLERIES_QUERY = `
    query {
      findGalleries(filter: { per_page: -1, sort: "created_at", direction: DESC }) {
        count
        galleries { id title image_count }
      }
    }
  `;

  const GALLERY_QUERY = `
    query($id: ID!, $galleryId: ID!) {
      findGallery(id: $id) {
        id
        title
        urls
        tags { id name }
        scenes {
          id
          title
          urls
          o_counter
          files {
            id
            size
            ... on VideoFile {
              video_codec
              width
              height
              frame_rate
            }
          }
          tags { id name }
          paths { stream screenshot preview }
        }
      }
      findImages(
        image_filter: { galleries: { value: [$galleryId], modifier: INCLUDES } }
        filter: { per_page: -1 }
      ) {
        images {
          id
          title
          o_counter
          tags { id name }
          paths { image thumbnail }
          visual_files { ... on ImageFile { path } }
        }
      }
    }
  `;

  async function graphql(query, variables) {
    const response = await fetch("/graphql", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ query: query, variables: variables || {} }),
    });
    const text = await response.text();
    let data;
    try {
      data = JSON.parse(text);
    } catch (err) {
      throw new Error("HTTP " + response.status + ": " + text.slice(0, 200));
    }
    if (data.errors && data.errors.length) {
      throw new Error(data.errors.map((e) => e.message).join("; "));
    }
    return data.data;
  }

  function graphqlXhr(query, variables) {
    return new Promise(function (resolve, reject) {
      try {
        const xhr = new XMLHttpRequest();
        xhr.open("POST", "/graphql", true);
        xhr.setRequestHeader("Content-Type", "application/json");
        xhr.onload = function () {
          try {
            const data = JSON.parse(xhr.responseText || "{}");
            if (data.errors && data.errors.length) {
              reject(new Error(data.errors.map((e) => e.message).join("; ")));
              return;
            }
            resolve(data.data || {});
          } catch (err) {
            reject(new Error("HTTP " + xhr.status + ": " + String(xhr.responseText || "").slice(0, 200)));
          }
        };
        xhr.onerror = function () {
          reject(new Error("Network error"));
        };
        xhr.send(JSON.stringify({ query: query, variables: variables || {} }));
      } catch (err) {
        reject(err);
      }
    });
  }

  function errorMessage(err) {
    return err && err.message ? err.message : String(err);
  }

  let favoriteTagCache = null;

  async function favoriteTag() {
    if (favoriteTagCache) return favoriteTagCache;
    const data = await graphql(
      'query { findTags(tag_filter: { name: { value: "Favorite", modifier: EQUALS } }, filter: { per_page: 1 }) { tags { id name } } }'
    );
    let tag = data.findTags && data.findTags.tags && data.findTags.tags[0];
    if (!tag) {
      const created = await graphql('mutation { tagCreate(input: { name: "Favorite" }) { id name } }');
      tag = created.tagCreate;
    }
    favoriteTagCache = { id: String(tag.id), name: tag.name || "Favorite" };
    return favoriteTagCache;
  }

  function isFavoriteItem(item) {
    return !!(item && (item.tags || []).some((tag) => String(tag.name || "").toLowerCase() === "favorite"));
  }

  function firstPath(image) {
    const files = image.visual_files || [];
    return (files[0] && files[0].path) || image.id || "";
  }

  function compareImages(a, b) {
    return String(firstPath(a)).localeCompare(String(firstPath(b)), undefined, { numeric: true });
  }

  function isPostUrl(url) {
    try {
      const parsed = new URL(url);
      const host = parsed.hostname.toLowerCase();
      const isRedditHost =
        host === "reddit.com" ||
        host === "www.reddit.com" ||
        host === "old.reddit.com" ||
        host === "m.reddit.com" ||
        host === "np.reddit.com" ||
        host === "redd.it" ||
        host === "www.redd.it";
      if (isRedditHost) return true;
      if (/\/comments\/[a-z0-9]+/i.test(parsed.pathname) && host.endsWith("reddit.com") && !/\.(jpe?g|png|gif|webp|avif|mp4|webm)(?:$|[?#])/i.test(url)) {
        return true;
      }
    } catch (err) {
      return false;
    }
    return false;
  }

  function redditPostUrl(gallery) {
    const urls = (gallery && gallery.urls) || [];
    return (
      urls.find(function (url) {
        return (
          /reddit\.com\/(?:r|u|user)\/[^/?#]+\/comments\//i.test(url) ||
          /reddit\.com\/(?:comments|gallery)\//i.test(url) ||
          /(?:^|\/\/)redd\.it\/[a-z0-9]+/i.test(url)
        );
      }) || null
    );
  }

  function placeholderType(url) {
    if (!url || isPostUrl(url)) return null;
    if (/redgifs\.com\/ifr\//i.test(url)) return "embed";
    if (/\.(jpe?g|png|gif|webp|avif|bmp)(?:$|[?#])/i.test(url)) return "image";
    if (/\.(mp4|webm|mov|m4v)(?:$|[?#])/i.test(url)) return "video";
    if (/external-preview\.redd\.it|preview\.redd\.it|i\.redd\.it|imgur\.com|i\.imgur\.com/i.test(url)) return "image";
    return null;
  }

  function placeholderPoster(url) {
    const match = String(url || "").match(
      /^https?:\/\/media\.redgifs\.com\/(.+?)-(?:mobile|silent|poster)\.(?:mp4|jpe?g)(?:$|[?#])/i
    );
    if (match) return "https://media.redgifs.com/" + match[1] + "-poster.jpg";
    return null;
  }

  // Stash answers /scene/<id>/screenshot with a 733-byte image/svg+xml play icon when a scene has no
  // generated cover. Stretched as a full-screen backdrop that looks like a giant play button, so
  // validate local scene posters once (cached) with a tiny ranged GET and drop SVG/tiny responses.
  const LOCAL_SCENE_POSTER_RE = /\/scene\/\d+\/screenshot(?:$|[?#])/i;
  const posterValidationCache = new Map();
  const invalidPosterUrls = new Set();
  function isLocalScenePoster(src) {
    const value = String(src || "");
    if (!LOCAL_SCENE_POSTER_RE.test(value)) return false;
    if (/^https?:\/\//i.test(value)) {
      try {
        return new URL(value, window.location.href).origin === window.location.origin;
      } catch (err) {
        return false;
      }
    }
    return value.indexOf("//") !== 0;
  }
  function validatePosterUrl(src) {
    const value = String(src || "");
    if (!value) return Promise.resolve(false);
    if (!isLocalScenePoster(value)) return Promise.resolve(true);
    if (invalidPosterUrls.has(value)) return Promise.resolve(false);
    const cached = posterValidationCache.get(value);
    if (cached) return cached;
    const promise = fetch(value, {
      method: "GET",
      headers: { Range: "bytes=0-2047" },
      cache: "force-cache",
      credentials: "same-origin",
    })
      .then(function (response) {
        try {
          if (response.body && response.body.cancel) response.body.cancel().catch(function () {});
        } catch (err) {}
        if (!response.ok) return false;
        const type = String((response.headers && response.headers.get("content-type")) || "").toLowerCase();
        if (type.indexOf("image/") !== 0 || type.indexOf("svg") >= 0) return false;
        let total = NaN;
        const contentRange = String((response.headers && response.headers.get("content-range")) || "");
        const rangeMatch = contentRange.match(/\/(\d+)\s*$/);
        if (rangeMatch) total = Number(rangeMatch[1]);
        if (!Number.isFinite(total)) {
          const lengthHeader = response.headers && response.headers.get("content-length");
          if (lengthHeader != null) total = Number(lengthHeader);
        }
        if (Number.isFinite(total) && total < 2048) return false;
        return true;
      })
      .catch(function () {
        return true;
      })
      .then(function (ok) {
        if (!ok) invalidPosterUrls.add(value);
        return ok;
      });
    posterValidationCache.set(value, promise);
    while (posterValidationCache.size > 256) {
      const oldest = posterValidationCache.keys().next().value;
      posterValidationCache.delete(oldest);
    }
    return promise;
  }

  // Local scene videos get a first-frame JPEG from the agent (/gmp-thumb/<scene_id>, served via
  // nginx from /api/scene-poster). Stash cover screenshots are often from a later timestamp (scene
  // jumps when motion starts) and coverless scenes return a giant SVG play icon, so peek/backdrop/
  // <video poster> use this frame instead; external placeholders keep their redgifs poster.
  function posterFor(item) {
    if (!item) return "";
    if (item.type === "video" && !item.external && item.stashType === "scene" && item.stashId) {
      return "/gmp-thumb/" + encodeURIComponent(String(item.stashId));
    }
    return item.poster || "";
  }

  function placeholderSceneMap(gallery) {
    const map = {};
    for (const scene of (gallery && gallery.scenes) || []) {
      // Stash returns a paths.stream URL even for fileless scenes; only files prove real media.
      const hasFile = (scene.files || []).length > 0;
      if (hasFile) continue;
      for (const url of scene.urls || []) {
        if (url) map[url] = String(scene.id);
      }
    }
    return map;
  }

  function placeholderItems(gallery) {
    const urls = (gallery && gallery.urls) || [];
    const sceneMap = placeholderSceneMap(gallery);
    const items = [];
    urls.forEach(function (url, index) {
      const type = placeholderType(url);
      if (!type) return;
      items.push({
        type: type,
        key: "placeholder-" + type + "-" + index,
        id: "placeholder-" + index,
        title: (gallery.title || "Placeholder") + " (not downloaded yet)",
        src: url,
        poster: placeholderPoster(url),
        external: true,
        placeholderSceneId: sceneMap[url] || null,
      });
    });
    return items;
  }

  async function loadGalleryMedia(galleryId) {
    const safeId = String(galleryId).replace(/[^0-9]/g, "");
    // One GraphQL round trip instead of two per gallery.
    const galleryData = await graphql(GALLERY_QUERY, { id: String(galleryId), galleryId: safeId });
    const imagesData = { findImages: { images: (galleryData.findImages && galleryData.findImages.images) || [] } };

    const gallery = galleryData.findGallery || {};
    const imageCompanions = {};
    for (const scene of gallery.scenes || []) {
      if ((scene.files || []).length > 0) continue;
      for (const url of scene.urls || []) {
        const match = String(url || "").match(/#stash-image-(\d+)/);
        if (match) imageCompanions[match[1]] = String(scene.id);
      }
    }
    const images = ((imagesData.findImages && imagesData.findImages.images) || [])
      .slice()
      .sort(compareImages)
      .map((image) => ({
        type: "image",
        key: "image-" + image.id,
        id: String(image.id),
        stashId: String(image.id),
        stashType: "image",
        climaxSceneId: imageCompanions[String(image.id)] || null,
        title: image.title || "Image #" + image.id,
        src: image.paths && image.paths.image,
        thumb: image.paths && image.paths.thumbnail,
        o_counter: Number(image.o_counter || 0),
        tags: (image.tags || []).map((tag) => ({ id: String(tag.id), name: tag.name || "" })),
      }))
      .filter((item) => item.src);

    const scenes = (gallery.scenes || [])
      .filter((scene) => (scene.files || []).length > 0)
      .slice()
      .sort((a, b) => Number(a.id) - Number(b.id))
      .map((scene) => {
        const videoFile = (scene.files || []).find(function (file) {
          return file && file.video_codec;
        }) || (scene.files || [])[0] || null;
        return {
          type: "video",
          key: "scene-" + scene.id,
          id: String(scene.id),
          stashId: String(scene.id),
          stashType: "scene",
          title: scene.title || "Scene #" + scene.id,
          src: scene.paths && scene.paths.stream,
          poster: scene.paths && scene.paths.screenshot,
          o_counter: Number(scene.o_counter || 0),
          tags: (scene.tags || []).map((tag) => ({ id: String(tag.id), name: tag.name || "" })),
          videoCodec: (videoFile && videoFile.video_codec) || null,
          width: (videoFile && videoFile.width) || null,
          height: (videoFile && videoFile.height) || null,
          frameRate: (videoFile && videoFile.frame_rate) || null,
          size: Number(videoFile && videoFile.size) || 0,
          heavyDecode: isHeavyDecodeFile(videoFile),
        };
      })
      .filter((item) => item.src)
      .map(function (item) {
        item.useMse = isLocalMseEligible(item);
        return item;
      });

    await Promise.all(
      scenes.map(function (item) {
        if (!item.poster || !isLocalScenePoster(item.poster)) return null;
        return validatePosterUrl(item.poster).then(function (ok) {
          if (!ok) item.poster = "";
        });
      })
    );

    const localItems = images.concat(scenes);
    if (localItems.length) {
      return { gallery: gallery, items: localItems };
    }
    return { gallery: gallery, items: placeholderItems(gallery) };
  }

  function GalleryMixedPlayerPage() {
    const [galleries, setGalleries] = React.useState([]);
    const [galleryIndex, setGalleryIndex] = React.useState(0);
    const [currentGallery, setCurrentGallery] = React.useState(null);
    const [items, setItems] = React.useState([]);
    const [itemIndex, setItemIndex] = React.useState(0);
    const [loading, setLoading] = React.useState(true);
    const [error, setError] = React.useState(null);
    const [finished, setFinished] = React.useState(false);
    const [externalVideoSrc, setExternalVideoSrc] = React.useState({ key: null, url: null });
    const [videoLoading, setVideoLoading] = React.useState(false);
    const [videoError, setVideoError] = React.useState(null);
    const [videoPlaying, setVideoPlaying] = React.useState(false);
    const [needsPlayClick, setNeedsPlayClick] = React.useState(false);
    const [actionBusy, setActionBusy] = React.useState(false);
    const [actionError, setActionError] = React.useState(null);
    const [downloadBusy, setDownloadBusy] = React.useState(false);
    const [downloadMessage, setDownloadMessage] = React.useState(null);
    const [menuOpen, setMenuOpen] = React.useState(false);
    const [peek, setPeek] = React.useState(null);
    const [slideVisible, setSlideVisible] = React.useState(true);
    const [activeSlot, setActiveSlot] = React.useState(0);
    const [preloadTarget, setPreloadTarget] = React.useState(null);
    const [localStandbyFor, setLocalStandbyFor] = React.useState(null);
    const localStandbyRef = React.useRef(null);
    const localLoopCandidateRef = React.useRef(null);
    const localLoopDurationRef = React.useRef(0);
    const localStandbyTimerRef = React.useRef(null);
    const [backdropSrc, setBackdropSrc] = React.useState(function () {
      try {
        const stored = window.localStorage.getItem(LAST_FRAME_KEY) || "";
        // Local scene screenshots must be validated async first: coverless scenes get a giant SVG icon.
        return isLocalScenePoster(stored) ? "" : stored;
      } catch (err) {
        return "";
      }
    });
    const [preloadCount, setPreloadCount] = React.useState(function () {
      try {
        const stored = Number(window.localStorage.getItem(PRELOAD_KEY));
        return Number.isFinite(stored) && stored >= 0 ? stored : 1;
      } catch (err) {
        return 1;
      }
    });
    const videoRef = React.useRef(null);
    const containerRef = React.useRef(null);
    const loadTokenRef = React.useRef(0);
    const slideRef = React.useRef(null);
    const gestureRef = React.useRef(null);
    const finishGestureRef = React.useRef(null);
    const videoSessionRef = React.useRef(null);
    const slotElsRef = React.useRef([null, null]);
    const slotSessionsRef = React.useRef([null, null]);
    const prewarmRef = React.useRef(null);
    const activeSlotRef = React.useRef(0);
    const activeSrcRef = React.useRef(null);
    const videoBufferCacheRef = React.useRef(new Map());
    const videoPrefetchJobsRef = React.useRef(new Map());
    const videoPreloadersRef = React.useRef(new Map());
    const peekTokenRef = React.useRef(0);
    const peekClearTimerRef = React.useRef(null);
    const peekRef = React.useRef(null);
    const deferredPlayRef = React.useRef(false);
    peekRef.current = peek;
    const climaxRef = React.useRef({
      configured: false,
      baseUrl: "",
      token: "",
      sceneId: null,
      timer: null,
      heartbeatBusy: false,
      startRequested: false,
      stopRequested: false,
      lastError: null,
      lastSentPlayingKey: null,
      tabId: "gallery_player_" + Math.random().toString(36).slice(2) + Date.now().toString(36),
    });

    const sendClimaxHeartbeat = React.useCallback(function (stateOverride) {
      const climax = climaxRef.current;
      if (!climax.sceneId || !climax.configured || climax.heartbeatBusy) return;
      const video = videoRef.current;
      let state = stateOverride;
      if (!state) {
        if (!video) state = "idle";
        else state = !video.paused && !video.ended && video.readyState >= 2 ? "playing" : "paused";
      }
      const stateKey = String(climax.sceneId) + ":" + state;
      // A seamless loop swap replays "playing"; suppress identical repeated playing heartbeats
      // so the plugin/GraphQL round trip does not fire at every loop boundary.
      if (state === "playing" && climax.lastSentPlayingKey === stateKey) return;
      climax.lastSentPlayingKey = state === "playing" ? stateKey : null;
      const payload = {
        action: "heartbeat",
        scene_id: String(climax.sceneId),
        tab_id: climax.tabId,
        source: "stash",
        state: state,
        current_time: video ? video.currentTime || 0 : 0,
        climax_url: climax.baseUrl || "",
        climax_token: climax.token || "",
      };
      climax.heartbeatBusy = true;
      const startedAt = DEBUG_ENABLED ? performance.now() : 0;
      debugEvent("heartbeat-start", { state: state, currentTime: payload.current_time });
      runClimaxOperation(payload)
        .catch(function () {})
        .finally(function () {
          climax.heartbeatBusy = false;
          if (DEBUG_ENABLED) {
            debugEvent("heartbeat-done", {
              state: state,
              ms: Math.round((performance.now() - startedAt) * 10) / 10,
            });
          }
        });
    }, []);

    const startClimaxSession = React.useCallback(async function () {
      const climax = climaxRef.current;
      if (climax.startRequested || climax.stopRequested) return;
      climax.startRequested = true;
      try {
        await runClimaxOperation({
          action: "start",
          climax_url: climax.baseUrl || "",
          climax_token: climax.token || "",
        });
      } catch (err) {
        climax.lastError = errorMessage(err);
      }
    }, []);

    const stopClimaxSession = React.useCallback(async function () {
      const climax = climaxRef.current;
      if (climax.stopRequested) return;
      climax.stopRequested = true;
      try {
        await runClimaxOperation({
          action: "stop",
          climax_url: climax.baseUrl || "",
          climax_token: climax.token || "",
        });
      } catch (err) {
        climax.lastError = errorMessage(err);
      }
    }, []);

    // Climax transport runs through the Stash plugin backend, never directly from the browser:
    // browsers block cross-origin WebSockets/HTTP from an HTTP Stash page to the Climax host
    // (Local Network Access / CORS), while the Stash host can reach Climax reliably.
    React.useEffect(
      function () {
        let closed = false;
        (async function () {
          try {
            const data = await graphql("{ configuration { plugins } }");
            if (closed) return;
            const plugins = (data.configuration && data.configuration.plugins) || {};
            const cfg = plugins["climax-bridge"];
            if (!cfg || cfg.s1Enabled === false) return;
            climaxRef.current.baseUrl = String(cfg.s3ClimaxUrl || "http://localhost:9998")
              .trim()
              .replace(/\/+$/, "");
            climaxRef.current.token = String(cfg.s4ClimaxToken || "").trim();
            climaxRef.current.configured = true;
            startClimaxSession();
          } catch (err) {
            // Climax Bridge not configured / not reachable; ignore.
          }
        })();
        return function () {
          closed = true;
          const climax = climaxRef.current;
          if (climax.timer) {
            clearInterval(climax.timer);
            climax.timer = null;
          }
          climax.sceneId = null;
        };
      },
      [startClimaxSession]
    );

    // O mutations in this player use graphqlXhr and call stopClimaxSession directly after the
    // event is sent; no global window.fetch monkey-patch is needed.
    const videoBlobCacheRef = React.useRef(new Map());
    const activeBlobSrcRef = React.useRef(null);
    const videoJobsRef = React.useRef(new Map());
    const videoQueueRef = React.useRef([]);
    const videoActiveRef = React.useRef(0);
    const videoDisposedRef = React.useRef(false);
    const imageCacheRef = React.useRef(new Map());
    const galleryMediaCacheRef = React.useRef(new Map());
    const preloadLimitRef = React.useRef(2);
    preloadLimitRef.current = isConstrainedViewport() ? 1 : 2;
    const VIDEO_FETCH_CONCURRENCY = 3;
    // Keep at least two of the largest transcoded 60 s clips (58.6 MB each) in memory.
    const videoBufferBytesLimit = 128 * 1024 * 1024;

    const clearVideoBlobCache = React.useCallback(function () {
      for (const url of videoBlobCacheRef.current.values()) {
        try {
          URL.revokeObjectURL(url);
        } catch (err) {}
      }
      videoBlobCacheRef.current.clear();
      activeBlobSrcRef.current = null;
    }, []);

    const cacheVideoBuffer = React.useCallback(function (src, buffer) {
      if (!buffer || buffer.byteLength > videoBufferBytesLimit) return;
      const cache = videoBufferCacheRef.current;
      cache.delete(src);
      cache.set(src, buffer);
      const limit = 2;
      let totalBytes = 0;
      for (const cached of cache.values()) totalBytes += cached.byteLength || 0;
      while (cache.size > limit || totalBytes > videoBufferBytesLimit) {
        const oldest = cache.keys().next().value;
        if (oldest === src && cache.size === 1) break;
        const removed = cache.get(oldest);
        cache.delete(oldest);
        totalBytes -= (removed && removed.byteLength) || 0;
        if (cache.size === 0) break;
      }
    }, [videoBufferBytesLimit]);

    const switchActiveSlot = React.useCallback(function (slot) {
      activeSlotRef.current = slot;
      setActiveSlot(slot);
      const element = slotElsRef.current[slot];
      if (element) videoRef.current = element;
    }, []);

    const disposeVideoSession = React.useCallback(function (session) {
      if (!session) return;
      session.cancelled = true;
      if (session.monitorTimer) {
        clearInterval(session.monitorTimer);
        session.monitorTimer = null;
      }
      if (session.monitorFirstTimer) {
        clearTimeout(session.monitorFirstTimer);
        session.monitorFirstTimer = null;
      }
      if (session.mp4) {
        try {
          session.mp4.stop();
        } catch (err) {}
        session.mp4 = null;
      }
      if (session.objectUrl) {
        try {
          URL.revokeObjectURL(session.objectUrl);
        } catch (err) {}
        session.objectUrl = null;
        session.url = null;
      }
      if (session.video) {
        try {
          session.video.pause();
        } catch (err) {}
        try {
          session.video.removeAttribute("src");
          session.video.muted = true;
          session.video.load();
        } catch (err) {}
      }
      if (typeof session.slot === "number" && slotSessionsRef.current[session.slot] === session) {
        slotSessionsRef.current[session.slot] = null;
      }
    }, []);

    const disposePrewarmEntry = React.useCallback(
      function (entry) {
        if (!entry) return;
        entry.disposed = true;
        entry.cancelled = true;
        if (entry.controller) {
          try {
            entry.controller.abort();
          } catch (err) {}
          entry.controller = null;
        }
        if (prewarmRef.current === entry) prewarmRef.current = null;
        if (entry.session) disposeVideoSession(entry.session);
      },
      [disposeVideoSession]
    );

    const prefetchExternalVideo = React.useCallback(
      function (item) {
        if (!item || item.type !== "video" || !item.src) return;
        const isLocalMse = !item.external && !!item.useMse;
        if (!item.external && !isLocalMse) return;
        const src = item.src;
        if (videoPrefetchJobsRef.current.has(src)) return;
        if (videoBufferCacheRef.current.has(src)) return;
        if (item.external) requestServerPrefetch(src);
        const maxBytes = isLocalMse ? LOCAL_MSE_MAX_BYTES : 20 * 1024 * 1024;
        const job = { controller: null };
        const controller = typeof AbortController !== "undefined" ? new AbortController() : null;
        job.controller = controller;
        const fetchSrc = item.external
          ? isConstrainedViewport()
            ? proxyMediaUrl(src) + "&wait=1"
            : src
          : src;
        const fetchOptions = controller ? { signal: controller.signal } : {};
        if (isLocalMse) fetchOptions.credentials = "same-origin";
        const promise = fetch(fetchSrc, fetchOptions)
          .then(function (response) {
            if (!response.ok) throw new Error("HTTP " + response.status);
            const length = Number(response.headers && response.headers.get && response.headers.get("content-length"));
            if (Number.isFinite(length) && length > maxBytes) return null;
            return response.arrayBuffer();
          })
          .then(function (buffer) {
            if (buffer && buffer.byteLength > 0 && buffer.byteLength <= maxBytes) {
              cacheVideoBuffer(src, buffer);
            }
          })
          .catch(function () {});
        job.promise = promise.finally(function () {
          const current = videoPrefetchJobsRef.current.get(src);
          if (current === job) videoPrefetchJobsRef.current.delete(src);
        });
        videoPrefetchJobsRef.current.set(src, job);
        return job.promise;
      },
      [cacheVideoBuffer]
    );

    const abortVideoPrefetch = React.useCallback(function (src) {
      if (!src) return;
      const job = videoPrefetchJobsRef.current.get(src);
      if (!job) return;
      videoPrefetchJobsRef.current.delete(src);
      if (job.controller) {
        try {
          job.controller.abort();
        } catch (err) {}
      }
    }, []);

    const loadGalleryMediaCached = React.useCallback(function (galleryId, consume) {
      const key = String(galleryId);
      const cache = galleryMediaCacheRef.current;
      let promise = cache.get(key);
      if (!promise) {
        promise = loadGalleryMedia(galleryId).catch(function (err) {
          if (cache.get(key) === promise) cache.delete(key);
          throw err;
        });
        cache.set(key, promise);
        while (cache.size > 24) {
          const oldest = cache.keys().next().value;
          if (oldest === key) break;
          cache.delete(oldest);
        }
      } else {
        cache.delete(key);
        cache.set(key, promise);
      }
      if (consume) {
        // Keep the resolved descriptor cached (LRU-refreshed) so swiping back/forward does not
        // have to wait for GraphQL again. Explicit refresh paths delete the key themselves.
        cache.delete(key);
        cache.set(key, promise);
      }
      return promise;
    }, []);

    const cacheBlobUrl = React.useCallback(function (src, url) {
      if (videoDisposedRef.current) {
        URL.revokeObjectURL(url);
        return;
      }
      const cache = videoBlobCacheRef.current;
      cache.delete(src);
      cache.set(src, url);
      const maxBlobUrls = isConstrainedViewport() ? 1 : 2;
      while (cache.size > maxBlobUrls) {
        // Never revoke the blob URL currently playing, or mobile playback dies at loop/seek.
        const active = activeBlobSrcRef.current;
        let evicted = false;
        for (const key of cache.keys()) {
          if (key === src || key === active) continue;
          const oldUrl = cache.get(key);
          cache.delete(key);
          URL.revokeObjectURL(oldUrl);
          evicted = true;
          break;
        }
        if (!evicted) break;
      }
    }, []);

    const pumpVideoQueue = React.useCallback(
      function () {
        while (videoActiveRef.current < VIDEO_FETCH_CONCURRENCY && videoQueueRef.current.length) {
          const job = videoQueueRef.current.shift();
          if (!job || videoJobsRef.current.get(job.src) !== job) continue;
          job.started = true;
          videoActiveRef.current += 1;
          fetchBlobUrl(job.src)
            .then(function (url) {
              if (videoDisposedRef.current) {
                URL.revokeObjectURL(url);
                job.reject(new Error("Player closed"));
                return;
              }
              cacheBlobUrl(job.src, url);
              job.resolve(url);
            })
            .catch(function (err) {
              job.reject(err);
            })
            .finally(function () {
              videoActiveRef.current = Math.max(0, videoActiveRef.current - 1);
              if (videoJobsRef.current.get(job.src) === job) videoJobsRef.current.delete(job.src);
              pumpVideoQueue();
            });
        }
      },
      [cacheBlobUrl]
    );

    const requestVideoBlob = React.useCallback(
      function (src, priority) {
        if (!src) return Promise.reject(new Error("No video URL"));
        const cache = videoBlobCacheRef.current;
        const cached = cache.get(src);
        if (cached) {
          // Refresh LRU position on use.
          cache.delete(src);
          cache.set(src, cached);
          return Promise.resolve(cached);
        }
        let job = videoJobsRef.current.get(src);
        if (job) {
          if (priority && !job.started) {
            const queue = videoQueueRef.current;
            const at = queue.indexOf(job);
            if (at > 0) {
              queue.splice(at, 1);
              queue.unshift(job);
            }
          }
          return job.promise;
        }
        let resolveJob;
        let rejectJob;
        const promise = new Promise(function (resolve, reject) {
          resolveJob = resolve;
          rejectJob = reject;
        });
        job = { src: src, promise: promise, resolve: resolveJob, reject: rejectJob, started: false };
        videoJobsRef.current.set(src, job);
        if (priority) videoQueueRef.current.unshift(job);
        else videoQueueRef.current.push(job);
        pumpVideoQueue();
        return promise;
      },
      [pumpVideoQueue]
    );

    const prefetchVideo = React.useCallback(
      function (src) {
        if (!src || videoBlobCacheRef.current.has(src) || videoJobsRef.current.has(src)) return;
        requestVideoBlob(src, false).catch(function () {});
      },
      [requestVideoBlob]
    );

    const disposeVideoPreloader = React.useCallback(function (src) {
      const preloaders = videoPreloadersRef.current;
      const entry = preloaders.get(src);
      if (!entry) return;
      entry.disposed = true;
      preloaders.delete(src);
      const video = entry.video;
      try {
        video.pause();
        video.removeAttribute("src");
        video.load();
      } catch (err) {}
    }, []);

    // Warm the next/previous video URL and capture local first-frame posters for peek/backdrop.
    // Never call play() here: a hidden playing decoder competes with the active video.
    const preloadMediaVideo = React.useCallback(
      function (item) {
        if (!item || item.type !== "video" || !item.src) return;
        if (gestureRef.current) return;
        if (item.external) {
          // External clips are covered by the server prefetch + hidden-slot prewarm (next) or the
          // cached static proxy Range stream (previous); a second detached video load only adds
          // decoder/network work and causes small frame gaps.
          requestServerPrefetch(item.src);
          return;
        }
        // Gecko/Android instantiates a hardware decoder for detached <video preload="auto">
        // elements and the first-frame nudge keeps it rendering; logcat showed 3-5 decoder
        // sessions at once after a swipe, starving the active clip. Skip video-element preloads
        // there; for MSE-eligible clips prefetch only the bytes (no decoder).
        if (isGeckoConstrained()) {
          if (item.useMse) prefetchExternalVideo(item);
          return;
        }
        const src = item.src;
        const preloaders = videoPreloadersRef.current;
        if (preloaders.has(src)) return;
        const video = document.createElement("video");
        video.muted = true;
        video.playsInline = true;
        video.preload = "auto";
        video.setAttribute("playsinline", "");
        const entry = { video: video, disposed: false };
        preloaders.set(src, entry);
        while (preloaders.size > 4) {
          const oldestKey = preloaders.keys().next().value;
          if (oldestKey === src) break;
          disposeVideoPreloader(oldestKey);
        }
        let ready = false;
        let nudged = false;
        const nudgeFirstFrame = function () {
          if (entry.disposed || nudged) return;
          nudged = true;
          try {
            if (video.readyState < 2) video.currentTime = 0.02;
          } catch (err) {}
        };
        const markReady = function () {
          if (entry.disposed || ready) return;
          ready = true;
        };
        debugEvent("preload-video", { src: src, external: !!item.external });
        video.addEventListener("loadedmetadata", nudgeFirstFrame, { once: true });
        video.addEventListener("loadeddata", markReady, { once: true });
        video.addEventListener("canplay", markReady, { once: true });
        video.src = src;
      },
      [disposeVideoPreloader, prefetchExternalVideo]
    );

    React.useEffect(
      function () {
        document.body.classList.add("gallery-mixed-player-active");
        return function () {
          document.body.classList.remove("gallery-mixed-player-active");
        };
      },
      []
    );

    // Hidden tabs must not keep decoders alive. Firefox keeps background <video> elements
    // playing/decoding; two open player tabs made both hardware decoders drop 9-15 frames/s.
    React.useEffect(
      function () {
        let wasPlaying = false;
        const pausePlayback = function () {
          const video = videoRef.current;
          wasPlaying = !!(video && !video.paused && !video.ended);
          if (video && !video.paused) {
            try {
              video.pause();
            } catch (err) {}
          }
          const standby = localStandbyRef.current;
          if (standby && !standby.paused) {
            try {
              standby.pause();
            } catch (err) {}
          }
          const session = videoSessionRef.current;
          if (session) {
            if (session.monitorTimer) {
              clearInterval(session.monitorTimer);
              session.monitorTimer = null;
            }
            if (session.monitorFirstTimer) {
              clearTimeout(session.monitorFirstTimer);
              session.monitorFirstTimer = null;
            }
            session.monitorStarted = false;
          }
          for (const key of Array.from(videoPreloadersRef.current.keys())) {
            disposeVideoPreloader(key);
          }
        };
        const onVisibility = function () {
          if (document.hidden) {
            pausePlayback();
            return;
          }
          const video = videoRef.current;
          if (!video) return;
          if (deferredPlayRef.current) {
            // The page was opened/loaded in a background tab; now that it is visible, start it.
            deferredPlayRef.current = false;
            wasPlaying = false;
            const promise = video.play();
            if (promise && promise.catch) promise.catch(function () {});
            return;
          }
          if (!wasPlaying) return;
          wasPlaying = false;
          const promise = video.play();
          if (promise && promise.catch) promise.catch(function () {});
        };
        const onPageHide = function () {
          pausePlayback();
          wasPlaying = false;
        };
        document.addEventListener("visibilitychange", onVisibility);
        window.addEventListener("pagehide", onPageHide);
        return function () {
          document.removeEventListener("visibilitychange", onVisibility);
          window.removeEventListener("pagehide", onPageHide);
        };
      },
      [disposeVideoPreloader]
    );

    React.useEffect(
      function () {
        videoDisposedRef.current = false;
        return function () {
          videoDisposedRef.current = true;
          videoQueueRef.current = [];
          for (const job of videoJobsRef.current.values()) {
            try {
              job.reject(new Error("Player closed"));
            } catch (err) {}
          }
          videoJobsRef.current.clear();
          for (const url of videoBlobCacheRef.current.values()) {
            URL.revokeObjectURL(url);
          }
          videoBlobCacheRef.current.clear();
          activeBlobSrcRef.current = null;
          for (const job of videoPrefetchJobsRef.current.values()) {
            if (job && job.controller) {
              try {
                job.controller.abort();
              } catch (err) {}
            }
          }
          videoPrefetchJobsRef.current.clear();
          videoBufferCacheRef.current.clear();
          for (const key of Array.from(videoPreloadersRef.current.keys())) {
            disposeVideoPreloader(key);
          }
          imageCacheRef.current.clear();
          galleryMediaCacheRef.current.clear();
        };
      },
      [disposeVideoPreloader]
    );

    const navigateTo = React.useCallback(
      async function (startIndex, direction, atEnd, startItem) {
        if (!galleries.length) return;
        const token = ++loadTokenRef.current;
        let index = startIndex;
        while (index >= 0 && index < galleries.length) {
          const gallery = galleries[index];
          setLoading(true);
          setFinished(false);
          try {
            if (!gallery) break;
            const media = await loadGalleryMediaCached(gallery.id, true);
            if (token !== loadTokenRef.current) return;
            if (!media.items.length) {
              index += direction;
              continue;
            }
            setGalleryIndex(index);
            setCurrentGallery(media.gallery);
            setItems(media.items);
            let item = 0;
            if (startItem != null) {
              item = Math.min(Math.max(0, Number(startItem) || 0), media.items.length - 1);
            } else if (atEnd) {
              item = media.items.length - 1;
            }
            setItemIndex(item);
            setLoading(false);
            return;
          } catch (err) {
            if (token !== loadTokenRef.current) return;
            setError(errorMessage(err));
            setLoading(false);
            return;
          }
        }
        if (token !== loadTokenRef.current) return;
        setLoading(false);
        setFinished(true);
      },
      [galleries, loadGalleryMediaCached]
    );

    React.useEffect(
      function () {
        let cancelled = false;
        (async function () {
          try {
            const data = await graphql(GALLERIES_QUERY);
            if (cancelled) return;
            const list = (data.findGalleries && data.findGalleries.galleries) || [];
            if (!list.length) {
              setGalleries([]);
              setLoading(false);
              setFinished(true);
              return;
            }
            setGalleries(list);
          } catch (err) {
            if (cancelled) return;
            setError(errorMessage(err));
            setLoading(false);
          }
        })();
        return function () {
          cancelled = true;
        };
      },
      []
    );

    React.useEffect(
      function () {
        if (galleries.length > 0) {
          const saved = loadProgress();
          let startIndex = 0;
          let startItem = null;
          if (saved) {
            const found = galleries.findIndex(function (gallery) {
              return String(gallery.id) === String(saved.galleryId);
            });
            if (found >= 0) {
              startIndex = found;
              startItem = saved.itemIndex;
            }
          }
          navigateTo(startIndex, 1, false, startItem);
        }
      },
      [galleries, navigateTo]
    );

    React.useEffect(
      function () {
        if (!currentGallery) return;
        try {
          const url = new URL(window.location.href);
          url.searchParams.set("gallery-mixed-player", "1");
          url.searchParams.set("gallery", String(currentGallery.id));
          url.searchParams.set("item", String(itemIndex));
          window.history.replaceState(null, "", url.pathname + "?" + url.searchParams.toString());
          window.localStorage.setItem(
            PROGRESS_KEY,
            JSON.stringify({ galleryId: String(currentGallery.id), itemIndex: itemIndex })
          );
        } catch (err) {}
      },
      [currentGallery, itemIndex]
    );

    React.useEffect(
      function () {
        if (finished && galleries.length) {
          clearUrlProgress();
        }
      },
      [finished, galleries.length]
    );

    const media = items[itemIndex] || null;

    React.useEffect(
      function () {
        localLoopCandidateRef.current = null;
        localLoopDurationRef.current = 0;
        if (localStandbyTimerRef.current) {
          clearTimeout(localStandbyTimerRef.current);
          localStandbyTimerRef.current = null;
        }
        setLocalStandbyFor(null);
        return function () {
          if (localStandbyTimerRef.current) {
            clearTimeout(localStandbyTimerRef.current);
            localStandbyTimerRef.current = null;
          }
        };
      },
      [media && media.key]
    );

    React.useEffect(
      function () {
        let stored = "";
        try {
          stored = window.localStorage.getItem(LAST_FRAME_KEY) || "";
        } catch (err) {}
        if (!stored) return undefined;
        let cancelled = false;
        validatePosterUrl(stored).then(function (ok) {
          if (cancelled || ok) return;
          try {
            if (window.localStorage.getItem(LAST_FRAME_KEY) === stored) {
              window.localStorage.removeItem(LAST_FRAME_KEY);
            }
          } catch (err) {}
          setBackdropSrc(function (previous) {
            return previous === stored ? "" : previous;
          });
        });
        return function () {
          cancelled = true;
        };
      },
      []
    );

    React.useEffect(
      function () {
        const src = media
          ? media.type === "image"
            ? media.thumb || media.src
            : posterFor(media)
          : "";
        if (!src || invalidPosterUrls.has(src)) return undefined;
        let cancelled = false;
        let image = null;
        const apply = function () {
          if (cancelled) return;
          setBackdropSrc(function (previous) {
            return previous === src ? previous : src;
          });
          try {
            window.localStorage.setItem(LAST_FRAME_KEY, src);
          } catch (err) {}
        };
        validatePosterUrl(src).then(function (ok) {
          if (cancelled || !ok || invalidPosterUrls.has(src)) return;
          image = new Image();
          image.onload = function () {
            if (cancelled || !image.naturalWidth || image.naturalWidth < 64) return;
            apply();
          };
          image.onerror = function () {};
          image.src = src;
          if (image.complete && image.naturalWidth >= 64) apply();
        });
        return function () {
          cancelled = true;
          if (image) {
            image.onload = null;
            image.onerror = null;
          }
        };
      },
      [media]
    );

    activeSrcRef.current = media && media.type === "video" && media.external ? media.src : null;
    // Never reuse the previous video's URL for even one render.
    const videoSrc =
      media && media.type === "video"
        ? media.useMse || media.external
          ? externalVideoSrc.key === media.src && externalVideoSrc.url
            ? externalVideoSrc.url
            : null
          : media.src
        : null;

    React.useEffect(
      function () {
        const climax = climaxRef.current;
        let sceneId = null;
        const forcedState = media && (media.type === "embed" || media.stashType === "image") ? "playing" : undefined;
        if (media) {
          if (media.type === "video" && !media.external && media.stashType === "scene" && media.stashId) {
            sceneId = String(media.stashId);
          } else if (media.stashType === "image" && media.climaxSceneId) {
            // Fileless companion scene so Climax can show picture O events in the session timeline.
            sceneId = String(media.climaxSceneId);
          } else if ((media.type === "video" || media.type === "embed") && media.placeholderSceneId) {
            // Fileless placeholder scene so Climax can track external redgifs clips before download.
            sceneId = String(media.placeholderSceneId);
          }
        }
        if (sceneId) {
          climax.sceneId = sceneId;
          sendClimaxHeartbeat(forcedState);
          if (climax.timer) clearInterval(climax.timer);
          climax.timer = setInterval(function () {
            if (!climax.sceneId) return;
            // Skip periodic transport while an active video is playing: the plugin call would
            // compete with decode on phones; play/pause events still send state changes.
            const activeVideo = videoRef.current;
            if (activeVideo && !activeVideo.paused && !activeVideo.ended && activeVideo.readyState >= 2) {
              return;
            }
            sendClimaxHeartbeat(forcedState);
          }, 15000);
        } else {
          climax.sceneId = null;
          if (climax.timer) {
            clearInterval(climax.timer);
            climax.timer = null;
          }
        }
        return function () {
          climax.sceneId = null;
          if (climax.timer) {
            clearInterval(climax.timer);
            climax.timer = null;
          }
        };
      },
      [media, itemIndex, galleryIndex, sendClimaxHeartbeat]
    );

    const updateItem = React.useCallback(function (index, patch) {
      setItems(function (previous) {
        return previous.map(function (item, at) {
          return at === index ? Object.assign({}, item, patch) : item;
        });
      });
    }, []);

    const openCurrent = React.useCallback(
      function () {
        if (!media) return;
        if (media.stashId) {
          const route = media.stashType === "scene" ? "scenes" : "images";
          window.open("/" + route + "/" + media.stashId, "_blank", "noopener");
        } else if (media.src) {
          window.open(media.src, "_blank", "noopener");
        }
      },
      [media]
    );

    const incrementItemO = React.useCallback(async function (item) {
      if (!item || !item.stashId) throw new Error("Media is not downloaded yet");
      // Use XMLHttpRequest for O mutations so Climax Bridge's fetch interceptor does not also send
      // an o_event (we send it ourselves over our own Climax WebSocket exactly once).
      if (item.stashType === "image") {
        let value;
        try {
          const data = await graphqlXhr("mutation($id: ID!) { imageIncrementO(id: $id) }", { id: item.stashId });
          value = Number(data.imageIncrementO);
        } catch (primaryErr) {
          const next = (item.o_counter || 0) + 1;
          await graphqlXhr("mutation($input: ImageUpdateInput!) { imageUpdate(input: $input) { id } }", {
            input: { id: item.stashId, o_counter: next },
          });
          value = next;
        }
        return Number.isFinite(value) ? value : (item.o_counter || 0) + 1;
      }
      const next = (item.o_counter || 0) + 1;
      const data = await graphqlXhr(
        "mutation($id: ID!, $times: [Timestamp!]) { sceneAddO(id: $id, times: $times) { count } }",
        { id: item.stashId, times: [new Date().toISOString()] }
      );
      const value = data.sceneAddO && data.sceneAddO.count;
      return Number(value != null ? value : next);
    }, []);

    const queuePostDownload = React.useCallback(async function (postUrl) {
      try {
        const job = await runPluginOperation("reddit-stash-agent-custom", {
          mode: "download_post",
          url: postUrl,
          wait: false,
        });
        return { pluginId: "reddit-stash-agent-custom", job: job };
      } catch (firstErr) {
        const job = await runPluginOperation("reddit-stash-agent", {
          mode: "download_post",
          url: postUrl,
          wait: false,
        });
        return { pluginId: "reddit-stash-agent", job: job };
      }
    }, []);

    const waitForDownload = React.useCallback(async function (pluginId, job) {
      let current = job;
      let tries = 0;
      while (
        current &&
        current.status &&
        (current.status === "queued" || current.status === "running") &&
        tries < 800
      ) {
        await sleep(500);
        tries++;
        current = await runPluginOperation(pluginId, { mode: "download_status", id: current.id });
      }
      if (!current) throw new Error("Download job disappeared");
      if (current.status !== "success") {
        throw new Error(
          (current.error_code ? current.error_code + ": " : "") + (current.error || current.status || "download failed")
        );
      }
      return current;
    }, []);

    const downloadPlaceholderAndRefresh = React.useCallback(
      async function (postUrl, placeholderIndex) {
        setDownloadMessage("Downloading...");
        const queued = await queuePostDownload(postUrl);
        await waitForDownload(queued.pluginId, queued.job);
        galleryMediaCacheRef.current.delete(String(currentGallery.id));
        let refreshed = await loadGalleryMediaCached(currentGallery.id, true);
        for (let attempt = 0; attempt < 5 && !refreshed.items.some((item) => !item.external); attempt++) {
          await sleep(600);
          galleryMediaCacheRef.current.delete(String(currentGallery.id));
          refreshed = await loadGalleryMediaCached(currentGallery.id, true);
        }
        if (!refreshed.items.some((item) => !item.external)) {
          throw new Error("Download finished but no media appeared in Stash yet");
        }
        const targetIndex = matchingLocalItemIndex(placeholderIndex, items, refreshed.items);
        return { refreshed: refreshed, targetIndex: targetIndex };
      },
      [currentGallery, items, queuePostDownload, waitForDownload, loadGalleryMediaCached]
    );

    const ensureImageCompanion = React.useCallback(async function (item, gallery, allItems) {
      if (!item || item.stashType !== "image") return null;
      if (item.climaxSceneId) return { sceneId: String(item.climaxSceneId), scene: null };
      const imageId = String(item.stashId);
      const imageList = (allItems || []).filter(function (entry) {
        return entry.type === "image";
      });
      const index = imageList.findIndex(function (entry) {
        return String(entry.stashId) === imageId;
      });
      const baseUrl = String(
        redditPostUrl(gallery) || ((gallery && gallery.urls && gallery.urls[0]) || "https://www.reddit.com/")
      ).split("#", 1)[0];
      const markerUrl = baseUrl + "#stash-image-" + imageId;
      const title =
        (gallery && gallery.title ? gallery.title : "Reddit image") +
        " (image " +
        (index >= 0 ? index + 1 : 1) +
        ")";
      const input = { title: title, urls: [markerUrl] };
      if (gallery && gallery.id != null) input.gallery_ids = [String(gallery.id)];
      const created = await graphql(
        "mutation($input: SceneCreateInput!) { sceneCreate(input: $input) { id } }",
        { input: input }
      );
      const sceneId = String(created.sceneCreate.id);
      return { sceneId: sceneId, scene: { id: sceneId, title: title, urls: [markerUrl], files: [] } };
    }, []);

    const sendClimaxOEvent = React.useCallback(async function (sceneId, occurredAt, item) {
      if (!sceneId) return false;
      const climax = climaxRef.current;
      if (!climax.configured) return false;
      const video = videoRef.current;
      let state;
      if (item && (item.type === "embed" || item.stashType === "image")) state = "playing";
      else if (!video) state = "playing";
      else state = !video.paused && !video.ended && video.readyState >= 2 ? "playing" : "paused";
      try {
        await runClimaxOperation({
          action: "o_event",
          scene_id: String(sceneId),
          occurred_at: occurredAt || Date.now(),
          tab_id: climax.tabId,
          source: "stash",
          state: state,
          current_time: video ? video.currentTime || 0 : 0,
          climax_url: climax.baseUrl || "",
          climax_token: climax.token || "",
        });
        return true;
      } catch (err) {
        climax.lastError = errorMessage(err);
        return false;
      }
    }, []);

    const incrementO = React.useCallback(
      async function () {
        if (!media || actionBusy || downloadBusy) return;
        if (media.stashId) {
          setActionBusy(true);
          setActionError(null);
          try {
            const value = await incrementItemO(media);
            let climaxSceneId = media.stashType === "scene" ? media.stashId : media.climaxSceneId || null;
            let companion = null;
            if (!climaxSceneId && media.stashType === "image") {
              try {
                companion = await ensureImageCompanion(media, currentGallery, items);
                if (companion) climaxSceneId = companion.sceneId;
              } catch (err) {}
            }
            const climax = climaxRef.current;
            if (climaxSceneId) climax.sceneId = String(climaxSceneId);
            const sent = await sendClimaxOEvent(climaxSceneId, Date.now(), media);
            const patch = { o_counter: value };
            if (companion && companion.sceneId) patch.climaxSceneId = companion.sceneId;
            updateItem(itemIndex, patch);
            if (companion && companion.scene) {
              setCurrentGallery(function (previous) {
                return previous
                  ? Object.assign({}, previous, { scenes: (previous.scenes || []).concat([companion.scene]) })
                  : previous;
              });
            }
            if (climaxSceneId && !sent && climax.configured) {
              setActionError(
                "O saved in Stash, but Climax did not acknowledge the O event" +
                  (climax.lastError ? ": " + climax.lastError : "")
              );
            }
            await stopClimaxSession();
          } catch (err) {
            setActionError(errorMessage(err));
          }
          setActionBusy(false);
          return;
        }
        const postUrl = redditPostUrl(currentGallery);
        if (!postUrl) return;
        setActionBusy(true);
        setActionError(null);
        try {
          const downloaded = await downloadPlaceholderAndRefresh(postUrl, itemIndex);
          const refreshed = downloaded.refreshed;
          const targetIndex = downloaded.targetIndex;
          const target = refreshed.items[targetIndex];
          if (!target || !target.stashId) throw new Error("Downloaded media not found in gallery");
          const value = await incrementItemO(target);
          let climaxSceneId = target.stashType === "scene" ? target.stashId : target.climaxSceneId || null;
          let companion = null;
          if (!climaxSceneId && target.stashType === "image") {
            try {
              companion = await ensureImageCompanion(target, refreshed.gallery, refreshed.items);
              if (companion) climaxSceneId = companion.sceneId;
            } catch (err) {}
          }
          const climax = climaxRef.current;
          if (climaxSceneId) climax.sceneId = String(climaxSceneId);
          const sent = await sendClimaxOEvent(climaxSceneId, Date.now(), target);
          const updatedItems = refreshed.items.map(function (item, index) {
            if (index !== targetIndex) return item;
            const patch = { o_counter: value };
            if (companion && companion.sceneId) patch.climaxSceneId = companion.sceneId;
            return Object.assign({}, item, patch);
          });
          const updatedGallery =
            companion && companion.scene
              ? Object.assign({}, refreshed.gallery, {
                  scenes: (refreshed.gallery.scenes || []).concat([companion.scene]),
                })
              : refreshed.gallery;
          setCurrentGallery(updatedGallery);
          setItems(updatedItems);
          setItemIndex(targetIndex);
          setDownloadMessage("Downloaded and O +1");
          if (climaxSceneId && !sent && climax.configured) {
            setActionError(
              "O saved in Stash, but Climax did not acknowledge the O event" +
                (climax.lastError ? ": " + climax.lastError : "")
            );
          }
          await stopClimaxSession();
        } catch (err) {
          setActionError(errorMessage(err));
          setDownloadMessage(null);
        }
        setActionBusy(false);
      },
      [
        media,
        itemIndex,
        actionBusy,
        downloadBusy,
        currentGallery,
        items,
        downloadPlaceholderAndRefresh,
        incrementItemO,
        ensureImageCompanion,
        updateItem,
        sendClimaxOEvent,
        stopClimaxSession,
      ]
    );

    const toggleFavorite = React.useCallback(
      async function () {
        const targetIsItem = !!(media && media.stashId);
        const galleryId =
          currentGallery && currentGallery.id != null ? String(currentGallery.id) : null;
        const targetId = targetIsItem ? media.stashId : galleryId;
        if (!media || !targetId || actionBusy) return;
        setActionBusy(true);
        setActionError(null);
        try {
          const tag = await favoriteTag();
          const sourceTags = targetIsItem ? media.tags || [] : (currentGallery && currentGallery.tags) || [];
          const currentTags = sourceTags.map((item) => ({ id: String(item.id), name: item.name || "" }));
          const hasFavorite = currentTags.some((item) => item.id === tag.id);
          const nextTags = hasFavorite
            ? currentTags.filter((item) => item.id !== tag.id)
            : currentTags.concat([tag]);
          const tagIds = nextTags.map((item) => item.id);
          if (!targetIsItem) {
            // Placeholder gallery: tag the gallery now; the agent copies the Favorite tag to
            // downloaded images/scenes when it links them to this gallery.
            await graphql(
              "mutation($input: GalleryUpdateInput!) { galleryUpdate(input: $input) { id } }",
              { input: { id: targetId, tag_ids: tagIds } }
            );
            setCurrentGallery(function (previous) {
              return previous ? Object.assign({}, previous, { tags: nextTags }) : previous;
            });
          } else if (media.stashType === "image") {
            await graphql(
              "mutation($input: ImageUpdateInput!) { imageUpdate(input: $input) { id } }",
              { input: { id: media.stashId, tag_ids: tagIds } }
            );
            updateItem(itemIndex, { tags: nextTags });
          } else {
            await graphql(
              "mutation($input: SceneUpdateInput!) { sceneUpdate(input: $input) { id } }",
              { input: { id: media.stashId, tag_ids: tagIds } }
            );
            updateItem(itemIndex, { tags: nextTags });
          }
        } catch (err) {
          setActionError(errorMessage(err));
        }
        setActionBusy(false);
      },
      [media, currentGallery, itemIndex, actionBusy, updateItem]
    );

    React.useEffect(
      function () {
        setActionError(null);
      },
      [media, itemIndex, galleryIndex]
    );

    const queueDownload = React.useCallback(
      async function () {
        const postUrl = redditPostUrl(currentGallery);
        if (!postUrl || downloadBusy) return;
        setDownloadBusy(true);
        setActionError(null);
        try {
          const downloaded = await downloadPlaceholderAndRefresh(postUrl, itemIndex);
          setCurrentGallery(downloaded.refreshed.gallery);
          setItems(downloaded.refreshed.items);
          setItemIndex(downloaded.targetIndex);
          setDownloadMessage("Downloaded");
        } catch (err) {
          setActionError(errorMessage(err));
          setDownloadMessage(null);
        }
        setDownloadBusy(false);
      },
      [currentGallery, downloadBusy, itemIndex, downloadPlaceholderAndRefresh]
    );

    const previewForDirectionRef = React.useRef(null);
    const previewPrevGalleryRef = React.useRef(null);

    const goNext = React.useCallback(
      function () {
        const preview = previewForDirectionRef.current;
        if (itemIndex + 1 < items.length) {
          if (preview) preview(1);
          setItemIndex(itemIndex + 1);
          return;
        }
        if (galleryIndex + 1 < galleries.length) {
          const proceed = function () {
            navigateTo(galleryIndex + 1, 1, false);
          };
          if (preview) preview(1).then(proceed, proceed);
          else proceed();
          return;
        }
        setFinished(true);
      },
      [itemIndex, items.length, galleryIndex, galleries.length, navigateTo]
    );

    const goPrev = React.useCallback(
      function () {
        const preview = previewForDirectionRef.current;
        if (itemIndex > 0) {
          if (preview) preview(-1);
          setItemIndex(itemIndex - 1);
          return;
        }
        if (galleryIndex > 0) {
          const proceed = function () {
            navigateTo(galleryIndex - 1, -1, true);
          };
          if (preview) preview(-1).then(proceed, proceed);
          else proceed();
        }
      },
      [itemIndex, galleryIndex, navigateTo]
    );

    const nextGallery = React.useCallback(
      function () {
        if (galleryIndex + 1 < galleries.length) {
          const preview = previewForDirectionRef.current;
          const proceed = function () {
            navigateTo(galleryIndex + 1, 1, false);
          };
          if (preview) preview(1).then(proceed, proceed);
          else proceed();
        } else {
          setFinished(true);
        }
      },
      [galleryIndex, galleries.length, navigateTo]
    );

    const setSlideStyle = React.useCallback(function (x, y, animate, opacity) {
      const node = slideRef.current;
      if (!node) return;
      if (node._gmpWillChangeTimer) clearTimeout(node._gmpWillChangeTimer);
      if (x === 0 && y === 0) {
        if (animate) {
          node.style.transition = "transform 180ms cubic-bezier(0.22, 0.61, 0.36, 1)";
          node.style.transform = "translate3d(0px,0px,0)";
          node.style.opacity = "";
          node.style.willChange = "transform";
          node._gmpWillChangeTimer = setTimeout(function () {
            node.style.transition = "none";
            node.style.transform = "";
            node.style.opacity = "";
            node.style.willChange = "";
          }, 200);
        } else {
          // At rest, leave NO transform/opacity on the video's ancestor: a persistent
          // translate3d layer forces Gecko/Android to composite video frames and stutters.
          node.style.transition = "none";
          node.style.transform = "";
          node.style.opacity = "";
          node.style.willChange = "";
        }
        return;
      }
      node.style.transition = animate ? "transform 180ms cubic-bezier(0.22, 0.61, 0.36, 1)" : "none";
      node.style.transform = "translate3d(" + x + "px," + y + "px,0)";
      node.style.opacity = "";
      node.style.willChange = "transform";
    }, []);

    const clearPeekSoon = React.useCallback(function () {
      if (peekClearTimerRef.current) clearTimeout(peekClearTimerRef.current);
      peekClearTimerRef.current = setTimeout(function () {
        peekClearTimerRef.current = null;
        peekTokenRef.current++;
        peekRef.current = null;
        setPeek(null);
        debugEvent("peek-clear");
      }, 240);
    }, []);

    const revealCurrent = React.useCallback(function () {
      peekTokenRef.current++;
      peekRef.current = null;
      setSlideVisible(true);
      setPeek(null);
      debugEvent("reveal-current");
    }, []);

    // Keep the peek/previous layer on top until the image is decoded AND painted for two frames.
    // Clearing the overlay on onLoad alone leaves one or more black frames on Gecko/Android.
    const revealImage = React.useCallback(
      function (event) {
        const img = event && event.currentTarget;
        let done = false;
        const finish = function () {
          if (done) return;
          done = true;
          requestAnimationFrame(function () {
            requestAnimationFrame(revealCurrent);
          });
        };
        if (img && typeof img.decode === "function") {
          try {
            img.decode().then(finish, finish);
            return;
          } catch (err) {}
        }
        finish();
      },
      [revealCurrent]
    );

    React.useLayoutEffect(
      function () {
        gestureRef.current = null;
        // Unhide the ambient backdrop before the new slide's first paint so a cross-gallery peek
        // image still decoding can never expose a pure black frame between clips.
        setVideoPlaying(false);
        if (peekClearTimerRef.current) {
          clearTimeout(peekClearTimerRef.current);
          peekClearTimerRef.current = null;
        }
        const currentPeek = peekRef.current;
        const keepPeek = !!(media && currentPeek && currentPeek.item && currentPeek.item.key === media.key);
        debugEvent("media-commit", {
          key: media && media.key,
          peek: currentPeek && currentPeek.item && currentPeek.item.key,
          keepPeek: keepPeek,
        });
        if (keepPeek) {
          // Keep the target's poster/thumbnail visible until the new slide has a real frame.
          setSlideVisible(false);
        } else {
          peekTokenRef.current++;
          setPeek(null);
          setSlideVisible(true);
        }
        setSlideStyle(0, 0, false, 1);
      },
      [media, itemIndex, galleryIndex, setSlideStyle]
    );

    React.useEffect(
      function () {
        return function () {
          gestureRef.current = null;
          peekTokenRef.current++;
          if (peekClearTimerRef.current) {
            clearTimeout(peekClearTimerRef.current);
            peekClearTimerRef.current = null;
          }
        };
      },
      []
    );

    const findAdjacentItem = React.useCallback(
      async function (direction) {
        if (direction > 0) {
          if (itemIndex + 1 < items.length) return items[itemIndex + 1];
          for (let gi = galleryIndex + 1; gi < galleries.length; gi++) {
            try {
              const media = await loadGalleryMediaCached(galleries[gi].id, false);
              if (media.items.length) return media.items[0];
            } catch (err) {}
          }
        } else {
          if (itemIndex > 0) return items[itemIndex - 1];
          for (let gi = galleryIndex - 1; gi >= 0; gi--) {
            try {
              const media = await loadGalleryMediaCached(galleries[gi].id, false);
              if (media.items.length) return media.items[media.items.length - 1];
            } catch (err) {}
          }
        }
        return null;
      },
      [galleries, galleryIndex, items, itemIndex, loadGalleryMediaCached]
    );

    const previewForDirection = React.useCallback(
      function (direction) {
        if (peekClearTimerRef.current) {
          clearTimeout(peekClearTimerRef.current);
          peekClearTimerRef.current = null;
        }
        const token = ++peekTokenRef.current;
        const local =
          direction > 0
            ? itemIndex + 1 < items.length
              ? items[itemIndex + 1]
              : null
            : itemIndex > 0
              ? items[itemIndex - 1]
              : null;
        if (local) {
          const value = { item: local, direction: direction };
          peekRef.current = value;
          setPeek(value);
          debugEvent("peek-set", { key: local.key || local.src });
          return Promise.resolve(local);
        }
        peekRef.current = null;
        setPeek(null);
        return findAdjacentItem(direction).then(function (item) {
          if (token === peekTokenRef.current) {
            const value = item ? { item: item, direction: direction } : null;
            peekRef.current = value;
            setPeek(value);
            debugEvent("peek-set", { key: item ? item.key || item.src : null });
          }
          return item;
        });
      },
      [items, itemIndex, findAdjacentItem]
    );
    previewForDirectionRef.current = previewForDirection;

    const previewPrevGallery = React.useCallback(
      function () {
        if (peekClearTimerRef.current) {
          clearTimeout(peekClearTimerRef.current);
          peekClearTimerRef.current = null;
        }
        const token = ++peekTokenRef.current;
        return (async function () {
          for (let gi = galleryIndex - 1; gi >= 0; gi--) {
            try {
              const media = await loadGalleryMediaCached(galleries[gi].id, false);
              if (token !== peekTokenRef.current) return null;
              if (media.items.length) {
                const item = media.items[0];
                const value = { item: item, direction: -1 };
                peekRef.current = value;
                setPeek(value);
                return item;
              }
            } catch (err) {}
          }
          return null;
        })();
      },
      [galleries, galleryIndex, loadGalleryMediaCached]
    );
    previewPrevGalleryRef.current = previewPrevGallery;

    const preparePeek = React.useCallback(
      function (direction, gesture) {
        const local =
          direction > 0
            ? itemIndex + 1 < items.length
              ? items[itemIndex + 1]
              : null
            : itemIndex > 0
              ? items[itemIndex - 1]
              : null;
        gesture.peekReady = !!local;
        gesture.peekPromise = previewForDirection(direction).then(function (item) {
          gesture.peekReady = true;
          return item;
        });
      },
      [items, itemIndex, previewForDirection]
    );

    const onStageTouchStart = React.useCallback(function (event) {
      if (gestureRef.current && gestureRef.current.busy) return;
      gestureRef.current = null;
      if (!event.touches || event.touches.length !== 1) return;
      const touch = event.touches[0];
      const target = event.target;
      if (
        target &&
        target.closest &&
        target.closest("button, input, select, textarea, a, label")
      ) {
        return;
      }
      if (target && target.tagName === "VIDEO") {
        const rect = target.getBoundingClientRect();
        // Leave the native bottom controls/scrubber alone.
        if (touch.clientY > rect.bottom - 56) return;
      }
      gestureRef.current = {
        startX: touch.clientX,
        startY: touch.clientY,
        at: Date.now(),
        axis: null,
        dx: 0,
        dy: 0,
        busy: false,
        peekDirection: null,
        peekPromise: null,
        peekReady: false,
      };
    }, []);

    const onStageTouchMove = React.useCallback(
      function (event) {
        const gesture = gestureRef.current;
        if (!gesture || gesture.busy || !event.touches || event.touches.length !== 1) return;
        const touch = event.touches[0];
        const dx = touch.clientX - gesture.startX;
        const dy = touch.clientY - gesture.startY;
        if (!gesture.axis) {
          if (Math.abs(dx) < 8 && Math.abs(dy) < 8) return;
          gesture.axis = Math.abs(dx) > Math.abs(dy) ? "x" : "y";
          // Freeze the current video while its ancestor is transformed: compositing a playing
          // Gecko/Android video layer during the drag causes dropped frames.
          const activeVideo = videoRef.current;
          if (activeVideo && !activeVideo.paused) {
            try {
              activeVideo.pause();
              gesture.pausedVideo = true;
            } catch (err) {}
          }
        }
        const canNext = itemIndex + 1 < items.length || galleryIndex + 1 < galleries.length;
        const canPrev = itemIndex > 0 || galleryIndex > 0;
        const primaryRaw = gesture.axis === "x" ? dx : dy;
        const direction = primaryRaw < 0 ? 1 : -1;
        if (gesture.peekDirection !== direction) {
          gesture.peekDirection = direction;
          const canDirection = direction > 0 ? canNext : canPrev;
          if (canDirection) {
            preparePeek(direction, gesture);
          } else {
            peekTokenRef.current++;
            gesture.peekReady = true;
            gesture.peekPromise = Promise.resolve(null);
            setPeek(null);
          }
        }
        let outX = 0;
        let outY = 0;
        if (gesture.axis === "x") {
          const blocked = (dx < 0 && !canNext) || (dx > 0 && !canPrev);
          outX = blocked ? dx * 0.25 : dx;
          outY = dy * 0.12;
        } else {
          const blocked = (dy < 0 && !canNext) || (dy > 0 && !canPrev);
          outY = blocked ? dy * 0.25 : dy;
          outX = dx * 0.12;
        }
        gesture.dx = outX;
        gesture.dy = outY;
        gesture.styleX = outX;
        gesture.styleY = outY;
        if (!gesture.styleRaf) {
          gesture.styleRaf = requestAnimationFrame(function () {
            gesture.styleRaf = null;
            if (gestureRef.current !== gesture) return;
            setSlideStyle(gesture.styleX || 0, gesture.styleY || 0, false, 1);
          });
        }
        // Fast flicks: commit as soon as the swipe is unambiguous instead of waiting for
        // touchend (which freezes the old clip ~150 ms during the synthetic swipe gesture).
        const canDirection = direction > 0 ? canNext : canPrev;
        const quickVelocity = Math.abs(primaryRaw) / Math.max(1, Date.now() - gesture.at);
        if (
          canDirection &&
          Math.abs(primaryRaw) >= 64 &&
          quickVelocity > 0.45 &&
          finishGestureRef.current
        ) {
          finishGestureRef.current(false);
          if (event.cancelable) event.preventDefault();
          return;
        }
        if (event.cancelable) event.preventDefault();
      },
      [
        itemIndex,
        items.length,
        galleryIndex,
        galleries.length,
        setSlideStyle,
        preparePeek,
      ]
    );

    const finishStageGesture = React.useCallback(
      function (cancelled) {
        const gesture = gestureRef.current;
        if (!gesture || gesture.busy) return;
        const resumePausedVideo = function () {
          if (!gesture.pausedVideo) return;
          gesture.pausedVideo = false;
          const video = videoRef.current;
          if (!video) return;
          try {
            const promise = video.play();
            if (promise && promise.catch) promise.catch(function () {});
          } catch (err) {}
        };
        if (gesture.styleRaf) {
          cancelAnimationFrame(gesture.styleRaf);
          gesture.styleRaf = null;
        }
        if (cancelled || !gesture.axis) {
          gestureRef.current = null;
          setSlideStyle(0, 0, true, 1);
          clearPeekSoon();
          resumePausedVideo();
          return;
        }
        const primary = gesture.axis === "x" ? gesture.dx : gesture.dy;
        const viewport =
          gesture.axis === "x" ? window.innerWidth || 360 : window.innerHeight || 640;
        const threshold = Math.min(120, Math.max(56, viewport * 0.14));
        const elapsed = Math.max(1, Date.now() - gesture.at);
        const velocity = Math.abs(primary) / elapsed;
        const shouldAdvance = Math.abs(primary) >= threshold || (velocity > 0.45 && Math.abs(primary) >= 28);
        const next = primary < 0;
        const canMove = next
          ? itemIndex + 1 < items.length || galleryIndex + 1 < galleries.length
          : itemIndex > 0 || galleryIndex > 0;
        if (!shouldAdvance || !canMove) {
          gestureRef.current = null;
          setSlideStyle(0, 0, true, 1);
          clearPeekSoon();
          resumePausedVideo();
          return;
        }
        const direction = next ? 1 : -1;
        if (gesture.peekDirection !== direction) {
          gesture.peekDirection = direction;
          preparePeek(direction, gesture);
        }
        const width = window.innerWidth || 360;
        const height = window.innerHeight || 640;
        const targetX = gesture.axis === "x" ? (next ? -width : width) : 0;
        const targetY = gesture.axis === "y" ? (next ? -height : height) : 0;
        const startExit = function () {
          gestureRef.current = { busy: true };
          debugEvent("start-exit", { next: next, peekReady: !!gesture.peekReady });
          const video = videoRef.current;
          if (video) {
            try {
              video.pause();
            } catch (err) {}
          }
          // Reveal the prefetched target poster immediately and begin loading the next
          // video without the old 175ms slide-out wait.
          setSlideStyle(targetX, targetY, false, 1);
          if (next) goNext();
          else goPrev();
        };
        if (!gesture.peekReady && gesture.peekPromise) {
          gesture.busy = true;
          gestureRef.current = gesture;
          let started = false;
          const proceed = function () {
            if (started) return;
            started = true;
            window.setTimeout(startExit, 16);
          };
          const fallbackTimer = window.setTimeout(proceed, 60);
          gesture.peekPromise.then(
            function () {
              window.clearTimeout(fallbackTimer);
              proceed();
            },
            function () {
              window.clearTimeout(fallbackTimer);
              proceed();
            }
          );
        } else {
          startExit();
        }
      },
      [
        goNext,
        goPrev,
        itemIndex,
        items.length,
        galleryIndex,
        galleries.length,
        setSlideStyle,
        clearPeekSoon,
        preparePeek,
      ]
    );

    finishGestureRef.current = finishStageGesture;

    const onStageTouchEnd = React.useCallback(
      function () {
        finishStageGesture(false);
      },
      [finishStageGesture]
    );

    const onStageTouchCancel = React.useCallback(
      function () {
        finishStageGesture(true);
      },
      [finishStageGesture]
    );

    const prevGallery = React.useCallback(
      function () {
        if (galleryIndex > 0) {
          const preview = previewPrevGalleryRef.current;
          const proceed = function () {
            navigateTo(galleryIndex - 1, -1, false);
          };
          if (preview) preview().then(proceed, proceed);
          else proceed();
        } else if (items.length) {
          setItemIndex(0);
        }
      },
      [galleryIndex, items.length, navigateTo]
    );

    const toggleFullscreen = React.useCallback(function () {
      const node = containerRef.current;
      const doc = document;
      const fullscreenElement =
        doc.fullscreenElement ||
        doc.webkitFullscreenElement ||
        doc.mozFullScreenElement ||
        doc.msFullscreenElement;
      if (fullscreenElement || doc.webkitIsFullScreen) {
        const exit =
          doc.exitFullscreen ||
          doc.webkitExitFullscreen ||
          doc.mozCancelFullScreen ||
          doc.msExitFullscreen;
        if (exit) {
          try {
            const result = exit.call(doc);
            if (result && result.catch) result.catch(function () {});
          } catch (err) {}
        }
        return;
      }
      const video = videoRef.current;
      const enterVideoFullscreen = function () {
        if (!video) return false;
        try {
          if (video.webkitEnterFullscreen) {
            video.webkitEnterFullscreen();
            return true;
          }
          if (video.requestFullscreen) {
            const result = video.requestFullscreen();
            if (result && result.catch) result.catch(function () {});
            return true;
          }
        } catch (err) {}
        return false;
      };
      const request =
        node &&
        (node.requestFullscreen ||
          node.webkitRequestFullscreen ||
          node.mozRequestFullScreen ||
          node.msRequestFullscreen);
      if (request) {
        try {
          const result = request.call(node);
          if (result && result.catch) {
            result.catch(function () {
              enterVideoFullscreen();
            });
          }
          return;
        } catch (err) {}
      }
      enterVideoFullscreen();
    }, []);

    const goToStart = React.useCallback(
      function () {
        clearUrlProgress();
        setFinished(false);
        navigateTo(0, 1, false, 0);
      },
      [navigateTo]
    );

    React.useEffect(
      function () {
        if (!galleries.length || !preloadCount) return undefined;
        let cancelled = false;
        const constrained = isConstrainedViewport();
        const gecko = isGeckoBrowser();
        const currentItem = items[itemIndex] || null;
        const currentIsVideo = !!(currentItem && currentItem.type === "video");
        const imageCacheLimit = constrained ? 16 : 24;
        const videoCandidates = [];
        const imageCache = imageCacheRef.current;
        function preloadImage(src, limitOverride) {
          if (!src) return;
          const existing = imageCache.get(src);
          if (existing) {
            // Refresh LRU position so far-away prefetched thumbnails cannot evict near ones.
            imageCache.delete(src);
            imageCache.set(src, existing);
            return;
          }
          const image = new Image();
          image.decoding = "async";
          image.src = src;
          if (typeof image.decode === "function") {
            try {
              image.decode().catch(function () {});
            } catch (err) {}
          }
          imageCache.set(src, image);
          const limit = limitOverride || imageCacheLimit;
          while (imageCache.size > limit) {
            const oldestKey = imageCache.keys().next().value;
            imageCache.delete(oldestKey);
          }
        }
        function preloadItem(item, thumbnailsOnly) {
          if (!item) return;
          if (item.type === "image") {
            const src = thumbnailsOnly ? item.thumb || item.src : item.src;
            if (src) preloadImage(src);
          } else if (item.type === "video") {
            // Peek/poster must be ready before a swipe so the transition never flashes black.
            const posterSrc = posterFor(item);
            if (posterSrc) preloadImage(posterSrc);
            if (item.external || item.useMse) videoCandidates.push(item);
          }
        }
        function preloadPeekImage(item) {
          if (!item) return;
          const src = item.type === "image" ? item.thumb || item.src : posterFor(item);
          if (src) preloadImage(src, Math.max(imageCacheLimit, 12));
        }
        function preloadFullImage(item) {
          if (!item || item.type !== "image" || !item.src) return;
          preloadImage(item.src);
          const cached = imageCache.get(item.src);
          if (cached && typeof cached.decode === "function") {
            try {
              cached.decode().catch(function () {});
            } catch (err) {}
          }
        }
        if (constrained) {
          if (itemIndex > 0) preloadPeekImage(items[itemIndex - 1]);
          for (let i = itemIndex + 1; i < Math.min(items.length, itemIndex + 4); i++) {
            preloadPeekImage(items[i]);
          }
        }
        // Immediate neighbours get the full image decoded so tap/swipe reveals instantly;
        // farther items stay thumbnail-only to protect mobile memory/bandwidth.
        preloadFullImage(items[itemIndex + 1]);
        preloadFullImage(items[itemIndex - 1]);
        for (let i = itemIndex + 1; i < Math.min(items.length, itemIndex + 4); i++) {
          preloadItem(items[i], true);
        }
        const prefetchDelay = constrained ? 0 : 150;
        let prefetchTimer = null;
        let cancelIdle = null;
        const runBackgroundPrefetch = async function () {
          if (cancelled) return;
          if (gestureRef.current) {
            prefetchTimer = setTimeout(runBackgroundPrefetch, 180);
            return;
          }
          // Phones ignore large stored preload values: prefetch only the immediate neighbours,
          // one worker, so background JSON/image work cannot starve swipe/animation frames.
          const effectivePreload = constrained ? Math.min(preloadCount, 1) : preloadCount;
          const targets = [];
          const end = Math.min(galleries.length, galleryIndex + 1 + effectivePreload);
          for (let index = galleryIndex + 1; index < end; index++) {
            if (galleries[index]) targets.push({ gallery: galleries[index], direction: 1 });
          }
          if (constrained) {
            const start = Math.max(0, galleryIndex - effectivePreload);
            for (let index = galleryIndex - 1; index >= start; index--) {
              if (galleries[index]) targets.push({ gallery: galleries[index], direction: -1 });
            }
          }
          async function worker() {
            while (!cancelled && targets.length) {
              const target = targets.shift();
              try {
                const media = await loadGalleryMediaCached(target.gallery.id, false);
                if (cancelled) return;
                const itemsToPreload = constrained
                  ? target.direction > 0
                    ? media.items.slice(0, 3)
                    : media.items.slice(-3)
                  : media.items;
                for (const item of itemsToPreload) {
                  if (cancelled) return;
                  // Mobile upcoming galleries: cache thumbnails/posters, not full-size images.
                  preloadItem(item, constrained);
                }
                if (media.items.length) {
                  // Boundary item (first of next gallery / last of previous gallery) is the one
                  // crossed on the next swipe: keep its full image decoded too.
                  const boundaryItem =
                    target.direction > 0 ? media.items[0] : media.items[media.items.length - 1];
                  preloadFullImage(boundaryItem);
                  preloadMediaVideo(boundaryItem);
                }
              } catch (err) {
                // Prefetch failures are harmless; the media will load when navigated to.
              }
            }
          }
          const workers = constrained ? 1 : Math.min(3, targets.length);
          await Promise.all(
            Array.from({ length: workers }, function () {
              return worker();
            })
          );
          if (cancelled) return;
          const mobileProxy = constrained && !isGeckoBrowser();
          const maxVideos = mobileProxy
            ? 0 // Blink phones stream external clips through /gmp-proxy; no whole-MP4 prefetch
            : constrained
              ? Math.max(1, Math.min(1, preloadCount))
              : Math.max(1, Math.min(2, preloadCount + 1));
          const seen = new Set();
          let queued = 0;
          for (const item of videoCandidates) {
            if (cancelled || queued >= maxVideos) break;
            if (!item || !item.src || seen.has(item.src)) continue;
            seen.add(item.src);
            await prefetchExternalVideo(item);
            if (cancelled) return;
            queued++;
          }
        };
        const startBackgroundWork = function () {
          if (cancelled) return;
          if (gestureRef.current) {
            prefetchTimer = setTimeout(startBackgroundWork, 180);
            return;
          }
          preloadMediaVideo(items[itemIndex + 1]);
          preloadMediaVideo(items[itemIndex - 1]);
          prefetchTimer = setTimeout(runBackgroundPrefetch, prefetchDelay);
        };
        // Wait until the active video has presented its first frame before warming neighbours.
        if (currentIsVideo && videoRef.current) {
          cancelIdle = afterPlaybackIdle(videoRef.current, startBackgroundWork, 900);
        } else {
          startBackgroundWork();
        }
        return function () {
          cancelled = true;
          if (cancelIdle) cancelIdle();
          if (prefetchTimer) clearTimeout(prefetchTimer);
        };
      },
      [
        galleries,
        galleryIndex,
        itemIndex,
        items,
        preloadCount,
        prefetchVideo,
        prefetchExternalVideo,
        preloadMediaVideo,
        loadGalleryMediaCached,
      ]
    );

    React.useEffect(
      function () {
        if (!preloadCount || !media || media.type !== "video" || !media.external) {
          setPreloadTarget(null);
          return undefined;
        }
        let cancelled = false;
        const currentSrc = media.src;
        const timerDelay = isConstrainedViewport() && !isGeckoBrowser() ? 200 : 1000;
        const timer = setTimeout(async function () {
          let next = null;
          try {
            if (itemIndex + 1 < items.length) {
              next = items[itemIndex + 1];
            } else {
              let index = galleryIndex + 1;
              while (index < galleries.length) {
                const nextMedia = await loadGalleryMediaCached(galleries[index].id, false);
                if (cancelled) return;
                if (nextMedia.items.length) {
                  next = nextMedia.items[0];
                  break;
                }
                index++;
              }
            }
          } catch (err) {}
          if (cancelled) return;
          if (next && next.type === "video" && next.external && next.src && next.src !== currentSrc) {
            setPreloadTarget(function (prev) {
              if (prev && prev.src === next.src && prev.poster === (next.poster || null)) return prev;
              return { src: next.src, poster: next.poster || null, title: next.title || "" };
            });
          } else {
            setPreloadTarget(null);
          }
        }, timerDelay);
        return function () {
          cancelled = true;
          clearTimeout(timer);
        };
      },
      [media, itemIndex, galleryIndex, items, galleries, preloadCount, loadGalleryMediaCached]
    );

    React.useEffect(
      function () {
        let cancelled = false;
        let controller = null;
        let session = null;
        let ownedSession = null;
        setVideoLoading(false);
        setVideoError(null);
        setVideoPlaying(false);
        setNeedsPlayClick(false);
        if (!media || media.type !== "video") {
          activeBlobSrcRef.current = null;
          if (isConstrainedViewport()) clearVideoBlobCache();
          return function () {};
        }
        const useLocalMse = !media.external && !!media.useMse;
        if (!media.external && !useLocalMse) {
          activeBlobSrcRef.current = null;
          if (isConstrainedViewport()) clearVideoBlobCache();
          return function () {};
        }
        const mediaSrc = media.src;

        function startProxyFallback() {
          if (!session || cancelled || session.cancelled || session.proxy) return;
          debugEvent("proxy-fallback", { key: mediaSrc });
          session.fallbackUsed = true;
          session.proxy = true;
          session.seamless = false;
          if (session.monitorTimer) {
            clearInterval(session.monitorTimer);
            session.monitorTimer = null;
          }
          if (session.monitorFirstTimer) {
            clearTimeout(session.monitorFirstTimer);
            session.monitorFirstTimer = null;
          }
          session.monitorStarted = false;
          if (session.mp4) {
            try {
              session.mp4.stop();
            } catch (err) {}
            session.mp4 = null;
          }
          const oldObjectUrl = session.objectUrl;
          session.objectUrl = null;
          const proxyUrl = proxyMediaUrl(mediaSrc);
          session.url = proxyUrl;
          if (session.video) {
            try {
              session.video.muted = false;
              session.video.src = proxyUrl;
            } catch (err) {}
          }
          setVideoError(null);
          setVideoLoading(false);
          setExternalVideoSrc({ key: mediaSrc, url: proxyUrl });
          if (oldObjectUrl) {
            try {
              URL.revokeObjectURL(oldObjectUrl);
            } catch (err) {}
          }
        }

        function startNativeFallback() {
          if (!session || cancelled || session.cancelled || session.proxy) return;
          debugEvent("native-fallback", { key: mediaSrc });
          session.fallbackUsed = true;
          session.proxy = true;
          session.seamless = false;
          if (session.monitorTimer) {
            clearInterval(session.monitorTimer);
            session.monitorTimer = null;
          }
          if (session.monitorFirstTimer) {
            clearTimeout(session.monitorFirstTimer);
            session.monitorFirstTimer = null;
          }
          session.monitorStarted = false;
          if (session.mp4) {
            try {
              session.mp4.stop();
            } catch (err) {}
            session.mp4 = null;
          }
          const oldObjectUrl = session.objectUrl;
          session.objectUrl = null;
          session.url = mediaSrc;
          if (session.video) {
            try {
              session.video.muted = false;
              session.video.src = mediaSrc;
            } catch (err) {}
          }
          setVideoError(null);
          setVideoLoading(false);
          setExternalVideoSrc({ key: mediaSrc, url: mediaSrc });
          if (oldObjectUrl) {
            try {
              URL.revokeObjectURL(oldObjectUrl);
            } catch (err) {}
          }
        }

        function startFetchMse() {
          if (!session || cancelled || session.cancelled || session.fetchStarted) return;
          session.fetchStarted = true;
          session.proxy = false;
          session.seamless = false;
          session.url = null;
          setVideoError(null);
          setVideoLoading(true);
          controller = typeof AbortController !== "undefined" ? new AbortController() : null;
          const cachedBuffer = videoBufferCacheRef.current.get(mediaSrc);
          if (cachedBuffer) videoBufferCacheRef.current.delete(mediaSrc);
          const prefetchJob = videoPrefetchJobsRef.current.get(mediaSrc);
          const maxFetchBytes = useLocalMse ? LOCAL_MSE_MAX_BYTES : 64 * 1024 * 1024;
          const fetchBuffer = function () {
            const options = controller ? { signal: controller.signal } : {};
            if (useLocalMse) options.credentials = "same-origin";
            const url = useLocalMse ? mediaSrc : mediaFetchUrl(mediaSrc);
            return fetch(url, options).then(function (response) {
              if (!response.ok) throw new Error("HTTP " + response.status);
              const length = Number(response.headers && response.headers.get && response.headers.get("content-length"));
              if (Number.isFinite(length) && length > maxFetchBytes) {
                throw new Error("Clip too large for in-memory MSE playback");
              }
              return response.arrayBuffer();
            });
          };
          let bufferPromise;
          if (cachedBuffer) {
            bufferPromise = Promise.resolve(cachedBuffer);
          } else if (prefetchJob && prefetchJob.promise) {
            bufferPromise = prefetchJob.promise.then(function () {
              const ready = videoBufferCacheRef.current.get(mediaSrc);
              if (ready) {
                videoBufferCacheRef.current.delete(mediaSrc);
                return ready;
              }
              return fetchBuffer();
            });
          } else {
            bufferPromise = fetchBuffer();
          }
          function playBufferAsBlob(buffer) {
            if (cancelled || session.cancelled || !session.video) return;
            const blobUrl = URL.createObjectURL(new Blob([buffer], { type: "video/mp4" }));
            session.url = blobUrl;
            session.objectUrl = blobUrl;
            session.seamless = false;
            session.video.src = blobUrl;
            setExternalVideoSrc({ key: mediaSrc, url: blobUrl });
            setVideoLoading(false);
          }
          bufferPromise
            .then(function (buffer) {
              if (cancelled || session.cancelled) return;
              debugEvent("mse-buffer", {
                bytes: buffer && buffer.byteLength,
                cached: !!cachedBuffer,
                fromPrefetch: !!prefetchJob,
              });
              if (typeof window.MediaSource === "undefined" || !session.video) {
                playBufferAsBlob(buffer);
                return;
              }
              return ensureMp4Box()
                .then(function () {
                  if (cancelled || session.cancelled || !session.video) return;
                  try {
                    session.seamless = true;
                    attachMseVideo(
                      session,
                      session.video,
                      buffer,
                      function () {
                        if (session.cancelled) return;
                        // Start decoding immediately; the play effect later sees it running.
                        const v = session.video;
                        if (v) {
                          try {
                            const p = v.play();
                            if (p && p.catch) p.catch(function () {});
                          } catch (err) {}
                        }
                        setExternalVideoSrc({ key: mediaSrc, url: session.url });
                        setVideoLoading(false);
                      },
                      function (message) {
                        if (session.cancelled) return;
                        if (useLocalMse) startNativeFallback();
                        else startProxyFallback();
                        if (session.proxy) return;
                        setVideoError(message);
                        setVideoLoading(false);
                      }
                    );
                  } catch (err) {
                    if (session.objectUrl) {
                      try {
                        URL.revokeObjectURL(session.objectUrl);
                      } catch (e) {}
                      session.objectUrl = null;
                      session.url = null;
                    }
                    playBufferAsBlob(buffer);
                  }
                })
                .catch(function () {
                  // Decompression/eval unavailable: plain blob playback still works.
                  playBufferAsBlob(buffer);
                });
            })
            .catch(function (err) {
              if (cancelled || session.cancelled) return;
              debugEvent("mse-fetch-error", {
                name: err && err.name,
                message: errorMessage(err),
              });
              if (err && err.name === "AbortError") return;
              if (useLocalMse) startNativeFallback();
              else startProxyFallback();
              if (session.proxy) return;
              setVideoError(errorMessage(err));
              setVideoLoading(false);
            });
        }

        const useNativeProxy = isConstrainedViewport() && !isGeckoBrowser();
        const candidate = prewarmRef.current;
        if (useLocalMse) {
          disposePrewarmEntry(prewarmRef.current);
          const videoEl = videoRef.current;
          if (!videoEl) return function () {};
          const stale = videoSessionRef.current;
          if (stale) disposeVideoSession(stale);
          session = {
            key: mediaSrc,
            slot: null,
            video: videoEl,
            url: null,
            objectUrl: null,
            cancelled: false,
            fallbackUsed: false,
            fetchStarted: false,
            proxy: false,
            seamless: false,
          };
          ownedSession = session;
          videoSessionRef.current = session;
          session.fallback = startNativeFallback;
          debugEvent("session-new", { key: mediaSrc, slot: "local-mse" });
          startFetchMse();
        } else if (
          candidate &&
          candidate.src === mediaSrc &&
          candidate.session &&
          candidate.url &&
          !candidate.failed &&
          !candidate.disposed &&
          candidate.videoEl === slotElsRef.current[candidate.slot]
        ) {
          const slot = candidate.slot;
          candidate.adopted = true;
          debugEvent("prewarm-adopt", { src: mediaSrc, ready: !!candidate.ready });
          if (prewarmRef.current === candidate) prewarmRef.current = null;
          session = candidate.session;
          ownedSession = session;
          session.slot = slot;
          session.cancelled = false;
          session.key = mediaSrc;
          session.deferMonitor = false;
          session.fallback = startProxyFallback;
          slotSessionsRef.current[slot] = session;
          videoSessionRef.current = session;
          switchActiveSlot(slot);
          setExternalVideoSrc({ key: mediaSrc, url: session.url });
          setVideoLoading(false);
          if (session.ready && session.startMonitor && session.video && !session.video.paused) {
            session.startMonitor();
          }
        } else {
          disposePrewarmEntry(prewarmRef.current);
          const slot = 1 - activeSlotRef.current;
          const videoEl = slotElsRef.current[slot];
          if (!videoEl) return function () {};
          const stale = slotSessionsRef.current[slot];
          if (stale) disposeVideoSession(stale);
          switchActiveSlot(slot);
          session = {
            key: mediaSrc,
            slot: slot,
            video: videoEl,
            url: null,
            objectUrl: null,
            cancelled: false,
            fallbackUsed: false,
            fetchStarted: false,
            proxy: false,
            seamless: false,
          };
          ownedSession = session;
          slotSessionsRef.current[slot] = session;
          videoSessionRef.current = session;
          session.fallback = startProxyFallback;
          debugEvent("session-new", { key: mediaSrc, slot: slot });
          if (useNativeProxy) {
            // Phones: Range-stream through same-origin /gmp-proxy for instant first frames and no
            // main-thread MP4Box parsing / full-file memory copies during navigation.
            session.fetchStarted = true;
            startProxyFallback();
          } else {
            startFetchMse();
          }
        }

        return function () {
          cancelled = true;
          if (controller) {
            try {
              controller.abort();
            } catch (err) {}
          }
          if (ownedSession) {
            debugEvent("session-dispose", { key: ownedSession.key, slot: ownedSession.slot });
            disposeVideoSession(ownedSession);
            if (videoSessionRef.current === ownedSession) videoSessionRef.current = null;
          }
        };
      },
      [media, itemIndex, galleryIndex, clearVideoBlobCache, disposePrewarmEntry, disposeVideoSession, switchActiveSlot]
    );

    React.useEffect(
      function () {
        const target = preloadTarget;
        if (!target || !target.src || !preloadCount) return undefined;
        if (!media || media.type !== "video" || !media.external) return undefined;
        if (target.src === media.src) return undefined;
        const slot = 1 - activeSlotRef.current;
        const videoEl = slotElsRef.current[slot];
        if (!videoEl) return undefined;
        const existing = prewarmRef.current;
        if (existing && existing.src === target.src && !existing.disposed && existing.slot === slot) {
          return undefined;
        }
        if (existing) disposePrewarmEntry(existing);
        const stale = slotSessionsRef.current[slot];
        if (stale) disposeVideoSession(stale);

        const entry = {
          src: target.src,
          poster: target.poster || null,
          slot: slot,
          videoEl: videoEl,
          session: null,
          url: null,
          ready: false,
          disposed: false,
          adopted: false,
          failed: false,
          controller: null,
        };
        prewarmRef.current = entry;
        const mobileProxyPrewarm = isConstrainedViewport() && !isGeckoBrowser();
        const session = {
          key: target.src,
          slot: slot,
          video: videoEl,
          url: null,
          objectUrl: null,
          cancelled: false,
          fallbackUsed: false,
          fetchStarted: true,
          proxy: mobileProxyPrewarm,
          seamless: !mobileProxyPrewarm,
          deferMonitor: !mobileProxyPrewarm,
        };
        entry.session = session;
        slotSessionsRef.current[slot] = session;
        let controller = typeof AbortController !== "undefined" ? new AbortController() : null;
        entry.controller = controller;

        function disposeEntryOnly() {
          if (entry.disposed) return;
          entry.disposed = true;
          entry.cancelled = true;
          if (prewarmRef.current === entry) prewarmRef.current = null;
          disposeVideoSession(session);
        }

        let prepareStarted = false;
        let cancelStart = null;
        let startTimer = null;
        const startPrepare = function () {
          if (prepareStarted || entry.disposed || session.cancelled) return;
          if (gestureRef.current) {
            startTimer = window.setTimeout(startPrepare, 180);
            return;
          }
          prepareStarted = true;
          debugEvent("prewarm-start", { src: target.src, mobileProxyPrewarm: mobileProxyPrewarm });
          (async function prepare() {
          try {
            if (mobileProxyPrewarm) {
              // Blink phones: buffer the next external clip through /gmp-proxy in the hidden
              // slot so adopting it on swipe shows the first frame immediately. Stay paused:
              // a hidden playing decoder competes with the active video.
              requestServerPrefetch(target.src);
              const proxyUrl = proxyMediaUrl(target.src) + "&wait=1";
              session.url = proxyUrl;
              entry.url = proxyUrl;
              videoEl.muted = true;
              videoEl.playsInline = true;
              videoEl.setAttribute("playsinline", "");
              videoEl.preload = "auto";
              let nudged = false;
              const nudgeFirstFrame = function () {
                if (entry.disposed || session.cancelled || entry.adopted || nudged) return;
                nudged = true;
                try {
                  if (videoEl.readyState < 2) videoEl.currentTime = 0.02;
                } catch (err) {}
              };
              const markReady = function () {
                if (entry.disposed || session.cancelled || entry.adopted) return;
                entry.ready = true;
                entry.url = proxyUrl;
                debugEvent("prewarm-ready", { src: target.src });
              };
              videoEl.addEventListener("loadedmetadata", nudgeFirstFrame, { once: true });
              videoEl.addEventListener("loadeddata", markReady, { once: true });
              videoEl.addEventListener("canplay", markReady, { once: true });
              videoEl.src = proxyUrl;
              return;
            }
            // Gecko: fetch/cache the next clip bytes only. Running MP4Box parse + MSE appends
            // here blocks the main thread while the current clip plays (measured 77-300ms frame
            // gap); parsing now happens on the swipe path from the cached buffer.
            requestServerPrefetch(target.src);
            if (!videoBufferCacheRef.current.has(target.src) && !videoPrefetchJobsRef.current.has(target.src)) {
              prefetchExternalVideo({
                type: "video",
                external: true,
                src: target.src,
                poster: target.poster || null,
              });
            }
            const job = videoPrefetchJobsRef.current.get(target.src);
            if (job && job.promise) {
              try {
                await job.promise;
              } catch (err) {}
            }
            if (entry.disposed || session.cancelled) return;
            const buffered = videoBufferCacheRef.current.get(target.src);
            entry.ready = !!(buffered && buffered.byteLength > 0);
            debugEvent("prewarm-buffer", {
              src: target.src,
              bytes: buffered ? buffered.byteLength : 0,
            });
            return;
          } catch (err) {
            entry.failed = true;
            if (entry.adopted && session.fallback) {
              session.fallback();
              if (session.proxy) return;
            }
            if (entry.adopted) {
              setVideoError(errorMessage(err));
              setVideoLoading(false);
            }
          }
          })();
        };
        const activeVideo = videoRef.current;
        if (activeVideo) {
          cancelStart = afterPlaybackIdle(activeVideo, startPrepare, 900);
        } else {
          startPrepare();
        }

        return function () {
          if (cancelStart) cancelStart();
          if (startTimer) window.clearTimeout(startTimer);
          // If this entry became the active source, the active-session effect owns it now.
          if (entry.adopted || entry.src === activeSrcRef.current) return;
          disposeEntryOnly();
        };
      },
      [
        preloadTarget,
        media,
        itemIndex,
        galleryIndex,
        preloadCount,
        prefetchExternalVideo,
        disposePrewarmEntry,
        disposeVideoSession,
      ]
    );

    // Keep the poster/peek layered on top until the new video has actually presented a frame.
    // Revealing on loadeddata/canplay/play is too early on Android Gecko: the decoder can take
    // another 100-200ms to paint, during which the video area flashes black.
    React.useEffect(
      function () {
        const video = videoRef.current;
        if (!media || media.type !== "video" || !video || !videoSrc || slideVisible) {
          return undefined;
        }
        let finished = false;
        let frameHandle = null;
        let raf1 = null;
        let raf2 = null;
        let revealRaf1 = null;
        let revealRaf2 = null;
        const finish = function () {
          if (finished) return;
          finished = true;
          revealRaf1 = requestAnimationFrame(function () {
            revealRaf2 = requestAnimationFrame(revealCurrent);
          });
        };
        const hasFrameCallback = typeof video.requestVideoFrameCallback === "function";
        const requestFrame = function () {
          if (!hasFrameCallback || finished || frameHandle != null) return;
          try {
            frameHandle = video.requestVideoFrameCallback(function () {
              frameHandle = null;
              finish();
            });
          } catch (err) {}
        };
        const onPlaying = function () {
          if (finished) return;
          if (hasFrameCallback) {
            requestFrame();
            return;
          }
          // Fallback for browsers without requestVideoFrameCallback: let two animation
          // frames pass so the first decoded frame is on screen before removing the poster.
          if (raf1) cancelAnimationFrame(raf1);
          if (raf2) cancelAnimationFrame(raf2);
          raf1 = requestAnimationFrame(function () {
            raf2 = requestAnimationFrame(finish);
          });
        };
        requestFrame();
        video.addEventListener("playing", onPlaying);
        if (video.readyState >= 3 && !video.paused) onPlaying();
        const timeout = setTimeout(finish, 2500);
        return function () {
          finished = true;
          video.removeEventListener("playing", onPlaying);
          if (frameHandle != null && typeof video.cancelVideoFrameCallback === "function") {
            try {
              video.cancelVideoFrameCallback(frameHandle);
            } catch (err) {}
          }
          if (raf1) cancelAnimationFrame(raf1);
          if (raf2) cancelAnimationFrame(raf2);
          if (revealRaf1) cancelAnimationFrame(revealRaf1);
          if (revealRaf2) cancelAnimationFrame(revealRaf2);
          clearTimeout(timeout);
        };
      },
      [media, videoSrc, slideVisible, revealCurrent]
    );

    React.useEffect(
      function () {
        const video = videoRef.current;
        if (!media || media.type !== "video" || !video || !videoSrc || videoLoading) {
          if (!video && videoSrc) debugEvent("play-no-video", { key: media && media.key });
          return;
        }
        const alreadyPlaying = !video.paused && !video.ended && video.currentTime > 0;
        if (!alreadyPlaying) debugEvent("play-call", { key: media.key, external: !!media.external });
        const seamless = !!(
          media.external &&
          videoSessionRef.current &&
          videoSessionRef.current.seamless
        );
        const localDualLoop = !!(
          media.type === "video" &&
          !media.external &&
          localStandbyFor === media.key &&
          localStandbyRef.current
        );
        video.loop = !seamless && !localDualLoop;
        if (seamless || localDualLoop) video.removeAttribute("loop");
        else video.setAttribute("loop", "");
        video.playsInline = true;
        video.setAttribute("playsinline", "");
        video.setAttribute("webkit-playsinline", "");
        video.muted = false;
        video.volume = 1;
        // Mounting the local standby changes localStandbyFor, which re-runs this effect to update
        // the loop attribute. Never call play() again on an already-playing video: on Gecko that
        // produced an extra play-call and startup frame gaps.
        if (alreadyPlaying) return;
        if (document.hidden) {
          // Background tabs (e.g. opened from a link or restored by Firefox) must not start a
          // decoder until they are actually shown.
          deferredPlayRef.current = true;
          return;
        }
        deferredPlayRef.current = false;
        // Do not call load() here: it restarts the already-started fetch/decode and stutters playback.
        const promise = video.play();
        if (promise && promise.catch) {
          promise.catch(function (err) {
            // Never force-mute: if Firefox blocks unmuted autoplay, offer a Play click overlay instead.
            if (err && err.name === "NotAllowedError") {
              setNeedsPlayClick(true);
            }
          });
        }
      },
      [media, videoSrc, videoLoading, itemIndex, galleryIndex, localStandbyFor]
    );

    React.useEffect(
      function () {
        if (!DEBUG_ENABLED) return undefined;
        const video = videoRef.current;
        if (!media || media.type !== "video" || !video || !videoSrc) return undefined;
        let cancelled = false;
        let frameId = null;
        let lastPresent = 0;
        let lastMediaTime = 0;
        let baselineMs = 0;
        const intervalSamples = [];
        const stats = {
          key: media.key,
          external: !!media.external,
          src: media.src,
          sequenceMode: null,
          baselineMs: 0,
          frames: 0,
          gapsOver34: 0,
          maxGapMs: 0,
          dropped: 0,
          totalFrames: 0,
          gapEvents: [],
        };
        if (!window.__gmpDebug) window.__gmpDebug = { events: [], stats: {} };
        if (!window.__gmpDebug.stats.sessions) window.__gmpDebug.stats.sessions = [];
        window.__gmpDebug.stats.current = stats;
        const sampleQuality = function () {
          try {
            if (typeof video.getVideoPlaybackQuality === "function") {
              const q = video.getVideoPlaybackQuality();
              stats.dropped = q.droppedVideoFrames || 0;
              stats.totalFrames = q.totalVideoFrames || 0;
            }
          } catch (err) {}
        };
        const onFrame = function (now, metadata) {
          if (cancelled) return;
          const mediaTime =
            metadata && Number.isFinite(metadata.mediaTime)
              ? metadata.mediaTime
              : Number(video.currentTime) || 0;
          if (lastPresent) {
            const gap = Math.round(now - lastPresent);
            // Compare against the clip's own median frame interval (25fps clips are ~40ms).
            if (gap > 4 && gap < 160) {
              intervalSamples.push(gap);
              if (intervalSamples.length > 24) intervalSamples.shift();
              const sortedSamples = intervalSamples.slice().sort(function (a, b) {
                return a - b;
              });
              baselineMs = sortedSamples[Math.floor(sortedSamples.length / 2)] || 0;
              stats.baselineMs = baselineMs;
            }
            // Gecko Android fires requestVideoFrameCallback at ~24 Hz even for 50/60 fps clips
            // (and beats against 20 fps clips), which produced false 70-100 ms "frame gaps" while
            // the hardware decoder rendered every frame (drop=0). Use a wider threshold there;
            // droppedVideoFrames remains the ground truth in the overlay.
            const threshold = isGeckoBrowser()
              ? Math.max(100, Math.round(baselineMs * 2.4))
              : Math.max(34, Math.round(baselineMs * 1.6));
            if (lastPresent && (baselineMs > 0 || gap <= 1000) && gap > threshold) {
              stats.gapsOver34 += 1;
              stats.maxGapMs = Math.max(stats.maxGapMs, gap);
              const recent = (window.__gmpDebug.events || [])
                .slice(-5)
                .map(function (item) {
                  return item.name;
                });
              const entry = {
                t: Math.round(now),
                gapMs: gap,
                baselineMs: baselineMs,
                mediaTime: Math.round(mediaTime * 1000) / 1000,
                recentEvents: recent,
              };
              stats.gapEvents.push(entry);
              if (stats.gapEvents.length > 100) stats.gapEvents.shift();
              debugEvent("frame-gap", entry);
            }
            if (mediaTime + 0.5 < lastMediaTime) {
              debugEvent("loop-boundary", {
                key: media.key,
                from: Math.round(lastMediaTime * 1000) / 1000,
                to: Math.round(mediaTime * 1000) / 1000,
              });
            }
          }
          lastPresent = now;
          lastMediaTime = mediaTime;
          stats.frames += 1;
          if (stats.frames % 30 === 0) sampleQuality();
          requestFrame();
        };
        const resetFrameBaseline = function () {
          lastPresent = 0;
          lastMediaTime = 0;
          baselineMs = 0;
          intervalSamples.length = 0;
        };
        video.addEventListener("playing", resetFrameBaseline);
        video.addEventListener("pause", resetFrameBaseline);
        const requestFrame = function () {
          if (cancelled) return;
          if (typeof video.requestVideoFrameCallback === "function") {
            try {
              frameId = video.requestVideoFrameCallback(onFrame);
              return;
            } catch (err) {}
          }
          frameId = requestAnimationFrame(function (now) {
            if (cancelled) return;
            onFrame(now, null);
            requestFrame();
          });
        };
        requestFrame();
        const updateOverlay = function () {
          try {
            let el = document.getElementById("gmp-debug-overlay");
            if (!el) {
              el = document.createElement("div");
              el.id = "gmp-debug-overlay";
              el.style.cssText =
                "position:fixed;left:4px;right:4px;bottom:130px;z-index:2147483647;background:rgba(0,0,0,.82);color:#7dff9a;font:15px/1.25 monospace;padding:4px 6px;border-radius:4px;pointer-events:none;white-space:pre-wrap;word-break:break-all;";
              document.body.appendChild(el);
            }
            const session = videoSessionRef.current;
            let seq = "";
            if (session && session.tracks) {
              seq = Object.values(session.tracks)
                .map(function (t) {
                  return (t.track && t.track.type ? t.track.type.charAt(0) : "?") + (t.sequenceMode ? "S" : "P");
                })
                .join("");
            }
            const lastEvent = (window.__gmpDebug.events || [])
              .slice(-1)
              .map(function (e) {
                return e.name;
              })[0];
            const lastGap = stats.gapEvents[stats.gapEvents.length - 1];
            const history = (window.__gmpDebug.events || [])
              .filter(function (e) {
                return (
                  e.name !== "quality" &&
                  e.name !== "frame-gap" &&
                  e.name !== "heartbeat-start" &&
                  e.name !== "heartbeat-done"
                );
              })
              .slice(-6)
              .map(function (e) {
                return e.name.replace("local-", "");
              })
              .join(",");
            const text =
              "GMP " +
              (media.external ? "ext" : "loc") +
              " f=" +
              stats.frames +
              " gap=" +
              stats.gapsOver34 +
              " max=" +
              stats.maxGapMs +
              " base=" +
              baselineMs +
              " drop=" +
              stats.dropped +
              "/" +
              stats.totalFrames +
              " " +
              (session ? (session.seamless ? "mse" : "proxy") : "-") +
              (seq ? " " + seq : "") +
              " last=" +
              (lastEvent || "-") +
              " k=" +
              stats.key +
              (lastGap
                ? " lg=" +
                  lastGap.gapMs +
                  "@" +
                  lastGap.mediaTime +
                  "[" +
                  lastGap.recentEvents.join(",") +
                  "]"
                : "") +
              " hist=" +
              history +
              " parse=" +
              (window.__gmpDebug.parseTimes || []).slice(-4).join(",") +
              " rs=" +
              video.readyState +
              " pr=" +
              (video.paused ? 1 : 0) +
              " ct=" +
              Math.round((Number(video.currentTime) || 0) * 100) / 100;
            el.textContent = text;
            stats.sequenceMode = seq || null;
          } catch (err) {}
        };
        const qualityTimer = setInterval(function () {
          if (cancelled) return;
          sampleQuality();
          debugEvent("quality", {
            key: stats.key,
            frames: stats.frames,
            baselineMs: baselineMs,
            gapsOver34: stats.gapsOver34,
            maxGapMs: stats.maxGapMs,
            dropped: stats.dropped,
            totalFrames: stats.totalFrames,
          });
          updateOverlay();
        }, 1000);
        return function () {
          cancelled = true;
          clearInterval(qualityTimer);
          video.removeEventListener("playing", resetFrameBaseline);
          video.removeEventListener("pause", resetFrameBaseline);
          sampleQuality();
          if (frameId != null && typeof video.cancelVideoFrameCallback === "function") {
            try {
              video.cancelVideoFrameCallback(frameId);
            } catch (err) {}
          } else if (frameId != null) {
            cancelAnimationFrame(frameId);
          }
          debugEvent("video-end", {
            key: stats.key,
            frames: stats.frames,
            gapsOver34: stats.gapsOver34,
            maxGapMs: stats.maxGapMs,
            dropped: stats.dropped,
            totalFrames: stats.totalFrames,
            gapEvents: stats.gapEvents.slice(-10),
          });
          window.__gmpDebug.stats.sessions.push(stats);
          if (window.__gmpDebug.stats.current === stats) window.__gmpDebug.stats.current = null;
        };
      },
      [media, videoSrc, videoLoading]
    );

    React.useEffect(
      function () {
        function onKey(event) {
          const tag = event.target && event.target.tagName;
          if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
          if (event.key === "ArrowRight") {
            event.preventDefault();
            goNext();
          } else if (event.key === "ArrowLeft") {
            event.preventDefault();
            goPrev();
          } else if (event.key === "Home") {
            event.preventDefault();
            goToStart();
          } else if (event.key === " ") {
            event.preventDefault();
            const video = videoRef.current;
            if (video) {
              if (video.paused) {
                const promise = video.play();
                if (promise && promise.catch) promise.catch(function () {});
              } else {
                video.pause();
              }
            }
          } else if (event.key === "Escape") {
            window.location.href = "/galleries";
          } else if (event.key === "f" || event.key === "F") {
            toggleFullscreen();
          } else if (event.key === "Enter") {
            event.preventDefault();
            openCurrent();
          } else if (event.key === "o" || event.key === "O") {
            event.preventDefault();
            incrementO();
          } else if (event.key === "r" || event.key === "R") {
            event.preventDefault();
            toggleFavorite();
          }
        }
        window.addEventListener("keydown", onKey);
        return function () {
          window.removeEventListener("keydown", onKey);
        };
      },
      [goNext, goPrev, goToStart, toggleFullscreen, openCurrent, incrementO, toggleFavorite]
    );

    function restart() {
      goToStart();
    }

    function exit() {
      if (document.fullscreenElement) {
        document.exitFullscreen().catch(function () {});
      }
      stopClimaxSession().finally(function () {
        window.location.href = "/galleries";
      });
    }

    function changePreloadCount(event) {
      const parsed = Math.floor(Number(event.target.value));
      const value = Number.isFinite(parsed) && parsed > 0 ? parsed : 0;
      setPreloadCount(value);
      try {
        window.localStorage.setItem(PRELOAD_KEY, String(value));
      } catch (err) {}
    }

    function scheduleLocalStandby() {
      const key = localLoopCandidateRef.current;
      if (!key || !media || media.key !== key || localStandbyFor === key) return;
      // Blink/Chrome loops native <video> seamlessly; a second hidden standby element only
      // toggles layer visibility at the boundary and shows black frames there.
      if (!isGeckoConstrained() || media.heavyDecode || media.useMse) return;
      if (localStandbyTimerRef.current) return;
      const arm = function () {
        localStandbyTimerRef.current = null;
        if (localLoopCandidateRef.current !== key || !media || media.key !== key) return;
        const active = videoRef.current;
        if (document.hidden || (active && (active.paused || active.ended))) {
          localStandbyTimerRef.current = window.setTimeout(arm, 250);
          return;
        }
        if (gestureRef.current) {
          localStandbyTimerRef.current = window.setTimeout(arm, 180);
          return;
        }
        debugEvent("local-standby-mount", { key: key });
        setLocalStandbyFor(key);
      };
      // Mount the standby only late in the clip, after first frames + idle. Mounting it at
      // startup starts a second decoder during the first second and caused 300 ms+ frame gaps
      // on Gecko/Android. Gecko needs a little more lead because the standby warms from metadata.
      const fallbackDuration = Number((videoRef.current && videoRef.current.duration) || 0);
      const duration = Number(localLoopDurationRef.current) || fallbackDuration;
      const current = Number((videoRef.current && videoRef.current.currentTime) || 0);
      const leadMs = isGeckoConstrained() ? 1400 : 500;
      const delay = duration > 0 ? Math.max(350, duration * 1000 - leadMs - current * 1000) : 350;
      localStandbyTimerRef.current = window.setTimeout(arm, delay);
    }

    function handleVideoPlay(event) {
      if (event && event.currentTarget && videoRef.current && event.currentTarget !== videoRef.current) return;
      // Some engines only report a finite duration after metadata/play; keep the short-loop
      // candidate fresh here as a fallback so the standby still mounts for short local clips.
      if (media && media.type === "video" && !media.external && !localLoopCandidateRef.current) {
        const active = videoRef.current;
        const duration = Number(active && active.duration);
        if (duration > 0 && duration <= 30 && !media.heavyDecode && !media.useMse) {
          localLoopCandidateRef.current = media.key;
          localLoopDurationRef.current = duration;
        }
      }
      setNeedsPlayClick(false);
      setVideoPlaying(true);
      debugEvent("video-play", {
        key: media && media.key,
        external: !!(media && media.external),
        time: videoRef.current ? Math.round((videoRef.current.currentTime || 0) * 1000) / 1000 : 0,
      });
      const playingSession = videoSessionRef.current;
      if (playingSession && playingSession.seamless && playingSession.startMonitor) {
        playingSession.startMonitor();
      }
      if (playingSession && playingSession.unlockAudio) {
        playingSession.unlockAudio();
      }
      scheduleLocalStandby();
      sendClimaxHeartbeat("playing");
    }

    function handleVideoPause(event) {
      if (event && event.currentTarget && videoRef.current && event.currentTarget !== videoRef.current) return;
      // Natural end fires pause just before ended; the loop swap immediately replays the clip,
      // so it is not a paused state. Sending a paused heartbeat here fired GraphQL at every
      // loop boundary and added a 70-120ms gap.
      if (event && event.currentTarget && event.currentTarget.ended) return;
      setVideoPlaying(false);
      debugEvent("video-pause", { key: media && media.key });
      sendClimaxHeartbeat("paused");
    }

    function handleLocalMetadata(event) {
      const video = event && event.currentTarget;
      if (!video || !media || media.external) return;
      const duration = Number(video.duration);
      // Remember short local clips; the standby element is mounted only late in the clip
      // (see scheduleLocalStandby), not while startup decode is happening.
      const eligible = duration > 0 && duration <= 30 && !media.heavyDecode && !media.useMse;
      localLoopCandidateRef.current = eligible ? media.key : null;
      localLoopDurationRef.current = eligible ? duration : 0;
      debugEvent("local-metadata", { key: media.key, duration: duration, heavy: !!media.heavyDecode });
      // Gecko can fire "playing" before loadedmetadata, so the candidate may only become known
      // here; schedule the standby now instead of waiting for another "playing" event.
      scheduleLocalStandby();
    }

    function handleVideoEnded(event) {
      const video = (event && event.currentTarget) || videoRef.current;
      if (!video) return;
      if (media && media.type === "video" && !media.external && video === videoRef.current) {
        const standby = localStandbyRef.current;
        if (standby && standby !== video && standby.readyState >= 2) {
          try {
            // Swap to the preloaded standby already buffered at t=0; old active becomes the next
            // standby. Avoids the native seek/flash gap at the loop boundary on Gecko/Android.
            videoRef.current = standby;
            localStandbyRef.current = video;
            standby.classList.remove("gallery-mixed-player-slot-hidden");
            video.classList.add("gallery-mixed-player-slot-hidden");
            standby.muted = false;
            standby.volume = 1;
            // Do not seek the standby at the boundary: it is already sitting at the nudged
            // first frame (~20ms). Seeking to 0 here was adding a 76-172ms decode gap.
            const playPromise = standby.play();
            if (playPromise && playPromise.catch) playPromise.catch(function () {});
            video.muted = true;
            try {
              video.pause();
              video.currentTime = 0.02;
            } catch (err) {}
            debugEvent("local-loop-swap", { key: media.key, standby: true });
            sendClimaxHeartbeat("playing");
            return;
          } catch (err) {}
        } else {
          debugEvent("local-loop-swap-skipped", {
            key: media && media.key,
            readyState: standby ? standby.readyState : -1,
          });
        }
      }
      // Some mobile browsers ignore the loop attribute; force an immediate replay.
      const activeSession = videoSessionRef.current;
      if (activeSession && activeSession.seamless) {
        // Seamless MSE should extend before ending; if it did end, resume from
        // the earliest still-buffered position instead of a pruned timestamp 0.
        try {
          const ranges = video.buffered;
          if (ranges.length) video.currentTime = ranges.start(ranges.length - 1);
          const p = video.play();
          if (p && p.catch) p.catch(function () {});
        } catch (err) {}
        return;
      }
      debugEvent("loop-replay", { key: media && media.key, external: !!(media && media.external) });
      try {
        video.currentTime = 0;
      } catch (err) {}
      const promise = video.play();
      if (promise && promise.then) {
        promise
          .then(function () {
            sendClimaxHeartbeat("playing");
          })
          .catch(function (err) {
            if (err && err.name === "NotAllowedError") setNeedsPlayClick(true);
            sendClimaxHeartbeat("paused");
          });
      } else {
        sendClimaxHeartbeat("playing");
      }
    }

    function handleVideoError(event) {
      if (!media || !media.external) return;
      if (event && event.currentTarget && videoRef.current && event.currentTarget !== videoRef.current) {
        return;
      }
      const activeSession = videoSessionRef.current;
      if (activeSession && activeSession.fallback && !activeSession.fallbackUsed) {
        activeSession.fallback();
        return;
      }
      revealCurrent();
      setVideoError("video playback failed");
    }

    const statusText = currentGallery
      ? "Gallery " + (galleryIndex + 1) + "/" + galleries.length + " - " + (currentGallery.title || "Gallery #" + currentGallery.id)
      : "Gallery Player";

    const mediaText = media
      ? (itemIndex + 1) +
        "/" +
        items.length +
        " " +
        (media.type === "video" ? "video" : media.type === "embed" ? "video (placeholder)" : media.type === "image" && media.external ? "image (placeholder)" : "image")
      : "";

    const favorite = media && media.stashId ? isFavoriteItem(media) : isFavoriteItem(currentGallery);

    return h(
      "div",
      {
        className:
          "gallery-mixed-player" +
          (isGeckoConstrained() ? " gallery-mixed-player-gecko" : "") +
          (menuOpen ? " gallery-mixed-player-menu-open" : "") +
          // Keep the dim ambient backdrop visible while a transition peek is still on screen
          // (Gecko play can fire before the peek image paints); hide it once playback is revealed.
          (videoPlaying && !peek ? " gallery-mixed-player-video-playing" : ""),
        ref: containerRef,
      },
      h("div", {
        className: "gallery-mixed-player-backdrop",
        style: backdropSrc ? { backgroundImage: 'url("' + backdropUrl(backdropSrc) + '")' } : null,
        "aria-hidden": "true",
      }),
      h(
        "div",
        { className: "gallery-mixed-player-bar" },
        h(
          "div",
          { className: "gallery-mixed-player-status" },
          h("strong", { className: "gallery-mixed-player-brand" }, "Gallery Player"),
          h("span", { className: "gallery-mixed-player-status-text" }, statusText),
          mediaText ? h("span", { className: "gallery-mixed-player-meta" }, mediaText) : null
        ),
        h(
          "div",
          { className: "gallery-mixed-player-controls" },
          h(
            "div",
            { className: "gallery-mixed-player-controls-primary" },
            h(
              Button,
              {
                size: "sm",
                variant: "secondary",
                className: "gallery-mixed-player-btn-prev",
                onClick: goPrev,
                title: "Previous (swipe down/right or Left arrow)",
              },
              "Prev"
            ),
            h(
              Button,
              {
                size: "sm",
                variant: "secondary",
                className: "gallery-mixed-player-btn-next",
                onClick: goNext,
                title: "Next (swipe up/left or Right arrow)",
              },
              "Next"
            ),
            h(
              Button,
              {
                size: "sm",
                variant: "secondary",
                className: "gallery-mixed-player-btn-o",
                onClick: incrementO,
                disabled: actionBusy || downloadBusy || !media || (!media.stashId && !redditPostUrl(currentGallery)),
                title:
                  media && media.stashId
                    ? "Increase O Count by 1 (O)"
                    : "Download this post, refresh the gallery and increase O Count (O)",
              },
              "O +1",
              media && media.o_counter
                ? h("span", { className: "gallery-mixed-player-o-count" }, " (" + media.o_counter + ")")
                : null
            ),
            h(
              Button,
              {
                size: "sm",
                variant: favorite ? "danger" : "secondary",
                className: "gallery-mixed-player-btn-favorite",
                onClick: toggleFavorite,
                disabled: actionBusy || !media || (!media.stashId && !(currentGallery && currentGallery.id != null)),
                title:
                  media && media.stashId
                    ? "Add/remove Favorite tag (R)"
                    : "Toggle Favorite tag on this gallery now; copied to media when downloaded (R)",
              },
              favorite ? "Fav*" : "Fav"
            ),
            h(
              Button,
              {
                size: "sm",
                variant: "secondary",
                className: "gallery-mixed-player-btn-fullscreen",
                onClick: toggleFullscreen,
                title: "Fullscreen (F)",
              },
              "Full"
            ),
            h(
              Button,
              {
                size: "sm",
                variant: "secondary",
                className: "gallery-mixed-player-menu-toggle",
                onClick: function () {
                  setMenuOpen(function (open) {
                    return !open;
                  });
                },
                title: "More controls",
                "aria-expanded": menuOpen,
              },
              menuOpen ? "Less" : "More"
            )
          ),
          h(
            "div",
            { className: "gallery-mixed-player-controls-secondary" },
            h(
              Button,
              {
                size: "sm",
                variant: "secondary",
                onClick: goToStart,
                disabled: loading || (!finished && galleryIndex === 0 && itemIndex === 0),
                title: "First item of the whole library (Home)",
              },
              "Start"
            ),
            h(
              Button,
              {
                size: "sm",
                variant: "secondary",
                onClick: prevGallery,
                disabled: galleryIndex <= 0 && itemIndex <= 0,
              },
              "Prev gallery"
            ),
            h(
              Button,
              {
                size: "sm",
                variant: "secondary",
                onClick: nextGallery,
                disabled: galleryIndex >= galleries.length - 1,
              },
              "Next gallery"
            ),
            h(
              "label",
              {
                className: "gallery-mixed-player-preload",
                title:
                  "Number of upcoming galleries to preload (0 = off).",
              },
              "Preload ",
              h("input", {
                type: "number",
                className: "gallery-mixed-player-preload-input",
                min: "0",
                step: "1",
                inputMode: "numeric",
                value: preloadCount,
                onChange: changePreloadCount,
              }),
              " next"
            ),
            media && media.external && redditPostUrl(currentGallery)
              ? h(
                  Button,
                  {
                    size: "sm",
                    variant: "success",
                    onClick: queueDownload,
                    disabled: downloadBusy || actionBusy,
                    title: "Download this post, refresh the gallery and show the media here",
                  },
                  downloadBusy ? "Downloading..." : "Download media"
                )
              : null,
            h(
              Button,
              {
                size: "sm",
                variant: "secondary",
                onClick: openCurrent,
                title:
                  media && media.stashId ? "Open in Stash (Enter)" : "Open external media source (Enter)",
              },
              media && media.stashId ? "Open in Stash" : "Open source"
            ),
            h(Button, { size: "sm", variant: "danger", onClick: exit, title: "Exit (Esc)" }, "Exit"),
            downloadMessage
              ? h("span", { className: "gallery-mixed-player-download-msg text-success small ml-1" }, downloadMessage)
              : null
          )
        )
      ),
      error && h("div", { className: "gallery-mixed-player-error" }, error),
      actionError && h("div", { className: "gallery-mixed-player-error" }, actionError),
      loading &&
        !media &&
        h(
          "div",
          { className: "gallery-mixed-player-center" },
          h(Spinner, { animation: "border" }),
          h("span", null, "Loading...")
        ),
      !loading &&
        finished &&
        !error &&
        h(
          "div",
          { className: "gallery-mixed-player-center" },
          h("div", null, galleries.length ? "Finished all galleries." : "No galleries found."),
          h(Button, { variant: "primary", onClick: restart, className: "mt-2" }, "Restart")
        ),
      !finished &&
        media &&
        h(
          "div",
          {
            className: "gallery-mixed-player-stage",
            onTouchStart: onStageTouchStart,
            onTouchMove: onStageTouchMove,
            onTouchEnd: onStageTouchEnd,
            onTouchCancel: onStageTouchCancel,
          },
          peek &&
            h(
              "div",
              {
                className:
                  "gallery-mixed-player-slide gallery-mixed-player-peek" +
                  (!slideVisible ? " gallery-mixed-player-peek-on-top" : ""),
                "aria-hidden": "true",
              },
              peek.item.type === "image"
                ? h("img", {
                    src: peek.item.thumb || peek.item.src,
                    alt: "",
                    className: "gallery-mixed-player-media",
                    draggable: false,
                  })
                : posterFor(peek.item)
                  ? h("img", {
                      src: posterFor(peek.item),
                      alt: "",
                      className: "gallery-mixed-player-media",
                      draggable: false,
                      // Show the validated Stash cover underneath while the first-frame thumb
                      // loads so a cold thumbnail can never make the transition black.
                      style:
                        peek.item && peek.item.poster
                          ? {
                              backgroundImage: 'url("' + backdropUrl(peek.item.poster) + '")',
                              backgroundPosition: "center",
                              backgroundSize: "contain",
                              backgroundRepeat: "no-repeat",
                            }
                          : null,
                      onError: function (event) {
                        const img = event.currentTarget;
                        const fallback = peek.item && peek.item.poster;
                        if (fallback && img.getAttribute("data-fallback") !== "1") {
                          img.setAttribute("data-fallback", "1");
                          img.src = fallback;
                        } else {
                          img.style.visibility = "hidden";
                        }
                      },
                    })
                  : h("div", { className: "gallery-mixed-player-peek-fallback" })
            ),
          h(
            "div",
            {
              // Keep one persistent native <video> across consecutive local clips on Blink so
              // swipes update src in place instead of destroying/recreating the video surface
              // (which exposes black compositor frames on Chrome Android).
              key:
                media.type === "video"
                  ? media.external
                    ? "external-video-slide"
                    : "local-video-slide"
                  : media.key,
              ref: slideRef,
              className:
                "gallery-mixed-player-slide" +
                (slideVisible ? "" : " gallery-mixed-player-slide-pending"),
            },
            media.type === "image"
              ? h("img", {
                  src: media.src,
                  alt: media.title,
                  className: "gallery-mixed-player-media",
                  decoding: "async",
                  draggable: false,
                  onLoad: revealImage,
                  onDragStart: function (event) {
                    event.preventDefault();
                  },
                })
              : media.type === "embed"
                ? h("iframe", {
                    src: media.src,
                    className: "gallery-mixed-player-media gallery-mixed-player-embed",
                    allow: "autoplay; fullscreen; encrypted-media",
                    allowFullScreen: true,
                    frameBorder: 0,
                    onLoad: revealCurrent,
                  })
                : media.external && videoError
                  ? h(
                      "div",
                      { className: "gallery-mixed-player-center" },
                      h("div", null, "Could not load placeholder video: " + videoError),
                      h(Button, { variant: "primary", onClick: goNext, className: "mt-2" }, "Next")
                    )
                  : media.external
                    ? [0, 1].map(function (index) {
                        const isActiveSlot = index === activeSlot;
                        return h("video", {
                          key: "video-slot-" + index,
                          ref: function (element) {
                            slotElsRef.current[index] = element;
                            // Use the live active-slot ref, not the render closure: when slot
                            // switches 1->0, the old slot-1 ref detach callback runs after the
                            // new slot-0 attach and used to clear videoRef.current to null,
                            // leaving the new MSE video with no play() caller until refresh.
                            if (index === activeSlotRef.current) {
                              videoRef.current = element || null;
                            }
                          },
                          poster: media.poster,
                          className:
                            "gallery-mixed-player-media" +
                            (isActiveSlot ? "" : " gallery-mixed-player-slot-hidden"),
                          playsInline: true,
                          loop: true,
                          controls: false,
                          preload: "auto",
                          onPlay: isActiveSlot ? handleVideoPlay : undefined,
                          onPause: isActiveSlot ? handleVideoPause : undefined,
                          onEnded: isActiveSlot ? handleVideoEnded : undefined,
                          onError: isActiveSlot ? handleVideoError : undefined,
                        });
                      })
                    : h(
                        React.Fragment,
                        null,
                        h("video", {
                          ref: videoRef,
                          src: media.useMse ? undefined : media.src,
                          poster: posterFor(media),
                          className: "gallery-mixed-player-media",
                          playsInline: true,
                          autoPlay: !media.useMse,
                          loop: false,
                          controls: false,
                          preload: media.useMse ? "metadata" : "auto",
                          onLoadedMetadata: media.useMse ? undefined : handleLocalMetadata,
                          onPlay: handleVideoPlay,
                          onPause: handleVideoPause,
                          onEnded: handleVideoEnded,
                          onError: handleVideoError,
                        }),
                        localStandbyFor === media.key
                          ? h("video", {
                              ref: localStandbyRef,
                              key: "local-standby-" + media.key,
                              src: media.src,
                              poster: posterFor(media),
                              className: "gallery-mixed-player-media gallery-mixed-player-slot-hidden",
                              playsInline: true,
                              muted: true,
                              loop: false,
                              controls: false,
                              preload: "auto",
                              "aria-hidden": "true",
                              onLoadedMetadata: function (event) {
                                // Nudge Gecko to decode/buffer the first frame while hidden so the
                                // swap can call play() without a seek delay at the loop boundary.
                                // On Gecko/Android that nudge starts a second hardware decoder which
                                // discards frames from the active clip, so skip it there.
                                try {
                                  if (!isGeckoConstrained() && event.currentTarget.readyState < 2) {
                                    event.currentTarget.currentTime = 0.02;
                                  }
                                } catch (err) {}
                              },
                              onPlay: handleVideoPlay,
                              onPause: handleVideoPause,
                              onEnded: handleVideoEnded,
                              onError: handleVideoError,
                            })
                          : null
                      ),
            needsPlayClick &&
              h(
                "div",
                { className: "gallery-mixed-player-play-overlay" },
                h(
                  Button,
                  {
                    variant: "primary",
                    size: "lg",
                    onClick: function () {
                      const video = videoRef.current;
                      if (!video) return;
                      video.muted = false;
                      setNeedsPlayClick(false);
                      const promise = video.play();
                      if (promise && promise.catch) promise.catch(function () {});
                    },
                  },
                  "Tap to play (unmuted)"
                )
              ),
            videoLoading &&
              h("div", { className: "gallery-mixed-player-loading-overlay" }, h(Spinner, { animation: "border" })),
            h("div", { className: "gallery-mixed-player-caption" }, media.title)
          ),
          loading &&
            h(
              "div",
              { className: "gallery-mixed-player-loading-overlay gallery-mixed-player-loading-subtle" },
              h(Spinner, { animation: "border" })
            )
        )
    );
  }

  function GalleryPlayerNavItem() {
    return h(
      "div",
      { className: "col-4 col-sm-3 col-md-2 col-lg-auto nav-link", id: "gallery-mixed-player-nav-container" },
      h(
        "a",
        {
          href: HOME_URL,
          title: "Gallery Player",
          className:
            "minimal p-4 p-xl-2 d-flex d-xl-inline-block flex-column justify-content-between align-items-center btn btn-primary",
        },
        h(
          "svg",
          {
            "aria-hidden": "true",
            focusable: "false",
            className: "svg-inline--fa fa-icon nav-menu-icon d-block d-xl-inline mb-2 mb-xl-0",
            xmlns: "http://www.w3.org/2000/svg",
            viewBox: "0 0 512 512",
          },
          h("path", {
            fill: "currentColor",
            d: "M0 96C0 60.7 28.7 32 64 32H448c35.3 0 64 28.7 64 64V416c0 35.3-28.7 64-64 64H64c-35.3 0-64-28.7-64-64V96zM64 80c-8.8 0-16 7.2-16 16V416c0 8.8 7.2 16 16 16H448c8.8 0 16-7.2 16-16V96c0-8.8-7.2-16-16-16H64zM208 168l128 88-128 88V168z",
          })
        ),
        h("span", null, "Gallery Player")
      )
    );
  }

  try {
    PluginApi.patch.before("MainNavBar.MenuItems", function (props) {
      try {
        if (!props) return [props];
        const children = React.Children.toArray(props.children);
        if (children.some((child) => child && child.type === GalleryPlayerNavItem)) return [props];
        children.push(h(GalleryPlayerNavItem, { key: "gallery-mixed-player-nav" }));
        return [Object.assign({}, props, { children: children })];
      } catch (err) {
        console.warn("[Gallery Mixed Player] nav registration failed:", err);
        return [props];
      }
    });
  } catch (err) {
    console.warn("[Gallery Mixed Player] MainNavBar patch failed:", err);
  }

  try {
    PluginApi.register.route("/plugin/gallery-mixed-player", GalleryMixedPlayerPage);
    PluginApi.register.route("/plugins/gallery-mixed-player", GalleryMixedPlayerPage);
  } catch (err) {
    console.warn("[Gallery Mixed Player] route registration failed:", err);
  }

  try {
    PluginApi.patch.after("FrontPage", function () {
      const result = arguments[arguments.length - 1];
      try {
        const params = new URLSearchParams(window.location.search);
        if (params.get("gallery-mixed-player") === "1") {
          return h(GalleryMixedPlayerPage);
        }
      } catch (err) {}
      return result;
    });
  } catch (err) {
    console.warn("[Gallery Mixed Player] FrontPage patch failed:", err);
  }
})();
