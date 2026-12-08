"""転職支援の無料相談フォーム（/api/consulting-career/applications）の項目・選択肢のテスト。

フォームの項目は Instagram広告（career-check）の質問項目に合わせてある。
年齢・最終学歴・重視条件は既存テーブルに列を足さず、相談内容（message）の末尾へ保存する。
"""

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from server import app as app_module

ORIGIN = {"Origin": "http://localhost:8000"}


class CareerApplicationFieldTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.temp.name) / "test.db")
        for item in (
            patch.object(app_module, "DB_PATH", self.db_path),
            patch.object(app_module, "BASE_URL", "http://localhost:8000"),
            patch.object(app_module, "send_career_application_notifications"),
        ):
            item.start()
            self.addCleanup(item.stop)
        self.addCleanup(self.temp.cleanup)
        app_module.init_db()
        self.client = TestClient(app_module.app)

    def payload(self, **overrides):
        data = {
            "client_submission_id": "career_1234567890",
            "website": "",
            "name": "山田 太郎",
            "email": "taro@example.com",
            "phone": "090-1234-5678",
            "age": "28",
            "education": "大学院",
            "industry": "金融・保険",
            "job": "企画・マーケティング",
            "experience": "4~6年目",
            "income": "600〜799万円",
            "area": "戦略、総合",
            "timing": "2〜3か月以内",
            "status": "情報収集中",
            "priority": "成長機会・裁量",
            "message": "ケース面接について相談したい",
            "consent": True,
        }
        data.update(overrides)
        return data

    def post(self, **overrides):
        return self.client.post("/api/consulting-career/applications", json=self.payload(**overrides), headers=ORIGIN)

    def saved_row(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute("SELECT * FROM career_applications").fetchone()
        finally:
            conn.close()

    def test_ad_form_values_are_saved(self):
        response = self.post()
        self.assertEqual(response.status_code, 200, response.text)
        row = self.saved_row()
        self.assertEqual(row["income"], "600〜799万円")
        self.assertEqual(row["timing"], "2〜3か月以内")
        # 新しい項目は message の末尾に残り、元の相談内容も消えない
        self.assertIn("ケース面接について相談したい", row["message"])
        self.assertIn("【年齢】28歳", row["message"])
        self.assertIn("【最終学歴】大学院", row["message"])
        self.assertIn("【次の選択で最も大切にしたいこと】成長機会・裁量", row["message"])

    def test_extra_fields_without_message(self):
        response = self.post(message="")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(self.saved_row()["message"].startswith("【年齢】28歳"))

    def test_previous_form_values_still_accepted(self):
        response = self.post(age="", education="", priority="", income="300~600万円未満", timing="3カ月以内")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.saved_row()["message"], "ケース面接について相談したい")

    def test_invalid_choices_are_rejected(self):
        for field, value in (
            ("income", "ありえない年収"), ("timing", "いつか"), ("education", "宇宙大学"),
            ("priority", "なし"), ("age", "17"), ("age", "81"), ("age", "abc"),
        ):
            with self.subTest(field=field, value=value):
                response = self.post(**{field: value})
                self.assertEqual(response.status_code, 422, response.text)


if __name__ == "__main__":
    unittest.main()
