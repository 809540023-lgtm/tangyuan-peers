"""湯圓同行供貨與調貨平台單元測試。"""

from __future__ import annotations

import base64
import os
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app import main as peers_main


class PeersAppTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(self.tmp.name)
        os.environ["PEERS_DB_PATH"] = str(tmp_path / "peers.db")
        os.environ["PEERS_UPLOAD_DIR"] = str(tmp_path / "uploads")
        os.environ["PORTAL_ADMIN_USER"] = "admin"
        os.environ["PORTAL_ADMIN_PASS"] = "peer-secret"
        os.environ["RADAR_WEBHOOK_TOKEN"] = "radar-token-123"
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
            files=[("images", ("fridge.jpg", b"fake-jpeg-bytes", "image/jpeg"))],
        )
        self.assertEqual(r_up.status_code, 200, r_up.text)
        res = r_up.json()
        self.assertTrue(res["saved"])
        self.assertEqual(len(res["image_urls"]), 1)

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


if __name__ == "__main__":
    unittest.main()
