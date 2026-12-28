"""Public search tests. Run with the app's Python and aiohttp. No network."""
from contextlib import aclosing
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "biblo_player"))
import catalogue

WORK_ID = "work-of:870970-basis:100001"
COVER = "https://fbiinfo-present.dbc.dk/images/mock/240px!mock"


def edition(year, art, code="AUDIO_BOOK_ONLINE"):
    return {
        "materialTypes": [{"materialTypeSpecific": {"code": code}}],
        "identifiers": [{"type": "PUBLIZON"}],
        "edition": {"publicationYear": {"year": year}},
        "cover": {"small": {"url": art}},
    }


def work(*editions):
    return {"workId": WORK_ID, "titles": {"full": ["Lydbog"]},
            "creators": [{"display": "Første"}, {"display": "Anden"}],
            "manifestations": {"all": list(editions)}}


def page(*works, count=20):
    return {"data": {"search": {"hitcount": count, "works": list(works)}}}


class Results(unittest.TestCase):
    def test_select_latest_audio_and_omit_non_playable_editions(self):
        item = work(edition(2026, COVER + "ebook", "EBOOK"), edition(2023, COVER),
                    edition(2019, COVER + "older"))
        withdrawn = edition(2023, COVER)
        withdrawn["identifiers"] = []
        items = page(item, work(edition(2025, COVER, "BOOK")), work(withdrawn))
        self.assertEqual(catalogue._results(items, 0), {
            "next": 3,
            "books": [{
                "id": WORK_ID, "title": "Lydbog", "author": "Første, Anden", "cover": COVER,
                "url": ("https://www.go.example.dk/work/work-of%3A870970-basis%3A100001"
                        "?type=AUDIO_BOOK_ONLINE"),
            }],
        })

    def test_empty_and_end_of_results(self):
        self.assertEqual(catalogue._results(page(), 0), {"books": [], "next": None})
        item = work(edition(2026, "https://unrelated.example/art"))
        result = catalogue._results(page(item, count=13), 12)
        self.assertIsNone(result["next"])
        self.assertEqual(result["books"][0]["cover"], "")

    def test_fixed_library_and_cover_hosts(self):
        self.assertTrue(catalogue.work_url("work-of:800010-katalog:100002"))
        for bad in [None, "https://host", WORK_ID + "/a", WORK_ID + "?x=y", "work-of:x:%2F"]:
            with self.assertRaises(ValueError):
                catalogue.work_url(bad)
        for bad in [None, COVER + "#", COVER.replace("dk/", "dk@untrusted.org/"),
                    COVER.replace("https:", "http:"), COVER.replace("mock/", "../")]:
            self.assertEqual(catalogue.cover_url(bad), "")


class Search(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_queries_rejected_before_fetching(self):
        session = MagicMock()
        for args in [("", 0), ("   ", 0), ("a" * 121, 0), ("Hello\n", 0), (False, 0),
                     ("bog", -1), ("bog", 10001), ("bog", True), ("bog", "0")]:
            with self.assertRaises(ValueError):
                await catalogue.search(session, *args)
        session.get.assert_not_called()
        session.post.assert_not_called()

    async def test_warm_anonymous_client_and_compact_utf8(self):
        session = MagicMock()
        session.cookie_jar = []
        first = session.get.return_value.__aenter__.return_value
        first.status, first.read = 200, AsyncMock()
        reply = session.post.return_value.__aenter__.return_value
        reply.status, reply.json = 200, AsyncMock(return_value=page())
        with patch.object(catalogue, "ClientSession") as client:
            client.return_value.__aenter__.return_value = session
            app = {}
            async with aclosing(catalogue.lifecycle(app)) as lifespan:
                await anext(lifespan)
                await catalogue.search(app[catalogue.CLIENT], "Æsel")
                session.cookie_jar = [True]
                await catalogue.search(app[catalogue.CLIENT], "Æsel", 12)
            client.return_value.__aexit__.assert_awaited_once()
            client.assert_called_once()
            session.get.assert_called_once()
            self.assertEqual(session.post.call_count, 2)
            request = session.post.call_args
            self.assertEqual(request.args, ("https://www.go.example.dk/ap-service/fbi",))
            self.assertFalse(request.kwargs["allow_redirects"])
            body = request.kwargs["data"]
            obj = json.loads(body)
            self.assertEqual(body, json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode())
            self.assertEqual(obj["variables"], {
                "q": {"all": "Æsel"}, "limit": 12, "offset": 12,
                "filters": {"materialTypesSpecific": ["lydbog (online)"]},
            })

    async def test_expired_public_visit_retried_only_once(self):
        session = MagicMock()
        session.cookie_jar = [True]
        visit = session.get.return_value.__aenter__.return_value
        visit.status, visit.read = 200, AsyncMock()
        session.post.return_value.__aenter__.return_value.status = 401
        with self.assertRaises(catalogue.CatalogueError):
            await catalogue._fetch(session, b"")
        self.assertEqual(session.post.call_count, 2)
        session.get.assert_called_once()

    async def test_bad_upstream_response_is_not_an_empty_search(self):
        with patch.object(catalogue, "_fetch", return_value={"errors": [{"message": "failed"}]}):
            with self.assertRaises(catalogue.CatalogueError):
                await catalogue.search(MagicMock(), "Lydbog")


if __name__ == "__main__":
    unittest.main()
