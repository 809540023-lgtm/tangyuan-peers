"""湯圓同行供貨與調貨平台單元測試。"""

from __future__ import annotations

import base64
import io
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from PIL import Image

from app import main as peers_main


class PeersAppTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(self.tmp.name)
        os.environ["PEERS_DB_PATH"] = str(tmp_path / "peers.db")
        os.environ["PEERS_UPLOAD_DIR"] = str(tmp_path / "uploads")
        os.environ["PORTAL_ADMIN_USER"] = "admin"
        os.environ["PORTAL_ADMIN_PASS"] = "peer-secret"
        os.environ["RADAR_WEBHOOK_TOKEN"] = "radar-token-123"
        os.environ["RADAR_PORTAL_URL"] = "https://radar.invalid/"
        self.radar = self.enterContext(patch.object(peers_main.httpx, "get"))
        self.radar.return_value = httpx.Response(200, json={"items": []})
        self.payload = dict(peer_name="供貨測試", phone="test", line_id="test", item_name="可供貨的品名",
                            asking_price="0", notes="不靠備註配對")
        image = io.BytesIO()
        Image.new("RGB", (4, 3)).save(image, "JPEG")
        self.jpeg = image.getvalue()
        peers_main.init_db()
        self.client = TestClient(peers_main.app)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _auth_header(self) -> dict[str, str]:
        tok = base64.b64encode(b"admin:peer-secret").decode("ascii")
        return {"Authorization": f"Basic {tok}"}

    def test_upload_listing_with_image_and_auth_isolation(self) -> None:
        r_up = self.client.post(
            "/api/peers/listings",
            data={
                "peer_name": "阿明設備",
                "line_id": "aming_eq",
                "phone": "0912345678",
                "item_name": "瑞興四門冰箱",
                "category": "冷藏冷凍設備",
                "region": "新北",
                "asking_price": "12000",
            },
            files=[("images", ("fridge.jpg", self.jpeg, "image/jpeg"))],
        )
        self.assertEqual(r_up.status_code, 200, r_up.text)
        res = r_up.json()
        self.assertTrue(res["saved"])
        self.assertEqual(len(res["image_urls"]), 1)
        self.assertIsNone(res["wanted_id"])
        self.radar.assert_not_called()

        # 未授權不可讀取同行名單與個資
        r_unauth = self.client.get("/api/peers/listings")
        self.assertEqual(r_unauth.status_code, 401)

        # 雷達系統可用 X-Radar-Token 讀取同行貨源
        r_tok = self.client.get("/api/peers/listings", headers={"X-Radar-Token": "radar-token-123"})
        self.assertEqual(r_tok.status_code, 200)
        self.assertEqual(r_tok.json()[0]["line_id"], "aming_eq")

        # 圖片可正常讀取
        r_img = self.client.get(res["image_urls"][0])
        self.assertEqual(r_img.status_code, 200)
        self.assertEqual(r_img.content, self.jpeg)

        # 同行可憑 manage_code 標記為已售出
        r_sold = self.client.post(
            f"/api/peers/listings/{res['id']}/status",
            data={"new_status": "sold", "manage_code": res["manage_code"]},
        )
        self.assertEqual(r_sold.status_code, 200)
        self.assertEqual(r_sold.json()["status"], "sold")

        # 管理者可刪除
        r_del = self.client.delete(f"/api/peers/listings/{res['id']}", headers=self._auth_header())
        self.assertEqual(r_del.status_code, 200)

    def test_selected_id_survives_reordering_and_status_change(self) -> None:
        rows = [
            dict(id=7, category="同分類", equipment_name="同名", photo_url="/api/v6/buyer-photos/a.jpg",
                 name="買家機密", contact="機密", max_budget=0),
            dict(id=19, category="同分類", equipment_name="同名", photo_url="https://cdn.invalid/b.png"),
            dict(id=21, category="舊分類", photo_url="javascript:alert(1)"),
        ]
        self.radar.return_value = httpx.Response(200, json={"items": rows})
        feed = self.client.get("/api/peers/wanted")
        self.assertNotIn("機密", feed.text)
        items = feed.json()["items"]
        self.assertEqual(items[0]["photo_url"], "https://radar.invalid/api/v6/buyer-photos/a.jpg")
        self.assertEqual(items[1]["photo_url"], rows[1]["photo_url"])
        self.assertEqual(items[2]["equipment_name"], "舊分類")
        self.assertEqual(items[2]["photo_url"], "")
        self.radar.return_value = httpx.Response(200, json={"items": rows[::-1]})
        response = self.client.post("/api/peers/listings", data={
            **self.payload, "wanted_id": items[0]["id"], "wanted_equipment_name": "偽造名稱",
        })
        self.assertEqual(response.status_code, 200, response.text)
        saved = response.json()
        self.assertEqual(saved["wanted_id"], 7)
        self.assertEqual(saved["wanted_equipment_name"], "同名")
        self.assertEqual(self.radar.call_count, 2)
        self.client.post(f"/api/peers/listings/{saved['id']}/status",
                         data={"new_status": "reserved", "manage_code": saved["manage_code"]})
        row, = self.client.get("/api/peers/listings?status_filter=reserved", headers=self._auth_header()).json()
        self.assertEqual((row["wanted_id"], row["wanted_equipment_name"]), (7, "同名"))
        self.assertEqual((row["item_name"], row["notes"]), (self.payload["item_name"], self.payload["notes"]))

    def test_invalid_or_unavailable_wanted_never_becomes_general_listing(self) -> None:
        def post(key):
            return self.client.post("/api/peers/listings", data={**self.payload, "wanted_id": key},
                                    files={"images": ("test.jpg", self.jpeg, "image/jpeg")})
        for key in ("0", "-1", "1.0", "abc", " ", "", "9007199254740992", ["7", "8"]):
            self.assertEqual(post(key).status_code, 422, key)
        self.radar.assert_not_called()
        self.assertEqual(self.client.get("/api/peers/wanted").json(), {"items": []})
        self.assertEqual(post(42).status_code, 409)
        self.radar.return_value = httpx.Response(200, json={"items": [{"id": 42, "status": "closed"}]})
        self.assertEqual(post(42).status_code, 409)
        for bad in (httpx.Response(500), httpx.Response(200, text="oops"),
                    httpx.Response(200, json={"items": [{"id": 42}, {"id": 42}]})):
            self.radar.return_value = bad
            self.assertEqual(post(42).status_code, 503)
        self.radar.side_effect = httpx.ReadTimeout("timeout")
        self.assertEqual(self.client.get("/api/peers/wanted").status_code, 503)
        self.assertEqual(post(42).status_code, 503)
        self.assertEqual(self.client.get("/api/peers/listings", headers=self._auth_header()).json(), [])
        self.assertEqual(list(peers_main.get_upload_dir().iterdir()), [])
        general = self.client.post("/api/peers/listings", data=self.payload)
        self.assertTrue(general.json()["saved"])

    def test_upload_failure_cleans_only_new_files(self) -> None:
        photo = ("images", ("a.jpg", self.jpeg, "image/jpeg"))
        bad = ("images", ("b.jpg", b"not a photo", "image/jpeg"))
        good = self.client.post("/api/peers/listings", data=self.payload, files=[photo]).json()
        for files in ([photo, bad], [photo] * 7):
            response = self.client.post("/api/peers/listings", data=self.payload, files=files)
            self.assertEqual(response.status_code, 422)
        with peers_main.db_connect() as conn:
            conn.execute("CREATE TRIGGER fail BEFORE INSERT ON peer_listings BEGIN SELECT RAISE(ABORT, 'test'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.client.post("/api/peers/listings", data=self.payload, files=[photo])
        self.assertEqual(len(list(peers_main.get_upload_dir().iterdir())), 1)
        self.assertEqual(self.client.get(good["image_urls"][0]).content, self.jpeg)

    def test_legacy_listings_migrate_twice(self) -> None:
        saved = self.client.post("/api/peers/listings", data=self.payload).json()
        with peers_main.db_connect() as conn:
            conn.execute("ALTER TABLE peer_listings DROP COLUMN wanted_id")
            conn.execute("ALTER TABLE peer_listings DROP COLUMN wanted_equipment_name")
        peers_main.init_db()
        peers_main.init_db()
        row, = self.client.get("/api/peers/listings", headers=self._auth_header()).json()
        self.assertEqual((row["id"], row["manage_code"]), (saved["id"], saved["manage_code"]))
        self.assertIsNone(row["wanted_id"])
        self.assertEqual(row["wanted_equipment_name"], "")

    def test_existing_peer_password_and_token_only_settings(self) -> None:
        os.environ["PEER_ADMIN_PASS"] = os.environ.pop("PORTAL_ADMIN_PASS")
        self.assertEqual(self.client.get("/admin").status_code, 401)
        self.assertEqual(self.client.get("/admin", headers=self._auth_header()).status_code, 200)
        del os.environ["PEER_ADMIN_PASS"]
        self.assertEqual(self.client.get("/api/peers/listings").status_code, 401)
        headers = {"X-Radar-Token": os.environ["RADAR_WEBHOOK_TOKEN"]}
        self.assertEqual(self.client.get("/api/peers/listings", headers=headers).status_code, 200)
        del os.environ["RADAR_WEBHOOK_TOKEN"]
        os.environ["RENDER"] = "true"
        self.assertEqual(self.client.get("/api/peers/listings").status_code, 503)
        self.assertEqual(self.client.get("/api/peers/wanted").status_code, 200)


    def test_supabase_storage_upload_serve_and_cleanup(self) -> None:
        os.environ["SUPABASE_URL"] = "https://supabase.invalid"
        os.environ["SUPABASE_SERVICE_ROLE_KEY"] = "mock-service-key"
        os.environ["SUPABASE_PEER_BUCKET"] = "peer-uploads"
        stored = {}

        def fake_up(bucket, key, content, content_type="image/jpeg"):
            stored[(bucket, key)] = (content, content_type)

        def fake_dl(bucket, key):
            item = stored.get((bucket, key))
            return item[0] if item else None

        def fake_del(bucket, key):
            stored.pop((bucket, key), None)

        with (
            patch.object(peers_main.supabase_storage, "upload_object", side_effect=fake_up),
            patch.object(peers_main.supabase_storage, "download_object", side_effect=fake_dl),
            patch.object(peers_main.supabase_storage, "delete_object", side_effect=fake_del),
        ):
            r = self.client.post(
                "/api/peers/listings",
                data=self.payload,
                files=[("images", ("peer.jpg", self.jpeg, "image/jpeg"))],
            )
            self.assertEqual(r.status_code, 200, r.text)
            url = r.json()["image_urls"][0]
            self.assertEqual(len(stored), 1)
            r_img = self.client.get(url)
            self.assertEqual(r_img.status_code, 200)
            self.assertEqual(r_img.content, self.jpeg)
            with peers_main.db_connect() as conn:
                conn.execute("CREATE TRIGGER fail_sb BEFORE INSERT ON peer_listings BEGIN SELECT RAISE(ABORT, 'test'); END")
            with self.assertRaises(sqlite3.IntegrityError):
                self.client.post(
                    "/api/peers/listings",
                    data=self.payload,
                    files=[("images", ("peer2.jpg", self.jpeg, "image/jpeg"))],
                )
            self.assertEqual(len(stored), 1)


    def test_admin_missing_password_shows_readable_html_not_blank_json(self) -> None:
        with patch.dict(os.environ, {"RENDER": "true", "RADAR_WEBHOOK_TOKEN": "tok-only"}, clear=True):
            res = self.client.get("/admin")
            self.assertEqual(res.status_code, 503)
            self.assertIn("text/html", res.headers.get("content-type", ""))
            self.assertIn("PORTAL_ADMIN_PASS", res.text)
            self.assertIn("DATABASE_URL", res.text)

    def test_wanted_proxy_retries_once_on_cold_start_timeout(self) -> None:
        import httpx

        calls = []

        class OkResp:
            status_code = 200
            def json(self):
                return {"items": [{"id": 7, "equipment_name": "測試設備", "category": "冷藏冷凍設備", "region": "新北", "status": "active"}]}

        def fake_get(url, timeout=None):
            calls.append((url, timeout))
            if len(calls) == 1:
                raise httpx.ReadTimeout("cold start")
            return OkResp()

        with patch("app.main.httpx.get", side_effect=fake_get):
            res = self.client.get("/api/peers/wanted")
            self.assertEqual(res.status_code, 200)
            self.assertEqual(len(res.json()["items"]), 1)
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0][1], 25.0)

if __name__ == "__main__":
    unittest.main()
