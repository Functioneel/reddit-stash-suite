import time

import requests


class StashError(Exception):
    pass


# Reddit media is mostly small clips and images; generating slow previews, sprites and phashes for
# every downloaded item saturates the Stash host. Thumbnails/covers are cheap and keep the UI usable.
DEFAULT_SCAN_OPTIONS = {
    "rescan": False,
    "scanGenerateCovers": True,
    "scanGeneratePreviews": False,
    "scanGenerateImagePreviews": False,
    "scanGenerateSprites": False,
    "scanGeneratePhashes": False,
    "scanGenerateImagePhashes": False,
    "scanGenerateThumbnails": True,
    "scanGenerateClipPreviews": False,
}


class StashClient:
    def __init__(self, url, api_key, timeout=60):
        self.url = url.rstrip("/")
        self.endpoint = f"{self.url}/graphql"
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers["Content-Type"] = "application/json"
        if api_key:
            self.session.headers["ApiKey"] = api_key

    @classmethod
    def from_config(cls, config):
        return cls(config["stash"]["url"], config["stash"]["api_key"])

    def _post_raw(self, query, variables=None):
        """POST one GraphQL document and return the decoded JSON without raising on GraphQL errors."""
        try:
            response = self.session.post(
                self.endpoint,
                json={"query": query, "variables": variables or {}},
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise StashError(f"Stash not reachable at {self.endpoint}: {exc}") from exc

        if response.status_code in (401, 403):
            raise StashError(f"Stash rejected the API key (HTTP {response.status_code})")

        try:
            result = response.json()
        except ValueError:
            raise StashError(
                f"Stash returned HTTP {response.status_code} without JSON: {response.text[:200]}"
            ) from None

        if not isinstance(result, dict):
            raise StashError(f"Stash returned an unexpected GraphQL response: {str(result)[:200]}")
        if response.status_code >= 400 and not result.get("errors"):
            raise StashError(f"Stash returned HTTP {response.status_code}: {response.text[:200]}")
        return result

    def query(self, query, variables=None):
        result = self._post_raw(query, variables)
        if result.get("errors"):
            messages = "; ".join(error.get("message", str(error)) for error in result["errors"])
            raise StashError(f"GraphQL error: {messages}")
        if "data" not in result:
            raise StashError("GraphQL response has no data")
        return result["data"]

    def mutate_batch(self, operations, chunk_size=50):
        """Run input-object mutations in aliased GraphQL batches.

        Each operation is {"field": "imageUpdate", "input_type": "ImageUpdateInput", "input": {...}}
        and optionally "select" (default "id"). Returns one {"ok": bool, "data": ..., "error": ...}
        per operation, in order. Transport/protocol failures raise StashError; per-operation
        GraphQL errors are reported on the matching result entry.
        """
        results = []
        if not operations:
            return results
        chunk_size = max(1, int(chunk_size))
        for start in range(0, len(operations), chunk_size):
            chunk = operations[start : start + chunk_size]
            var_defs = []
            fields = []
            variables = {}
            aliases = []
            for index, operation in enumerate(chunk):
                alias = f"op{index}"
                aliases.append((alias, operation))
                var_defs.append(f"${alias}: {operation['input_type']}!")
                if "select" in operation and operation["select"] is None:
                    fields.append(f"{alias}: {operation['field']}(input: ${alias})")
                else:
                    select = operation.get("select") or "id"
                    fields.append(f"{alias}: {operation['field']}(input: ${alias}) {{ {select} }}")
                variables[alias] = operation["input"]
            document = "mutation Batch(" + ", ".join(var_defs) + ") { " + " ".join(fields) + " }"
            result = self._post_raw(document, variables)
            data = result.get("data") or {}
            errors = result.get("errors") or []
            by_alias = {}
            global_errors = []
            for error in errors:
                path = error.get("path") or []
                message = error.get("message", str(error))
                if path:
                    by_alias.setdefault(str(path[0]), []).append(message)
                else:
                    global_errors.append(message)
            chunk_results = []
            for alias, _operation in aliases:
                if alias in by_alias:
                    chunk_results.append({"ok": False, "error": "; ".join(by_alias[alias])})
                elif global_errors:
                    chunk_results.append({"ok": False, "error": "; ".join(global_errors)})
                elif alias in data and data[alias] is not None:
                    value = data[alias]
                    if value is False:
                        chunk_results.append({"ok": False, "data": value, "error": "mutation returned false"})
                    else:
                        chunk_results.append({"ok": True, "data": value})
                else:
                    chunk_results.append({"ok": False, "error": "empty GraphQL response"})
            # A failed field can prevent later aliases in the same mutation document from running.
            # Retry those skipped aliases one-by-one so a single bad object does not hide the
            # outcome of other objects in the batch.
            for index, result in enumerate(chunk_results):
                if not result["ok"] and result["error"] == "empty GraphQL response" and len(chunk) > 1:
                    chunk_results[index] = self.mutate_batch([chunk[index]], chunk_size=1)[0]
            results.extend(chunk_results)
        return results

    def _batched_object_query(self, kind, object_ids, fields, chunk_size=100):
        """{id: selected fields dict or None} for scenes/images using aliased queries."""
        ids = sorted({str(object_id) for object_id in object_ids if object_id is not None})
        if not ids:
            return {}
        find, _, _ = self._OBJECTS[kind]
        result = {}
        chunk_size = max(1, int(chunk_size))
        for start in range(0, len(ids), chunk_size):
            chunk = ids[start : start + chunk_size]
            var_defs = []
            fields_list = []
            variables = {}
            for index, object_id in enumerate(chunk):
                alias = f"op{index}"
                var_defs.append(f"${alias}: ID!")
                fields_list.append(f"{alias}: {find}(id: ${alias}) {{ {fields} }}")
                variables[alias] = object_id
            document = "query Objects(" + ", ".join(var_defs) + ") { " + " ".join(fields_list) + " }"
            payload = self._post_raw(document, variables)
            if payload.get("errors"):
                messages = "; ".join(error.get("message", str(error)) for error in payload["errors"])
                raise StashError(f"GraphQL error: {messages}")
            data = payload.get("data") or {}
            for index, object_id in enumerate(chunk):
                result[object_id] = data.get(f"op{index}")
        return result

    def get_o_counters(self, kind, object_ids, chunk_size=100):
        """{id: o_counter or None} for scenes/images using aliased queries instead of one call each."""
        found = self._batched_object_query(kind, object_ids, "id o_counter", chunk_size)
        return {object_id: None if obj is None else int(obj.get("o_counter") or 0) for object_id, obj in found.items()}

    def get_performer_sets(self, kind, object_ids, chunk_size=100):
        """{id: set(performer ids) or None if the object no longer exists}."""
        found = self._batched_object_query(kind, object_ids, "id performers { id }", chunk_size)
        return {
            object_id: None if obj is None else {str(performer["id"]) for performer in obj.get("performers") or []}
            for object_id, obj in found.items()
        }

    # Performers

    def get_reddit_performers(self):
        data = self.query(
            """
            query {
              findPerformers(
                performer_filter: { url: { value: "reddit.com", modifier: INCLUDES } }
                filter: { per_page: -1 }
              ) {
                performers { id name urls }
              }
            }
            """
        )
        return data["findPerformers"]["performers"]

    def count_performers(self):
        data = self.query("query { findPerformers(filter: { per_page: 0 }) { count } }")
        return data["findPerformers"]["count"]

    # Scans and jobs

    def scan_path(self, path, options=None):
        """Start a scan of one path or a list of paths. Returns the job ID.

        Heavy Stash media generation (slow previews, sprites, phashes) is disabled by default for
        agent scans; callers can override individual flags through options.
        """
        paths = [path] if isinstance(path, str) else list(path)
        payload = dict(DEFAULT_SCAN_OPTIONS)
        if options:
            payload.update(options)
        payload["paths"] = paths
        data = self.query(
            "mutation($input: ScanMetadataInput!) { metadataScan(input: $input) }",
            {"input": payload},
        )
        return data["metadataScan"]

    def wait_for_job(self, job_id, timeout=1800, interval=1.0):
        """Wait until a Stash job leaves the queue. Returns its last known status."""
        deadline = time.monotonic() + timeout
        status = None

        while time.monotonic() < deadline:
            data = self.query(
                "query($input: FindJobInput!) { findJob(input: $input) { status progress error } }",
                {"input": {"id": str(job_id)}},
            )
            job = data["findJob"]
            if job is None:
                return status or "FINISHED"

            status = job["status"]
            if status in ("FINISHED", "CANCELLED", "FAILED"):
                return status

            time.sleep(interval)

        return "TIMEOUT"

    def generate_scene_media(self, scene_ids, previews=False):
        scene_ids = sorted({str(scene_id) for scene_id in scene_ids if scene_id is not None})
        if not scene_ids:
            return None

        data = self.query(
            "mutation($input: GenerateMetadataInput!) { metadataGenerate(input: $input) }",
            {
                "input": {
                    "covers": True,
                    "previews": bool(previews),
                    "sprites": False,
                    "phashes": False,
                    "sceneIDs": scene_ids,
                    "overwrite": False,
                }
            },
        )
        return data["metadataGenerate"]

    # Files below the download root

    def get_scene_file_map(self, root=None, directories=None):
        if directories:
            result = {}
            unique = sorted({str(directory) for directory in directories if directory})
            for start in range(0, len(unique), 50):
                chunk = unique[start : start + 50]
                var_defs, fields, variables = [], [], {}
                for index, directory in enumerate(chunk):
                    alias = f"op{index}"
                    var_defs.append(f"${alias}: String!")
                    fields.append(
                        f"{alias}: findScenes(scene_filter: {{ path: {{ value: ${alias}, modifier: INCLUDES }} }}, "
                        "filter: { per_page: -1 }) { scenes { id files { path } } }"
                    )
                    variables[alias] = directory
                document = "query SceneFileMaps(" + ", ".join(var_defs) + ") { " + " ".join(fields) + " }"
                data = self.query(document, variables)
                for index in range(len(chunk)):
                    for scene in (data.get(f"op{index}") or {}).get("scenes") or []:
                        for file in scene.get("files") or []:
                            if file.get("path"):
                                result[file["path"]] = scene["id"]
            return result

        data = self.query(
            """
            query($path: String!) {
              findScenes(
                scene_filter: { path: { value: $path, modifier: INCLUDES } }
                filter: { per_page: -1 }
              ) {
                scenes { id files { path } }
              }
            }
            """,
            {"path": root},
        )
        return {file["path"]: scene["id"] for scene in data["findScenes"]["scenes"] for file in scene["files"]}

    def get_scene_objects(self, root, mode="full"):
        """Scenes below root with their linked tags/performers (for batch linking without N+1 queries)."""
        fields = {
            "full": "id files { path } tags { id } performers { id }",
            "performers": "id files { path } performers { id }",
        }.get(mode)
        if fields is None:
            raise ValueError(f"Unknown scene fields mode: {mode}")
        data = self.query(
            f"""
            query($path: String!) {{
              findScenes(
                scene_filter: {{ path: {{ value: $path, modifier: INCLUDES }} }}
                filter: {{ per_page: -1 }}
              ) {{
                scenes {{ {fields} }}
              }}
            }}
            """,
            {"path": root},
        )
        return data["findScenes"]["scenes"]

    def get_images(self, root, mode="full"):
        visual_files = "visual_files { ... on ImageFile { path } ... on VideoFile { path } }"
        fields = {
            "full": f"id photographer galleries {{ id }} tags {{ id }} performers {{ id }} {visual_files}",
            "gallery_sync": f"id photographer galleries {{ id }} tags {{ id }} {visual_files}",
            "performers": f"id performers {{ id }} {visual_files}",
            "reconcile": f"id {visual_files}",
        }.get(mode)
        if fields is None:
            raise ValueError(f"Unknown image fields mode: {mode}")
        data = self.query(
            f"""
            query($path: String!) {{
              findImages(
                image_filter: {{ path: {{ value: $path, modifier: INCLUDES }} }}
                filter: {{ per_page: -1 }}
              ) {{
                images {{ {fields} }}
              }}
            }}
            """,
            {"path": root},
        )
        return data["findImages"]["images"]

    def get_image_file_map(self, root=None, directories=None):
        visual_files = "visual_files { ... on ImageFile { path } ... on VideoFile { path } }"
        result = {}
        if directories:
            unique = sorted({str(directory) for directory in directories if directory})
            for start in range(0, len(unique), 50):
                chunk = unique[start : start + 50]
                var_defs, fields, variables = [], [], {}
                for index, directory in enumerate(chunk):
                    alias = f"op{index}"
                    var_defs.append(f"${alias}: String!")
                    fields.append(
                        f"{alias}: findImages(image_filter: {{ path: {{ value: ${alias}, modifier: INCLUDES }} }}, "
                        f"filter: {{ per_page: -1 }}) {{ images {{ id {visual_files} }} }}"
                    )
                    variables[alias] = directory
                document = "query ImageFileMaps(" + ", ".join(var_defs) + ") { " + " ".join(fields) + " }"
                data = self.query(document, variables)
                for index in range(len(chunk)):
                    for image in (data.get(f"op{index}") or {}).get("images") or []:
                        for visual_file in image.get("visual_files") or []:
                            if visual_file.get("path"):
                                result[visual_file["path"]] = image["id"]
            return result

        data = self.query(
            f"""
            query($path: String!) {{
              findImages(
                image_filter: {{ path: {{ value: $path, modifier: INCLUDES }} }}
                filter: {{ per_page: -1 }}
              ) {{
                images {{ id {visual_files} }}
              }}
            }}
            """,
            {"path": root},
        )
        for image in data["findImages"]["images"]:
            for visual_file in image.get("visual_files") or []:
                if visual_file.get("path"):
                    result[visual_file["path"]] = image["id"]
        return result

    # Galleries

    @staticmethod
    def _gallery_fields(light=False):
        if light:
            return "id title urls scenes { id urls files { id } }"
        return (
            "id title urls photographer tags { id name } "
            "scenes { id title urls files { id } tags { id } } performers { id }"
        )

    def get_reddit_gallery_map(self, light=False):
        data = self.query(
            f"""
            query {{
              findGalleries(
                gallery_filter: {{ url: {{ value: "reddit.com", modifier: INCLUDES }} }}
                filter: {{ per_page: -1 }}
              ) {{
                galleries {{ {self._gallery_fields(light)} }}
              }}
            }}
            """
        )
        result = {}
        for gallery in data["findGalleries"]["galleries"]:
            for url in gallery.get("urls") or []:
                result.setdefault(url, gallery)
        return result

    def find_gallery_by_url(self, url, light=False):
        data = self.query(
            f"""
            query($url: String!) {{
              findGalleries(
                gallery_filter: {{ url: {{ value: $url, modifier: INCLUDES }} }}
                filter: {{ per_page: -1 }}
              ) {{
                galleries {{ {self._gallery_fields(light)} }}
              }}
            }}
            """,
            {"url": url},
        )
        return next((g for g in data["findGalleries"]["galleries"] if url in (g.get("urls") or [])), None)

    def create_gallery(self, title, url, extra_urls=None, photographer=None, performer_ids=None):
        urls = [url] if url else []
        for extra in extra_urls or []:
            if extra and extra not in urls:
                urls.append(extra)
        payload = {"title": title, "urls": urls}
        if photographer:
            payload["photographer"] = photographer
        if performer_ids:
            payload["performer_ids"] = sorted({str(performer_id) for performer_id in performer_ids})
        data = self.query(
            "mutation($input: GalleryCreateInput!) { galleryCreate(input: $input) { id } }",
            {"input": payload},
        )
        return data["galleryCreate"]["id"]

    def update_gallery_urls(self, gallery_id, urls):
        self.query(
            "mutation($input: GalleryUpdateInput!) { galleryUpdate(input: $input) { id } }",
            {"input": {"id": str(gallery_id), "urls": [url for url in urls if url]}},
        )

    def update_gallery_title(self, gallery_id, title):
        self.query(
            "mutation($input: GalleryUpdateInput!) { galleryUpdate(input: $input) { id } }",
            {"input": {"id": str(gallery_id), "title": title}},
        )

    def update_gallery_photographer(self, gallery_id, photographer):
        self.query(
            "mutation($input: GalleryUpdateInput!) { galleryUpdate(input: $input) { id } }",
            {"input": {"id": str(gallery_id), "photographer": photographer}},
        )

    def update_image_photographer(self, image_id, photographer):
        self.query(
            "mutation($input: ImageUpdateInput!) { imageUpdate(input: $input) { id } }",
            {"input": {"id": str(image_id), "photographer": photographer}},
        )

    def add_gallery_images(self, gallery_id, image_ids):
        if not image_ids:
            return None

        return self.query(
            "mutation($input: GalleryAddInput!) { addGalleryImages(input: $input) }",
            {"input": {"gallery_id": str(gallery_id), "image_ids": [str(image_id) for image_id in image_ids]}},
        )

    def create_fileless_scene(self, title, urls, gallery_id=None):
        """Create a fileless scene (placeholder / Climax companion) and return its ID."""
        payload = {"title": title, "urls": [url for url in urls if url]}
        if gallery_id is not None:
            payload["gallery_ids"] = [str(gallery_id)]
        data = self.query(
            "mutation($input: SceneCreateInput!) { sceneCreate(input: $input) { id } }",
            {"input": payload},
        )
        return str(data["sceneCreate"]["id"])

    def set_gallery_scene_ids(self, gallery_id, scene_ids):
        self.query(
            "mutation($input: GalleryUpdateInput!) { galleryUpdate(input: $input) { id } }",
            {"input": {"id": str(gallery_id), "scene_ids": sorted({str(scene_id) for scene_id in scene_ids})}},
        )

    def get_gallery_scenes(self, gallery_id):
        data = self.query(
            "query($id: ID!) { findGallery(id: $id) { id scenes { id title urls files { id } } } }",
            {"id": str(gallery_id)},
        )
        gallery = data.get("findGallery")
        return None if gallery is None else gallery.get("scenes") or []

    def get_gallery_scene_ids(self, gallery_id):
        data = self.query(
            "query($id: ID!) { findGallery(id: $id) { id scenes { id } } }",
            {"id": str(gallery_id)},
        )
        gallery = data.get("findGallery")
        if gallery is None:
            return None
        return {str(scene["id"]) for scene in gallery.get("scenes") or []}

    def add_gallery_scenes(self, gallery_id, scene_ids):
        """Attach scenes (e.g. redgifs videos) to a gallery, keeping existing scenes."""
        wanted = {str(scene_id) for scene_id in scene_ids}
        if not wanted:
            return None
        existing = self.get_gallery_scene_ids(gallery_id)
        if existing is None:
            return None
        merged = existing | wanted
        return self.query(
            "mutation($input: GalleryUpdateInput!) { galleryUpdate(input: $input) { id } }",
            {"input": {"id": str(gallery_id), "scene_ids": sorted(merged)}},
        )

    # Performer links on scenes, images and galleries

    _OBJECTS = {
        "scene": ("findScene", "sceneUpdate", "SceneUpdateInput"),
        "image": ("findImage", "imageUpdate", "ImageUpdateInput"),
        "gallery": ("findGallery", "galleryUpdate", "GalleryUpdateInput"),
    }

    def get_performer_ids(self, kind, object_id):
        """Performer IDs on a Stash object, or None if the object does not exist."""
        find, _, _ = self._OBJECTS[kind]
        data = self.query(
            f"query($id: ID!) {{ {find}(id: $id) {{ id performers {{ id }} }} }}",
            {"id": str(object_id)},
        )
        obj = data[find]
        if obj is None:
            return None
        return {str(performer["id"]) for performer in obj["performers"]}

    def add_performer(self, kind, object_id, performer_id, existing=None):
        """Add a performer without touching existing ones.

        Returns "added", "exists" or "missing" (object no longer in Stash).
        Pass existing (known performer IDs) to skip the lookup query.
        """
        if existing is None:
            existing = self.get_performer_ids(kind, object_id)
            if existing is None:
                return "missing"
        else:
            existing = {str(value) for value in existing}

        performer_id = str(performer_id)
        if performer_id in existing:
            return "exists"

        _, update, input_type = self._OBJECTS[kind]
        self.query(
            f"mutation($input: {input_type}!) {{ {update}(input: $input) {{ id }} }}",
            {"input": {"id": str(object_id), "performer_ids": sorted(existing | {performer_id})}},
        )
        return "added"

    def set_performer_ids(self, kind, object_id, performer_ids):
        """Replace the performers of a scene, image or gallery with performer_ids."""
        _, update, input_type = self._OBJECTS[kind]
        self.query(
            f"mutation($input: {input_type}!) {{ {update}(input: $input) {{ id }} }}",
            {"input": {"id": str(object_id), "performer_ids": sorted({str(i) for i in performer_ids})}},
        )

    def remove_performer(self, kind, object_id, performer_id):
        """Remove one performer from a scene, image or gallery, keeping the others.

        Returns "removed", "absent" or "missing" (object no longer in Stash).
        """
        existing = self.get_performer_ids(kind, object_id)
        if existing is None:
            return "missing"

        performer_id = str(performer_id)
        if performer_id not in existing:
            return "absent"

        self.set_performer_ids(kind, object_id, existing - {performer_id})
        return "removed"

    def get_tag_ids(self, kind, object_id):
        find, _, _ = self._OBJECTS[kind]
        data = self.query(
            f"query($id: ID!) {{ {find}(id: $id) {{ id tags {{ id }} }} }}",
            {"id": str(object_id)},
        )
        obj = data.get(find)
        if obj is None:
            return None
        return {str(tag["id"]) for tag in obj.get("tags") or []}

    def add_tag(self, kind, object_id, tag_id, existing=None):
        """Add a tag to a scene, image or gallery without touching existing tags.

        Pass existing (known tag IDs) to skip the lookup query.
        """
        if existing is None:
            existing = self.get_tag_ids(kind, object_id)
            if existing is None:
                return "missing"
        else:
            existing = {str(value) for value in existing}
        tag_id = str(tag_id)
        if tag_id in existing:
            return "exists"
        _, update, input_type = self._OBJECTS[kind]
        self.query(
            f"mutation($input: {input_type}!) {{ {update}(input: $input) {{ id }} }}",
            {"input": {"id": str(object_id), "tag_ids": sorted(existing | {tag_id})}},
        )
        return "added"

    def clear_performers(self, kind, object_id):
        """Remove all performers from a scene, image or gallery. Returns how many links were removed."""
        existing = self.get_performer_ids(kind, object_id)
        if not existing:
            return 0
        self.set_performer_ids(kind, object_id, set())
        return len(existing)

    def get_performer(self, performer_id):
        data = self.query(
            "query($id: ID!) { findPerformer(id: $id) { id name urls } }",
            {"id": str(performer_id)},
        )
        return data.get("findPerformer")

    # o_counter (O Count) and retention deletion

    def get_o_counter(self, kind, object_id):
        find, _, _ = self._OBJECTS[kind]
        data = self.query(
            f"query($id: ID!) {{ {find}(id: $id) {{ id o_counter }} }}",
            {"id": str(object_id)},
        )
        obj = data.get(find)
        return int(obj.get("o_counter") or 0) if obj else 0

    def object_exists(self, kind, object_id):
        find, _, _ = self._OBJECTS[kind]
        data = self.query(
            f"query($id: ID!) {{ {find}(id: $id) {{ id }} }}",
            {"id": str(object_id)},
        )
        return data.get(find) is not None

    def destroy_scene(self, scene_id, delete_file=True):
        if not self.object_exists("scene", scene_id):
            return False
        self.query(
            "mutation($input: SceneDestroyInput!) { sceneDestroy(input: $input) }",
            {"input": {"id": str(scene_id), "delete_file": delete_file, "delete_generated": True}},
        )
        return True

    def destroy_image(self, image_id, delete_file=True):
        if not self.object_exists("image", image_id):
            return False
        self.query(
            "mutation($input: ImageDestroyInput!) { imageDestroy(input: $input) }",
            {"input": {"id": str(image_id), "delete_file": delete_file, "delete_generated": True}},
        )
        return True

    def destroy_gallery(self, gallery_id):
        if not self.object_exists("gallery", gallery_id):
            return False
        self.query(
            "mutation($input: GalleryDestroyInput!) { galleryDestroy(input: $input) }",
            {"input": {"ids": [str(gallery_id)], "delete_file": False, "delete_generated": True}},
        )
        return True
