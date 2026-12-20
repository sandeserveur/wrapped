import io
import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import ThreadingHTTPServer
from unittest import mock

os.environ.setdefault("PLEX_TOKEN", "test-token")
os.environ.setdefault("TAUTULLI_KEY", "test-key")
os.environ["TZ"] = "UTC"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app  # noqa: E402


def ts(year, month=6, day=1, hour=12):
    return int(datetime(year, month, day, hour, tzinfo=app.TZ).timestamp())


class FakeResponse(io.BytesIO):
    def __init__(self, payload, headers=None):
        super().__init__(payload)
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def tautulli_response(rows):
    return FakeResponse(json.dumps({"response": {"data": {"data": rows}}}).encode())


class ImgPathTest(unittest.TestCase):
    def test_accepts_plex_thumbs(self):
        for p in ("/library/metadata/123/thumb", "/library/metadata/123/thumb/1699999999", "/library/metadata/9/art/1"):
            self.assertTrue(app.valid_img_path(p), p)

    def test_rejects_traversal_and_injection(self):
        for p in (
            "/library/metadata/../../status/sessions",
            "/library/metadata/1/thumb?X-Plex-Token=x",
            "/library/metadata/1/thumb&url=http://evil",
            "/library/metadata/1/thumb#x",
            "/library/metadata/1/thumb/1\n",
            "/library/metadata/abc/thumb",
            "/library/sections",
            "http://evil/library/metadata/1/thumb",
            "",
        ):
            self.assertFalse(app.valid_img_path(p), p)


class ParseYearTest(unittest.TestCase):
    def test_default_is_current_year(self):
        self.assertEqual(app.parse_year({}), datetime.now(app.TZ).year)

    def test_valid_year(self):
        self.assertEqual(app.parse_year({"year": ["2025"]}), 2025)

    def test_invalid_year(self):
        for raw in ("abc", "", "20250", "-1", "1969", "2025 "):
            self.assertIsNone(app.parse_year({"year": [raw]}), raw)


class TautulliTest(unittest.TestCase):
    def run_with(self, rows, year=2026):
        with mock.patch.object(app.urllib.request, "urlopen", return_value=tautulli_response(rows)):
            return app.tautulli(year)

    def test_zero_play_duration_does_not_fall_back_to_duration(self):
        rows = [
            {"started": ts(2026), "play_duration": 0, "duration": 600, "percent_complete": 0, "player": "Plexamp"},
            {"started": ts(2026), "play_duration": 120, "duration": 600, "percent_complete": 100, "player": "Plexamp"},
        ]
        r = self.run_with(rows)
        self.assertEqual(r["minutes"], 2)
        self.assertEqual(r["plays"], 2)
        self.assertEqual(r["skipped_pct"], 50)
        self.assertEqual(r["player"], "Plexamp")

    def test_missing_play_duration_uses_duration(self):
        r = self.run_with([{"started": ts(2026), "duration": 300}])
        self.assertEqual(r["minutes"], 5)

    def test_filters_other_years(self):
        r = self.run_with([{"started": ts(2025), "play_duration": 60}, {"started": ts(2026), "play_duration": 60}])
        self.assertEqual(r["plays"], 1)

    def test_bad_started_returns_none(self):
        self.assertIsNone(self.run_with([{"started": "bad"}]))
        self.assertIsNone(self.run_with([{"play_duration": 10}]))

    def test_network_error_returns_none(self):
        with mock.patch.object(app.urllib.request, "urlopen", side_effect=OSError("down")):
            self.assertIsNone(app.tautulli(2026))

    def test_no_key_returns_none(self):
        with mock.patch.object(app, "TAUTULLI_KEY", ""):
            self.assertIsNone(app.tautulli(2026))


class CacheTest(unittest.TestCase):
    def setUp(self):
        app.cache.clear()

    def test_result_is_cached(self):
        with mock.patch.object(app, "compute", return_value={"year": 2026}) as compute:
            app.wrapped(2026)
            app.wrapped(2026)
        self.assertEqual(compute.call_count, 1)

    def test_concurrent_access(self):
        errors = []

        def worker(y):
            try:
                for _ in range(50):
                    app.wrapped(y)
            except Exception as e:
                errors.append(e)

        with mock.patch.object(app, "compute", side_effect=lambda y: {"year": y}):
            threads = [threading.Thread(target=worker, args=(2000 + i % 5,)) for i in range(10)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(errors, [])
        self.assertEqual(sorted(app.cache), [2000, 2001, 2002, 2003, 2004])

    def test_cold_cache_computes_once(self):
        started = threading.Event()
        release = threading.Event()

        def slow(y):
            started.set()
            release.wait(5)
            return {"year": y}

        with mock.patch.object(app, "compute", side_effect=slow) as compute:
            threads = [threading.Thread(target=app.wrapped, args=(2026,)) for _ in range(5)]
            for th in threads:
                th.start()
            started.wait(5)
            release.set()
            for th in threads:
                th.join()
        self.assertEqual(compute.call_count, 1)

    def test_stale_data_served_when_upstream_fails(self):
        app.cache[2026] = (0, {"year": 2026, "stale": True})
        with mock.patch.object(app, "compute", side_effect=urllib.error.URLError("down")), \
                mock.patch.object(app, "log"):
            self.assertEqual(app.wrapped(2026), {"year": 2026, "stale": True})

    def test_failure_without_cache_raises(self):
        with mock.patch.object(app, "compute", side_effect=urllib.error.URLError("down")):
            with self.assertRaises(urllib.error.URLError):
                app.wrapped(2026)
        self.assertNotIn(2026, app.cache)


class ComputeTest(unittest.TestCase):
    def test_compute_with_mocked_plex(self):
        hist = [
            {"type": "track", "accountID": 1, "viewedAt": ts(2026, 3, 1, 9), "title": "Song", "grandparentTitle": "Artist", "parentTitle": "Album", "ratingKey": "1", "grandparentThumb": "/library/metadata/5/thumb/1"},
            {"type": "track", "accountID": 1, "viewedAt": ts(2026, 3, 2, 9), "title": "Song", "grandparentTitle": "Artist", "parentTitle": "Album", "ratingKey": "1"},
            {"type": "track", "accountID": 2, "viewedAt": ts(2026, 3, 2, 9), "title": "Other", "grandparentTitle": "X"},
            {"type": "track", "accountID": None, "viewedAt": ts(2026, 3, 2, 9), "title": "Other", "grandparentTitle": "X"},
            {"type": "track", "viewedAt": ts(2026, 3, 2, 9), "title": "Other", "grandparentTitle": "X"},
        ]
        with mock.patch.object(app, "plex_history", return_value=hist), \
                mock.patch.object(app, "library_index", return_value=({"1": 180.0}, {}, {})), \
                mock.patch.object(app, "tautulli", return_value=None):
            r = app.compute(2026)
        self.assertEqual(r["plays"], 2)
        self.assertEqual(r["minutes"], 6)
        self.assertEqual(r["streak"]["days"], 2)
        self.assertEqual(r["top_artists"][0]["name"], "Artist")
        self.assertTrue(app.valid_img_path(urllib.parse.unquote(r["top_artists"][0]["image"][len("/img?p="):])))

    def test_various_artists_resolved_by_title_or_excluded_from_top(self):
        va = {"type": "track", "accountID": 1, "grandparentTitle": "Various Artists", "parentTitle": "Hits", "grandparentThumb": "/library/metadata/9/thumb/1"}
        hist = [
            dict(va, viewedAt=ts(2026, 1, 1, 9), title="Bored"),
            dict(va, viewedAt=ts(2026, 1, 2, 9), title="September"),
            dict(va, viewedAt=ts(2026, 1, 3, 9), title="Fresh"),
            {"type": "track", "accountID": 1, "viewedAt": ts(2026, 1, 4, 9), "title": "Song", "grandparentTitle": "Artist", "parentTitle": "Album"},
        ]
        library = ({}, {}, {"bored": "Billie Eilish"})
        with mock.patch.object(app, "plex_history", return_value=hist), \
                mock.patch.object(app, "library_index", return_value=library), \
                mock.patch.object(app, "tautulli", return_value=None):
            r = app.compute(2026)
        self.assertEqual(r["first"]["artist"], "Billie Eilish")
        self.assertEqual([a["name"] for a in r["top_artists"]], ["Billie Eilish", "Artist"])
        self.assertIsNone(r["top_artists"][0]["image"])
        self.assertEqual(r["distinct_artists"], 3)

    def test_library_index_keeps_only_unambiguous_titles(self):
        tracks = [
            {"ratingKey": "1", "duration": 1000, "title": "Bored", "grandparentTitle": "Billie Eilish"},
            {"ratingKey": "2", "duration": 1000, "title": "Heat Waves", "grandparentTitle": "Various Artists", "originalTitle": "Glass Animals"},
            {"ratingKey": "3", "duration": 1000, "title": "Intro", "grandparentTitle": "A"},
            {"ratingKey": "4", "duration": 1000, "title": "Intro", "grandparentTitle": "B"},
            {"ratingKey": "5", "duration": 1000, "title": "Fresh", "grandparentTitle": "Various Artists"},
        ]

        def fake_plex(path, **params):
            if path == "/library/sections":
                return {"Directory": [{"type": "artist", "key": "3"}, {"type": "movie", "key": "1"}]}
            return {"Metadata": tracks}

        with mock.patch.object(app, "plex", side_effect=fake_plex):
            _, _, artist_by_title = app.library_index()
        self.assertEqual(artist_by_title, {"bored": "Billie Eilish", "heat waves": "Glass Animals"})

    def test_empty_year(self):
        with mock.patch.object(app, "plex_history", return_value=[]):
            self.assertTrue(app.compute(2026)["empty"])


class HttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.real_urlopen = staticmethod(urllib.request.urlopen)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def get(self, path):
        try:
            with self.real_urlopen(self.base + path, timeout=5) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_invalid_year_is_400(self):
        self.assertEqual(self.get("/api/wrapped?year=abc")[0], 400)

    def test_valid_year_is_200(self):
        app.cache.clear()
        with mock.patch.object(app, "compute", return_value={"year": 2026, "empty": True, "years": []}):
            code, body = self.get("/api/wrapped?year=2026")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["year"], 2026)

    def test_img_rejects_bad_path_without_calling_plex(self):
        with mock.patch.object(app.urllib.request, "urlopen") as upstream:
            code, _ = self.get("/img?p=" + urllib.parse.quote("/library/metadata/1/thumb?url=http://evil"))
            code2, _ = self.get("/img?p=" + urllib.parse.quote("/library/metadata/../../status"))
        self.assertEqual((code, code2), (400, 400))
        upstream.assert_not_called()

    def test_img_proxies_valid_path(self):
        fake = FakeResponse(b"jpeg", {"Content-Type": "image/jpeg"})
        with mock.patch.object(app.urllib.request, "urlopen", return_value=fake) as upstream:
            code, body = self.get("/img?p=" + urllib.parse.quote("/library/metadata/1/thumb/2"))
        self.assertEqual((code, body), (200, b"jpeg"))
        self.assertIn("/photo/:/transcode?", upstream.call_args[0][0])

    def test_img_upstream_error_is_502(self):
        with mock.patch.object(app.urllib.request, "urlopen", side_effect=urllib.error.URLError("down")), \
                mock.patch.object(app, "log"):
            code, _ = self.get("/img?p=" + urllib.parse.quote("/library/metadata/1/thumb/2"))
        self.assertEqual(code, 502)

    def test_unknown_path_is_404(self):
        self.assertEqual(self.get("/nope")[0], 404)


if __name__ == "__main__":
    unittest.main()
