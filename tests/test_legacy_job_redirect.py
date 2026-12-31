"""旧ジョブ対策講座ページ（/job.html）から最新の申込ページ（/booking.html）への恒久転送のテスト。"""

import unittest

from fastapi.testclient import TestClient
from server import app as app_module


class LegacyJobRedirectTests(unittest.TestCase):
    """/job.html へのアクセスが、表記や HTTP メソッドによらず 301 転送になることを確認する。"""

    def setUp(self):
        """転送先を追わずに応答そのものを確認できるクライアントを用意する。"""
        self.client = TestClient(app_module.app, follow_redirects=False)

    def assert_redirects_to_booking(self, response, expected_location="/booking.html"):
        """応答が指定の転送先への 301 であることを確認する。"""
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response.headers["location"], expected_location)

    def test_job_page_redirects_to_booking(self):
        """クエリなしのアクセスは /booking.html へ 301 で転送される。"""
        self.assert_redirects_to_booking(self.client.get("/job.html"))

    def test_head_request_redirects(self):
        """リンクチェッカーやクローラーが使う HEAD でも旧ページを返さずに転送する。"""
        self.assert_redirects_to_booking(self.client.head("/job.html"))

    def test_alternative_spellings_redirect(self):
        """静的配信が同じファイルに正規化してしまう別表記でも、旧ページを返さずに転送する。"""
        for url in ["/job.html/", "http://testserver//job.html", "/./job.html", "/%6Aob.html", "/%2Fjob.html"]:
            with self.subTest(url=url):
                self.assert_redirects_to_booking(self.client.get(url))
                self.assert_redirects_to_booking(self.client.head(url))

    def test_non_get_methods_are_not_redirected(self):
        """GET/HEAD 以外は転送せず、他の静的ページと同じく 405 を返す。"""
        for method in ["POST", "PUT", "DELETE", "PATCH"]:
            with self.subTest(method=method):
                self.assertEqual(self.client.request(method, "/job.html").status_code, 405)

    def test_query_string_is_kept(self):
        """広告計測などのクエリ文字列は転送先にそのまま引き継がれる。"""
        response = self.client.get("/job.html?utm_source=google&utm_campaign=job")
        self.assert_redirects_to_booking(response, "/booking.html?utm_source=google&utm_campaign=job")

    def test_booking_page_is_still_served(self):
        """転送先の /booking.html は通常どおり配信される。"""
        response = self.client.get("/booking.html")
        self.assertEqual(response.status_code, 200)
        self.assertIn("ジョブ対策講座", response.text)

    def test_other_pages_are_not_redirected(self):
        """転送の対象は旧ページだけで、他のページは通常どおり配信される。"""
        for url in ["/services.html", "/lp-training.html", "/"]:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)


if __name__ == "__main__":
    unittest.main()
