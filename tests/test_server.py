import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import server


class ServerApiTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        data = Path(self.tempdir.name)
        self.paths = patch.multiple(
            server,
            DATA=data,
            SEEDS=data / "seeds.json",
            LOCAL_PHOTOS=data / "photos.json",
            SOURCE_CONFIG=data / "source.json",
            REMOTE_PHOTOS=data / "remote-photos.json",
            PROJECTS_DIR=data / "projects",
            WRITE_TOKEN="",
        )
        self.paths.start()
        (data / "photos.json").write_text(
            json.dumps({"photos": [{"id": "local-1", "thumb": "thumbs/1.jpg", "date": "2026-08-11"}], "dates": ["2026-08-11"]}),
            encoding="utf-8",
        )
        self.client = server.app.test_client()

    def tearDown(self):
        self.paths.stop()
        self.tempdir.cleanup()

    def test_health_and_local_photos(self):
        health = self.client.get("/api/health")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.get_json()["backend"], "flask")

        photos = self.client.get("/api/photos")
        self.assertEqual(photos.status_code, 200)
        self.assertEqual(photos.headers["X-BPS-Photo-Source"], "local")
        self.assertEqual(photos.get_json()["photos"][0]["id"], "local-1")

    def test_only_public_static_files_are_served(self):
        response = self.client.get("/styles.css")
        self.assertEqual(response.status_code, 200)
        response.close()
        self.assertEqual(self.client.get("/server.py").status_code, 404)
        self.assertEqual(self.client.get("/data/source.json").status_code, 404)

    def test_seeds_round_trip(self):
        payload = {"byFloor": {"UG": [{"id": "photo-1", "x": 1, "y": 2}]}}
        saved = self.client.post("/api/seeds", json=payload)
        self.assertEqual(saved.status_code, 200)

        loaded = self.client.get("/api/seeds").get_json()
        self.assertEqual(loaded["byFloor"], payload["byFloor"])
        self.assertIsNotNone(loaded["updatedAt"])

    def test_invalid_seeds_are_rejected(self):
        response = self.client.post("/api/seeds", json={"byFloor": []})
        self.assertEqual(response.status_code, 400)

    def test_write_token_protects_changes(self):
        with patch.object(server, "WRITE_TOKEN", "secret"):
            denied = self.client.post("/api/seeds", json={"byFloor": {}})
            allowed = self.client.post(
                "/api/seeds",
                json={"byFloor": {}},
                headers={"X-BPS-Token": "secret"},
            )
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(allowed.status_code, 200)

    def test_remote_source_is_cached_and_activated(self):
        manifest = {
            "photos": [{"id": "remote-1", "thumb": "https://cdn.example/photo.jpg", "date": "2026-08-12"}],
            "dates": ["2026-08-12"],
            "syncedAt": "2026-08-12T00:00:00+00:00",
        }
        with patch.object(server, "_download_manifest", return_value=manifest):
            response = self.client.post(
                "/api/source",
                json={"name": "Облако", "url": "https://example.com/photos.json"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["photoCount"], 1)

        photos = self.client.get("/api/photos")
        self.assertEqual(photos.headers["X-BPS-Photo-Source"], "remote")
        self.assertEqual(photos.get_json()["photos"][0]["id"], "remote-1")

    def test_failed_source_does_not_replace_local_source(self):
        with patch.object(server, "_download_manifest", side_effect=server.SourceError("bad source")):
            response = self.client.post("/api/source", json={"url": "https://bad.example/photos.json"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.client.get("/api/photos").headers["X-BPS-Photo-Source"], "local")

    def test_local_addresses_are_blocked(self):
        with self.assertRaises(server.SourceError):
            server._validate_public_url("http://127.0.0.1/photos.json")

    def test_invalid_port_is_rejected(self):
        with self.assertRaises(server.SourceError):
            server._validate_public_url("https://example.com:invalid/photos.json")

    def test_live_photos_root_does_not_serve_stale_bundle(self):
        photos = Path(self.tempdir.name) / "live" / "100_BPS.OSZ" / "04_DOC" / "00_KOR" / "Fotos building"
        photos.mkdir(parents=True)
        source = Path(self.tempdir.name) / "photos-source.json"
        source.write_text(json.dumps({"photosRoot": str(photos)}), encoding="utf-8")
        with patch.object(server, "PHOTOS_SOURCE", source):
            self.assertIsNone(server._active_bundle_dir())
            self.assertEqual(server._job_id_from_photos_root(photos), "100_BPS.OSZ")

    def test_upload_plan_is_stored_in_project_bundle(self):
        data = Path(self.tempdir.name)
        project = data / "projects" / "100_BPS.OSZ"
        (project / "data").mkdir(parents=True)
        (project / "data" / "photos.json").write_text("{}", encoding="utf-8")
        (data / "active-project.json").write_text(
            json.dumps({"id": "100_BPS.OSZ"}),
            encoding="utf-8",
        )
        payload = {
            "floorId": "UG",
            "date": "2026-09-30",
            "fileName": "fund.pdf",
            "contentBase64": base64.b64encode(b"%PDF-1.4 replaced").decode("ascii"),
        }
        with patch.object(server, "PLAN_ROOT", data / "plan"), patch.object(
            server, "FLOORS", data / "floors.json"
        ), patch.object(server, "_photos_root", return_value=None):
            response = self.client.post("/api/plan", json=payload)
        self.assertEqual(response.status_code, 200)
        stored = project / "plan" / "UG" / "fund.pdf"
        self.assertTrue(stored.is_file())
        self.assertEqual(stored.read_bytes(), b"%PDF-1.4 replaced")
        local = data / "plan" / "UG" / "fund.pdf"
        self.assertEqual(local.read_bytes(), b"%PDF-1.4 replaced")

    def test_activate_bundled_copies_seeds_and_floors(self):
        projects = Path(self.tempdir.name) / "projects"
        bundle = projects / "100_BPS.OSZ"
        (bundle / "data").mkdir(parents=True)
        (bundle / "data" / "photos.json").write_text(
            json.dumps({"photos": [{"id": "osz-1"}], "dates": [], "count": 1, "buildStamp": "x"}),
            encoding="utf-8",
        )
        (bundle / "data" / "seeds.json").write_text(
            json.dumps({"byFloor": {"UG": [{"id": "osz-1", "x": 1, "y": 2}]}}),
            encoding="utf-8",
        )
        (bundle / "data" / "floors.json").write_text(
            json.dumps({"activeFloorId": "UG", "floors": [{"id": "UG", "planFile": "site.pdf"}]}),
            encoding="utf-8",
        )
        item = {"id": "100_BPS.OSZ", "photosRoot": "100_BPS.OSZ", "label": "100_BPS.OSZ"}
        meta = Path(self.tempdir.name) / "meta.json"
        floors_path = Path(self.tempdir.name) / "floors.json"
        with patch.multiple(server, META=meta, FLOORS=floors_path):
            payload = server._activate_bundled(item)
        self.assertTrue(payload["ok"])
        seeds = json.loads((Path(self.tempdir.name) / "seeds.json").read_text(encoding="utf-8"))
        floors = json.loads(floors_path.read_text(encoding="utf-8"))
        self.assertEqual(seeds["byFloor"]["UG"][0]["id"], "osz-1")
        self.assertEqual(floors["floors"][0]["planFile"], "site.pdf")

    def test_manifest_relative_urls_become_absolute(self):
        manifest = server._normalise_manifest(
            {"photos": [{"id": "one", "thumb": "thumb/one.jpg", "originalUrl": "original/one.jpg"}]},
            "https://cdn.example/project/photos.json",
        )
        self.assertEqual(manifest["photos"][0]["thumb"], "https://cdn.example/project/thumb/one.jpg")
        self.assertEqual(manifest["photos"][0]["originalUrl"], "https://cdn.example/project/original/one.jpg")


if __name__ == "__main__":
    unittest.main()
