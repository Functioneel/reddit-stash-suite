import json

import pytest

from app.stash.client import DEFAULT_SCAN_OPTIONS, StashClient, StashError


class FakeResponse:
    def __init__(self, payload, status=200, text=None):
        self._payload = payload
        self.status_code = status
        self.text = text if text is not None else json.dumps(payload)

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def make_client(handler):
    client = StashClient("http://stash:9999", "key", timeout=5)
    calls = []

    def fake_post(url, json=None, timeout=None):
        calls.append({"url": url, "json": json, "timeout": timeout})
        return handler(json["query"], json.get("variables") or {})

    client.session.post = fake_post
    return client, calls


def test_scan_path_disables_heavy_generation_and_allows_overrides():
    client, calls = make_client(lambda q, v: FakeResponse({"data": {"metadataScan": "7"}}))
    assert client.scan_path("/downloads/reddit") == "7"
    payload = calls[0]["json"]["variables"]["input"]
    assert payload["paths"] == ["/downloads/reddit"]
    for key, value in DEFAULT_SCAN_OPTIONS.items():
        assert payload[key] is value
    assert payload["scanGeneratePreviews"] is False
    assert payload["scanGenerateSprites"] is False

    client.scan_path(["/a", "/b"], options={"scanGeneratePreviews": True, "rescan": True})
    payload = calls[1]["json"]["variables"]["input"]
    assert payload["paths"] == ["/a", "/b"]
    assert payload["scanGeneratePreviews"] is True and payload["rescan"] is True
    assert payload["scanGenerateSprites"] is False


def test_generate_scene_media_skips_previews_by_default():
    client, calls = make_client(lambda q, v: FakeResponse({"data": {"metadataGenerate": "9"}}))
    assert client.generate_scene_media([3, "1", 2, None]) == "9"
    payload = calls[0]["json"]["variables"]["input"]
    assert payload["sceneIDs"] == ["1", "2", "3"]
    assert payload["covers"] is True
    assert payload["previews"] is False
    assert payload["sprites"] is False and payload["phashes"] is False

    client.generate_scene_media(["1"], previews=True)
    assert calls[1]["json"]["variables"]["input"]["previews"] is True


def test_mutate_batch_builds_aliases_and_maps_errors():
    responses = [
        FakeResponse(
            {
                "data": {
                    "op0": {"id": "1"},
                    "op1": None,
                    "op2": True,
                    "op3": False,
                },
                "errors": [{"message": "gone", "path": ["op1", "imageUpdate"]}],
            }
        )
    ]
    client, calls = make_client(lambda q, v: responses.pop(0))
    operations = [
        {"field": "imageUpdate", "input_type": "ImageUpdateInput", "input": {"id": "1", "photographer": "x"}},
        {"field": "imageUpdate", "input_type": "ImageUpdateInput", "input": {"id": "2"}},
        {"field": "addGalleryImages", "input_type": "GalleryAddInput", "input": {}, "select": None},
        {"field": "addGalleryImages", "input_type": "GalleryAddInput", "input": {}, "select": None},
    ]
    results = client.mutate_batch(operations, chunk_size=10)
    query = calls[0]["json"]["query"]
    assert "mutation Batch(" in query
    assert "op0: imageUpdate(input: $op0) { id }" in query
    assert "op2: addGalleryImages(input: $op2)" in query
    assert "op2: addGalleryImages(input: $op2) {" not in query
    assert calls[0]["json"]["variables"]["op0"]["photographer"] == "x"
    assert [r["ok"] for r in results] == [True, False, True, False]
    assert results[1]["error"] == "gone"
    assert results[3]["error"] == "mutation returned false"


def test_mutate_batch_chunks_and_handles_empty():
    client, calls = make_client(lambda q, v: FakeResponse({"data": {k: {"id": k} for k in v}}))
    assert client.mutate_batch([]) == []
    ops = [{"field": "sceneCreate", "input_type": "SceneCreateInput", "input": {"title": str(i)}} for i in range(3)]
    results = client.mutate_batch(ops, chunk_size=2)
    assert len(calls) == 2 and len(results) == 3 and all(r["ok"] for r in results)


def test_mutate_batch_retries_skipped_alias_individually():
    responses = [
        FakeResponse(
            {
                "data": {"op0": {"id": "1"}, "op1": None},
                "errors": [{"message": "image not found", "path": ["op1"]}],
            }
        ),
        FakeResponse({"data": {"op0": {"id": "2"}}}),
    ]
    client, calls = make_client(lambda q, v: responses.pop(0))
    ops = [
        {"field": "imageUpdate", "input_type": "ImageUpdateInput", "input": {"id": "1"}},
        {"field": "imageUpdate", "input_type": "ImageUpdateInput", "input": {"id": "2"}},
        {"field": "imageUpdate", "input_type": "ImageUpdateInput", "input": {"id": "3"}},
    ]
    results = client.mutate_batch(ops)
    assert [r["ok"] for r in results] == [True, False, True]
    assert results[1]["error"] == "image not found"
    assert results[2]["data"] == {"id": "2"}
    assert len(calls) == 2
    # Second request contains only the skipped alias.
    assert calls[1]["json"]["variables"] == {"op0": {"id": "3"}}


def test_mutate_batch_raises_transport_error():
    client, _ = make_client(lambda q, v: FakeResponse({"errors": []}, status=500))
    with pytest.raises(StashError):
        client.mutate_batch([{"field": "imageUpdate", "input_type": "ImageUpdateInput", "input": {}}])


def test_batched_o_counters_and_performer_sets():
    def handler(query, variables):
        data = {}
        for alias, object_id in variables.items():
            if "o_counter" in query:
                data[alias] = None if object_id == "2" else {"id": object_id, "o_counter": int(object_id) + 1}
            else:
                data[alias] = (
                    None if object_id == "9" else {"id": object_id, "performers": [{"id": "10"}, {"id": "20"}]}
                )
        return FakeResponse({"data": data})

    client, calls = make_client(handler)
    counters = client.get_o_counters("scene", ["1", "2", "3"])
    assert counters == {"1": 2, "2": None, "3": 4}
    assert "op0: findScene(id: $op0) { id o_counter }" in calls[0]["json"]["query"]

    performers = client.get_performer_sets("image", ["9", "8"])
    assert performers == {"8": {"10", "20"}, "9": None}
    assert "op0: findImage(id: $op0) { id performers { id } }" in calls[1]["json"]["query"]

    errors_client, _ = make_client(lambda q, v: FakeResponse({"errors": [{"message": "boom"}]}))
    with pytest.raises(StashError, match="boom"):
        errors_client.get_o_counters("scene", ["1"])


def test_light_gallery_queries_are_smaller():
    client, calls = make_client(lambda q, v: FakeResponse({"data": {"findGalleries": {"galleries": []}}}))
    client.get_reddit_gallery_map(light=True)
    query = calls[0]["json"]["query"]
    assert "scenes { id urls files { id } }" in query
    assert "photographer" not in query and "tags { id name }" not in query and "performers" not in query
    client.get_reddit_gallery_map()
    full = calls[1]["json"]["query"]
    assert "photographer" in full and "performers { id }" in full and "tags { id }" in full


def test_image_and_scene_queries_by_directories():
    def handler(query, variables):
        if query.startswith("query ImageFileMaps"):
            data = {
                f"op{i}": {"images": [{"id": str(i + 1), "visual_files": [{"path": f"{directory}/img.jpg"}]}]}
                for i, directory in enumerate(variables.values())
            }
            return FakeResponse({"data": data})
        if query.startswith("query SceneFileMaps"):
            data = {
                f"op{i}": {"scenes": [{"id": str(i + 1), "files": [{"path": f"{directory}/vid.mp4"}]}]}
                for i, directory in enumerate(variables.values())
            }
            return FakeResponse({"data": data})
        if "findImages" in query:
            return FakeResponse(
                {"data": {"findImages": {"images": [{"id": "4", "visual_files": [{"path": "/d/a.jpg"}]}]}}}
            )
        if "findScenes" in query:
            return FakeResponse({"data": {"findScenes": {"scenes": []}}})
        return FakeResponse({"data": {}})

    client, calls = make_client(handler)
    assert client.get_image_file_map(directories=["/d", "/e"]) == {"/d/img.jpg": "1", "/e/img.jpg": "2"}
    assert "query ImageFileMaps(" in calls[0]["json"]["query"]
    assert client.get_scene_file_map(directories=["/d"]) == {"/d/vid.mp4": "1"}

    client2, calls2 = make_client(handler)
    assert client2.get_image_file_map(root="/root") == {"/d/a.jpg": "4"}
    assert "ImageFileMaps" not in calls2[0]["json"]["query"]
    assert calls2[0]["json"]["variables"] == {"path": "/root"}


def test_query_raises_on_graphql_errors_and_bad_json():
    client, _ = make_client(lambda q, v: FakeResponse({"errors": [{"message": "nope"}]}))
    with pytest.raises(StashError, match="nope"):
        client.query("{ x }")
    bad, _ = make_client(lambda q, v: FakeResponse(ValueError("bad"), status=502, text="not json"))
    with pytest.raises(StashError, match="without JSON"):
        bad.query("{ x }")
    unauthorized, _ = make_client(lambda q, v: FakeResponse({}, status=401))
    with pytest.raises(StashError, match="rejected"):
        unauthorized.query("{ x }")


def test_get_images_modes_trim_fields():
    client, calls = make_client(lambda q, v: FakeResponse({"data": {"findImages": {"images": []}}}))
    client.get_images("/root", mode="gallery_sync")
    assert "photographer" in calls[0]["json"]["query"] and "performers" not in calls[0]["json"]["query"]
    client.get_images("/root", mode="performers")
    assert "performers" in calls[1]["json"]["query"] and "photographer" not in calls[1]["json"]["query"]
    with pytest.raises(ValueError):
        client.get_images("/root", mode="wat")
    client2, calls2 = make_client(lambda q, v: FakeResponse({"data": {"findScenes": {"scenes": []}}}))
    client2.get_scene_objects("/root", mode="performers")
    assert "performers" in calls2[0]["json"]["query"] and "tags" not in calls2[0]["json"]["query"]
