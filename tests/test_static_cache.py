import unittest

from app.main import app


class StaticCacheTest(unittest.TestCase):
    def test_browsers_do_not_store_page_files(self) -> None:
        for path in ("/", "/static/auth.html", "/static/auth.js", "/static/passkey.js", "/static/admin.html",
                     "/static/delete-account.html", "/static/styles.css", "/static/sw.js"):
            with self.subTest(path=path):
                scope = {"type": "http", "method": "GET", "path": path, "headers": [], "client": ("127.0.0.1", 0)}
                status, headers, body = app.handle(scope, b"")
                self.assertEqual(status, 200)
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertTrue(body)


if __name__ == "__main__":
    unittest.main()
