from datetime import datetime, timezone
import re
from urllib.parse import urlsplit


def shopee_item_key(product):
    """Recognize Vietnam product URLs without forwarding affiliate parameters."""
    for url in (product["source_url"], product["url"]):
        try:
            parts = urlsplit(url or "")
            if parts.scheme not in {"https", "http"} or parts.hostname not in {"shopee.vn", "www.shopee.vn", "m.shopee.vn"}:
                continue
        except ValueError:
            continue
        match = re.fullmatch(r"/(?:universal-link/)?(?:product|opaanlp)/([1-9][0-9]*)/([1-9][0-9]*)/?", parts.path)
        if not match:
            match = re.fullmatch(r"/(?:[^/]+-)?i\.([1-9][0-9]*)\.([1-9][0-9]*)/?", parts.path)
        if match:
            return match.groups()
    return None


def check_gap(db, post_id, local_time):
    product = db.execute("""
        SELECT posts.page_id, products.id, products.source_url, products.url
        FROM posts JOIN pages ON pages.id = posts.page_id
        JOIN products ON products.id = posts.product_id
        WHERE posts.id = ? AND posts.status = 'approved' AND pages.state = 'active'
            AND pages.product_gap_enabled = 1
    """, (post_id,)).fetchone()
    if product is None:
        return

    moment = local_time.astimezone(timezone.utc).isoformat()
    other_posts = db.execute("""
        SELECT posts.id AS post_id, posts.scheduled_at, products.id, products.source_url, products.url
        FROM posts JOIN products ON products.id = posts.product_id
        WHERE posts.page_id = :page AND posts.status = 'scheduled'
            AND julianday(posts.scheduled_at) > julianday(:moment) - 7
            AND julianday(posts.scheduled_at) < julianday(:moment) + 7
        ORDER BY julianday(posts.scheduled_at), posts.id
    """, {"page": product["page_id"], "moment": moment})
    item = shopee_item_key(product)
    for other in other_posts:
        if product["id"] == other["id"] or (item is not None and item == shopee_item_key(other)):
            stored = datetime.fromisoformat(other["scheduled_at"].replace("Z", "+00:00"))
            if stored.tzinfo is None:
                stored = stored.replace(tzinfo=timezone.utc)
            conflict = stored.astimezone(local_time.tzinfo)
            raise ValueError(
                f"Bài #{other['post_id']} đã có lịch cho cùng sản phẩm lúc {conflict:%H:%M ngày %d/%m/%Y}. "
                "Hai bài trên Fanpage này cần cách nhau ít nhất 7 ngày."
            )
