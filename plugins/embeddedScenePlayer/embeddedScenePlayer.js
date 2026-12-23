"use strict";
function urlEmbeddable(url, embeddable) {
    return embeddable.some((u) => String(url).indexOf(u) !== -1);
}
function parseEmbeddableURLs(urls) {
    if (!urls) return [];
    if (Array.isArray(urls)) return urls;
    try {
        const ret = JSON.parse(urls);
        if (!Array.isArray(ret)) {
            return [];
        }
        return ret;
    } catch (e) {
        return [];
    }
}
(function () {
    const PluginApi = window.PluginApi;
    if (!PluginApi) return;
    const React = PluginApi.React;

    // Only file-less scenes need the configuration lookup and embeddable URL check. Ordinary
    // file-backed scenes return Original directly without subscribing to configuration or
    // re-rendering on configuration updates.
    function EmbeddedScenePlayer(props) {
        const Original = props.Original;
        const originalProps = Object.assign({}, props);
        delete originalProps.Original;
        const scene = props.scene;
        const { data, error, loading } = PluginApi.utils.StashService.useConfiguration();
        const embeddableURLsString =
            data &&
            data.configuration &&
            data.configuration.plugins &&
            data.configuration.plugins.embeddedScenePlayer
                ? data.configuration.plugins.embeddedScenePlayer.urls
                : "";
        const embeddableURLs = React.useMemo(() => parseEmbeddableURLs(embeddableURLsString), [embeddableURLsString]);
        const sceneUrls = scene.urls || [];
        const embeddableURL = React.useMemo(
            () => sceneUrls.find((u) => urlEmbeddable(u, embeddableURLs)),
            [sceneUrls, embeddableURLs]
        );
        if (loading || error) {
            return React.createElement(React.Fragment, null);
        }
        if (embeddableURL) {
            return React.createElement("div", { className: "scene-player-embedded-container" },
                React.createElement("iframe", { className: "scene-player-embedded", src: embeddableURL, allowFullScreen: true }));
        }
        return React.createElement(Original, originalProps);
    }

    PluginApi.patch.instead("ScenePlayer", function (props, _, Original) {
        const scene = props.scene;
        if (scene && scene.files && scene.files.length > 0) {
            // Use default player directly; no hooks or configuration work.
            return React.createElement(Original, { ...props });
        }
        return React.createElement(EmbeddedScenePlayer, { ...props, Original });
    });
})();
