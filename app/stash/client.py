import time

import requests


class StashError(Exception):
    pass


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

    def query(self, query, variables=None):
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

        if result.get("errors"):
            messages = "; ".join(error.get("message", str(error)) for error in result["errors"])
            raise StashError(f"GraphQL error: {messages}")

        response.raise_for_status()
        return result["data"]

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

    def scan_path(self, path):
        """Start a scan of one path or a list of paths. Returns the job ID."""
        paths = [path] if isinstance(path, str) else list(path)
        data = self.query(
            "mutation($input: ScanMetadataInput!) { metadataScan(input: $input) }",
            {"input": {"paths": paths}},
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

    def generate_scene_media(self, scene_ids):
        scene_ids = sorted({str(scene_id) for scene_id in scene_ids if scene_id is not None})
        if not scene_ids:
            return None

        data = self.query(
            "mutation($input: GenerateMetadataInput!) { metadataGenerate(input: $input) }",
            {"input": {"covers": True, "previews": True, "sceneIDs": scene_ids, "overwrite": False}},
        )
        return data["metadataGenerate"]

    # Files below the download root

    def get_scene_file_map(self, root):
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

    def get_scene_objects(self, root):
        """Scenes below root with their linked tags/performers (for batch linking without N+1 queries)."""
        data = self.query(
            """
            query($path: String!) {
              findScenes(
                scene_filter: { path: { value: $path, modifier: INCLUDES } }
                filter: { per_page: -1 }
              ) {
                scenes {
                  id
                  files { path }
                  tags { id }
                  performers { id }
                }
              }
            }
            """,
            {"path": root},
        )
        return data["findScenes"]["scenes"]

    def get_images(self, root):
        data = self.query(
            """
            query($path: String!) {
              findImages(
                image_filter: { path: { value: $path, modifier: INCLUDES } }
                filter: { per_page: -1 }
              ) {
                images {
                  id
                  photographer
                  galleries { id }
                  tags { id }
                  performers { id }
                  visual_files {
                    ... on ImageFile { path }
                    ... on VideoFile { path }
                  }
                }
              }
            }
            """,
            {"path": root},
        )
        return data["findImages"]["images"]

    def get_image_file_map(self, root):
        result = {}
        for image in self.get_images(root):
            for visual_file in image.get("visual_files") or []:
                if visual_file.get("path"):
                    result[visual_file["path"]] = image["id"]
        return result

    # Galleries

    def get_reddit_gallery_map(self):
        data = self.query(
            """
            query {
              findGalleries(
                gallery_filter: { url: { value: "reddit.com", modifier: INCLUDES } }
                filter: { per_page: -1 }
              ) {
                galleries { id title urls photographer tags { id name } scenes { id title urls files { id } tags { id } } performers { id } }
              }
            }
            """
        )
        result = {}
        for gallery in data["findGalleries"]["galleries"]:
            for url in gallery.get("urls") or []:
                result.setdefault(url, gallery)
        return result

    def find_gallery_by_url(self, url):
        data = self.query(
            """
            query($url: String!) {
              findGalleries(
                gallery_filter: { url: { value: $url, modifier: INCLUDES } }
                filter: { per_page: -1 }
              ) {
                galleries { id title urls photographer tags { id name } scenes { id title urls files { id } tags { id } } performers { id } }
              }
            }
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
