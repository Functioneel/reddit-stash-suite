import json
from datetime import datetime, timedelta

import pytest

from app.commands import (
    gallery_sync,
    import_reddit,
    link_reddit_performers,
    placeholders,
    retention,
    source_scan,
)
from app.database.database import SessionLocal, init_db
from app.database.models import DownloadedFile, RedditPost, RedditSource
from app.runtime import ui_settings


@pytest.fixture()
def db(tmp_path):
    init_db(str(tmp_path / "agent.db"))
    session = SessionLocal()
    yield session
    session.rollback()
    session.close()
    cleanup = SessionLocal()
    cleanup.query(DownloadedFile).delete()
    cleanup.query(RedditPost).delete()
    cleanup.query(RedditSource).delete()
    cleanup.commit()
    cleanup.close()


class RecordingStash:
    """Minimal StashClient fake for batched mutation tests."""

    def __init__(self):
        self.batch_calls = []
        self.next_id = 1000
        self.fail_fields = {}
        self.on_batch = None
        self.galleries = {}
        self.images = []
        self.gallery_scenes_cache = {}

    def mutate_batch(self, operations):
        ops = [dict(op) for op in operations]
        self.batch_calls.append(ops)
        if self.on_batch:
            self.on_batch(ops)
        results = []
        for op in ops:
            field = op["field"]
            if field in self.fail_fields:
                results.append({"ok": False, "error": self.fail_fields[field]})
                continue
            self.next_id += 1
            if op.get("select", "id") is None:
                results.append({"ok": True, "data": True})
            elif field == "galleryCreate":
                results.append({"ok": True, "data": {"id": str(self.next_id)}})
            elif field == "sceneCreate":
                results.append({"ok": True, "data": {"id": str(self.next_id)}})
            else:
                results.append({"ok": True, "data": {"id": str(op["input"].get("id", self.next_id))}})
        return results

    def get_reddit_gallery_map(self, light=False):
        assert light in (True, False)
        return self.galleries

    def get_images(self, root, mode="full"):
        assert mode in ("full", "gallery_sync", "performers", "reconcile")
        return self.images

    def get_gallery_scenes(self, gallery_id):
        return self.gallery_scenes_cache.get(str(gallery_id), [])

    def find_gallery_by_url(self, url, light=False):
        raise AssertionError("find_gallery_by_url must not be used when the gallery map is loaded")


def make_post(db, reddit_id, url, title="Title", author="Author", source="sub", posted_at=None, downloaded=True):
    post = RedditPost(
        reddit_id=reddit_id,
        source=source,
        url=url,
        title=title,
        author=author,
        posted_at=posted_at or datetime(2026, 1, 1),
        downloaded=downloaded,
    )
    db.add(post)
    db.flush()
    return post


def test_placeholders_batch_existing_updates_and_new_galleries():
    stash = RecordingStash()
    stash.galleries = {
        "https://www.reddit.com/comments/old/": {
            "id": "50",
            "title": "Old",
            "urls": ["https://www.reddit.com/comments/old/"],
            "scenes": [],
        }
    }
    posts = [
        {
            "reddit_id": "t3_old",
            "url": "https://www.reddit.com/comments/old/",
            "title": "Old",
            "author": "a",
            "media_urls": [
                "https://www.reddit.com/comments/old/",
                "https://media.redgifs.com/Clip-mobile.mp4",
            ],
        },
        {
            "reddit_id": "t3_new",
            "url": "https://www.reddit.com/comments/new/",
            "title": "New",
            "author": "some_author",
            "media_urls": [
                "https://www.reddit.com/comments/new/",
                "https://v.redd.it/abc/video.mp4",
            ],
        },
    ]
    original = placeholders.StashClient.from_config
    placeholders.StashClient.from_config = classmethod(lambda cls, c: stash)
    try:
        result = placeholders.create_placeholder_galleries({}, posts)
    finally:
        placeholders.StashClient.from_config = original

    assert result == {"placeholder_galleries_created": 1}
    assert len(stash.batch_calls) == 3
    existing_ops = stash.batch_calls[0]
    assert [op["field"] for op in existing_ops] == ["galleryUpdate", "sceneCreate"]
    assert existing_ops[0]["input"]["urls"][1].endswith("Clip-mobile.mp4")
    assert existing_ops[1]["input"]["gallery_ids"] == ["50"]
    assert "redgifs" in existing_ops[1]["input"]["urls"][0]
    new_gallery = stash.batch_calls[1][0]
    assert new_gallery["field"] == "galleryCreate"
    assert new_gallery["input"]["title"] == "New"
    assert new_gallery["input"]["photographer"] == "some_author"
    assert new_gallery["input"]["urls"][1] == "https://v.redd.it/abc/video.mp4"
    new_scene = stash.batch_calls[2][0]
    assert new_scene["field"] == "sceneCreate"
    assert new_scene["input"]["gallery_ids"] == ["1003"]


def test_placeholders_skips_empty_posts():
    stash = RecordingStash()
    original = placeholders.StashClient.from_config
    placeholders.StashClient.from_config = classmethod(lambda cls, c: stash)
    try:
        assert placeholders.create_placeholder_galleries({}, []) == {"placeholder_galleries_created": 0}
    finally:
        placeholders.StashClient.from_config = original
    assert stash.batch_calls == []


def test_placeholders_existing_video_placeholder_scene_not_recreated():
    stash = RecordingStash()
    video = "https://media.redgifs.com/Clip-mobile.mp4"
    stash.galleries = {
        "https://www.reddit.com/comments/old/": {
            "id": "50",
            "title": "Old",
            "urls": ["https://www.reddit.com/comments/old/", video],
            "scenes": [{"id": "60", "urls": [video, "https://www.reddit.com/comments/old/"], "files": []}],
        }
    }
    original = placeholders.StashClient.from_config
    placeholders.StashClient.from_config = classmethod(lambda cls, c: stash)
    try:
        result = placeholders.create_placeholder_galleries(
            {},
            [
                {
                    "reddit_id": "t3_old",
                    "url": "https://www.reddit.com/comments/old/",
                    "title": "Old",
                    "author": "a",
                    "media_urls": ["https://www.reddit.com/comments/old/", video],
                }
            ],
        )
    finally:
        placeholders.StashClient.from_config = original
    assert result == {"placeholder_galleries_created": 0}
    assert stash.batch_calls == []


def test_retention_batches_placeholders_and_uses_cached_counters(db, monkeypatch, tmp_path):
    root = tmp_path / "dl"
    root.mkdir()
    downloaded_path = root / "img.jpg"
    downloaded_path.write_text("x")
    now = datetime(2026, 1, 1, 12, 0, 0)
    old = make_post(db, "t3_dl", "https://www.reddit.com/comments/dl/", posted_at=now - timedelta(days=5))
    placeholder_posts = [
        make_post(
            db,
            f"t3_p{i}",
            f"https://www.reddit.com/comments/p{i}/",
            posted_at=now - timedelta(days=4 - i),
            downloaded=False,
        )
        for i in range(2)
    ]
    make_post(db, "t3_recent", "https://www.reddit.com/comments/recent/", posted_at=now, downloaded=True)
    db.add(
        DownloadedFile(
            reddit_post_id=old.id,
            path=str(downloaded_path),
            image_id=11,
            gallery_id=99,
            stash_imported=True,
        )
    )
    db.commit()

    stash = RecordingStash()
    stash.galleries = {
        post.url: {
            "id": str(200 + i),
            "title": post.title,
            "urls": [post.url],
            "scenes": [{"id": str(300 + i), "urls": ["https://media/x.mp4"], "files": []}],
        }
        for i, post in enumerate(placeholder_posts)
    }
    o_counter_calls = []
    stash.get_o_counters = lambda kind, ids: o_counter_calls.append((kind, ids)) or {"11": 0}

    monkeypatch.setattr(ui_settings, "retention_settings", lambda config: {"max_posts": 1, "keep_ocount": 1})
    monkeypatch.setattr(retention.StashClient, "from_config", classmethod(lambda cls, c: stash))

    result = retention.run({"downloads": {"root": str(root)}, "dry_run": False})

    assert result["posts_deleted"] == 3
    assert result["placeholder_posts_deleted"] == 2
    assert result["posts_delete_failed"] == 0
    assert o_counter_calls == [("scene", set()), ("image", {"11"})]
    # One batch for old post media, then one for placeholder scenes, one for placeholder galleries.
    fields = [[op["field"] for op in batch] for batch in stash.batch_calls]
    assert len(fields) == 3
    assert "imageDestroy" in fields[0] and "galleryDestroy" in fields[0]
    assert fields[1] == ["sceneDestroy", "sceneDestroy"]
    assert fields[2] == ["galleryDestroy", "galleryDestroy"]
    assert not downloaded_path.exists()
    db.expire_all()
    assert db.query(DownloadedFile).count() == 0
    assert db.query(RedditPost).filter(RedditPost.deleted.isnot(True)).count() == 1


def test_retention_keeps_marked_and_placeholder_batch_failure_is_kept(db, monkeypatch, tmp_path):
    root = tmp_path / "dl"
    root.mkdir()
    now = datetime(2026, 1, 1, 12, 0, 0)
    marked = make_post(db, "t3_marked", "https://www.reddit.com/comments/marked/", posted_at=now - timedelta(days=2))
    placeholder = make_post(
        db, "t3_p", "https://www.reddit.com/comments/p/", posted_at=now - timedelta(days=1), downloaded=False
    )
    make_post(db, "t3_recent", "https://www.reddit.com/comments/recent/", posted_at=now, downloaded=True)
    db.add(DownloadedFile(reddit_post_id=marked.id, path=str(root / "x.jpg"), image_id=5, scene_id=6))
    db.commit()

    stash = RecordingStash()
    stash.galleries = {
        placeholder.url: {
            "id": "200",
            "title": "p",
            "urls": [placeholder.url],
            "scenes": [{"id": "300", "urls": ["https://media/x.mp4"], "files": []}],
        }
    }
    stash.get_o_counters = lambda kind, ids: {"5": 0, "6": 0} if kind == "scene" else {"5": 1}
    stash.fail_fields = {"galleryDestroy": "busy"}
    monkeypatch.setattr(ui_settings, "retention_settings", lambda config: {"max_posts": 1, "keep_ocount": 1})
    monkeypatch.setattr(retention.StashClient, "from_config", classmethod(lambda cls, c: stash))

    result = retention.run({"downloads": {"root": str(root)}, "dry_run": False})
    assert result["posts_kept_marked"] == 1
    assert result["posts_deleted"] == 0
    assert result["posts_delete_failed"] == 1
    db.expire_all()
    assert db.get(RedditPost, placeholder.id).deleted is not True
    assert db.get(RedditPost, marked.id).deleted is not True


def test_retention_treats_already_deleted_stash_objects_as_ok(db, monkeypatch, tmp_path):
    root = tmp_path / "dl"
    root.mkdir()
    now = datetime(2026, 1, 1, 12, 0, 0)
    old = make_post(db, "t3_old", "https://www.reddit.com/comments/old/", posted_at=now - timedelta(days=2))
    make_post(db, "t3_recent", "https://www.reddit.com/comments/recent/", posted_at=now, downloaded=True)
    path = root / "x.jpg"
    path.write_text("x")
    db.add(DownloadedFile(reddit_post_id=old.id, path=str(path), image_id=5, gallery_id=9))
    db.commit()
    stash = RecordingStash()
    stash.get_o_counters = lambda kind, ids: {str(i): 0 for i in ids}
    stash.fail_fields = {"imageDestroy": "image with id 5 not found"}
    monkeypatch.setattr(ui_settings, "retention_settings", lambda config: {"max_posts": 1, "keep_ocount": 1})
    monkeypatch.setattr(retention.StashClient, "from_config", classmethod(lambda cls, c: stash))
    result = retention.run({"downloads": {"root": str(root)}, "dry_run": False})
    assert result["posts_deleted"] == 1 and result["posts_delete_failed"] == 0
    assert not path.exists()


def test_retention_o_counter_failure_keeps_downloaded_posts(db, monkeypatch, tmp_path):
    root = tmp_path / "dl"
    root.mkdir()
    now = datetime(2026, 1, 1, 12, 0, 0)
    old = make_post(db, "t3_old", "https://www.reddit.com/comments/old/", posted_at=now - timedelta(days=2))
    make_post(db, "t3_recent", "https://www.reddit.com/comments/recent/", posted_at=now, downloaded=True)
    db.add(DownloadedFile(reddit_post_id=old.id, path=str(root / "x.jpg"), image_id=5))
    db.commit()

    stash = RecordingStash()

    def fail(kind, ids):
        raise retention.StashError("boom")

    stash.get_o_counters = fail
    monkeypatch.setattr(ui_settings, "retention_settings", lambda config: {"max_posts": 1, "keep_ocount": 1})
    monkeypatch.setattr(retention.StashClient, "from_config", classmethod(lambda cls, c: stash))

    result = retention.run({"downloads": {"root": str(root)}, "dry_run": False})
    assert result["posts_kept_marked"] == 1
    assert result["posts_deleted"] == 0
    assert stash.batch_calls == []


def test_retention_dry_run_does_not_mutate_or_delete_files(db, monkeypatch, tmp_path):
    root = tmp_path / "dl"
    root.mkdir()
    now = datetime(2026, 1, 1, 12, 0, 0)
    old = make_post(db, "t3_old", "https://www.reddit.com/comments/old/", posted_at=now - timedelta(days=2))
    make_post(db, "t3_recent", "https://www.reddit.com/comments/recent/", posted_at=now, downloaded=True)
    path = root / "x.jpg"
    path.write_text("x")
    db.add(DownloadedFile(reddit_post_id=old.id, path=str(path), image_id=5))
    db.commit()
    stash = RecordingStash()
    stash.get_o_counters = lambda kind, ids: {str(i): 0 for i in ids}
    monkeypatch.setattr(ui_settings, "retention_settings", lambda config: {"max_posts": 1, "keep_ocount": 1})
    monkeypatch.setattr(retention.StashClient, "from_config", classmethod(lambda cls, c: stash))
    result = retention.run({"downloads": {"root": str(root)}, "dry_run": True})
    assert result["posts_would_delete"] == 1
    assert stash.batch_calls == []
    assert path.exists()


def test_link_performers_skips_stash_when_mapping_empty(db, monkeypatch):
    now = datetime(2026, 1, 1)
    post = make_post(db, "t3_a", "https://www.reddit.com/comments/a/", posted_at=now)
    db.add(RedditSource(performer_id="7", source_type="user", source_name="someone", paused=True))
    db.add(
        DownloadedFile(
            reddit_post_id=post.id, path="/x/a.jpg", image_id=11, stash_imported=True, performer_linked=False
        )
    )
    db.commit()

    class NoStash(RecordingStash):
        def get_performer_sets(self, *a, **k):
            raise AssertionError("must not query Stash without a performer mapping")

    stash = NoStash()
    monkeypatch.setattr(link_reddit_performers.StashClient, "from_config", classmethod(lambda cls, c: stash))
    result = link_reddit_performers.run({})
    assert result == {"performers_linked": 0, "link_errors": 0}
    assert stash.batch_calls == []


def test_link_performers_batches_existing_and_updates(db, monkeypatch):
    post = make_post(db, "t3_a", "https://www.reddit.com/comments/a/", source="someone")
    db.add(RedditSource(performer_id="7", source_type="user", source_name="someone", paused=False))
    db.add(DownloadedFile(reddit_post_id=post.id, path="/x/a.jpg", image_id=11, stash_imported=True))
    db.add(DownloadedFile(reddit_post_id=post.id, path="/x/b.mp4", scene_id=22, stash_imported=True))
    db.add(DownloadedFile(reddit_post_id=post.id, path="/x/c.jpg", image_id=33, stash_imported=True))
    db.commit()

    stash = RecordingStash()
    queried = []

    def fake_performer_sets(kind, ids):
        queried.append((kind, sorted(ids)))
        if kind == "scene":
            return {"22": {"7"}}
        return {"11": {"3"}, "33": None}

    stash.get_performer_sets = fake_performer_sets
    monkeypatch.setattr(link_reddit_performers.StashClient, "from_config", classmethod(lambda cls, c: stash))
    result = link_reddit_performers.run({})

    assert queried == [("scene", ["22"]), ("image", ["11", "33"])]
    assert result == {"performers_linked": 2, "link_errors": 0}
    assert len(stash.batch_calls) == 1
    op = stash.batch_calls[0][0]
    assert op["field"] == "imageUpdate"
    assert op["input"] == {"id": "11", "performer_ids": ["3", "7"]}
    db.expire_all()
    rows = {f.path: f for f in db.query(DownloadedFile).all()}
    assert rows["/x/a.jpg"].performer_linked is True
    assert rows["/x/b.mp4"].performer_linked is True
    # Stale object resets its row so the next import/gallery sync recovers it.
    assert rows["/x/c.jpg"].image_id is None
    assert rows["/x/c.jpg"].stash_imported is False
    assert rows["/x/c.jpg"].performer_linked is False


def test_import_uses_parent_directories_and_limited_lookup(db, tmp_path, monkeypatch):
    root = tmp_path / "dl"
    (root / "reddit" / "sub").mkdir(parents=True)
    picture = root / "reddit" / "sub" / "abc 01 x.jpg"
    picture.write_text("x")
    post = make_post(db, "t3_abc", "https://www.reddit.com/comments/abc/")
    db.add(DownloadedFile(reddit_post_id=post.id, path=str(picture), stash_imported=False))
    db.commit()

    class ImportStash:
        def __init__(self):
            self.scans = []
            self.lookups = []
            self.generated = []

        def scan_path(self, paths, options=None):
            self.scans.append(paths)
            return "1"

        def wait_for_job(self, job_id):
            return "FINISHED"

        def get_image_file_map(self, root=None, directories=None):
            self.lookups.append(directories)
            return {str(picture): "55"}

        def get_scene_file_map(self, root=None, directories=None):
            return {}

        def generate_scene_media(self, ids, previews=False):
            self.generated.append(ids)
            return "job"

    stash = ImportStash()
    monkeypatch.setattr(import_reddit.StashClient, "from_config", classmethod(lambda cls, c: stash))
    result = import_reddit.run({"downloads": {"root": str(root)}})
    import os

    assert result["images_linked"] == 1
    expected_dir = os.path.abspath(str(root / "reddit" / "sub"))
    assert stash.scans == [[expected_dir]]
    assert stash.lookups and stash.lookups[0] == [expected_dir]
    db.expire_all()
    file = db.query(DownloadedFile).one()
    assert file.image_id == 55 and file.stash_imported is True


def test_wait_for_paths_retries_with_small_attempts(monkeypatch):
    calls = []
    monkeypatch.setattr(import_reddit.time, "sleep", lambda s: None)

    def loader():
        calls.append(1)
        return {} if len(calls) < 3 else {"/x/a.jpg": "1"}

    result = import_reddit.wait_for_paths(loader, {"/x/a.jpg"}, "Images", attempts=5, interval=0.1)
    assert result == {"/x/a.jpg": "1"} and len(calls) == 3


class FakeListingResponse:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200
        self.closed = False

    def json(self):
        return self._payload

    def close(self):
        self.closed = True


class FakeListingSession:
    def __init__(self, pages):
        self.pages = list(pages)
        self.urls = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.urls.append((url, dict(params or {})))
        return FakeListingResponse(self.pages.pop(0))


def listing_page(ids, after="next"):
    children = [
        {
            "kind": "t3",
            "data": {
                "id": post_id,
                "title": f"title {post_id}",
                "permalink": f"/r/sub/comments/{post_id}/x/",
                "author": "a",
                "subreddit": "sub",
                "created_utc": 1767225600,
                "url": f"https://i.redd.it/{post_id}.jpg",
                "domain": "i.redd.it",
            },
        }
        for post_id in ids
    ]
    return {"data": {"children": children, "after": after}}


def test_source_scan_incremental_stops_at_known_post(monkeypatch, tmp_path):
    monkeypatch.setattr(ui_settings, "source_post_limit", lambda config: 500)
    monkeypatch.setattr(ui_settings, "active_subreddit_weights", lambda: {})
    session = FakeListingSession([listing_page(["new1", "known1", "old2"]), listing_page(["old3"], after=None)])
    known = {"t3_known1", "t3_old2", "t3_old3"}
    # page1 contains known1 after new1; listing stops after that page and never requests page2
    posts = source_scan.fetch_source_posts(
        {"reddit": {"cookies": str(tmp_path / "missing")}},
        "user",
        "someone",
        session=session,
        is_known=lambda ids: {rid for rid in ids if rid in known},
    )
    assert [p["reddit_id"] for p in posts] == ["t3_new1"]
    assert len(session.urls) == 1


def test_source_scan_incremental_without_known_pages_all(monkeypatch, tmp_path):
    monkeypatch.setattr(ui_settings, "source_post_limit", lambda config: 5)
    monkeypatch.setattr(ui_settings, "active_subreddit_weights", lambda: {})
    session = FakeListingSession([listing_page(["a", "b"]), listing_page(["c", "d"], after=None)])
    posts = source_scan.fetch_source_posts(
        {"reddit": {"cookies": str(tmp_path / "missing")}},
        "user",
        "someone",
        session=session,
        is_known=lambda ids: set(),
        incremental=True,
    )
    assert [p["reddit_id"] for p in posts] == ["t3_a", "t3_b", "t3_c", "t3_d"]
    assert len(session.urls) == 2


def test_source_scan_weighted_multireddit_does_not_stop_early(monkeypatch, tmp_path):
    monkeypatch.setattr(ui_settings, "source_post_limit", lambda config: 2)
    monkeypatch.setattr(ui_settings, "active_subreddit_weights", lambda: {"sub": 2})
    monkeypatch.setattr(ui_settings, "load_settings", lambda: {})
    session = FakeListingSession([listing_page(["new1", "known1"]), listing_page(["old3"], after=None)])
    posts = source_scan.fetch_source_posts(
        {"reddit": {"cookies": str(tmp_path / "missing")}},
        "multireddit",
        "owner/multi",
        session=session,
        is_known=lambda ids: {"t3_known1"},
    )
    assert len(session.urls) == 2
    assert "t3_new1" in [p["reddit_id"] for p in posts]


def test_scan_sources_reports_changed_existing_posts(db, monkeypatch):
    db.add(RedditSource(performer_id=None, source_type="subreddit", source_name="pics"))
    old = make_post(
        db,
        "t3_old",
        "https://www.reddit.com/r/pics/comments/old/",
        author=None,
        downloaded=False,
        posted_at=datetime(2026, 1, 1),
    )
    old.media_urls = json.dumps(["old-url"])
    db.commit()

    fetched = [
        {
            "reddit_id": "t3_old",
            "title": "Old",
            "url": "https://www.reddit.com/r/pics/comments/old/",
            "author": "newauthor",
            "subreddit": "pics",
            "posted_at": datetime(2026, 1, 1),
            "media_urls": ["new-url"],
            "media_key": None,
        }
    ]
    monkeypatch.setattr(source_scan, "fetch_source_posts", lambda *a, **k: fetched)
    result = source_scan.scan_sources({"reddit": {}})
    assert result["posts_new"] == 0
    assert len(result["updated_posts"]) == 1
    updated = result["updated_posts"][0]
    assert updated["reddit_id"] == "t3_old"
    assert updated["media_urls"] == ["new-url"]
    assert updated["author"] == "newauthor"


def test_scan_sources_flushes_placeholders_progressively(db, monkeypatch):
    db.add(RedditSource(performer_id=None, source_type="subreddit", source_name="pics"))
    db.commit()
    fetched = [
        {
            "reddit_id": f"t3_{index}",
            "title": f"Post {index}",
            "url": f"https://www.reddit.com/r/pics/comments/p{index}/",
            "author": "author",
            "subreddit": "pics",
            "posted_at": datetime(2026, 1, 1),
            "media_urls": [],
            "media_key": None,
        }
        for index in range(5)
    ]
    batches = []

    def on_posts(posts):
        batches.append([post["reddit_id"] for post in posts])
        return {"placeholder_galleries_created": len(posts)}

    monkeypatch.setattr(source_scan, "PLACEHOLDER_FLUSH_POSTS", 2)
    monkeypatch.setattr(source_scan, "fetch_source_posts", lambda *a, **k: fetched)
    result = source_scan.scan_sources({"reddit": {}}, on_posts=on_posts)
    assert [len(batch) for batch in batches] == [2, 2, 1]
    assert [rid for batch in batches for rid in batch] == [f"t3_{index}" for index in range(5)]
    assert result["placeholder_galleries_created"] == 5


def test_source_scan_run_only_updates_new_and_changed_placeholders(monkeypatch):
    created = []

    def fake_create(config, posts):
        created.extend(posts)
        return {"placeholder_galleries_created": len(posts)}

    monkeypatch.setattr(placeholders, "create_placeholder_galleries", fake_create)
    monkeypatch.setattr(
        placeholders,
        "pending_posts",
        lambda: (_ for _ in ()).throw(AssertionError("should not process all pending posts")),
    )
    monkeypatch.setattr(
        source_scan,
        "scan_sources",
        lambda config: {
            "sources_scanned": 1,
            "new_posts": [{"reddit_id": "t3_new", "url": "u1"}],
            "updated_posts": [{"reddit_id": "t3_old", "url": "u2"}],
        },
    )
    result = source_scan.run({})
    assert [p["reddit_id"] for p in created] == ["t3_new", "t3_old"]
    assert result["placeholder_galleries_created"] == 2


def test_gallery_sync_batches_updates_without_companion_scenes(db, tmp_path, monkeypatch):
    root = tmp_path / "dl"
    root.mkdir()
    picture = root / "a.jpg"
    picture.write_text("x")
    url = "https://www.reddit.com/comments/abc/"
    post = make_post(db, "t3_abc", url, title="New title", author="some_author", source="sub")
    db.add(
        DownloadedFile(
            reddit_post_id=post.id,
            path=str(picture),
            image_id=11,
            scene_id=None,
            gallery_id=None,
            stash_imported=True,
        )
    )
    db.commit()

    stash = RecordingStash()
    stash.galleries = {
        url: {
            "id": "99",
            "title": "Old title",
            "urls": [url],
            "photographer": None,
            "tags": [{"id": "5", "name": "Favorite"}],
            "scenes": [],
            "performers": [],
        }
    }
    stash.images = [
        {
            "id": "11",
            "photographer": None,
            "galleries": [],
            "tags": [],
            "visual_files": [{"path": str(picture)}],
        }
    ]
    monkeypatch.setattr(gallery_sync.StashClient, "from_config", classmethod(lambda cls, c: stash))
    result = gallery_sync.run(
        {
            "downloads": {"root": str(root)},
            "stash": {"url": "http://stash", "api_key": ""},
        }
    )

    assert result == {"galleries_created": 0, "gallery_images_added": 1, "gallery_scenes_added": 0}
    all_ops = [op for batch in stash.batch_calls for op in batch]
    fields = [op["field"] for op in all_ops]
    assert fields == ["galleryUpdate", "addGalleryImages", "imageUpdate"]
    gallery_input = all_ops[0]["input"]
    assert gallery_input["title"] == "New title"
    assert gallery_input["photographer"] == "some_author"
    assert all_ops[1]["input"]["image_ids"] == ["11"]
    image_input = all_ops[2]["input"]
    assert image_input["tag_ids"] == ["5"]
    assert image_input["photographer"] == "some_author"
    db.expire_all()
    assert db.query(DownloadedFile).one().gallery_id == 99


def test_gallery_sync_creates_missing_gallery_in_batch(db, tmp_path, monkeypatch):
    root = tmp_path / "dl"
    root.mkdir()
    picture = root / "a.jpg"
    picture.write_text("x")
    url = "https://www.reddit.com/comments/new/"
    post = make_post(db, "t3_new", url, title="Fresh", author="author", source="sub")
    db.add(DownloadedFile(reddit_post_id=post.id, path=str(picture), image_id=21, stash_imported=True))
    db.commit()
    stash = RecordingStash()
    stash.galleries = {}
    stash.images = [{"id": "21", "photographer": None, "galleries": [], "tags": [], "visual_files": []}]
    monkeypatch.setattr(gallery_sync.StashClient, "from_config", classmethod(lambda cls, c: stash))
    result = gallery_sync.run({"downloads": {"root": str(root)}})
    assert result["galleries_created"] == 1 and result["gallery_images_added"] == 1
    fields = [op["field"] for batch in stash.batch_calls for op in batch]
    assert fields[0] == "galleryCreate"
    assert "sceneCreate" not in fields
    assert "addGalleryImages" in fields and "imageUpdate" in fields
    db.expire_all()
    file = db.query(DownloadedFile).one()
    assert file.gallery_id is not None


def test_gallery_sync_survives_concurrent_row_delete(db, tmp_path, monkeypatch):
    root = tmp_path / "dl"
    root.mkdir()
    picture = root / "a.jpg"
    picture.write_text("x")
    url = "https://www.reddit.com/comments/abc/"
    post = make_post(db, "t3_abc", url, author="author", title="New title")
    db.add(
        DownloadedFile(
            reddit_post_id=post.id,
            path=str(picture),
            image_id=11,
            gallery_id=None,
            stash_imported=True,
        )
    )
    db.commit()
    stash = RecordingStash()
    stash.galleries = {
        url: {
            "id": "99",
            "title": "Old title",
            "urls": [url],
            "photographer": "author",
            "tags": [],
            "scenes": [],
            "performers": [{"id": "7"}],
        }
    }
    stash.images = [{"id": "11", "photographer": "author", "galleries": [{"id": "99"}], "tags": [], "visual_files": []}]

    def delete_row_before_phase4(ops):
        other = SessionLocal()
        other.query(DownloadedFile).delete()
        other.commit()
        other.close()

    stash.on_batch = delete_row_before_phase4
    monkeypatch.setattr(gallery_sync.StashClient, "from_config", classmethod(lambda cls, c: stash))
    # No StaleDataError: the targeted UPDATE affects 0 rows cleanly.
    result = gallery_sync.run({"downloads": {"root": str(root)}})
    assert result["galleries_created"] == 0


def test_gallery_sync_resets_stale_image_reference(db, tmp_path, monkeypatch):
    root = tmp_path / "dl"
    root.mkdir()
    picture = root / "a.jpg"
    picture.write_text("x")
    url = "https://www.reddit.com/comments/abc/"
    post = make_post(db, "t3_abc", url, author="author")
    db.add(
        DownloadedFile(
            reddit_post_id=post.id,
            path=str(picture),
            image_id=999,
            gallery_id=99,
            stash_imported=True,
        )
    )
    db.commit()
    stash = RecordingStash()
    stash.galleries = {
        url: {
            "id": "99",
            "title": "Title",
            "urls": [url],
            "photographer": "author",
            "tags": [],
            "scenes": [],
            "performers": [{"id": "7"}],
        }
    }
    stash.images = []
    monkeypatch.setattr(gallery_sync.StashClient, "from_config", classmethod(lambda cls, c: stash))
    result = gallery_sync.run({"downloads": {"root": str(root)}, "dry_run": False})
    assert stash.batch_calls == []
    assert result["galleries_created"] == 0
    db.expire_all()
    file = db.query(DownloadedFile).one()
    assert file.image_id is None and file.gallery_id is None
    assert file.stash_imported is False and file.performer_linked is False
