(function () {
  "use strict";

  const PluginApi = window.PluginApi;
  if (!PluginApi) {
    console.error("[Reddit Stash Agent] PluginApi unavailable");
    return;
  }

  const PLUGIN_ID = "reddit-stash-agent";
  const ROUTE = "/plugin/reddit-stash-agent";
  // The in-app nav opens the page on a root URL with a query flag, so refreshing the browser
  // (F5) is served by Stash instead of returning 404 for a plugin-only route.
  const HOME_URL = "/?reddit-agent=1";
  const ACTIVE_POLL_MS = 3000;
  const IDLE_POLL_MS = 15000;

  const React = PluginApi.React;
  const h = React.createElement;
  const { Button, Card, Badge, Spinner, ProgressBar } = PluginApi.libraries.Bootstrap;
  const { gql, useMutation } = PluginApi.libraries.Apollo;
  const { useHistory } = PluginApi.libraries.ReactRouterDOM;

  const RUN_OPERATION = gql`
    mutation RedditStashAgentOperation($pluginId: ID!, $args: Map) {
      runPluginOperation(plugin_id: $pluginId, args: $args)
    }
  `;

  function formatDate(value) {
    if (!value) return "-";
    const date = new Date(value);
    return isNaN(date) ? value : date.toLocaleString();
  }

  function errorMessage(err) {
    if (err && err.graphQLErrors && err.graphQLErrors.length) {
      return err.graphQLErrors.map((e) => e.message).join("; ");
    }
    return err && err.message ? err.message : String(err);
  }

  const RESULT_VARIANTS = {
    success: "success",
    running: "info",
    failed: "danger",
    interrupted: "warning",
    cancelled: "secondary",
  };

  const DOWNLOAD_VARIANTS = {
    queued: "secondary",
    running: "info",
    success: "success",
    failed: "danger",
    interrupted: "warning",
  };

  const DOWNLOAD_ACTIVE = ["queued", "running"];

  // Warn this many days before the Reddit login cookie expires.
  const COOKIE_WARN_DAYS = 14;

  function cookieInfo(cookies, summary) {
    if (!cookies) return "-";
    if (!cookies.present) {
      return h("span", { className: "text-danger" }, "No reddit_session cookie in " + cookies.file);
    }

    let text = "session cookie (no expiry date)";
    let className = "";
    if (cookies.expires_at) {
      const days = cookies.days_left;
      if (cookies.expired) {
        text = "expired on " + formatDate(cookies.expires_at) + " – export fresh cookies";
        className = "text-danger font-weight-bold";
      } else {
        text = "valid until " + formatDate(cookies.expires_at) + " (" + days + (days === 1 ? " day" : " days") + ")";
        if (days < COOKIE_WARN_DAYS) className = "text-warning";
      }
    }

    const blocked = summary && summary.downloads_blocked > 0;
    return h(
      "span",
      null,
      h("span", { className: className }, text),
      blocked &&
        h("span", { className: "text-danger d-block" }, "Reddit blocked downloads in the last sync – the cookies may be invalid")
    );
  }

  function Row(props) {
    return h("div", { className: "reddit-stash-agent-row" }, h("span", null, props.label), h("span", null, props.children));
  }

  function stashLink(href, text) {
    return h(
      "a",
      { href: href, className: "reddit-stash-agent-link", target: "_blank", rel: "noreferrer" },
      text
    );
  }

  function DownloadJobDetails(props) {
    const job = props.job;
    if (!job) return null;

    const active = DOWNLOAD_ACTIVE.indexOf(job.status) !== -1;
    const result = job.result || {};
    const links = [];
    if (result.gallery_id) links.push(stashLink("/galleries/" + result.gallery_id, "Gallery #" + result.gallery_id));
    (result.scene_ids || []).forEach((id) => links.push(stashLink("/scenes/" + id, "Scene #" + id)));
    (result.image_ids || []).forEach((id) => links.push(stashLink("/images/" + id, "Image #" + id)));
    if (result.performer_id) links.push(stashLink("/performers/" + result.performer_id, "Performer #" + result.performer_id));

    return h(
      "div",
      { className: "reddit-stash-agent-job" },
      h(
        "div",
        { className: "reddit-stash-agent-job-head" },
        h(Badge, { variant: DOWNLOAD_VARIANTS[job.status] || "secondary" }, job.status),
        job.step_label && active
          ? h("span", { className: "ml-2" }, "Step " + job.step + "/" + job.step_count + ": " + job.step_label)
          : null,
        h("span", { className: "ml-2 text-muted reddit-stash-agent-job-url" }, job.url)
      ),
      active &&
        h(ProgressBar, {
          className: "mt-2",
          now: Math.round((job.progress || 0) * 100),
          animated: true,
          striped: true,
        }),
      job.status === "success" &&
        h(
          "div",
          { className: "mt-2" },
          h("div", { className: "font-weight-bold" }, result.title || job.url),
          h(
            "div",
            { className: "text-muted" },
            result.already_downloaded
              ? "Already in Stash - nothing was downloaded."
              : (result.files || 0) + " file(s) downloaded and imported."
          ),
          links.length ? h("div", { className: "mt-1" }, links) : null
        ),
      (job.status === "failed" || job.status === "interrupted") &&
        h(
          "div",
          { className: "text-danger mt-2" },
          (job.error_code ? "Download failed (" + job.error_code + "): " : "") + (job.error || job.status)
        ),
      h(
        "div",
        { className: "mt-2" },
        h(
          Button,
          { variant: "secondary", size: "sm", onClick: props.onToggleLog },
          props.showLog ? "Hide log" : "Show log"
        )
      ),
      props.showLog &&
        h("pre", { className: "reddit-stash-agent-log mt-2" }, (job.log || []).join("\n") || "(no log yet)")
    );
  }

  function RedditPerformerActions(props) {
    const performerId = props.performer && props.performer.id != null ? String(props.performer.id) : "";
    const [runOperation] = useMutation(RUN_OPERATION);
    const [busy, setBusy] = React.useState(false);
    const [message, setMessage] = React.useState(null);
    const [error, setError] = React.useState(null);

    if (!performerId) return null;

    async function act(mode) {
      setBusy(true);
      setMessage(null);
      setError(null);
      try {
        const result = await runOperation({
          variables: { pluginId: PLUGIN_ID, args: { mode: mode, performer_id: performerId } },
        });
        const data = result.data ? result.data.runPluginOperation : {};
        if (mode === "link_performer") {
          setMessage(
            "Linked: " +
              (data.scenes_linked || 0) +
              " scene(s), " +
              (data.images_linked || 0) +
              " image(s), " +
              (data.galleries_linked || 0) +
              " gallery(ies)."
          );
        } else {
          setMessage(
            "Unlinked: " +
              (data.scenes_unlinked || 0) +
              " scene(s), " +
              (data.images_unlinked || 0) +
              " image(s), " +
              (data.galleries_unlinked || 0) +
              " gallery(ies)."
          );
        }
      } catch (err) {
        setError(errorMessage(err));
      }
      setBusy(false);
    }

    return h(
      "div",
      { className: "reddit-stash-agent-performer-actions" },
      h("span", { className: "font-weight-bold" }, "Reddit downloads"),
      h(
        Button,
        {
          variant: "primary",
          size: "sm",
          disabled: busy,
          onClick: () => act("link_performer"),
          title: "Add this performer to Reddit-downloaded scenes, images and galleries matching their Reddit URLs",
        },
        "Link Reddit downloads"
      ),
      h(
        Button,
        {
          variant: "danger",
          size: "sm",
          disabled: busy,
          onClick: () => act("unlink_performer"),
          title: "Remove this performer from all Reddit-downloaded scenes, images and galleries",
        },
        "Unlink Reddit downloads"
      ),
      busy ? h(Spinner, { animation: "border", size: "sm" }) : null,
      message ? h("span", { className: "text-success small" }, message) : null,
      error ? h("span", { className: "text-danger small" }, error) : null
    );
  }

  function RedditStashAgentPage() {
    const [runOperation] = useMutation(RUN_OPERATION);
    const [status, setStatus] = React.useState(null);
    const [error, setError] = React.useState(null);
    const [busy, setBusy] = React.useState(false);
    const [logLines, setLogLines] = React.useState(null);
    // null = editor closed, otherwise the pasted cookie export
    const [cookieText, setCookieText] = React.useState(null);
    const [cookieMessage, setCookieMessage] = React.useState(null);
    // Single post download
    const [postUrl, setPostUrl] = React.useState("");
    const [postBusy, setPostBusy] = React.useState(false);
    const [downloadJob, setDownloadJob] = React.useState(null);
    const downloadJobRef = React.useRef(null);
    React.useEffect(
      function () {
        downloadJobRef.current = downloadJob;
      },
      [downloadJob]
    );
    const [downloadError, setDownloadError] = React.useState(null);
    const [showJobLog, setShowJobLog] = React.useState(false);
    const [recentDownloads, setRecentDownloads] = React.useState([]);
    // Subreddit and user sources
    const [sources, setSources] = React.useState([]);
    const [sourceInput, setSourceInput] = React.useState("");
    const [sourceBusy, setSourceBusy] = React.useState(false);
    const [sourceMessage, setSourceMessage] = React.useState(null);
    const [sourceError, setSourceError] = React.useState(null);
    const [clearBusy, setClearBusy] = React.useState(false);
    const [performerBusy, setPerformerBusy] = React.useState(false);
    const [performerMessage, setPerformerMessage] = React.useState(null);
    const [pruneBusy, setPruneBusy] = React.useState(false);
    const [pruneMessage, setPruneMessage] = React.useState(null);
    // Runtime options and subreddit weight presets
    const [options, setOptions] = React.useState({
      external_media_only: false,
      source_post_limit: 500,
      retention_max_posts: 500,
      retention_keep_ocount: 1,
    });
    const [optionsBusy, setOptionsBusy] = React.useState(false);
    const [optionsMessage, setOptionsMessage] = React.useState(null);
    const [weightsConfig, setWeightsConfig] = React.useState({
      active_preset: "Default",
      presets: { Default: {} },
    });
    const [weightsBusy, setWeightsBusy] = React.useState(false);
    const [weightsMessage, setWeightsMessage] = React.useState(null);
    const [weightSubreddit, setWeightSubreddit] = React.useState("");
    const [weightValue, setWeightValue] = React.useState("1");
    const [weightPresetName, setWeightPresetName] = React.useState("");

    const call = React.useCallback(
      async function (mode, extraArgs) {
        const args = Object.assign({ mode: mode }, extraArgs || {});
        const result = await runOperation({ variables: { pluginId: PLUGIN_ID, args: args } });
        return result.data ? result.data.runPluginOperation : null;
      },
      [runOperation]
    );

    const refresh = React.useCallback(
      async function () {
        let current = null;
        try {
          let downloads = null;
          try {
            const dashboard = await call("dashboard");
            if (dashboard && dashboard.status) {
              current = dashboard.status;
              downloads = dashboard.downloads || { downloads: [] };
            }
          } catch (dashboardErr) {
            // Older agent without /api/dashboard: fall back to separate calls.
          }
          if (!current) {
            current = await call("status");
            try {
              downloads = await call("download_status");
            } catch (downloadsErr) {
              // Keep the old list; the status call above already proved the agent is reachable.
            }
          }
          setStatus(current);
          if (downloads) setRecentDownloads((downloads && downloads.downloads) || []);
          setError(null);
          const last = current && current.last_download;
          if (last && last.id && !downloadJobRef.current) {
            call("download_status", { id: last.id })
              .then(function (job) {
                if (job && !downloadJobRef.current) {
                  downloadJobRef.current = job;
                  setDownloadJob(job);
                }
              })
              .catch(function () {});
          }
        } catch (err) {
          setStatus(null);
          setError(errorMessage(err));
        }
        return current;
      },
      [call]
    );

    const refreshJob = React.useCallback(
      async function (jobId) {
        try {
          const job = await call("download_status", { id: jobId });
          setDownloadJob(job);
          setDownloadError(null);
          if (job && DOWNLOAD_ACTIVE.indexOf(job.status) === -1) {
            await refresh();
          }
        } catch (err) {
          setDownloadError(errorMessage(err));
        }
      },
      [call, refresh]
    );

    async function startDownload() {
      const url = postUrl.trim();
      if (!url) return;
      setPostBusy(true);
      setDownloadError(null);
      setShowJobLog(false);
      try {
        const job = await call("download_post", { url: url, wait: false });
        setDownloadJob(job);
        try {
          const downloads = await call("download_status");
          setRecentDownloads((downloads && downloads.downloads) || []);
        } catch (listErr) {
          // The job was queued; the next poll refreshes the list.
        }
        setError(null);
      } catch (err) {
        setDownloadError(errorMessage(err));
      }
      setPostBusy(false);
    }

    async function showDownloadJob(jobId) {
      setShowJobLog(false);
      setDownloadError(null);
      await refreshJob(jobId);
    }

    async function clearDownloadHistory() {
      setClearBusy(true);
      try {
        await call("clear_downloads");
        setDownloadJob(null);
        setShowJobLog(false);
        setDownloadError(null);
        setRecentDownloads([]);
        setError(null);
        await refresh();
      } catch (err) {
        setError(errorMessage(err));
      }
      setClearBusy(false);
    }

    async function clearSyncLog() {
      setClearBusy(true);
      try {
        await call("clear_logs");
        setLogLines(null);
        setError(null);
        await refresh();
      } catch (err) {
        setError(errorMessage(err));
      }
      setClearBusy(false);
    }

    async function pruneOldPosts() {
      setPruneBusy(true);
      setPruneMessage(null);
      try {
        const result = await call("prune_posts");
        setPruneMessage(
          "Old-post cleanup: deleted " +
            ((result && result.posts_deleted) || 0) +
            " post(s), kept " +
            ((result && result.posts_kept_marked) || 0) +
            " marked old post(s)."
        );
        setError(null);
        await refreshDownloadList();
        await refresh();
      } catch (err) {
        setError(errorMessage(err));
      }
      setPruneBusy(false);
    }

    async function unlinkAllPerformers() {
      if (
        !window.confirm(
          "Remove all performers from Reddit-downloaded scenes, images and galleries? The downloaded files stay in Stash."
        )
      ) {
        return;
      }
      setPerformerBusy(true);
      setPerformerMessage(null);
      try {
        const result = await call("unlink_performer", { all: true });
        setPerformerMessage(
          "Unlinked " +
            ((result && result.links_removed) || 0) +
            " performer link(s) from " +
            ((result && result.objects_unlinked) || 0) +
            " item(s)."
        );
        setError(null);
        await refresh();
      } catch (err) {
        setError(errorMessage(err));
      }
      setPerformerBusy(false);
    }

    const refreshSources = React.useCallback(
      async function () {
        try {
          const result = await call("sources");
          setSources((result && result.sources) || []);
        } catch (err) {
          // Status refresh reports connection problems.
        }
      },
      [call]
    );

    async function refreshDownloadList() {
      try {
        const downloads = await call("download_status");
        setRecentDownloads((downloads && downloads.downloads) || []);
      } catch (err) {
        // Keep the existing list.
      }
    }

    const refreshRuntimeSettings = React.useCallback(
      async function () {
        try {
          const [loadedOptions, loadedWeights] = await Promise.all([call("options"), call("weights")]);
          if (loadedOptions) setOptions(loadedOptions);
          if (loadedWeights) setWeightsConfig(loadedWeights);
        } catch (err) {
          // Status refresh reports connection problems.
        }
      },
      [call]
    );

    async function saveOptions() {
      setOptionsBusy(true);
      setOptionsMessage(null);
      try {
        const payload = {
          external_media_only: !!options.external_media_only,
          source_post_limit: Math.max(1, Number(options.source_post_limit) || 500),
          retention_max_posts: Math.max(0, Number(options.retention_max_posts) || 0),
          retention_keep_ocount: Math.max(0, Number(options.retention_keep_ocount) || 0),
        };
        const saved = await call("save_options", { options: payload });
        setOptions(saved || payload);
        setOptionsMessage("Settings saved.");
        setError(null);
        await refresh();
      } catch (err) {
        setError(errorMessage(err));
      }
      setOptionsBusy(false);
    }

    function cloneWeightsConfig() {
      return JSON.parse(JSON.stringify(weightsConfig));
    }

    async function persistWeights(next, message) {
      setWeightsBusy(true);
      setWeightsMessage(null);
      try {
        const saved = await call("save_weights", { config: next });
        setWeightsConfig(saved || next);
        setWeightsMessage(message || "Weights saved.");
        setError(null);
      } catch (err) {
        setError(errorMessage(err));
      }
      setWeightsBusy(false);
    }

    function activePresetName() {
      return (weightsConfig && weightsConfig.active_preset) || "Default";
    }

    function activeWeights() {
      const presets = (weightsConfig && weightsConfig.presets) || {};
      return presets[activePresetName()] || {};
    }

    function setSubredditWeight() {
      let name = weightSubreddit.trim();
      if (!name) return;
      name = name.replace(/^https?:\/\/[^/]*reddit\.com\//i, "").replace(/^\/+/, "").replace(/^r\//i, "");
      name = name.split("/")[0].trim().toLowerCase();
      const value = Number(weightValue);
      if (!name || !isFinite(value) || value < 0) {
        setError("Enter a subreddit and a weight of 0 or higher");
        return;
      }
      const next = cloneWeightsConfig();
      next.presets[next.active_preset] = Object.assign({}, next.presets[next.active_preset] || {}, {
        [name]: value,
      });
      setWeightSubreddit("");
      persistWeights(next, "Set r/" + name + " weight to " + value + ".");
    }

    function removeSubredditWeight(name) {
      const next = cloneWeightsConfig();
      const preset = Object.assign({}, next.presets[next.active_preset] || {});
      delete preset[name];
      next.presets[next.active_preset] = preset;
      persistWeights(next, "Removed r/" + name + " weight.");
    }

    function selectWeightPreset(name) {
      const next = cloneWeightsConfig();
      next.active_preset = name;
      persistWeights(next, "Active weight preset: " + name + ".");
    }

    function duplicateWeightPreset() {
      const name = weightPresetName.trim();
      if (!name) {
        setError("Enter a name for the new preset");
        return;
      }
      if (weightsConfig.presets && Object.prototype.hasOwnProperty.call(weightsConfig.presets, name)) {
        setError("A preset with that name already exists");
        return;
      }
      const next = cloneWeightsConfig();
      next.presets[name] = Object.assign({}, activeWeights());
      next.active_preset = name;
      setWeightPresetName("");
      persistWeights(next, "Saved current weights as preset '" + name + "'.");
    }

    function deleteWeightPreset() {
      const current = activePresetName();
      const names = Object.keys(weightsConfig.presets || {});
      if (names.length <= 1) {
        setError("At least one weight preset must remain");
        return;
      }
      if (!window.confirm("Delete weight preset '" + current + "'?")) return;
      const next = cloneWeightsConfig();
      delete next.presets[current];
      next.active_preset = Object.keys(next.presets)[0] || "Default";
      persistWeights(next, "Deleted preset '" + current + "'. Active preset: " + next.active_preset + ".");
    }

    async function checkSources(showMessage) {
      const checked = await call("check_sources");
      const scanned = (checked && checked.sources_scanned) || 0;
      const failed = (checked && checked.sources_failed) || 0;
      const postsNew = (checked && checked.posts_new) || 0;
      const queued = (checked && checked.queued) || 0;
      setSourceMessage(
        "Checked " +
          scanned +
          " source(s)" +
          (failed ? " (" + failed + " failed)" : "") +
          ": " +
          postsNew +
          " new post(s), " +
          (checked && checked.external_media_only
            ? "external media only is on - placeholders updated, nothing downloaded."
            : checked && checked.sync_started
              ? "bulk sync started for " + queued + " post(s)."
              : queued + " queued for download.")
      );
      await refreshSources();
      await refreshDownloadList();
      await refresh();
    }

    async function addSource() {
      const url = sourceInput.trim();
      if (!url) return;
      setSourceBusy(true);
      setSourceError(null);
      setSourceMessage(null);
      try {
        const result = await call("add_source", { url: url });
        setSourceInput("");
        const source = result && result.source;
        const label = (source && source.label) || url;
        await refreshSources();
        if (result && result.already_exists) {
          setSourceMessage(label + " is already in the list. Checking sources...");
        } else {
          setSourceMessage("Added " + label + ". Checking sources...");
        }
        await checkSources(true);
      } catch (err) {
        setSourceError(errorMessage(err));
      }
      setSourceBusy(false);
    }

    async function removeSource(sourceId, label) {
      setSourceBusy(true);
      setSourceError(null);
      setSourceMessage(null);
      try {
        await call("remove_source", { id: sourceId });
        setSourceMessage("Removed " + label + ".");
        await refreshSources();
      } catch (err) {
        setSourceError(errorMessage(err));
      }
      setSourceBusy(false);
    }

    async function checkSourcesClicked() {
      setSourceBusy(true);
      setSourceError(null);
      setSourceMessage(null);
      try {
        await checkSources(true);
      } catch (err) {
        setSourceError(errorMessage(err));
      }
      setSourceBusy(false);
    }

    async function action(mode) {
      setBusy(true);
      try {
        await call(mode);
        setError(null);
      } catch (err) {
        setError(errorMessage(err));
      }
      await refresh();
      setBusy(false);
    }

    async function saveCookies() {
      setBusy(true);
      setCookieMessage(null);
      try {
        const result = await call("set_cookies", { cookies: cookieText });
        setCookieText(null);
        setCookieMessage(
          "Cookies saved" + (result && result.expires_at ? ", valid until " + formatDate(result.expires_at) : "") + "."
        );
        setError(null);
      } catch (err) {
        setCookieMessage(null);
        setError("Cookies not saved: " + errorMessage(err));
      }
      await refresh();
      setBusy(false);
    }

    async function toggleLog() {
      if (logLines) {
        setLogLines(null);
        return;
      }
      try {
        const result = await call("logs");
        setLogLines((result && result.lines) || []);
      } catch (err) {
        setError(errorMessage(err));
      }
    }

    React.useEffect(
      function () {
        let cancelled = false;
        let timer = null;
        async function tick() {
          if (cancelled) return;
          let current = null;
          if (!document.hidden) current = await refresh();
          if (cancelled) return;
          const active = !!(current && current.running);
          const delay = document.hidden ? IDLE_POLL_MS : active ? ACTIVE_POLL_MS : IDLE_POLL_MS;
          timer = setTimeout(tick, delay);
        }
        function onVisibility() {
          if (!document.hidden) {
            if (timer) clearTimeout(timer);
            tick();
          }
        }
        refreshSources();
        refreshRuntimeSettings();
        tick();
        document.addEventListener("visibilitychange", onVisibility);
        return function () {
          cancelled = true;
          if (timer) clearTimeout(timer);
          document.removeEventListener("visibilitychange", onVisibility);
        };
      },
      [refresh, refreshSources, refreshRuntimeSettings]
    );

    // Poll the running post download faster than the general status.
    const activeJobId =
      downloadJob && DOWNLOAD_ACTIVE.indexOf(downloadJob.status) !== -1 ? downloadJob.id : null;
    React.useEffect(
      function () {
        if (!activeJobId) return undefined;
        const timer = setInterval(function () {
          if (!document.hidden) refreshJob(activeJobId);
        }, 2000);
        return function () {
          clearInterval(timer);
        };
      },
      [activeJobId, refreshJob]
    );

    const online = status !== null;
    const running = online && status.running;
    const scheduler = (online && status.scheduler) || {};
    const summary = (online && status.summary) || {};

    const downloadCard = h(
      Card,
      { className: "mb-3" },
      h(
        Card.Body,
        null,
        h(
          "div",
          { className: "reddit-stash-agent-card-head mb-2" },
          h("h5", { className: "mb-0" }, "Download Reddit post"),
          h(
            Button,
            {
              variant: "secondary",
              size: "sm",
              disabled: !online || busy || clearBusy || (!downloadJob && recentDownloads.length === 0),
              onClick: clearDownloadHistory,
              title: "Clear the recent downloads list and job logs (downloaded files stay in Stash)",
            },
            "Clear history"
          )
        ),
        h(
          "p",
          { className: "text-muted mb-2" },
          "Paste a Reddit post link (image, video or gallery). The post is downloaded with your Reddit cookies, " +
            "imported into Stash and linked to the matching performer."
        ),
        h(
          "div",
          { className: "reddit-stash-agent-download-form" },
          h("input", {
            type: "text",
            className: "form-control text-input",
            placeholder: "https://www.reddit.com/r/.../comments/...",
            spellCheck: false,
            value: postUrl,
            disabled: postBusy,
            onChange: (event) => setPostUrl(event.target.value),
            onKeyDown: (event) => {
              if (event.key === "Enter" && online && !postBusy && postUrl.trim()) startDownload();
            },
          }),
          h(
            Button,
            {
              variant: "primary",
              disabled: !online || postBusy || !postUrl.trim(),
              onClick: startDownload,
            },
            postBusy ? "Queuing..." : "Download"
          )
        ),
        downloadError && h("div", { className: "text-danger mt-2" }, downloadError),
        downloadJob &&
          h(
            "div",
            { className: "mt-3" },
            h(
              "div",
              { className: "text-muted small mb-1" },
              "Last requested post" + (downloadJob.id ? " (" + downloadJob.id + ")" : "")
            ),
            h(DownloadJobDetails, {
              job: downloadJob,
              showLog: showJobLog,
              onToggleLog: () => setShowJobLog(!showJobLog),
            })
          ),
        recentDownloads.length > 0 &&
          h(
            "div",
            { className: "mt-3" },
            h("div", { className: "text-muted small mb-1" }, "Recent downloads"),
            recentDownloads.slice(0, 8).map(function (job) {
              const result = job.result || {};
              return h(
                "div",
                { key: job.id, className: "reddit-stash-agent-recent" },
                h(Badge, { variant: DOWNLOAD_VARIANTS[job.status] || "secondary" }, job.status),
                h(
                  "span",
                  { className: "reddit-stash-agent-recent-title", title: job.error || result.title || job.url },
                  result.title || job.url
                ),
                h("span", { className: "text-muted small" }, formatDate(job.finished_at || job.created_at)),
                h(
                  Button,
                  { variant: "link", size: "sm", className: "p-0", onClick: () => showDownloadJob(job.id) },
                  "Details"
                )
              );
            })
          )
      )
    );

    const sourcesCard = h(
      Card,
      { className: "mb-3" },
      h(
        Card.Body,
        null,
        h("h5", { className: "mb-2" }, "Subreddits and users"),
        h(
          "p",
          { className: "text-muted mb-2" },
          "Add subreddits (r/name), users (u/name) or multireddits (m/owner/name) to download their latest posts. " +
            "Adding a source checks all your sources and queues new posts automatically; Start sync also scans them."
        ),
        h(
          "div",
          { className: "reddit-stash-agent-download-form" },
          h("input", {
            type: "text",
            className: "form-control text-input",
            placeholder: "r/subreddit, u/username, m/owner/multireddit (or Reddit URL)",
            spellCheck: false,
            value: sourceInput,
            disabled: sourceBusy,
            onChange: (event) => setSourceInput(event.target.value),
            onKeyDown: (event) => {
              if (event.key === "Enter" && online && !sourceBusy && sourceInput.trim()) addSource();
            },
          }),
          h(
            Button,
            {
              variant: "primary",
              disabled: !online || sourceBusy || !sourceInput.trim(),
              onClick: addSource,
            },
            sourceBusy ? "Working..." : "Add"
          ),
          h(
            Button,
            {
              variant: "secondary",
              disabled: !online || sourceBusy || sources.length === 0,
              onClick: checkSourcesClicked,
              title: "Fetch the latest posts of your sources and queue new ones",
            },
            "Check sources"
          )
        ),
        sourceError && h("div", { className: "text-danger mt-2" }, sourceError),
        sourceMessage && h("div", { className: "text-success mt-2" }, sourceMessage),
        sources.length > 0
          ? h(
              "div",
              { className: "mt-3" },
              sources.map(function (source) {
                return h(
                  "div",
                  { key: source.id, className: "reddit-stash-agent-source" },
                  h("span", { className: "font-weight-bold" }, source.label),
                  h(
                    "span",
                    { className: "text-muted small reddit-stash-agent-source-meta" },
                    source.last_scan ? "last checked " + formatDate(source.last_scan) : "not checked yet"
                  ),
                  h(
                    Button,
                    {
                      variant: "link",
                      size: "sm",
                      className: "p-0 text-danger",
                      disabled: sourceBusy,
                      onClick: () => removeSource(source.id, source.label),
                    },
                    "Remove"
                  )
                );
              })
            )
          : h("div", { className: "text-muted small mt-2" }, "No subreddits or users added yet.")
      )
    );

    const presetNames = Object.keys((weightsConfig && weightsConfig.presets) || {});
    const currentPreset = activePresetName();
    const currentWeights = activeWeights();
    const weightEntries = Object.keys(currentWeights).sort();

    const weightsCard = h(
      Card,
      { className: "mb-3" },
      h(
        Card.Body,
        null,
        h("h5", { className: "mb-2" }, "Subreddit weights"),
        h(
          "p",
          { className: "text-muted mb-2" },
          "Weights apply when scanning multireddit sources: 1 = normal, 2 = about twice as many posts, " +
            "0.5 = half, 0 = hide. Scans still end with your configured post limit."
        ),
        h(
          "div",
          { className: "reddit-stash-agent-download-form mb-2" },
          h(
            "select",
            {
              className: "form-control text-input",
              value: currentPreset,
              disabled: weightsBusy,
              title: "Active weight preset",
              onChange: (event) => selectWeightPreset(event.target.value),
            },
            presetNames.map(function (name) {
              return h("option", { key: name, value: name }, name);
            })
          ),
          h(
            Button,
            {
              variant: "danger",
              size: "sm",
              disabled: weightsBusy || presetNames.length <= 1,
              onClick: deleteWeightPreset,
              title: "Delete the active weight preset",
            },
            "Delete preset"
          )
        ),
        h(
          "div",
          { className: "reddit-stash-agent-download-form mb-2" },
          h("input", {
            type: "text",
            className: "form-control text-input",
            placeholder: "New preset name",
            spellCheck: false,
            value: weightPresetName,
            disabled: weightsBusy,
            onChange: (event) => setWeightPresetName(event.target.value),
          }),
          h(
            Button,
            {
              variant: "secondary",
              disabled: weightsBusy || !weightPresetName.trim(),
              onClick: duplicateWeightPreset,
              title: "Copy the current weights into a new preset and make it active",
            },
            "Save current as preset"
          )
        ),
        h(
          "div",
          { className: "reddit-stash-agent-download-form mb-2" },
          h("input", {
            type: "text",
            className: "form-control text-input",
            placeholder: "r/subreddit",
            spellCheck: false,
            value: weightSubreddit,
            disabled: weightsBusy,
            onChange: (event) => setWeightSubreddit(event.target.value),
            onKeyDown: (event) => {
              if (event.key === "Enter") setSubredditWeight();
            },
          }),
          h("input", {
            type: "number",
            className: "form-control text-input reddit-stash-agent-weight-input",
            min: "0",
            step: "0.1",
            title: "Weight multiplier",
            value: weightValue,
            disabled: weightsBusy,
            onChange: (event) => setWeightValue(event.target.value),
            onKeyDown: (event) => {
              if (event.key === "Enter") setSubredditWeight();
            },
          }),
          h(
            Button,
            {
              variant: "primary",
              disabled: weightsBusy || !weightSubreddit.trim(),
              onClick: setSubredditWeight,
            },
            "Set weight"
          )
        ),
        weightsMessage && h("div", { className: "text-success mt-2" }, weightsMessage),
        weightEntries.length > 0
          ? h(
              "div",
              { className: "mt-2" },
              weightEntries.map(function (name) {
                return h(
                  "div",
                  { key: name, className: "reddit-stash-agent-source" },
                  h("span", { className: "font-weight-bold" }, "r/" + name),
                  h("span", { className: "text-muted small reddit-stash-agent-source-meta" }, "weight " + currentWeights[name]),
                  h(
                    Button,
                    {
                      variant: "link",
                      size: "sm",
                      className: "p-0 text-danger",
                      disabled: weightsBusy,
                      onClick: () => removeSubredditWeight(name),
                    },
                    "Remove"
                  )
                );
              })
            )
          : h(
              "div",
              { className: "text-muted small mt-2" },
              "No subreddit weights in this preset (all subreddits weighted 1)."
            )
      )
    );

    const optionsCard = h(
      Card,
      { className: "mb-3" },
      h(
        Card.Body,
        null,
        h("h5", { className: "mb-2" }, "Automation and retention"),
        h(
          "div",
          { className: "form-check mb-1" },
          h("input", {
            type: "checkbox",
            className: "form-check-input",
            id: "reddit-stash-agent-external-only",
            checked: !!options.external_media_only,
            disabled: optionsBusy,
            onChange: (event) =>
              setOptions(Object.assign({}, options, { external_media_only: event.target.checked })),
          }),
          h("label", { className: "form-check-label", htmlFor: "reddit-stash-agent-external-only" }, "External media only")
        ),
        h(
          "div",
          { className: "text-muted small mb-2" },
          "Source scans only create placeholder galleries with external media; nothing is auto-downloaded. " +
            "Use the Download media button in Gallery Mixed Player or paste a post URL above to download manually."
        ),
        h(
          "div",
          { className: "reddit-stash-agent-options-grid mb-2" },
          h(
            "label",
            null,
            "Newest posts kept",
            h("input", {
              type: "number",
              className: "form-control text-input",
              min: "0",
              value: options.retention_max_posts,
              disabled: optionsBusy,
              onChange: (event) =>
                setOptions(Object.assign({}, options, { retention_max_posts: event.target.value })),
            })
          ),
          h(
            "label",
            null,
            "Keep older if O Count >=",
            h("input", {
              type: "number",
              className: "form-control text-input",
              min: "0",
              value: options.retention_keep_ocount,
              disabled: optionsBusy,
              onChange: (event) =>
                setOptions(Object.assign({}, options, { retention_keep_ocount: event.target.value })),
            })
          ),
          h(
            "label",
            null,
            "Posts scanned per source",
            h("input", {
              type: "number",
              className: "form-control text-input",
              min: "1",
              value: options.source_post_limit,
              disabled: optionsBusy,
              onChange: (event) =>
                setOptions(Object.assign({}, options, { source_post_limit: event.target.value })),
            })
          )
        ),
        h(
          "div",
          { className: "mt-2" },
          h(
            Button,
            { variant: "primary", disabled: !online || optionsBusy, onClick: saveOptions },
            optionsBusy ? "Saving..." : "Save settings"
          ),
          optionsMessage && h("span", { className: "text-success ml-2" }, optionsMessage)
        )
      )
    );

    return h(
      "div",
      { className: "reddit-stash-agent-page" },
      h("h2", null, "Reddit Stash Agent"),
      downloadCard,
      sourcesCard,
      weightsCard,
      optionsCard,
      h(
        Card,
        { className: "mb-3" },
        h(
          Card.Body,
          null,
          h(
            "div",
            { className: "mb-3" },
            h(Badge, { variant: online ? "success" : "danger" }, online ? "Online" : "Offline"),
            online && status.version ? h("span", { className: "ml-2 text-muted" }, "v" + status.version) : null,
            busy ? h(Spinner, { animation: "border", size: "sm", className: "ml-2" }) : null
          ),
          online &&
            h(
              React.Fragment,
              null,
              running &&
                h(
                  "div",
                  { className: "mb-3" },
                  h("div", null, "Step " + status.step + "/" + status.step_count + ": " + (status.step_label || "")),
                  h(ProgressBar, { now: Math.round((status.progress || 0) * 100), animated: true, striped: true })
                ),
              h(
                Row,
                { label: "Last result" },
                h(Badge, { variant: RESULT_VARIANTS[status.last_result] || "secondary" }, status.last_result || "never")
              ),
              h(Row, { label: "Trigger" }, status.last_trigger || "-"),
              h(Row, { label: "Started" }, formatDate(status.last_started_at)),
              h(Row, { label: "Finished" }, formatDate(status.last_finished_at)),
              status.last_error && h(Row, { label: "Error" }, h("span", { className: "text-danger" }, status.last_error)),
              Object.keys(summary).length > 0 &&
                h(
                  Row,
                  { label: "Summary" },
                  Object.keys(summary)
                    .map((key) => key + ": " + summary[key])
                    .join(", ")
                ),
              h("hr"),
              h(Row, { label: "Automatic sync" }, scheduler.enabled ? "every " + scheduler.interval_hours + " h" : "off"),
              h(Row, { label: "Next run" }, formatDate(scheduler.next_run_at)),
              h("hr"),
              h(Row, { label: "Reddit cookies" }, cookieInfo(status.reddit_cookies, summary)),
              cookieText === null
                ? h(
                    "div",
                    { className: "mt-2" },
                    h(
                      Button,
                      { variant: "secondary", size: "sm", disabled: busy, onClick: () => setCookieText("") },
                      "Update cookies"
                    ),
                    cookieMessage && h("span", { className: "text-success ml-2" }, cookieMessage)
                  )
                : h(
                    "div",
                    { className: "reddit-stash-agent-cookies mt-2" },
                    h(
                      "p",
                      { className: "text-muted mb-2" },
                      "Log in on reddit.com in your browser, open the Cookie-Editor extension there, choose Export \u2192 JSON " +
                        "(or Netscape) and paste the result here. Only the reddit.com cookies are stored, on the agent."
                    ),
                    h("textarea", {
                      className: "form-control text-input",
                      rows: 6,
                      spellCheck: false,
                      placeholder: '[{"domain": ".reddit.com", "name": "reddit_session", "value": "...", ...}]',
                      value: cookieText,
                      onChange: (event) => setCookieText(event.target.value),
                    }),
                    h(
                      "div",
                      { className: "mt-2" },
                      h(
                        Button,
                        { variant: "primary", size: "sm", disabled: busy || !cookieText.trim(), onClick: saveCookies },
                        "Save cookies"
                      ),
                      h(
                        Button,
                        { variant: "secondary", size: "sm", className: "ml-2", disabled: busy, onClick: () => setCookieText(null) },
                        "Cancel"
                      )
                    )
                  )
            ),
          error && h("div", { className: "text-danger mt-3" }, error)
        )
      ),
      h(
        "div",
        { className: "reddit-stash-agent-actions" },
        h(
          Button,
          { variant: "success", disabled: !online || busy || running, onClick: () => action("start") },
          running ? "Sync running" : "Start sync"
        ),
        running && h(Button, { variant: "danger", disabled: busy, onClick: () => action("cancel") }, "Cancel"),
        h(Button, { variant: "secondary", disabled: busy, onClick: refresh }, "Refresh"),
        h(
          Button,
          { variant: "secondary", disabled: !online || busy, onClick: () => action("config"), title: "Send the plugin settings to the agent" },
          "Apply scheduler settings"
        ),
        h(Button, { variant: "secondary", disabled: !online, onClick: toggleLog }, logLines ? "Hide log" : "Show log"),
        h(
          Button,
          {
            variant: "secondary",
            disabled: !online || busy || clearBusy || running,
            onClick: clearSyncLog,
            title: "Delete the stored sync run logs",
          },
          "Clear log"
        ),
        h(
          Button,
          {
            variant: "danger",
            disabled: !online || busy || clearBusy || performerBusy || running,
            onClick: unlinkAllPerformers,
            title: "Remove all performers from Reddit-downloaded scenes, images and galleries",
          },
          "Unlink all performers"
        ),
        h(
          Button,
          {
            variant: "secondary",
            disabled: !online || busy || clearBusy || performerBusy || pruneBusy || running,
            onClick: pruneOldPosts,
            title: "Delete Reddit posts older than the newest 500 unless marked with Stash O Count >= 1",
          },
          pruneBusy ? "Pruning..." : "Prune old posts"
        )
      ),
      performerMessage && h("div", { className: "text-success mt-2" }, performerMessage),
      pruneMessage && h("div", { className: "text-success mt-2" }, pruneMessage),
      logLines && h("pre", { className: "reddit-stash-agent-log mt-3" }, logLines.join("\n") || "(empty)")
    );
  }

  function RedditAgentNavItem() {
    return h(
      "div",
      { className: "col-4 col-sm-3 col-md-2 col-lg-auto nav-link", id: "reddit-stash-agent-nav-container" },
      h(
        "a",
        {
          href: HOME_URL,
          title: "Reddit Agent",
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
            d: "M370.7 133.3C339.5 102.1 297 84.6 252.9 84.6c-73.8 0-136.5 48.1-158.3 114.7L48 183.8C75.7 95.8 157.9 32 252.9 32c58.1 0 113.8 23.1 154.9 64.2L448 56v120H328l42.7-42.7zM141.3 378.7c31.2 31.2 73.7 48.7 117.8 48.7 73.8 0 136.5-48.1 158.3-114.7L464 328.2C436.3 416.2 354.1 480 259.1 480c-58.1 0-113.8-23.1-154.9-64.2L64 456V336h120l-42.7 42.7z",
          })
        ),
        h("span", null, "Reddit Agent")
      )
    );
  }

  // patch.before is the reliable hook for MainNavBar.MenuItems: other plugins on
  // this Stash version use it because the after-hook does not receive the children.
  try {
    PluginApi.patch.before("MainNavBar.MenuItems", function (props) {
      try {
        if (!props) return [props];
        const children = React.Children.toArray(props.children);
        if (children.some((child) => child && child.type === RedditAgentNavItem)) return [props];
        children.push(h(RedditAgentNavItem, { key: "reddit-stash-agent-nav" }));
        return [Object.assign({}, props, { children: children })];
      } catch (err) {
        console.warn("[Reddit Stash Agent] nav registration failed:", err);
        return [props];
      }
    });
  } catch (err) {
    console.warn("[Reddit Stash Agent] MainNavBar patch failed:", err);
  }

  PluginApi.register.route(ROUTE, RedditStashAgentPage);
  PluginApi.register.route("/plugins/reddit-stash-agent", RedditStashAgentPage);

  try {
    PluginApi.patch.after("FrontPage", function () {
      const result = arguments[arguments.length - 1];
      try {
        const params = new URLSearchParams(window.location.search);
        if (params.get("reddit-agent") === "1") {
          return h(RedditStashAgentPage);
        }
      } catch (err) {
        // Fall back to the normal front page.
      }
      return result;
    });
  } catch (err) {
    console.warn("[Reddit Stash Agent] FrontPage patch failed:", err);
  }

  try {
    PluginApi.patch.after("PerformerPage", function (props) {
      const result = arguments[arguments.length - 1];
      if (!props || !props.performer) return result;
      return h(
        React.Fragment,
        null,
        result,
        h(RedditPerformerActions, { key: "reddit-performer-actions", performer: props.performer })
      );
    });
  } catch (err) {
    console.warn("[Reddit Stash Agent] PerformerPage patch failed:", err);
  }
})();
