from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch
from urllib.parse import urlencode
from wsgiref.util import setup_testing_defaults

import app
import workflow


class ProductSamplesTest(unittest.TestCase):
    base = "/products/samples"
    source = "https://shopee.vn/product/12/34"
    candidate = "https://example.test/my-product"

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = patch.object(app, "DATABASE", str(Path(tmp.name) / "app.sqlite3"))
        db.start()
        self.addCleanup(db.stop)
        app.initialize()
        self.full = {
            "source_url": self.source, "affiliate_url": self.candidate, "platform": "shopee",
            "name": "Sản phẩm thử", "shop": "Shop thử", "tracking_note": "Đã đối chiếu tài khoản thử và mẫu.",
            "commission": "Điều kiện trong báo cáo thử.", "media_rights": "Ảnh tự chụp cho bài thử.",
        }

    def request(self, url, fields=None, status=None):
        env = {}
        setup_testing_defaults(env)
        path, _, query = url.partition("?")
        data = urlencode(fields or {}).encode()
        env.update(PATH_INFO=path, QUERY_STRING=query, CONTENT_LENGTH=str(len(data)),
                   REQUEST_METHOD="POST" if fields is not None else "GET")
        env["wsgi.input"] = BytesIO(data)
        response = {}

        def start(code, headers):
            response.update(code=int(code.split()[0]), headers=dict(headers))

        body = b"".join(app.application(env, start)).decode()
        expected = status if status is not None else (303 if fields is not None else 200)
        self.assertEqual(response["code"], expected, body)
        return response["headers"].get("Location") if expected == 303 else body

    def query(self, sql, args=()):
        with app.database() as db:
            return [tuple(row) for row in db.execute(sql, args)]

    def test_partial_dossier_is_persistent_and_handoff_is_explicit(self):
        loc = self.request(self.base, {"source_url": self.source})
        self.assertEqual(self.request(self.base, {"source_url": self.source}), loc)
        form = {"id": 1, "revision": 1}
        self.assertIn("Cần bổ sung", self.request(self.base + "/handoff", form, 400))
        self.assertNotIn('action="/products/samples/handoff"', self.request(loc))
        self.request(self.base + "/save", {**form, **self.full, "name": "<Tên thử>"})
        self.assertIn("vừa được cập nhật", self.request(self.base + "/handoff", form, 400))
        app.initialize()
        self.assertIn("&lt;Tên thử&gt;", self.request(loc))
        self.assertEqual(self.query("SELECT count(*) FROM products"), [(0,)])
        self.request(self.base + "/handoff", {**form, "revision": 2})
        product_url = "/products?p=1#product-1"
        self.assertIn(product_url, self.request(loc))
        self.assertIn('href="/products/samples?id=1"', self.request("/products"))
        self.assertEqual(self.query("SELECT id, url FROM products"), [(1, self.candidate)])
        self.assertIn("Đã bàn giao", self.request(loc))
        self.request(self.base + "/save", {**form, "name": "tin cũ"}, 400)
        self.request(self.base + "?id=222", status=404)

    def test_csv_import_quotes_retry_and_atomic_error(self):
        row = '"Tên, có dấu",https://example.test/a,Shopee,' + self.source
        table = "\ufefften_san_pham,link_affiliate,san,link_goc\r\n" + row
        self.request(self.base + "/import", {"rows": table + "\r\nSai,a,shopee,link"}, 400)
        self.assertEqual(self.query("SELECT count(*) FROM product_samples"), [(0,)])
        target = self.request(self.base + "/import", {"rows": table})
        self.assertIn("Đã thêm 1 mẫu", self.request(target))
        self.request(self.base + "/save", {"id": 1, "revision": 1, "shop": "Shop đã sửa"})
        target = self.request(self.base + "/import", {"rows": table})
        self.assertIn("1 dòng trùng", self.request(target))
        self.assertEqual(self.query("SELECT name, platform, shop, revision FROM product_samples"),
                         [("Tên, có dấu", "shopee", "Shop đã sửa", 2)])
        self.request(self.base + "/import", {"rows": "link_goc\tphan_loai\n" + self.source + "\tĐỏ"})
        self.assertEqual(self.query("SELECT count(*) FROM product_samples"), [(2,)])
        self.request(self.base + "/import", {"rows": "link_goc,link_goc\n" + self.source + "," + self.source}, 400)
        self.request(self.base + "/import", {"rows": "link_goc\n" + (self.source + "\n") * 101}, 400)

    def test_reuses_legacy_product_and_preserves_old_draft_history(self):
        self.request("/products", {"name": "Món cũ", "url": self.candidate,
                                   "platform": "shopee", "source_url": "https://shopee.vn/Mon-i.12.34?utm_source=test"})
        self.request("/posts", {"page_id": 3, "product_id": 1, "body": "Bản nháp gốc"})
        before = self.query("SELECT * FROM post_versions")
        self.request(self.base, self.full)
        post = self.request("/?post_id=1")
        self.assertIn("Mở hồ sơ sản phẩm", post)
        self.assertNotIn('action="/posts/approve"', post)
        self.request("/posts/approve", {"id": 1}, 400)
        self.request(self.base + "/handoff", {"id": 1, "revision": 1})
        self.request("/posts/approve", {"id": 1})
        self.assertEqual(self.query("SELECT id, name FROM products"), [(1, "Món cũ")])
        self.assertEqual(self.query("SELECT product_id, status FROM posts"), [(1, "approved")])
        self.assertEqual(self.query("SELECT * FROM post_versions"), before)

    def test_link_change_keeps_old_approved_post_on_hold_until_revised(self):
        self.request("/products", {"name": "Món", "url": self.candidate})
        self.request("/posts", {"page_id": 3, "product_id": 1, "body": "Xem " + self.candidate})
        self.request("/posts/approve", {"id": 1})
        self.request(self.base, self.full)
        new_url = self.candidate + "-new-account"
        self.request(self.base + "/save", {"id": 1, "revision": 1, "affiliate_url": new_url})
        self.assertEqual(self.query("SELECT tracking_note, commission, media_rights FROM product_samples"),
                         [("", "", self.full["media_rights"])])
        self.request(self.base + "/save", {"id": 1, "revision": 2, "tracking_note": "Đối soát link mới.",
                                           "commission": "Điều kiện mới."})
        self.request(self.base + "/handoff", {"id": 1, "revision": 3})
        when = (datetime.now(workflow.VIETNAM_TIME) + timedelta(days=5)).strftime("%Y-%m-%dT%H:%M")
        self.request("/posts/schedule", {"id": 1, "when": when}, 400)
        self.assertIn("Trả về nháp để sửa link", self.request("/?post_id=1"))
        self.request("/posts/reopen-link", {"id": 1})
        self.request("/posts/edit", {"id": 1, "version": 1, "body": "Xem (" + self.candidate + ").", "product_id": 2})
        self.request("/posts/approve", {"id": 1}, 400)
        self.request("/posts/edit", {"id": 1, "version": 2, "body": "Xem " + new_url, "product_id": 2})
        self.request("/posts/approve", {"id": 1})
        self.request("/posts/schedule", {"id": 1, "when": when})
        self.assertEqual(self.query("SELECT product_id, status FROM posts"), [(2, "scheduled")])
        self.assertEqual(self.query("SELECT affiliate_url FROM post_versions ORDER BY version"),
                         [(self.candidate,), (new_url,), (new_url,)])

    def test_different_listing_or_variant_cannot_take_over_a_catalog_entry(self):
        self.request("/products", {"name": "Mẫu đỏ", "url": self.candidate, "source_url": self.source + "?variant=red"})
        self.request(self.base, {**self.full, "source_url": self.source + "?variant=blue"})
        self.request(self.base + "/handoff", {"id": 1, "revision": 1}, 400)
        self.request(self.base + "/save", {"id": 1, "revision": 1, "source_url": self.source + "?variant=red"})
        self.assertEqual(self.query("SELECT tracking_note, commission, media_rights FROM product_samples"),
                         [("", "", "")])
        self.request(self.base + "/save", {**self.full, "id": 1, "revision": 2,
                                           "source_url": self.source + "?variant=red"})
        self.request(self.base + "/handoff", {"id": 1, "revision": 3})
        self.request("/products/source", {"id": 1, "platform": "shopee", "source_url": self.source + "?variant=blue"}, 400)
        self.request(self.base + "/reopen", {"id": 1, "revision": 4})
        self.request("/products/source", {"id": 1, "platform": "shopee", "source_url": self.source + "?variant=blue"})
        self.request(self.base + "/handoff", {"id": 1, "revision": 5}, 400)

    def test_switching_products_requires_fixing_all_purchase_links_in_the_caption(self):
        towel = "https://s.shopee.vn/T978"
        blender = "https://s.shopee.vn/T978-2L"
        self.request("/products", {"name": "Máy xay 2 lít", "url": blender})
        self.request(self.base, {**self.full, "name": "Khăn T978", "affiliate_url": towel})
        self.request(self.base + "/handoff", {"id": 1, "revision": 1})
        self.request("/posts", {"page_id": 3, "product_id": 1, "body": "Xem " + blender})
        self.request("/posts/edit", {"id": 1, "version": 1, "product_id": 2, "body": "Xem " + blender})
        error = self.request("/posts/approve", {"id": 1}, 400)
        self.assertIn("Khăn T978", error)
        self.assertIn(towel, error)
        detail = self.request("/?post_id=1")
        self.assertNotIn('action="/posts/approve"', detail)
        self.assertIn('href="/products/samples?id=1"', detail)

        pending = "https://partner.example.test/san-pham-khac"
        self.request(self.base, {"source_url": "https://example.test/other", "affiliate_url": pending})
        wrong_links = [blender, pending, towel + "?ref=khac", "s.shopee.vn/ChuaCoTrongKho",
                       "https://shopee.vn/product/12/35"]
        version = 2
        for wrong in wrong_links:
            with self.subTest(wrong=wrong):
                self.request("/posts/edit", {"id": 1, "version": version,
                                             "body": f"Khăn ({towel}). Mua tại {wrong}!"})
                self.request("/posts/approve", {"id": 1}, 400)
                version += 1
        self.assertEqual(self.query("SELECT status, scheduled_at FROM posts"), [("draft", None)])
        self.assertEqual(self.query("SELECT COUNT(*) FROM editorial_activity WHERE event = 'post_approved'"), [(0,)])
        self.request("/posts/edit", {"id": 1, "version": version,
                                     "body": f"Hướng dẫn https://help.example.test/giat-khan. Mua khăn ({towel})."})
        self.request("/posts/approve", {"id": 1})
        self.assertEqual(self.query("SELECT product_id, status FROM posts"), [(2, "approved")])

    def test_legacy_approved_post_with_wrong_caption_can_be_reopened_and_scheduled_after_repair(self):
        towel = "https://partner.example.test/mua?ma=T978"
        blender = "https://partner.example.test/mua?ma=2L"
        self.request("/products", {"name": "Khăn T978", "url": towel})
        self.request("/products", {"name": "Máy xay", "url": blender})
        self.request("/posts", {"page_id": 3, "product_id": 1, "body": "Đặt mua ở " + blender})
        with app.database() as db:
            db.execute("UPDATE posts SET status = 'approved' WHERE id = 1")
        when = (datetime.now(workflow.VIETNAM_TIME) + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M")
        error = self.request("/posts/schedule", {"id": 1, "when": when}, 400)
        self.assertIn("Khăn T978", error)
        self.assertIn("Mở lại bài viết", error)
        self.assertEqual(self.query("SELECT status, scheduled_at FROM posts"), [("approved", None)])
        detail = self.request("/?post_id=1")
        self.assertNotIn('action="/posts/schedule"', detail)
        self.assertIn('action="/posts/reopen-link"', detail)
        self.request("/posts/reopen-link", {"id": 1})
        self.request("/posts/edit", {"id": 1, "version": 1, "body": "Đặt mua ở " + towel})
        self.request("/posts/approve", {"id": 1})
        self.request("/posts/schedule", {"id": 1, "when": when})
        self.assertEqual(self.query("SELECT status, scheduled_at IS NOT NULL FROM posts"), [("scheduled", 1)])

    def test_concurrent_handoff_keeps_one_receipt_and_one_product(self):
        self.request(self.base, self.full)
        go = Barrier(2)

        def submit(_):
            go.wait(timeout=5)
            return self.request(self.base + "/handoff", {"id": 1, "revision": 1})

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(submit, range(2))), [self.base + "?id=1"] * 2)
        self.assertEqual(self.query("SELECT count(*) FROM products"), [(1,)])
        self.assertEqual(self.query("SELECT product_id, revision, checked_at IS NOT NULL FROM product_samples"),
                         [(1, 2, 1)])
