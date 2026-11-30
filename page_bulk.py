import hashlib
from html import escape
import json
import re
import sqlite3
from uuid import uuid4

import profiles

MAX_PAGES = 20
RETRYABLE = {"changed", "blocked"}


def initialize(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS page_bulk_requests (
            id TEXT PRIMARY KEY, state TEXT NOT NULL, category TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS page_bulk_results (
            request_id TEXT NOT NULL REFERENCES page_bulk_requests(id) ON DELETE CASCADE,
            page_id TEXT NOT NULL, name TEXT NOT NULL, status TEXT NOT NULL,
            detail TEXT NOT NULL, version TEXT NOT NULL,
            PRIMARY KEY (request_id, page_id)
        )
    """)


def page_version(page):
    keys = ("name", "facebook_id", "state", "category", *profiles.PROFILE_KEYS)
    snapshot = json.dumps([page[key] or "" for key in keys], ensure_ascii=False)
    return hashlib.sha256(snapshot.encode()).hexdigest()


def result_url(request_id):
    return f"/pages/bulk/result?request_id={request_id}"


def page_key(value):
    raw = str(value).strip()
    if raw.isascii() and raw.isdecimal():
        return raw.lstrip("0") or "0"
    return raw


def update_one(db, batch, key, expected):
    if not re.fullmatch(r"[1-9][0-9]{0,18}", key) or int(key) > 2**63 - 1:
        return "", "invalid", "ID Fanpage không hợp lệ.", ""
    page = profiles.get(db, int(key))
    if page is None:
        return "", "missing", "Không tìm thấy Fanpage. Mở danh sách để kiểm tra lại ID.", ""
    version = page_version(page)
    if expected is not None and version != expected:
        state = profiles.PAGE_STATES[page["state"]]
        category = page["category"] or "chưa phân nhóm"
        return page["name"], "changed", f"Cấu hình đã thay đổi. Hiện tại · {state} · {category}.", version

    # A constraint raised with SQLite FAIL can leave trigger writes behind.
    db.execute("SAVEPOINT bulk_page")
    try:
        updated = db.execute("UPDATE pages SET state = ?, category = ? WHERE id = ?", (
            batch["state"] or page["state"], batch["category"] or page["category"], page["id"],
        )).rowcount == 1
    except sqlite3.IntegrityError:
        updated = False
    if not updated:
        db.execute("ROLLBACK TO bulk_page")
    db.execute("RELEASE bulk_page")
    if updated:
        return page["name"], "done", "Đã cập nhật", ""
    return page["name"], "blocked", "Chưa lưu được thay đổi. Kiểm tra cấu hình rồi thử lại.", version


def record_page(db, batch, key, expected):
    result = update_one(db, batch, key, expected)
    db.execute("""
        INSERT INTO page_bulk_results (request_id, page_id, name, status, detail, version)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(request_id, page_id) DO UPDATE SET
            name = excluded.name, status = excluded.status,
            detail = excluded.detail, version = excluded.version
    """, (batch["id"], key, *result))


def apply(db, fields):
    keys = list(dict.fromkeys(page_key(value) for value in fields.get("page_ids", ())))
    state = fields.get("state", "")
    category = fields.get("category", "").strip()
    if not 1 <= len(keys) <= MAX_PAGES:
        raise ValueError(f"Chọn từ 1 đến {MAX_PAGES} Fanpage trong danh sách.")
    if state and state not in profiles.PAGE_STATES:
        raise ValueError("Chọn trạng thái Fanpage hợp lệ.")
    if len(category) > 80:
        raise ValueError("Tên nhóm cần tối đa 80 ký tự.")
    if not (state or category):
        raise ValueError("Chọn trạng thái hoặc nhập nhóm để cập nhật.")
    request_id = fields["request_id"] if "request_id" in fields else uuid4().hex
    if not re.fullmatch(r"[0-9a-f]{32}", request_id):
        raise ValueError("Mã lần cập nhật không hợp lệ. Mở lại danh sách Fanpage.")

    # The first write serializes double submits before any Page is touched.
    inserted = db.execute("""
        INSERT INTO page_bulk_requests (id, state, category) VALUES (?, ?, ?)
        ON CONFLICT(id) DO NOTHING
    """, (request_id, state, category)).rowcount
    batch = db.execute("SELECT * FROM page_bulk_requests WHERE id = ?", (request_id,)).fetchone()
    if inserted:
        for key in keys:
            record_page(db, batch, key, fields.get(f"version_{key}"))
    else:
        saved = db.execute("SELECT page_id FROM page_bulk_results WHERE request_id = ?", (request_id,))
        saved_keys = {row[0] for row in saved}
        if batch["state"] != state or batch["category"] != category or set(keys) != saved_keys:
            raise ValueError("Mã này đã dùng cho lựa chọn khác. Mở danh sách Fanpage để tạo lần cập nhật mới.")
    return result_url(request_id)


def retry(db, fields):
    request_id = fields.get("request_id", "")
    key = fields.get("page_id", "")
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    row = db.execute("""
        SELECT status, version FROM page_bulk_results WHERE request_id = ? AND page_id = ?
    """, (request_id, key)).fetchone()
    if row is None:
        raise ValueError("Fanpage không có trong lần cập nhật này.")
    if row["status"] in RETRYABLE and fields.get("version") == row["version"]:
        batch = db.execute("SELECT * FROM page_bulk_requests WHERE id = ?", (request_id,)).fetchone()
        record_page(db, batch, key, row["version"])
    return result_url(request_id)


def report(db, request_id):
    batch = db.execute("SELECT * FROM page_bulk_requests WHERE id = ?", (request_id,)).fetchone()
    if batch is None:
        return None
    rows = db.execute("""
        SELECT * FROM page_bulk_results WHERE request_id = ? ORDER BY rowid
    """, (request_id,)).fetchall()
    done = sum(row["status"] == "done" for row in rows)
    state = profiles.PAGE_STATES.get(batch["state"], "Giữ trạng thái hiện tại")
    category = batch["category"] or "Giữ nhóm hiện tại"
    body = "".join(result_row(row) for row in rows)
    return f"""
        <section><p>Đã cập nhật {done}/{len(rows)} Fanpage.</p>
        <p>Trạng thái · {state}<br>Nhóm · {escape(category)}</p>
        <div class="table-wrap"><table><thead><tr><th scope="col">Fanpage</th>
        <th scope="col">Kết quả</th><th scope="col">Thao tác</th></tr></thead>
        <tbody>{body}</tbody></table></div>
        <p><a href="/pages">Về danh sách Fanpage</a></p></section>
    """


def result_row(row):
    key = escape(row["page_id"][:64])
    label = escape(row["name"]) if row["name"] else f"ID {key or 'trống'}"
    action = ""
    if row["status"] in RETRYABLE:
        action = f"""
            <a href="/pages/settings?page_id={key}">Xem cấu hình</a>
            <form method="post" action="/pages/bulk/retry">
                <input type="hidden" name="request_id" value="{row['request_id']}">
                <input type="hidden" name="page_id" value="{key}">
                <input type="hidden" name="version" value="{row['version']}">
                <button aria-label="Thử lại {label}">Thử lại</button>
            </form>
        """
    return f'<tr><th scope="row">{label}</th><td>{escape(row["detail"])}</td><td>{action}</td></tr>'
