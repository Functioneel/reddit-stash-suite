import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed

from app.database.database import SessionLocal
from app.database.models import DownloadedFile, RedditPost
from app.providers.reddit.rss import gallery_dl_cookie_file
from app.settings import DATA_DIR

GALLERY_DL_TIMEOUT = 15 * 60
GALLERY_DL_CONFIG = "/config/gallery-dl.conf"

GALLERY_DL_COOKIES = os.path.join(DATA_DIR, "gallery-dl-cookies.txt")

# Reddit refuses the request itself (IP block, rate limit, expired cookies). Not the post's fault:
# do not count it as an attempt, and stop the step when it keeps happening.
BLOCK_MARKERS = ("blocked by network security", "too many requests", "403 forbidden", "429")
MAX_CONSECUTIVE_BLOCKS = 3
# Permanent gallery-dl failures: retrying the same post cannot succeed without user action.
PERMANENT_MARKERS = (
    "notfounderror",
    "404 not found",
    "http error 404",
    "not found",
    "has been deleted",
    "deleted by",
    "no results",
    "unsupported url",
)

# "{id} {num} {filename}": the post ID first (the import matches files to posts by it), then the
# position inside a gallery post, so Stash shows gallery images in Reddit's order. Single-media posts
# have num 0 and keep "{id} {filename}".
FILENAME_FORMAT = "{id}{num:? //>02} {filename}.{extension}"

# A post can link to a whole profile or search (e.g. redgifs.com/users/NAME); gallery-dl would then
# download that entire account and the import would link all of it to the post's performer.
# Only the media of the post itself is wanted.
CHILD_BLACKLIST = "*:user,*:search,*:collections,*:niches,redgifs:collection"


def is_blocked(output):
    text = f"{output.stderr}\n{output.stdout}".lower()
    return any(marker in text for marker in BLOCK_MARKERS)


def short_error(output):
    """First error line, without the HTML pages Reddit sometimes returns."""
    for line in (output.stderr or output.stdout or "").splitlines():
        line = line.strip()
        if line:
            return line[:300]
    return f"exit {output.returncode}"


def is_permanent_failure(output):
    """True when gallery-dl says the post/media is gone or unsupported (do not retry)."""
    text = f"{output.stderr}\n{output.stdout}".lower()
    return any(marker in text for marker in PERMANENT_MARKERS)


def extract_downloaded_paths(stdout, download_root):
    """Paths gallery-dl reports on stdout ("# " prefix marks already existing files)."""
    download_root = os.path.abspath(download_root)
    paths = []

    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if line.startswith("# "):
            line = line[2:].strip()
        if not line:
            continue

        path = os.path.abspath(line)
        try:
            inside = os.path.commonpath([download_root, path]) == download_root
        except ValueError:
            inside = False

        if inside and os.path.isfile(path):
            paths.append(path)

    return list(dict.fromkeys(paths))


def gallery_dl_options(config):
    """Extra gallery-dl arguments: optional config file, Reddit cookies, browser emulation, and no
    downloads of whole profiles linked from a post.

    Reddit blocks plain gallery-dl requests; logged-in cookies plus Firefox headers get through.
    """
    options = []
    if os.path.exists(GALLERY_DL_CONFIG):
        options += ["--config", GALLERY_DL_CONFIG]

    cookie_file = gallery_dl_cookie_file(config["reddit"]["cookies"], GALLERY_DL_COOKIES)
    if cookie_file:
        options += ["--cookies", cookie_file]

    browser = config["downloads"].get("gallery_dl_browser")
    if browser:
        options += ["-o", f"browser={browser}"]
    options += ["-o", f"blacklist={CHILD_BLACKLIST}"]
    return options


def run_gallery_dl(url, download_root, options=()):
    command = ["gallery-dl", "-d", download_root, "--filename", FILENAME_FORMAT, *options]

    return subprocess.run(
        command + [url],
        capture_output=True,
        text=True,
        timeout=GALLERY_DL_TIMEOUT,
    )


def copy_path_for_post(path, reddit_id):
    """Give a shared download (e.g. the same redgifs clip posted twice) its own file path for a post.

    Uses a hard link when possible, otherwise copies the file, so each Reddit post has its own
    DownloadedFile row and Stash scene/gallery link.
    """
    directory = os.path.dirname(path)
    basename = os.path.basename(path)
    short_id = (reddit_id or "post").replace("t3_", "")
    candidate = os.path.join(directory, f"{short_id} {basename}")
    counter = 1
    while os.path.exists(candidate) and counter < 1000:
        if os.path.getsize(candidate) == os.path.getsize(path):
            # A retry of the same post: reuse its existing copy.
            return candidate
        candidate = os.path.join(directory, f"{short_id} {counter} {basename}")
        counter += 1
    if not os.path.exists(candidate):
        try:
            os.link(path, candidate)
        except OSError:
            shutil.copy2(path, candidate)
    return candidate


def _download_worker(post_id, url, download_root, options):
    print(f"Downloading: {url}", flush=True)
    try:
        return post_id, run_gallery_dl(url, download_root, options), False
    except subprocess.TimeoutExpired:
        return post_id, None, True


def run(config):
    from app.runtime import ui_settings

    if ui_settings.external_media_only():
        print("External media only is enabled; skipping automatic downloads (placeholders still get created).")
        return {"posts_downloaded": 0, "files_new": 0, "downloads_failed": 0, "downloads_blocked": 0}

    download_root = config["downloads"]["root"]
    max_attempts = int(config["downloads"].get("max_attempts") or 5)
    workers = int((config.get("agent") or {}).get("download_workers") or 6)
    workers = max(1, min(workers, 8))

    options = gallery_dl_options(config)
    if "--cookies" not in options and "--config" not in options:
        print("No Reddit cookies for gallery-dl; Reddit usually blocks downloads without them (see README).")

    db = SessionLocal()
    downloaded = created_files = failed = empty = blocked = consecutive_blocks = 0

    try:
        posts = (
            db.query(RedditPost)
            .filter(RedditPost.downloaded.is_(False))
            .filter((RedditPost.download_attempts.is_(None)) | (RedditPost.download_attempts < max_attempts))
            .all()
        )
        given_up = (
            db.query(RedditPost)
            .filter(RedditPost.downloaded.is_(False), RedditPost.download_attempts >= max_attempts)
            .count()
        )

        print(
            f"Downloading Reddit media: {len(posts)} pending, {given_up} given up after {max_attempts} attempts "
            f"({workers} worker(s))"
        )

        def process(post, output, timed_out):
            nonlocal downloaded, created_files, failed, empty, blocked, consecutive_blocks
            post.download_attempts = (post.download_attempts or 0) + 1

            if timed_out:
                post.last_error = "gallery-dl timed out"
                failed += 1
                db.commit()
                print(f"DOWNLOAD TIMEOUT: {post.title}")
                return

            if output.returncode != 0 and is_blocked(output):
                post.download_attempts -= 1
                post.last_error = short_error(output)
                blocked += 1
                consecutive_blocks += 1
                db.commit()
                print(f"BLOCKED BY REDDIT: {post.last_error}")
                if consecutive_blocks >= MAX_CONSECUTIVE_BLOCKS:
                    print(
                        f"Reddit blocked {consecutive_blocks} downloads in a row; stopping this step. "
                        "Pending posts stay queued. Export fresh Reddit cookies (see README)."
                    )
                return

            consecutive_blocks = 0

            if output.returncode != 0:
                post.last_error = short_error(output)
                failed += 1
                if is_permanent_failure(output):
                    post.download_attempts = max_attempts
                db.commit()
                print(f"DOWNLOAD FAILED (exit {output.returncode}, attempt {post.download_attempts}): {post.title}")
                print(post.last_error)
                return

            paths = extract_downloaded_paths(output.stdout, download_root)
            if not paths:
                post.last_error = "no media files found"
                post.download_attempts = max_attempts
                empty += 1
                db.commit()
                print(f"NO MEDIA FILES (attempt {post.download_attempts}, permanent): {post.title}")
                return

            new_rows = 0
            for path in paths:
                existing = db.query(DownloadedFile).filter_by(path=path).first()
                if existing is not None and existing.reddit_post_id != post.id:
                    try:
                        path = copy_path_for_post(path, post.reddit_id)
                        print(f"Shared media file copied for this post: {path}")
                    except OSError as exc:
                        print(f"Path already belongs to another post and could not be copied ({exc}): {path}")
                        continue
                    existing = db.query(DownloadedFile).filter_by(path=path).first()
                if existing:
                    if existing.reddit_post_id != post.id:
                        print(f"Path already belongs to another post: {path}")
                    continue

                db.add(DownloadedFile(reddit_post_id=post.id, path=path, stash_imported=False, performer_linked=False))
                new_rows += 1

            post.downloaded = True
            post.last_error = None
            downloaded += 1
            created_files += new_rows
            db.commit()
            print(f"DONE: {post.title} ({len(paths)} files, {new_rows} new)")

        if workers > 1 and len(posts) > 1:
            posts_by_id = {post.id: post for post in posts}
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="bulk-download") as pool:
                futures = {
                    pool.submit(_download_worker, post.id, post.url, download_root, options): post.id for post in posts
                }
                for future in as_completed(futures):
                    post_id, output, timed_out = future.result()
                    process(posts_by_id[post_id], output, timed_out)
        else:
            for post in posts:
                post_id, output, timed_out = _download_worker(post.id, post.url, download_root, options)
                process(post, output, timed_out)

    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

    print(
        f"Downloaded posts: {downloaded}, new files: {created_files}, failed: {failed}, "
        f"without media: {empty}, blocked by Reddit: {blocked}"
    )
    return {
        "posts_downloaded": downloaded,
        "files_new": created_files,
        "downloads_failed": failed + empty,
        "downloads_blocked": blocked,
    }
