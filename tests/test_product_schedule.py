from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch
from urllib.parse import urlencode
from wsgiref.util import setup_testing_defaults

import app
import catalog
import workflow


class ProductScheduleTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.sqlite3"
        db_patch = patch.object(app, "DATABASE", str(self.path))
        db_patch.start()
        self.addCleanup(db_patch.stop)
        app.initialize()
        self.clock = (datetime.now(workflow.VIETNAM_TIME) + timedelta(days=30)).replace(
            hour=19, minute=30, second=0, microsecond=0,
        )
        with app.database() as db:
            self.page = db.execute("SELECT id FROM pages WHERE name = 'Có Gì Hay'").fetchone()[0]
            self.fashion = db.execute("SELECT id FROM pages WHERE name = 'Tủ Đồ Hay'").fetchone()[0]
        self.product = self.item("https://s.shopee.vn/one", "https://shopee.vn/product/15/228")

    def item(self, url, source=""):
        with app.database() as db:
            catalog.add_product(db, {"name": "Sản phẩm thử", "platform": "shopee", "url": url, "source_url": source})
            return db.execute("SELECT id FROM products WHERE url = ?", (url,)).fetchone()[0]

    def draft(self, page, item):
        with app.database() as db:
            post_id = workflow.create_draft(db, {"page_id": page, "product_id": item, "body": "Bài lịch thử"})
            workflow.approve(db, {"id": post_id})
            return post_id

    def post(self, path, fields):
        environ = {}
        setup_testing_defaults(environ)
        body = urlencode(fields).encode()
        environ.update({"PATH_INFO": path, "REQUEST_METHOD": "POST", "CONTENT_LENGTH": str(len(body)),
                        "wsgi.input": BytesIO(body)})
        codes = []
        response = b"".join(app.application(environ, lambda status, headers: codes.append(int(status[:3]))))
        return codes[0], response.decode()

    def schedule(self, post, time):
        return self.post("/posts/schedule", {"id": post, "when": time.strftime("%Y-%m-%dT%H:%M")})

    def test_gap_and_exact_minute_boundary_via_normal_route(self):
        first = self.draft(self.page, self.product)
        second = self.draft(self.page, self.product)
        self.assertEqual(self.schedule(first, self.clock)[0], 303)
        for gap in (timedelta(), timedelta(days=1), timedelta(days=7, minutes=-1)):
            code, message = self.schedule(second, self.clock + gap)
            self.assertEqual(code, 400)
            self.assertIn(f"Bài #{first}", message)
            self.assertIn("19:30", message)
        with app.database() as db:
            self.assertEqual(db.execute("SELECT status FROM posts WHERE id = ?", (second,)).fetchone()[0], "approved")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM editorial_activity WHERE event = 'post_scheduled'").fetchone()[0], 1)
        self.assertEqual(self.schedule(second, self.clock + timedelta(days=7))[0], 303)
        far_future = self.draft(self.page, self.product)
        self.assertEqual(self.post("/posts/schedule", {"id": far_future, "when": "9999-12-31T19:30"})[0], 303)

    def test_conflict_with_a_later_booking_includes_legacy_timezone_offset(self):
        future = self.draft(self.page, self.product)
        earlier = self.draft(self.page, self.product)
        self.assertEqual(self.schedule(future, self.clock)[0], 303)
        with app.database() as db:
            db.execute("UPDATE posts SET scheduled_at = ? WHERE id = ?", (self.clock.isoformat(), future))
        self.assertEqual(self.schedule(earlier, self.clock - timedelta(days=7) + timedelta(minutes=1))[0], 400)
        self.assertEqual(self.schedule(earlier, self.clock - timedelta(days=7))[0], 303)

    def test_links_for_the_same_shop_and_item_and_distinct_listings(self):
        self.assertEqual(self.schedule(self.draft(self.page, self.product), self.clock)[0], 303)
        for idx, source in enumerate(("https://shopee.vn/opaanlp/15/228?utm_medium=affiliates",
                                     "https://shopee.vn/Khan-tam-i.15.228?variant=blue",
                                     "https://shopee.vn/universal-link/product/15/228")):
            alias = self.item(f"https://s.shopee.vn/alias{idx}", source)
            self.assertEqual(self.schedule(self.draft(self.page, alias), self.clock)[0], 400)
        for url in ("https://shopee.vn/product/16/228", "https://shopee.vn/product/15/229",
                    "https://notshopee.example/product/15/228"):
            self.assertEqual(self.schedule(self.draft(self.page, self.item(url)), self.clock)[0], 303)

    def test_other_pages_and_unattached_posts(self):
        for page, product in ((self.page, self.product), (self.fashion, self.product),
                              (self.fashion, self.product), (self.page, None), (self.page, None)):
            self.assertEqual(self.schedule(self.draft(page, product), self.clock)[0], 303)

    def test_cancelling_a_slot_allows_a_new_booking(self):
        first = self.draft(self.page, self.product)
        second = self.draft(self.page, self.product)
        self.assertEqual(self.schedule(first, self.clock)[0], 303)
        self.assertEqual(self.post("/posts/unschedule", {"id": first})[0], 303)
        self.assertEqual(self.schedule(second, self.clock)[0], 303)

    def test_migration_page_rename_and_settings_updates(self):
        legacy = self.path.with_name("old.sqlite3")
        with sqlite3.connect(legacy) as db:
            db.execute("CREATE TABLE pages(id INTEGER PRIMARY KEY, name TEXT UNIQUE, state TEXT, category TEXT, facebook_id TEXT)")
            db.execute("INSERT INTO pages VALUES (42, 'Có Gì Hay', 'active', '', NULL)")
        with patch.object(app, "DATABASE", str(legacy)):
            app.initialize()
            updates = {"page_id": 42, "name": "Tên mới", "state": "active"}
            self.assertEqual(self.post("/pages/settings", updates)[0], 303)
            app.initialize()
            with app.database() as db:
                self.assertEqual(db.execute("SELECT product_gap_enabled FROM pages WHERE id=42").fetchone()[0], 1)
            self.assertEqual(self.post("/pages/settings", dict(updates, product_gap_enabled="3"))[0], 400)
            self.assertEqual(self.post("/pages/settings", dict(updates, product_gap_enabled="0"))[0], 303)
            app.initialize()
            with app.database() as db:
                self.assertEqual(db.execute("SELECT product_gap_enabled FROM pages WHERE id=42").fetchone()[0], 0)

    def test_two_simultaneous_requests_leave_one_calendar_entry(self):
        posts = [self.draft(self.page, self.product), self.draft(self.page, self.product)]
        go = Barrier(2)
        def submit(post):
            go.wait(timeout=4)
            return self.schedule(post, self.clock)[0]
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(submit, posts)), [303, 400])
        with app.database() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM posts WHERE status='scheduled'").fetchone()[0], 1)
