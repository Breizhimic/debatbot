"""Tests des routes web liées à la PWA et à l'accès distant (aucun appel à Ollama)."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from debatbot.web import app  # noqa: E402


class PwaRoutesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)

    def test_manifest_served_at_root(self):
        r = self.client.get("/manifest.webmanifest")
        self.assertEqual(r.status_code, 200)
        self.assertIn("application/manifest+json", r.headers["content-type"])
        manifest = r.json()
        self.assertEqual(manifest["display"], "standalone")
        self.assertEqual(manifest["scope"], "/")
        for icon in manifest["icons"]:
            self.assertEqual(self.client.get(icon["src"]).status_code, 200, icon["src"])

    def test_service_worker_root_scope_and_no_cache(self):
        r = self.client.get("/sw.js")
        self.assertEqual(r.status_code, 200)
        self.assertIn("javascript", r.headers["content-type"])
        self.assertEqual(r.headers.get("cache-control"), "no-cache")
        # le service worker ne doit jamais mettre l'API ni le flux SSE en cache
        self.assertIn('startsWith("/api/")', r.text)

    def test_index_has_ios_pwa_tags(self):
        html = self.client.get("/").text
        for tag in ('rel="manifest"', 'rel="apple-touch-icon"', "apple-mobile-web-app-capable", "viewport-fit=cover"):
            self.assertIn(tag, html)

    def test_archives_list_example_and_serve_it(self):
        items = self.client.get("/api/archives").json()
        example = next(a for a in items if a["example"])
        self.assertTrue(example["title"])
        page = self.client.get(example["html"])
        self.assertEqual(page.status_code, 200)
        self.assertIn("DebatRender.renderExport", page.text)

    def test_archives_cannot_escape_directory(self):
        self.assertEqual(self.client.get("/exports/../config.yaml").status_code, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
