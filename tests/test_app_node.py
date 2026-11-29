"""The app surface (ADR-0149) through the client's wrappers, against a node.

Opt-in like the rest of the node tier. The node must be CLOSED (a store with
a user) and the credentials must own it, because the app surface's whole
story is credentials:

    TESSARIDB_TEST_HTTP_CLOSED=127.0.0.1:47918 \\
    TESSARIDB_TEST_USER=corpus TESSARIDB_TEST_PASSWORD=... \\
    python3 -m unittest tests.test_app_node
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from tessaridb import HTTPClient, HTTPError  # noqa: E402

SCHEMA = (
    "DEFINE NAMESPACE IF NOT EXISTS pyapp; USE NAMESPACE pyapp;"
    " DEFINE DATABASE IF NOT EXISTS shop; USE DATABASE shop;"
    " DEFINE COLLECTION IF NOT EXISTS orders;"
    " DEFINE GRAPH IF NOT EXISTS social;"
    " DEFINE EDGE IF NOT EXISTS follows IN social FROM social TO social;"
    " DEFINE BUCKET IF NOT EXISTS media;"
    " DEFINE SPACE IF NOT EXISTS cache;"
    " DEFINE SERIES IF NOT EXISTS readings RETAIN 365d TIME at;"
)


class AppSurface(unittest.TestCase):
    def setUp(self) -> None:
        address = os.environ.get("TESSARIDB_TEST_HTTP_CLOSED")
        if not address:
            self.skipTest("set TESSARIDB_TEST_HTTP_CLOSED=<host:port> for the app-surface tests")
        user = os.environ.get("TESSARIDB_TEST_USER", "corpus")
        password = os.environ.get("TESSARIDB_TEST_PASSWORD", "")
        self.owner = HTTPClient(address, user=user, password=password)
        self.owner.script(SCHEMA)
        self.owner.script(
            "USE NAMESPACE pyapp; USE DATABASE shop;"
            " DELETE FROM orders WHERE true LIMIT ALL;"
            " UPSERT social:1 = { name: 'ada' }; UPSERT social:2 = { name: 'bob' };"
            " RELATE social:1->follows->social:2 = {};"
        )
        # The app surface signs in as the node's own test user: the wrapper's
        # pair is its own, beside the client's /session token.
        self.app = HTTPClient(address).app("pyapp", "shop")
        self.app.signin(user, password)

    def test_records_round_trip_through_the_builder(self) -> None:
        orders = self.app.records("orders")
        created = orders.create({"total": 10, "tenant": "a"})
        self.assertEqual(created["total"], 10)
        page = orders.filter("total", "gte", 5).order("total.desc").limit(10).list()
        self.assertEqual(len(page.records), 1)
        one = orders.get(page.records[0]["id"])
        self.assertEqual(one["tenant"], "a")
        # A value that would be syntax anywhere else is one bound string.
        hostile = orders.filter("tenant", "eq", "a'; DROP TABLE orders; --").list()
        self.assertEqual(hostile.records, [])

    def test_spaces_carry_keys_counters_and_structures(self) -> None:
        cache = self.app.space("cache")
        self.assertTrue(cache.put("greeting", "hello"))
        self.assertEqual(cache.get("greeting")["value"], "hello")
        self.assertEqual(cache.incr("hits", 5), 5)
        self.assertEqual(cache.list_push("jobs", ["a", "b"]), 2)
        self.assertEqual(cache.scores_add("top", {"ada": 10}), 1)
        self.assertIsNone(cache.get("nothing"))

    def test_a_bucket_round_trips_bytes_and_serves_a_signed_url(self) -> None:
        media = self.app.bucket("media")
        media.put("/a.bin", bytes([0x89, 0x00, 0xFF]))
        self.assertEqual(media.get("/a.bin"), bytes([0x89, 0x00, 0xFF]))
        url = media.sign("/a.bin", 600)
        self.assertEqual(media.fetch_signed(url), bytes([0x89, 0x00, 0xFF]))

    def test_graph_series_operation_and_description(self) -> None:
        reached = self.app.graph("social").traverse("social:1", "follows", "social", 2)
        self.assertEqual(len(reached), 1)
        self.assertEqual(reached[0]["name"], "bob")
        # The series route is reached and answers in its own words; a datetime
        # is a TessariQL spelling JSON cannot carry, so a text one is refused.
        with self.assertRaises(HTTPError):
            self.app.series("readings").append([{"at": "2026-11-01", "v": 1}])
        described = self.app.describe()
        self.assertIn("orders", str(described))

    def test_signout_ends_the_family(self) -> None:
        app = HTTPClient(self.app._node.address).app("pyapp", "shop")
        user = os.environ.get("TESSARIDB_TEST_USER", "corpus")
        password = os.environ.get("TESSARIDB_TEST_PASSWORD", "")
        app.signin(user, password)
        app.signout()
        with self.assertRaises(HTTPError) as caught:
            app.records("orders").list()
        self.assertEqual(caught.exception.status, 401)


if __name__ == "__main__":
    unittest.main()
