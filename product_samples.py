import csv
from datetime import datetime, timezone
from html import escape
from io import StringIO

import catalog
from workflow import VIETNAM_TIME, options


FIELDS = (
    ("source_url", "Link sản phẩm gốc", 2048),
    ("sku", "Mã hoặc phân loại sản phẩm (nếu có)", 160),
    ("name", "Tên sản phẩm", 160),
    ("shop", "Tên hoặc mã shop", 160),
    ("affiliate_url", "Link affiliate cần đối soát", 2048),
    ("tracking_note", "Kết quả đối soát link với tài khoản và phân loại sản phẩm", 1200),
    ("commission", "Điều kiện hoa hồng và nguồn đối chiếu", 1200),
    ("media_rights", "Nguồn và quyền dùng ảnh hoặc video", 1200),
)
CSV_COLUMNS = {
    "ten_san_pham": "name", "link_affiliate": "affiliate_url", "san": "platform",
    "link_goc": "source_url", "phan_loai": "sku", "shop": "shop", "tu_lieu": "media_rights",
    "doi_soat_tracking": "tracking_note", "dieu_kien_hoa_hong": "commission",
}


def initialize(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS product_samples (
            id INTEGER PRIMARY KEY,
            source_url TEXT NOT NULL, sku TEXT NOT NULL DEFAULT '',
            name TEXT NOT NULL DEFAULT '', shop TEXT NOT NULL DEFAULT '',
            platform TEXT NOT NULL DEFAULT '', affiliate_url TEXT NOT NULL DEFAULT '',
            tracking_note TEXT NOT NULL DEFAULT '', commission TEXT NOT NULL DEFAULT '',
            media_rights TEXT NOT NULL DEFAULT '', revision INTEGER NOT NULL DEFAULT 1,
            checked_at TEXT, product_id INTEGER UNIQUE REFERENCES products(id),
            UNIQUE (source_url, sku)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS product_sample_links (
            url TEXT NOT NULL, sample_id INTEGER NOT NULL REFERENCES product_samples(id) ON DELETE CASCADE,
            PRIMARY KEY (url, sample_id)
        )
    """)
    db.execute("""
        INSERT OR IGNORE INTO product_sample_links(url, sample_id)
        SELECT affiliate_url, id FROM product_samples WHERE affiliate_url <> ''
    """)


def location(sample_id):
    return f"/products/samples?id={sample_id}"


def validated(fields):
    values = {}
    for key, label, limit in FIELDS:
        value = fields.get(key, "").strip()
        if len(value) > limit:
            raise ValueError(f"{label} cần tối đa {limit} ký tự.")
        values[key] = value
    catalog.validate_url(values["source_url"], "link sản phẩm gốc")
    if values["affiliate_url"]:
        catalog.validate_url(values["affiliate_url"], "link affiliate")
    platform = fields.get("platform", "").strip().casefold()
    labels = {name.casefold(): code for code, name in catalog.PLATFORMS.items()}
    values["platform"] = labels.get(platform, platform)
    if values["platform"] not in catalog.PLATFORMS:
        raise ValueError("Chọn sàn có trong danh sách.")
    return values


def remember_link(db, sample_id, url):
    if url:
        db.execute("INSERT OR IGNORE INTO product_sample_links(url, sample_id) VALUES (?, ?)", (url, sample_id))


def insert_sample(db, values):
    cursor = db.execute("""
        INSERT INTO product_samples(source_url, sku, name, shop, platform, affiliate_url,
            tracking_note, commission, media_rights)
        VALUES (:source_url, :sku, :name, :shop, :platform, :affiliate_url,
            :tracking_note, :commission, :media_rights)
        ON CONFLICT(source_url, sku) DO NOTHING
    """, values)
    if cursor.rowcount:
        remember_link(db, cursor.lastrowid, values["affiliate_url"])
    return cursor.rowcount


def create(db, fields):
    values = validated(fields)
    insert_sample(db, values)
    row = db.execute("SELECT id FROM product_samples WHERE source_url = :source_url AND sku = :sku",
                     values).fetchone()
    return location(row["id"])


def import_samples(db, fields):
    content = fields.get("rows", "").lstrip("\ufeff").strip()
    if not content:
        raise ValueError("Chọn tệp CSV hoặc dán bảng mẫu sản phẩm.")
    delimiter = "\t" if "\t" in content.splitlines()[0] else ","
    rows = csv.reader(StringIO(content, newline=""), delimiter=delimiter, strict=True)
    count = added = 0
    try:
        header = [s.strip() for s in next(rows)]
        if ("link_goc" not in header or len(header) != len(set(header))
                or any(key not in CSV_COLUMNS for key in header)):
            raise ValueError("Dòng tiêu đề cần có link_goc và các tên cột trong hướng dẫn.")
        keys = [CSV_COLUMNS[key] for key in header]
        for row in rows:
            if not any(cell.strip() for cell in row):
                continue
            if len(row) != len(keys):
                raise ValueError(f"Dòng {rows.line_num} khác số cột ở tiêu đề.")
            count += 1
            if count > catalog.MAX_IMPORT_ROWS:
                raise ValueError(f"Mỗi lượt nhập tối đa {catalog.MAX_IMPORT_ROWS} mẫu.")
            try:
                values = validated(dict(zip(keys, row)))
            except ValueError as error:
                raise ValueError(f"Dòng {rows.line_num}. {error}") from None
            added += insert_sample(db, values)
    except csv.Error:
        raise ValueError(f"Định dạng CSV hoặc TSV chưa đúng ở dòng {rows.line_num}.") from None
    if not count:
        raise ValueError("Bảng chưa có dòng sản phẩm.")
    return f"/products/samples?added={added}&existing={count - added}"


def get(db, sample_id):
    return db.execute("SELECT * FROM product_samples WHERE id = ?", (sample_id,)).fetchone()


def current_for_edit(db, fields):
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    sample = get(db, fields.get("id"))
    if sample is None:
        raise ValueError("Không tìm thấy mẫu sản phẩm.")
    return sample


def check_revision(sample, fields):
    if str(sample["revision"]) != fields.get("revision"):
        raise ValueError("Hồ sơ vừa được cập nhật. Mở lại mẫu để xem dữ liệu mới nhất.")


def save(db, fields):
    sample = current_for_edit(db, fields)
    if sample["product_id"] is not None:
        raise ValueError("Hồ sơ này đã bàn giao vào kho.")
    check_revision(sample, fields)
    values = validated({**dict(sample), **fields})
    duplicate = db.execute("""
        SELECT id FROM product_samples WHERE source_url = ? AND sku = ? AND id <> ?
    """, (values["source_url"], values["sku"], sample["id"])).fetchone()
    if duplicate:
        raise ValueError(f'Link gốc và mã này đã có ở mẫu #{duplicate["id"]}.')
    changed_item = any(values[k] != sample[k] for k in ("source_url", "sku", "shop", "platform"))
    if changed_item or values["affiliate_url"] != sample["affiliate_url"]:
        evidence = ("tracking_note", "commission", "media_rights") if changed_item else ("tracking_note", "commission")
        for key in evidence:
            if values[key] == sample[key]:
                values[key] = ""
    db.execute("""
        UPDATE product_samples SET source_url = :source_url, sku = :sku, name = :name,
            shop = :shop, platform = :platform, affiliate_url = :affiliate_url,
            tracking_note = :tracking_note, commission = :commission, media_rights = :media_rights,
            revision = revision + 1 WHERE id = :id
    """, {**values, "id": sample["id"]})
    remember_link(db, sample["id"], values["affiliate_url"])
    return location(sample["id"])


def missing(sample):
    return [label for key, label, _ in FIELDS if key != "sku" and not sample[key]]


def catalog_product(db, sample):
    existing = db.execute("SELECT * FROM products WHERE url = ?", (sample["affiliate_url"],)).fetchone()
    if existing is None:
        catalog.add_product(db, {"name": sample["name"], "url": sample["affiliate_url"],
                                 "platform": sample["platform"], "source_url": sample["source_url"]})
        return db.execute("SELECT id FROM products WHERE url = ?", (sample["affiliate_url"],)).fetchone()["id"]
    # Old Reel drafts may already reference this catalog row. Retain its id and history.
    if db.execute("SELECT 1 FROM product_samples WHERE product_id = ?", (existing["id"],)).fetchone():
        raise ValueError("Link affiliate này đã bàn giao cho một mẫu khác. Hãy đối chiếu lại link và phân loại.")
    if existing["platform"] and sample["platform"] and existing["platform"] != sample["platform"]:
        raise ValueError("Sàn trong kho khác với sàn trên hồ sơ mẫu.")
    if existing["source_url"] and not catalog.same_source(existing["source_url"], sample["source_url"]):
        raise ValueError("Link affiliate trong kho đang gắn với một link gốc khác. Hãy kiểm tra lại sản phẩm.")
    db.execute("UPDATE products SET source_url = ?, platform = ? WHERE id = ?",
               (existing["source_url"] or sample["source_url"], existing["platform"] or sample["platform"], existing["id"]))
    return existing["id"]


def handoff(db, fields):
    sample = current_for_edit(db, fields)
    if sample["product_id"] is not None:
        return location(sample["id"])
    check_revision(sample, fields)
    remaining = missing(sample)
    if remaining:
        raise ValueError("Cần bổ sung trước khi bàn giao: " + ", ".join(remaining) + ".")
    product_id = catalog_product(db, sample)
    db.execute("UPDATE product_samples SET product_id = ?, checked_at = ?, revision = revision + 1 WHERE id = ?",
               (product_id, datetime.now(timezone.utc).isoformat(timespec="seconds"), sample["id"]))
    return location(sample["id"])


def reopen(db, fields):
    sample = current_for_edit(db, fields)
    if sample["product_id"] is not None:
        check_revision(sample, fields)
        db.execute("UPDATE product_samples SET product_id = NULL, revision = revision + 1 WHERE id = ?",
                   (sample["id"],))
    return location(sample["id"])


def field_input(key, label, limit, value):
    required = " required" if key == "source_url" else ""
    if limit == 1200:
        return (f'<label>{label}<br><textarea name="{key}" maxlength="{limit}" rows="2" '
                f'cols="55">{escape(value)}</textarea></label>')
    kind = "url" if key.endswith("_url") else "text"
    return (f'<label>{label}<br><input type="{kind}" name="{key}" maxlength="{limit}" '
            f'value="{escape(value)}"{required}></label>')


def detail(db, sample):
    sample_id = sample["id"]
    title = escape(sample["name"] or sample["sku"] or f"Mẫu #{sample_id}")
    top = f'<p><a href="/products/samples">Danh sách mẫu</a></p><section><h2>{title}</h2>'
    hidden = (f'<input type="hidden" name="id" value="{sample_id}">'
              f'<input type="hidden" name="revision" value="{sample["revision"]}">')
    if sample["product_id"] is not None:
        checked = datetime.fromisoformat(sample["checked_at"]).astimezone(VIETNAM_TIME)
        details = "".join(f'<dt>{label}</dt><dd style="white-space:pre-wrap">{escape(sample[key])}</dd>'
                          for key, label, _ in FIELDS)
        product_url = catalog.product_location(db, sample["product_id"])
        return (top + f'<p>Đã bàn giao lúc {checked:%H:%M ngày %d/%m/%Y} (giờ Việt Nam).</p>'
                f'<p><a href="{escape(product_url)}">Mở sản phẩm trong kho</a></p>'
                f'<h3>Hồ sơ tại thời điểm bàn giao</h3><dl>{details}</dl>'
                f'<form method="post" action="/products/samples/reopen">{hidden}'
                '<button>Đối soát lại</button></form></section>')
    inputs = "".join(field_input(key, label, limit, sample[key]) for key, label, limit in FIELDS)
    remaining = missing(sample)
    if remaining:
        final = "<p>Còn thiếu " + ", ".join(remaining) + ".</p>"
    else:
        final = (f'<form method="post" action="/products/samples/handoff">{hidden}'
                 '<button>Đã đối chiếu hồ sơ · Chuyển vào kho</button></form>')
    return (top + '<p>Lưu từng phần khi có dữ liệu. Ghi nguồn và thời điểm đối soát link, hoa hồng. '
            'Khi đổi link hoặc phân loại, hãy cập nhật căn cứ tương ứng.</p>'
            f'<form method="post" action="/products/samples/save">{hidden}{inputs}'
            f'<label>Sàn <select name="platform">{options(catalog.PLATFORMS.items(), sample["platform"])}</select></label>'
            '<button>Lưu hồ sơ</button></form></section>'
            f'<section><h2>Bàn giao vào kho sản phẩm</h2>{final}</section>')


def directory(db, filters):
    if "id" in filters:
        sample = get(db, filters["id"][-1])
        return detail(db, sample) if sample else None
    total = db.execute("SELECT COUNT(*) FROM product_samples").fetchone()[0]
    last = max(1, (total + catalog.PAGE_SIZE - 1) // catalog.PAGE_SIZE)
    try:
        page = max(1, min(int(filters.get("p", ["1"])[-1]), last))
    except ValueError:
        page = 1
    rows = db.execute("""
        SELECT id, source_url, sku, name, product_id FROM product_samples
        ORDER BY id DESC LIMIT ? OFFSET ?
    """, (catalog.PAGE_SIZE, (page - 1) * catalog.PAGE_SIZE))
    items = []
    for row in rows:
        label = escape(row["name"] or row["source_url"])
        sku = f' · {escape(row["sku"])}' if row["sku"] else ""
        status = "Đã bàn giao" if row["product_id"] is not None else "Đang chuẩn bị"
        items.append(f'<li><a href="{location(row["id"])}">{label}{sku}</a> · {status}</li>')
    links = [f'<a href="/products/samples?p={n}">{label}</a>'
             for n, label in [(page - 1, "Trang trước"), (page + 1, "Trang sau")] if 1 <= n <= last]
    counts = [filters.get(key, [""])[-1] for key in ("added", "existing")]
    result = ""
    if all(len(s) <= 3 and s.isascii() and s.isdecimal() for s in counts):
        result = f'<p role="status">Đã thêm {int(counts[0])} mẫu. Có {int(counts[1])} dòng trùng hồ sơ đã lưu.</p>'
    return f"""
        {result}
        <section><h2>Lưu mẫu từ link gốc</h2>
            <form method="post" action="/products/samples">
                {field_input("source_url", "Link sản phẩm gốc", 2048, "")}
                {field_input("sku", "Mã sản phẩm hoặc biến thể (nếu có)", 160, "")}
                <button>Lưu mẫu</button>
            </form>
        </section>
        <section><details><summary>Nhập mẫu từ CSV hoặc bảng tính</summary>
            <p>Cột bắt buộc là <code>link_goc</code>. Các cột hỗ trợ gồm
                <code>{", ".join(CSV_COLUMNS)}</code>. Mỗi lượt tối đa {catalog.MAX_IMPORT_ROWS} dòng.
                Dòng trùng link gốc và phân loại sẽ giữ hồ sơ đã lưu.</p>
            <form id="sample-import" method="post" action="/products/samples/import">
                <label>Chọn tệp CSV hoặc TSV <input type="file" id="sample-file" accept=".csv,.tsv,text/csv"></label>
                <label>Hoặc dán dữ liệu kèm tiêu đề <textarea name="rows" rows="4" cols="65"></textarea></label>
                <button>Nhập mẫu chờ đối soát</button><p role="status" id="file-status"></p>
            </form>
            <script>
            const form = document.getElementById('sample-import');
            form.addEventListener('submit', async event => {{
                const file = document.getElementById('sample-file').files[0];
                if (!file) return;
                event.preventDefault();
                const status = document.getElementById('file-status');
                if (file.size > {catalog.MAX_IMPORT_FORM_BYTES}) {{
                    status.textContent = 'Tệp vượt quá 2 MB. Hãy chia thành nhiều lượt.';
                    return;
                }}
                try {{
                    form.elements.rows.value = await file.text();
                    form.submit();
                }} catch {{
                    status.textContent = 'Không đọc được tệp. Bạn có thể bỏ chọn tệp và dán dữ liệu.';
                }}
            }});
            </script>
        </details></section>
        <section><h2>Mẫu sản phẩm ({total})</h2>
            {('<ul>' + ''.join(items) + '</ul>') if items else '<p>Chưa có mẫu.</p>'}
            <nav>{' '.join(links)}</nav>
        </section>
    """
