import time

from app.commands import (
    download,
    gallery_sync,
    import_reddit,
    link_reddit_performers,
    reconcile_reddit_files,
    retention,
    rss_scan,
    source_scan,
    sync_reddit_sources,
)

RSS_STEP = ("RSS scan", rss_scan.run)
SOURCE_SCAN_STEP = ("Scan Reddit sources", source_scan.run)

STEPS = [
    ("Sync Reddit performer sources", sync_reddit_sources.run),
    SOURCE_SCAN_STEP,
    ("Download", download.run),
    ("Import into Stash", import_reddit.run),
    ("Reconcile Reddit image files", reconcile_reddit_files.run),
    ("Sync galleries", gallery_sync.run),
    ("Link performers", link_reddit_performers.run),
    ("Prune old Reddit posts", retention.run),
]


def steps(config):
    """Pipeline steps. Reddit shut down its RSS feeds (November 2026), so posts are discovered
    with the gallery-dl listing scan; the old RSS scan only runs when reddit.rss_scan is enabled."""
    if config.get("reddit", {}).get("rss_scan"):
        return STEPS[:2] + [RSS_STEP] + STEPS[2:]
    return list(STEPS)


def run(config, on_step=None):
    """Run the whole pipeline. on_step(index, label, summary) is called before each step."""
    pipeline = steps(config)
    print("=== Reddit Stash sync started ===", flush=True)
    start = time.time()
    summary = {}

    for index, (label, command) in enumerate(pipeline, start=1):
        if on_step:
            on_step(index, label, summary)

        print(f"\n--- {index}/{len(pipeline)} {label} ---", flush=True)
        summary.update(command(config) or {})

    summary["duration_seconds"] = round(time.time() - start, 1)
    print(f"\n=== Sync finished in {summary['duration_seconds']} s ===", flush=True)
    print("Summary: " + ", ".join(f"{key}={value}" for key, value in summary.items()), flush=True)
    return summary
