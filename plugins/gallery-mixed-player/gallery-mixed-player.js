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

  async function fetchBlobUrl(src) {
    const response = await fetch(src);
    if (!response.ok) throw new Error("HTTP " + response.status);
    const blob = await response.blob();
    return URL.createObjectURL(blob);
  }

  function sleep(ms) {
    return new Promise(function (resolve) {
      setTimeout(resolve, ms);
    });
  }

  async function runPluginOperation(pluginId, args) {
    const data = await graphql(
      "mutation($pluginId: ID!, $args: Map) { runPluginOperation(plugin_id: $pluginId, args: $args) }",
      { pluginId: pluginId, args: args }
    );
    return data.runPluginOperation;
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
    query($id: ID!) {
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
          files { id }
          tags { id name }
          paths { stream screenshot preview }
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

  function placeholderSceneMap(gallery) {
    const map = {};
    for (const scene of (gallery && gallery.scenes) || []) {
      const hasFile = (scene.files || []).length > 0 || !!(scene.paths && scene.paths.stream);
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
        poster: null,
        external: true,
        placeholderSceneId: sceneMap[url] || null,
      });
    });
    return items;
  }

  async function loadGalleryMedia(galleryId) {
    const safeId = String(galleryId).replace(/[^0-9]/g, "");
    const [galleryData, imagesData] = await Promise.all([
      graphql(GALLERY_QUERY, { id: String(galleryId) }),
      graphql(
        `query {
          findImages(
            image_filter: { galleries: { value: ["${safeId}"], modifier: INCLUDES } }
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
        }`
      ),
    ]);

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
      .map((scene) => ({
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
      }))
      .filter((item) => item.src);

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
    const [videoSrc, setVideoSrc] = React.useState(null);
    const [videoLoading, setVideoLoading] = React.useState(false);
    const [videoError, setVideoError] = React.useState(null);
    const [needsPlayClick, setNeedsPlayClick] = React.useState(false);
    const [actionBusy, setActionBusy] = React.useState(false);
    const [actionError, setActionError] = React.useState(null);
    const [downloadBusy, setDownloadBusy] = React.useState(false);
    const [downloadMessage, setDownloadMessage] = React.useState(null);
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
    const climaxRef = React.useRef({
      ws: null,
      url: null,
      httpUrl: null,
      sceneId: null,
      timer: null,
      pendingO: null,
      startedSession: false,
      stopRequested: false,
      hasWebUi: false,
      tabId: "gallery_player_" + Math.random().toString(36).slice(2) + Date.now().toString(36),
    });

    const sendClimaxHeartbeat = React.useCallback(function (stateOverride) {
      const climax = climaxRef.current;
      if (!climax.sceneId || !climax.ws || climax.ws.readyState !== 1) return;
      const video = videoRef.current;
      let state = stateOverride;
      if (!state) {
        if (!video) state = "idle";
        else state = !video.paused && !video.ended && video.readyState >= 2 ? "playing" : "paused";
      }
      try {
        climax.ws.send(
          JSON.stringify({
            type: "heartbeat",
            source: "stash",
            tab_id: climax.tabId,
            scene_id: climax.sceneId,
            video: { state: state, current_time: video ? video.currentTime || 0 : 0 },
            sent_at: Date.now(),
          })
        );
      } catch (err) {}
    }, []);

    const sendClimax = React.useCallback(function (message) {
      const climax = climaxRef.current;
      if (!climax.ws || climax.ws.readyState !== 1) return false;
      try {
        climax.ws.send(JSON.stringify(message));
        return true;
      } catch (err) {
        return false;
      }
    }, []);

    const startClimaxSession = React.useCallback(async function () {
      const climax = climaxRef.current;
      if (climax.startRequested || climax.stopRequested) return;
      climax.startRequested = true;
      // Server-side RPC path (works when Climax is reachable from the Stash host).
      for (const pluginId of ["reddit-stash-agent-custom", "reddit-stash-agent"]) {
        try {
          await runPluginOperation(pluginId, { mode: "climax_session", action: "start" });
          return;
        } catch (err) {
          // try next plugin id; WebSocket start_session is also attempted
        }
      }
    }, []);

    const stopClimaxSession = React.useCallback(async function () {
      const climax = climaxRef.current;
      if (climax.stopRequested) return;
      climax.stopRequested = true;
      // Preferred: ask the Stash plugin backend to call Climax's local RPC (avoids browser CORS).
      for (const pluginId of ["reddit-stash-agent-custom", "reddit-stash-agent"]) {
        try {
          await runPluginOperation(pluginId, { mode: "climax_session", action: "stop" });
          return;
        } catch (err) {
          // try the next plugin id / fallback
        }
      }
      // Fallback: Climax Bridge's WebSocket stop flow.
      if (climax.hasWebUi && climax.httpUrl) {
        window.open(climax.httpUrl + "/dashboard?wrapup=1", "_blank", "noopener");
      } else {
        sendClimax({ type: "request_stop" });
      }
    }, [sendClimax]);

    // Report scene playback from the gallery player to Climax Bridge's WebSocket endpoint
    // so Climax sessions/stats include videos watched inside Gallery Mixed Player.
    React.useEffect(
      function () {
        let closed = false;
        let reconnectTimer = null;
        function connect() {
          const climax = climaxRef.current;
          if (closed || !climax.url) return;
          let ws;
          try {
            ws = new WebSocket(climax.url);
          } catch (err) {
            reconnectTimer = setTimeout(connect, 5000);
            return;
          }
          climax.ws = ws;
          ws.addEventListener("open", function () {
            if (!climax.stopRequested) {
              // One Climax session starts when Gallery Player opens and runs until an O is logged.
              // Re-send on reconnects: Climax's start_session is idempotent and never stops a session.
              climax.startedSession = true;
              try {
                ws.send(JSON.stringify({ type: "start_session" }));
              } catch (err) {}
            }
            if (climax.sceneId) sendClimaxHeartbeat();
          });
          ws.addEventListener("message", function (event) {
            try {
              const msg = JSON.parse(event.data);
              if (msg.type === "hello") climax.hasWebUi = !!msg.web_ui;
              if (msg.type === "o_ack" && climax.pendingO) {
                const pending = climax.pendingO;
                climax.pendingO = null;
                pending.finish(true);
              } else if (msg.type === "error" && climax.pendingO) {
                const pending = climax.pendingO;
                climax.pendingO = null;
                pending.finish(false);
              }
            } catch (err) {}
          });
          ws.addEventListener("close", function () {
            if (climax.ws === ws) climax.ws = null;
            if (climax.pendingO) {
              const pending = climax.pendingO;
              climax.pendingO = null;
              pending.finish(false);
            }
            if (!closed) reconnectTimer = setTimeout(connect, 2000);
          });
          ws.addEventListener("error", function () {});
        }
        (async function () {
          try {
            const data = await graphql("{ configuration { plugins } }");
            if (closed) return;
            const plugins = (data.configuration && data.configuration.plugins) || {};
            const cfg = plugins["climax-bridge"];
            if (!cfg || cfg.s1Enabled === false) return;
            const base = String(cfg.s3ClimaxUrl || "http://localhost:9998")
              .trim()
              .replace(/\/+$/, "");
            const token = String(cfg.s4ClimaxToken || "").trim();
            climaxRef.current.httpUrl = base;
            climaxRef.current.url =
              base.replace(/^http/i, "ws") + "/ws" + (token ? "?token=" + encodeURIComponent(token) : "");
            startClimaxSession();
            connect();
          } catch (err) {
            // Climax Bridge not configured / not reachable; ignore.
          }
        })();
        return function () {
          closed = true;
          if (reconnectTimer) clearTimeout(reconnectTimer);
          const climax = climaxRef.current;
          if (climax.pendingO) {
            const pending = climax.pendingO;
            climax.pendingO = null;
            pending.finish(false);
          }
          if (climax.ws) {
            try {
              climax.ws.close();
            } catch (err) {}
            climax.ws = null;
          }
          if (climax.timer) {
            clearInterval(climax.timer);
            climax.timer = null;
          }
          climax.sceneId = null;
        };
      },
      [sendClimaxHeartbeat, startClimaxSession]
    );

    // Detect O increments (sceneAddO / imageIncrementO) from this tab and end the session.
    React.useEffect(
      function () {
        const originalFetch = window.fetch.bind(window);
        window.fetch = function (input, init) {
          const promise = originalFetch(input, init);
          try {
            const url = typeof input === "string" ? input : input && input.url;
            const method = String((init && init.method) || (input && input.method) || "GET").toUpperCase();
            const body = init && typeof init.body === "string" ? init.body : "";
            if (
              url &&
              String(url).indexOf("/graphql") !== -1 &&
              method === "POST" &&
              /\b(sceneAddO|imageIncrementO)\b/.test(body)
            ) {
              promise.then(
                function () {
                  stopClimaxSession();
                },
                function () {}
              );
            }
          } catch (err) {}
          return promise;
        };
        return function () {
          window.fetch = originalFetch;
        };
      },
      [stopClimaxSession]
    );
    const videoBlobCacheRef = React.useRef(new Map());
    const videoJobsRef = React.useRef(new Map());
    const videoQueueRef = React.useRef([]);
    const videoActiveRef = React.useRef(0);
    const videoDisposedRef = React.useRef(false);
    const imageCacheRef = React.useRef(new Map());
    const galleryMediaCacheRef = React.useRef(new Map());
    const preloadLimitRef = React.useRef(6);
    preloadLimitRef.current = Math.max(6, preloadCount + 4);
    const VIDEO_FETCH_CONCURRENCY = 4;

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
      }
      if (consume) cache.delete(key);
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
      while (cache.size > preloadLimitRef.current) {
        const oldestKey = cache.keys().next().value;
        if (oldestKey === src) break;
        const oldUrl = cache.get(oldestKey);
        cache.delete(oldestKey);
        URL.revokeObjectURL(oldUrl);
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
        const cached = videoBlobCacheRef.current.get(src);
        if (cached) return Promise.resolve(cached);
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
          imageCacheRef.current.clear();
          galleryMediaCacheRef.current.clear();
        };
      },
      []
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
            if (climax.sceneId) {
              sendClimaxHeartbeat(forcedState);
            }
          }, 5000);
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

    const sendClimaxOEvent = React.useCallback(
      function (sceneId, occurredAt) {
        return new Promise(function (resolve) {
          if (!sceneId) {
            resolve(false);
            return;
          }
          const climax = climaxRef.current;
          if (climax.pendingO) {
            const previous = climax.pendingO;
            climax.pendingO = null;
            previous.finish(false);
          }
          if (!climax.ws || climax.ws.readyState !== 1) {
            resolve(false);
            return;
          }
          let settled = false;
          const finish = function (ok) {
            if (settled) return;
            settled = true;
            clearTimeout(timer);
            if (climax.pendingO && climax.pendingO.finish === finish) climax.pendingO = null;
            resolve(ok);
          };
          const timer = setTimeout(function () {
            finish(false);
          }, 2500);
          climax.pendingO = { finish: finish };
          const sent = sendClimax({
            type: "o_event",
            source: "stash",
            scene_id: String(sceneId),
            occurred_at: occurredAt || Date.now(),
          });
          if (!sent) finish(false);
        });
      },
      [sendClimax]
    );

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
            if (climaxSceneId) {
              climax.sceneId = String(climaxSceneId);
              sendClimaxHeartbeat(media.type === "embed" || media.stashType === "image" ? "playing" : undefined);
            }
            const sent = await sendClimaxOEvent(climaxSceneId, Date.now());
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
            if (climaxSceneId && !sent && climax.url) {
              setActionError("O saved in Stash, but Climax did not acknowledge the O event (is Climax connected?)");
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
          if (climaxSceneId) {
            climax.sceneId = String(climaxSceneId);
            sendClimaxHeartbeat(target.type === "embed" || target.stashType === "image" ? "playing" : undefined);
          }
          const sent = await sendClimaxOEvent(climaxSceneId, Date.now());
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
          if (climaxSceneId && !sent && climax.url) {
            setActionError("O saved in Stash, but Climax did not acknowledge the O event (is Climax connected?)");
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
        sendClimaxHeartbeat,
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

    const goNext = React.useCallback(
      function () {
        if (itemIndex + 1 < items.length) {
          setItemIndex(itemIndex + 1);
          return;
        }
        if (galleryIndex + 1 < galleries.length) {
          navigateTo(galleryIndex + 1, 1, false);
          return;
        }
        setFinished(true);
      },
      [itemIndex, items.length, galleryIndex, galleries.length, navigateTo]
    );

    const goPrev = React.useCallback(
      function () {
        if (itemIndex > 0) {
          setItemIndex(itemIndex - 1);
          return;
        }
        if (galleryIndex > 0) {
          navigateTo(galleryIndex - 1, -1, true);
        }
      },
      [itemIndex, galleryIndex, navigateTo]
    );

    const nextGallery = React.useCallback(
      function () {
        if (galleryIndex + 1 < galleries.length) {
          navigateTo(galleryIndex + 1, 1, false);
        } else {
          setFinished(true);
        }
      },
      [galleryIndex, galleries.length, navigateTo]
    );

    const prevGallery = React.useCallback(
      function () {
        if (galleryIndex > 0) {
          navigateTo(galleryIndex - 1, -1, false);
        } else if (items.length) {
          setItemIndex(0);
        }
      },
      [galleryIndex, items.length, navigateTo]
    );

    const toggleFullscreen = React.useCallback(function () {
      const node = containerRef.current;
      if (!node) return;
      if (document.fullscreenElement) {
        document.exitFullscreen();
      } else if (node.requestFullscreen) {
        node.requestFullscreen().catch(function () {});
      }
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
        function preloadItem(item) {
          if (!item) return;
          if (item.type === "image") {
            if (imageCacheRef.current.has(item.src)) return;
            const image = new Image();
            image.decoding = "async";
            image.src = item.src;
            imageCacheRef.current.set(item.src, image);
            while (imageCacheRef.current.size > 200) {
              const oldestKey = imageCacheRef.current.keys().next().value;
              imageCacheRef.current.delete(oldestKey);
            }
          } else if (item.type === "video" && item.external) {
            prefetchVideo(item.src);
          }
        }
        for (let i = itemIndex + 1; i < Math.min(items.length, itemIndex + 4); i++) {
          preloadItem(items[i]);
        }
        const timer = setTimeout(async function () {
          const end = Math.min(galleries.length, galleryIndex + 1 + preloadCount);
          const targets = [];
          for (let index = galleryIndex + 1; index < end; index++) {
            if (galleries[index]) targets.push(galleries[index]);
          }
          async function worker() {
            while (!cancelled && targets.length) {
              const gallery = targets.shift();
              try {
                const media = await loadGalleryMediaCached(gallery.id, false);
                if (cancelled) return;
                for (const item of media.items) {
                  if (cancelled) return;
                  preloadItem(item);
                }
              } catch (err) {
                // Prefetch failures are harmless; the media will load when navigated to.
              }
            }
          }
          await Promise.all(
            Array.from({ length: Math.min(3, targets.length) }, function () {
              return worker();
            })
          );
        }, 50);
        return function () {
          cancelled = true;
          clearTimeout(timer);
        };
      },
      [galleries, galleryIndex, itemIndex, items, preloadCount, prefetchVideo, loadGalleryMediaCached]
    );

    React.useEffect(
      function () {
        let cancelled = false;
        let objectUrl = null;
        setVideoSrc(null);
        setVideoLoading(false);
        setVideoError(null);
        setNeedsPlayClick(false);
        if (!media || media.type !== "video") {
          return function () {};
        }
        if (!media.external) {
          setVideoSrc(media.src);
          return function () {};
        }
        // External placeholder videos (v.redd.it etc.) are fetched as a blob because Stash's CSP
        // only allows blob:/self media sources. v.redd.it allows cross-origin fetches.
        const cachedUrl = videoBlobCacheRef.current.get(media.src);
        if (cachedUrl) {
          setVideoSrc(cachedUrl);
          return function () {};
        }
        setVideoLoading(true);
        requestVideoBlob(media.src, true)
          .then(function (url) {
            if (cancelled) return;
            setVideoSrc(url);
            setVideoLoading(false);
          })
          .catch(function (err) {
            if (cancelled) return;
            setVideoError(errorMessage(err));
            setVideoLoading(false);
          });
        return function () {
          cancelled = true;
        };
      },
      [media, itemIndex, galleryIndex, requestVideoBlob]
    );

    React.useEffect(
      function () {
        const video = videoRef.current;
        if (!media || media.type !== "video" || !video || !videoSrc) return;
        video.loop = true;
        video.muted = false;
        video.load();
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
      [media, videoSrc, itemIndex, galleryIndex]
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
      { className: "gallery-mixed-player", ref: containerRef },
      h(
        "div",
        { className: "gallery-mixed-player-bar" },
        h(
          "div",
          { className: "gallery-mixed-player-status" },
          h("strong", null, "Gallery Player"),
          h("span", null, statusText),
          mediaText ? h("span", { className: "gallery-mixed-player-meta" }, mediaText) : null
        ),
        h(
          "div",
          { className: "gallery-mixed-player-controls" },
          h(Button, { size: "sm", variant: "secondary", onClick: goPrev, title: "Previous (Left arrow)" }, "Prev"),
          h(Button, { size: "sm", variant: "secondary", onClick: goNext, title: "Next (Right arrow)" }, "Next"),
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
            { size: "sm", variant: "secondary", onClick: prevGallery, disabled: galleryIndex <= 0 && itemIndex <= 0 },
            "Prev gallery"
          ),
          h(
            Button,
            { size: "sm", variant: "secondary", onClick: nextGallery, disabled: galleryIndex >= galleries.length - 1 },
            "Next gallery"
          ),
          h(
            "label",
            {
              className: "gallery-mixed-player-preload",
              title: "Number of upcoming galleries to preload (0 = off). Images are preloaded and external placeholder videos are cached.",
            },
            "Preload ",
            h("input", {
              type: "number",
              className: "gallery-mixed-player-preload-input",
              min: "0",
              step: "1",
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
              title: media && media.stashId ? "Open in Stash (Enter)" : "Open external media source (Enter)",
            },
            media && media.stashId ? "Open in Stash" : "Open source"
          ),
          h(
            Button,
            {
              size: "sm",
              variant: favorite ? "danger" : "secondary",
              onClick: toggleFavorite,
              disabled: actionBusy || !media || (!media.stashId && !(currentGallery && currentGallery.id != null)),
              title:
                media && media.stashId
                  ? "Add/remove Favorite tag (R)"
                  : "Toggle Favorite tag on this gallery now; copied to media when downloaded (R)",
            },
            favorite ? "♥ Favorite tag" : "♡ Add Favorite tag"
          ),
          h(
            Button,
            {
              size: "sm",
              variant: "secondary",
              onClick: incrementO,
              disabled: actionBusy || downloadBusy || !media || (!media.stashId && !redditPostUrl(currentGallery)),
              title:
                media && media.stashId
                  ? "Increase O Count by 1 (O)"
                  : "Download this post, refresh the gallery and increase O Count (O)",
            },
            "O +1" + (media && media.o_counter ? " (" + media.o_counter + ")" : "")
          ),
          h(Button, { size: "sm", variant: "secondary", onClick: toggleFullscreen, title: "Fullscreen (F)" }, "Fullscreen"),
          h(Button, { size: "sm", variant: "danger", onClick: exit, title: "Exit (Esc)" }, "Exit"),
          downloadMessage ? h("span", { className: "text-success small ml-1" }, downloadMessage) : null
        )
      ),
      error && h("div", { className: "gallery-mixed-player-error" }, error),
      actionError && h("div", { className: "gallery-mixed-player-error" }, actionError),
      loading && h("div", { className: "gallery-mixed-player-center" }, h(Spinner, { animation: "border" }), h("span", null, "Loading...")),
      !loading && finished && !error &&
        h(
          "div",
          { className: "gallery-mixed-player-center" },
          h("div", null, galleries.length ? "Finished all galleries." : "No galleries found."),
          h(Button, { variant: "primary", onClick: restart, className: "mt-2" }, "Restart")
        ),
      !loading && !finished && media &&
        h(
          "div",
          { className: "gallery-mixed-player-stage" },
          media.type === "image"
            ? h("img", {
                key: media.key,
                src: media.src,
                alt: media.title,
                className: "gallery-mixed-player-media",
              })
            : media.type === "embed"
              ? h("iframe", {
                  key: media.key,
                  src: media.src,
                  className: "gallery-mixed-player-media gallery-mixed-player-embed",
                  allow: "autoplay; fullscreen; encrypted-media",
                  allowFullScreen: true,
                  frameBorder: 0,
                })
              : media.external && videoError
                ? h(
                    "div",
                    { className: "gallery-mixed-player-center" },
                    h("div", null, "Could not load placeholder video: " + videoError),
                    h(Button, { variant: "primary", onClick: goNext, className: "mt-2" }, "Next")
                  )
                : h("video", {
                    key: media.key,
                    ref: videoRef,
                    src: videoSrc || undefined,
                    poster: media.poster,
                    className: "gallery-mixed-player-media",
                    playsInline: true,
                    autoPlay: true,
                    loop: true,
                    controls: true,
                    preload: "auto",
                    onPlay: function () {
                      setNeedsPlayClick(false);
                      sendClimaxHeartbeat("playing");
                    },
                    onPause: function () {
                      sendClimaxHeartbeat("paused");
                    },
                    onEnded: function () {
                      sendClimaxHeartbeat("paused");
                    },
                    onError: function () {
                      if (media.external) setVideoError("video playback failed");
                    },
                  }),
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
                "Click to play (unmuted)"
              )
            ),
          videoLoading &&
            h("div", { className: "gallery-mixed-player-loading-overlay" }, h(Spinner, { animation: "border" })),
          h("div", { className: "gallery-mixed-player-caption" }, media.title)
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
