"""Public search and the site's settings, against an offline GO!."""
import asyncio
import json
import unittest
from unittest.mock import patch

from go import COVER, LIBRARY, SITE, Go, edition, work
import catalogue

WORK_ID = "work-of:870970-basis:100001"
ISBN = "9780000100001"


def page(*works, count=20):
    return {"data": {"search": {"hitcount": count, "works": list(works)}}}


def titled(*editions):
    return work(WORK_ID, "Lydbog", *editions, creators=("Første", "Anden"))


class Results(unittest.TestCase):
    def test_select_latest_audio_and_omit_non_playable_editions(self):
        item = titled(edition("9780000000003", year=2026, code="EBOOK", cover=COVER + "ebook"),
                      edition(ISBN, year=2023), edition("9780000000001", year=2019, cover=COVER + "older"))
        withdrawn = edition(ISBN, year=2023)
        withdrawn["identifiers"] = []
        items = page(item, titled(edition(ISBN, year=2025, code="BOOK")), titled(withdrawn))
        self.assertEqual(catalogue._results(items, 0), {"next": 3, "books": [{
            "id": WORK_ID, "title": "Lydbog", "author": "Første, Anden", "cover": COVER, "isbn": ISBN}]})

    def test_empty_and_end_of_results(self):
        self.assertEqual(catalogue._results(page(), 0), {"books": [], "next": None})
        result = catalogue._results(page(titled(edition(ISBN, cover="https://unrelated.example/art")), count=13), 12)
        self.assertIsNone(result["next"])
        self.assertEqual(result["books"][0]["cover"], "")

    def test_fixed_library_and_cover_hosts(self):
        self.assertEqual(catalogue.work_url("work-of:800010-katalog:100002"),
                         f"https://{SITE}/work/work-of%3A800010-katalog%3A100002?type=AUDIO_BOOK_ONLINE")
        for bad in [None, "https://host", WORK_ID + "/a", WORK_ID + "?x=y", "work-of:x:%2F"]:
            with self.assertRaises(ValueError):
                catalogue.work_url(bad)
        for bad in [None, COVER + "#", COVER.replace("dk/", "dk@untrusted.org/"),
                    COVER.replace("https:", "http:"), COVER.replace("id/", "../")]:
            self.assertEqual(catalogue.cover_url(bad), "")

    def test_a_missing_small_cover_falls_back_to_the_thumbnail(self):
        for small in (None, {"url": None}, {"url": "https://unrelated.example/art"}):
            item = titled(edition(ISBN))
            item["manifestations"]["all"][0]["cover"]["small"] = small
            self.assertEqual(catalogue._book(item)["cover"], COVER + "thumb")


class Visitor(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.go = await self.enterAsyncContext(Go())
        self.catalogue = catalogue.Catalogue(self.go.session())

    async def fails(self, work):
        with self.assertRaises(catalogue.CatalogueError):
            await work

    async def test_invalid_queries_rejected_before_fetching(self):
        for query, offset in [("", 0), ("   ", 0), ("a" * 121, 0), ("Hello\n", 0), (False, 0),
                              ("bog", -1), ("bog", 10001), ("bog", True), ("bog", "0")]:
            with self.assertRaises(ValueError):
                await self.catalogue.search(query, offset)
        self.assertFalse(self.go.asked)

    async def test_pages_share_one_anonymous_visit(self):
        self.go.works = [work(f"work-of:870970-basis:{n}", f"Æsel {n}", edition(str(9780000000000 + n)))
                         for n in range(15)]
        # The fake refuses any other form than the compact text that GO!'s proxy expects.
        first, second = await asyncio.gather(self.catalogue.search(" æsel "), self.catalogue.search("æsel", 12))
        self.assertEqual([len(first["books"]), first["next"], len(second["books"]), second["next"]], [12, 12, 3, None])
        self.assertEqual((self.go.count("/search"), self.go.count("/fbi")), (1, 2))
        self.assertEqual((await self.catalogue.search("ukendt"))["books"], [])

    async def test_expired_public_visit_retried_only_once(self):
        await self.catalogue.search("bog")
        self.catalogue.session.cookie_jar.clear()
        await self.catalogue.search("bog")
        self.assertEqual((self.go.count("/search"), self.go.count("/fbi")), (2, 3))
        self.go.answers = {"/fbi": 401}
        await self.fails(self.catalogue.search("bog"))
        self.assertEqual((self.go.count("/search"), self.go.count("/fbi")), (3, 5))

    async def test_bad_upstream_response_is_not_an_empty_search(self):
        for reply in ({"errors": [{"message": "failed"}]}, {"data": {}}, {"data": None}, {}):
            with self.subTest(reply=reply), patch.object(self.go, "catalogue", return_value=reply):
                await self.fails(self.catalogue.search("Lydbog"))
                await self.fails(self.catalogue.lookup([ISBN]))
        for change in (dict(answers={"/fbi": 500}), dict(answers={"/fbi": 404}), dict(down=("/fbi",))):
            with self.subTest(change=change), patch.multiple(self.go, **change):
                await self.fails(self.catalogue.search("Lydbog"))

    async def test_gos_own_page_tells_where_to_sign_in(self):
        self.assertEqual(await self.catalogue.site(), dict(login=f"https://{LIBRARY}/login?current-path=/go"))
        await self.catalogue.site()
        self.assertEqual(self.go.count("/search"), 1)

    async def test_changed_or_missing_settings_are_an_outage(self):
        def html(config):
            text = json.dumps("7:" + json.dumps(["$", {"dplCmsConfig": config}], separators=(",", ":")))
            return f"<script>self.__next_f.push([1,{text}])</script>"

        login = f"https://{LIBRARY}/login"
        self.assertEqual(catalogue._settings(html({"loginUrls": {"adgangsplatformen": login}})), {"login": login})
        for config in ({"loginUrls": {"adgangsplatformen": "https://other.invalid/login"}}, {"loginUrls": {}}, {}):
            with self.subTest(config=config):
                self.assertIsNone(catalogue._settings(html(config)))
        for text in ("", "<html>", "<script>self.__next_f.push([1,\"7:{\\\"dplCmsConfig\\\":{\"])</script>"):
            self.assertIsNone(catalogue._settings(text))
        with patch("catalogue._settings", return_value=None):
            await self.fails(self.catalogue.site())
        # The next attempt reads the page again.
        self.assertIn(LIBRARY, (await self.catalogue.site())["login"])
        self.go.down = ("/search",)
        await self.fails(catalogue.Catalogue(self.go.session()).site())


if __name__ == "__main__":
    unittest.main()
