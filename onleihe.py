#!/usr/bin/env -S uv run
"""onleihe-search – tool for comparing Onleihe library catalogs"""

import html as html_module
import json
import random
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import click
import requests

# Onleihe 3 API
API_BASE = "https://api.onleihe.de"
V3_PAGE_SIZE = 1000

# Onleihe 2 scraper
V2_PAGE_SIZE = 1000  # elementsPerPage POST param; server returns up to 999


def normalize_media_type(raw: str) -> str:
    """Normalize media type to lowercase v2-style names (ebook, eaudio, …).

    V3 uses uppercase with underscores (E_BOOK, E_MAGAZINE); v2 uses lowercase
    without underscores (ebook, emagazin).  E_MAGAZINE becomes emagazin (not
    emagazine) to match the v2 spelling.
    """
    if not raw:
        return ""
    normalized = raw.lower().replace("_", "")
    if normalized == "emagazine":
        normalized = "emagazin"
    return normalized


def normalize_author(raw: str) -> str:
    """Normalize author name(s) to 'Firstname Lastname' format.

    V2 uses 'Lastname, Firstname' (comma-separated) and separates multiple
    authors with ' / '.  V3 already outputs 'Firstname Lastname', so names
    without a comma pass through unchanged.
    """
    if not raw:
        return ""
    authors = []
    for part in re.split(r"\s*/\s*", raw):
        part = part.strip()
        if not part:
            continue
        if "," in part:
            last, *first_parts = [x.strip() for x in part.split(",")]
            first = " ".join(first_parts).strip()
            part = f"{first} {last}".strip() if first else last
        authors.append(part)
    return ", ".join(authors)

DB_PATH          = Path("onleihe.db")
STATS_CACHE_PATH = Path("onleihe_stats.json")

_session = requests.Session()
_session.headers.update({
    "User-Agent": "onleihe-search/0.1",
})


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

def db_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS installations (
            id           INTEGER PRIMARY KEY,
            name         TEXT NOT NULL,
            base_url     TEXT NOT NULL UNIQUE,
            version      TEXT NOT NULL,
            last_crawled TEXT
        );
        CREATE TABLE IF NOT EXISTS media (
            id              INTEGER PRIMARY KEY,
            installation_id INTEGER NOT NULL REFERENCES installations(id) ON DELETE CASCADE,
            title           TEXT NOT NULL,
            subtitle        TEXT,
            author          TEXT,
            media_type      TEXT
        );
        CREATE INDEX IF NOT EXISTS media_title           ON media(title);
        CREATE INDEX IF NOT EXISTS media_author          ON media(author);
        CREATE INDEX IF NOT EXISTS media_installation_id ON media(installation_id);
    """)
    try:
        conn.execute("ALTER TABLE installations ADD COLUMN has_account INTEGER NOT NULL DEFAULT 0")
        conn.commit()
    except sqlite3.OperationalError:
        pass  # column already exists
    return conn


def _register_from_file(conn: sqlite3.Connection, path: str, mark: bool) -> tuple[int, int, int]:
    """Read a libraries file and add-installation (+ optionally mark) each URL.

    Returns (registered, marked, skipped).
    """
    try:
        lines = open(path, encoding="utf-8").readlines()
    except FileNotFoundError:
        return 0, 0, 0
    registered = marked = skipped = 0
    for raw in lines:
        url = raw.strip()
        if not url or url.startswith("#"):
            continue
        try:
            base_url = normalize_url(url)
        except ValueError as e:
            click.echo(f"  warning: {e} — skipping", err=True)
            skipped += 1
            continue
        try:
            row = conn.execute(
                "SELECT id, name FROM installations WHERE base_url = ?", (base_url,)
            ).fetchone()
            if row is None:
                version, base_url = detect_version(base_url)
                row = conn.execute(
                    "SELECT id, name FROM installations WHERE base_url = ?", (base_url,)
                ).fetchone()
            if row is None:
                name = scrape_name(base_url, version)
                conn.execute(
                    "INSERT INTO installations (name, base_url, version) VALUES (?, ?, ?)",
                    (name, base_url, version),
                )
                conn.commit()
                row = conn.execute(
                    "SELECT id, name FROM installations WHERE base_url = ?", (base_url,)
                ).fetchone()
                click.echo(f"  registered: {row['name']}")
                registered += 1
            if mark:
                conn.execute("UPDATE installations SET has_account = 1 WHERE id = ?", (row["id"],))
                conn.commit()
                marked += 1
        except Exception as e:
            msg = str(e) or type(e).__name__
            click.echo(f"  warning: {url} — {msg} — skipping", err=True)
            skipped += 1
    return registered, marked, skipped


def db_store_media(conn: sqlite3.Connection, installation_id: int, items: list[dict]) -> None:
    conn.execute("DELETE FROM media WHERE installation_id = ?", (installation_id,))
    conn.executemany(
        "INSERT INTO media (installation_id, title, subtitle, author, media_type) VALUES (:installation_id, :title, :subtitle, :author, :media_type)",
        [{"installation_id": installation_id, "subtitle": None, **item} for item in items],
    )


# ---------------------------------------------------------------------------
# URL normalization
# ---------------------------------------------------------------------------

def normalize_url(url: str) -> str:
    """Extract the Onleihe base URL from any URL belonging to that installation."""
    parsed = urlparse(url)
    host = parsed.hostname or ""

    if host == "www.onleihe.de":
        slug = parsed.path.lstrip("/").split("/")[0]
        if not slug:
            raise ValueError(f"Cannot extract slug from URL: {url}")
        return f"https://www.onleihe.de/{slug}"

    if host.endswith(".onleihe.de"):
        return f"https://{host}"

    raise ValueError(f"Not a recognized Onleihe URL: {url}")


# ---------------------------------------------------------------------------
# Version detection
# ---------------------------------------------------------------------------

def _slug(base_url: str) -> str:
    """Extract the installation slug from a base URL (handles both v2 and v3 formats)."""
    parsed = urlparse(base_url)
    if parsed.hostname == "www.onleihe.de":
        return parsed.path.lstrip("/").split("/")[0]
    return (parsed.hostname or "").split(".")[0]


def detect_version(base_url: str) -> tuple[str, str]:
    """Return (version, canonical_base_url).

    Subdomain URLs (slug.onleihe.de) are always v3 and already canonical.
    For www.onleihe.de/{slug} we follow the redirect: if it lands on a
    subdomain the installation has migrated to v3 and we return the new URL.
    """
    host = urlparse(base_url).hostname or ""
    if host != "www.onleihe.de":
        return "v3", base_url
    resp = _session.get(base_url, allow_redirects=False)
    location = resp.headers.get("Location", "")
    if "onleihe.de" in location and not location.startswith("https://www.onleihe.de"):
        canonical = normalize_url(location)
        return "v3", canonical
    return "v2", base_url


# ---------------------------------------------------------------------------
# Name scraping
# ---------------------------------------------------------------------------

def scrape_name(base_url: str, version: str) -> str:
    if version == "v2":
        resp = _session.get(f"{base_url}/frontend/welcome,51-0-0-100-0-0-1-0-0-0-0.html")
        m = re.search(r'<meta\s+name="author"\s+content="([^"]+)"', resp.text)
        if m:
            return m.group(1)
    else:
        record = v3_resolve_domain(base_url)
        return record.get("onleiheName") or _slug(base_url).replace("-", " ").title()

    return urlparse(base_url).path.lstrip("/").split("/")[0] or base_url


# ---------------------------------------------------------------------------
# Onleihe 2
# ---------------------------------------------------------------------------

def v2_fetch_page(base_url: str, page: int) -> str:
    url = f"{base_url}/frontend/mediaList,0-0-0-0-0-0-{page}-0-0-0-0.html"
    resp = _session.post(url, data={"elementsPerPage": str(V2_PAGE_SIZE)})
    resp.raise_for_status()
    return resp.text


def v2_parse_page(html: str) -> list[dict]:
    blocks = re.split(r"test-id='cardImage'", html)[1:]
    items = []

    def clean(raw: str) -> str:
        return html_module.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", raw)).strip())

    for block in blocks:
        title_m  = re.search(r"test-id='cardTitle'>([^<]+)<", block)
        sub_m    = re.search(r"test-id='cardSubTitle'>(.*?)</(?:p|span|div)", block, re.S)
        author_m = re.search(r"test-id='cardAuthor'>(.*?)</p>", block, re.S)
        type_m   = re.search(r'test-id="ic_(e[^"]+)"', block)

        if not title_m:
            continue

        items.append({
            "title":      clean(title_m.group(1)),
            "subtitle":   clean(sub_m.group(1)) if sub_m else "",
            "author":     normalize_author(clean(author_m.group(1))) if author_m else "",
            "media_type": normalize_media_type(type_m.group(1)) if type_m else "",
        })
    return items


def crawl_v2(base_url: str, max_pages: int | None) -> list[dict]:
    all_items: list[dict] = []
    page = 0
    while True:
        if max_pages is not None and page >= max_pages:
            break
        html = v2_fetch_page(base_url, page)
        items = v2_parse_page(html)
        if not items:
            break
        all_items.extend(items)
        click.echo(f"  page {page + 1}  —  {len(items):,} new  —  {len(all_items):,} items total")
        delay = random.randint(10, 60)
        click.echo(f"  waiting {delay}s ...")
        time.sleep(delay)
        page += 1
    return all_items


# ---------------------------------------------------------------------------
# Onleihe 3
# ---------------------------------------------------------------------------

def v3_resolve_domain(base_url: str) -> dict:
    """Resolve an Onleihe 3 base URL to its domain record (onleiheId, onleiheName)."""
    host = urlparse(base_url).hostname or ""
    resp = _session.get(
        f"{API_BASE}/management/v1/auth/domains",
        params={"host": host},
        headers={"Accept": "application/json"},
    )
    resp.raise_for_status()
    entries = resp.json()
    if not entries:
        raise ValueError(f"No domain record found for '{host}'.")
    return entries[0]


def v3_resolve_onleihe_id(base_url: str) -> str:
    return v3_resolve_domain(base_url)["onleiheId"]


def v3_guest_login(onleihe_id: str, base_url: str) -> str:
    """Obtain an anonymous guest access token for the given onleihe."""
    resp = _session.post(
        f"{API_BASE}/user-application/v1/auth/login",
        json={"onleiheId": onleihe_id, "tos": True},
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Origin": base_url,
        },
    )
    resp.raise_for_status()
    return resp.json()["accessToken"]


def v3_search_page(onleihe_id: str, page: int, token: str) -> dict:
    resp = _session.post(
        f"{API_BASE}/ui/v1/onleihe/{onleihe_id}/search",
        json={
            "from": page * V3_PAGE_SIZE,
            "size": V3_PAGE_SIZE,
            "userLanguage": "de_DE",
            "query": [{"query": "*", "fields": [], "isExact": False, "operator": "AND"}],
        },
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
    )
    resp.raise_for_status()
    return resp.json()


def v3_parse_page(data: dict) -> list[dict]:
    raw = data.get("content") or data.get("items") or data.get("results") or []
    items = []
    for entry in raw:
        product = entry.get("product") or entry
        authors_raw = product.get("authors") or []
        authors = []
        for a in authors_raw:
            if isinstance(a, dict):
                name = " ".join(p for p in [a.get("firstName", ""), a.get("lastName", "")] if p)
                authors.append(name)
            else:
                authors.append(str(a))
        items.append({
            "title":      product.get("title", ""),
            "subtitle":   product.get("subTitle", ""),
            "author":     normalize_author(", ".join(authors)),
            "media_type": normalize_media_type(product.get("mediaType", "")),
        })
    return items


def crawl_v3(base_url: str, max_pages: int | None) -> list[dict]:
    click.echo(f"Resolving Onleihe 3 ID for {base_url} ...")
    onleihe_id = v3_resolve_onleihe_id(base_url)
    click.echo(f"Onleihe ID: {onleihe_id}")

    click.echo("Obtaining guest token ...")
    token = v3_guest_login(onleihe_id, base_url)

    all_items: list[dict] = []
    total_pages = 0
    total_items = 0
    page = 0

    while True:
        if max_pages is not None and page >= max_pages:
            break
        try:
            data = v3_search_page(onleihe_id, page=page, token=token)
        except requests.exceptions.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 403:
                click.echo("  token expired, refreshing ...")
                token = v3_guest_login(onleihe_id, base_url)
                data = v3_search_page(onleihe_id, page=page, token=token)
            else:
                raise

        total_pages = data.get("totalPages", 0) or total_pages
        total_items = data.get("totalItems", 0) or total_items

        items = v3_parse_page(data)
        if not items:
            break
        all_items.extend(items)
        page_str  = f"{page + 1}/{total_pages}" if total_pages else str(page + 1)
        items_str = f"{len(all_items):,}/{total_items:,}" if total_items else f"{len(all_items):,}"
        click.echo(f"  page {page_str}  —  {len(items):,} new  —  {items_str} items total")
        if total_items and len(all_items) >= total_items:
            break
        if page + 1 >= total_pages:
            break
        delay = random.randint(10, 60)
        click.echo(f"  waiting {delay}s ...")
        time.sleep(delay)
        page += 1

    return all_items


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

@click.group(context_settings={"max_content_width": 120})
def cli():
    """onleihe-search – download and compare Onleihe library catalogs"""


@cli.command("add-installation")
@click.argument("url")
def add_installation(url: str):
    """Register an Onleihe installation. URL can be any page from that installation."""
    try:
        base_url = normalize_url(url)
    except ValueError as e:
        click.echo(str(e), err=True)
        sys.exit(1)

    click.echo(f"Base URL: {base_url}")

    click.echo("Detecting version ...")
    version, base_url = detect_version(base_url)
    click.echo(f"Version: {version}  Base URL: {base_url}")

    click.echo("Fetching name ...")
    name = scrape_name(base_url, version)
    click.echo(f"Name: {name}")

    conn = db_connect()
    try:
        conn.execute(
            "INSERT INTO installations (name, base_url, version) VALUES (?, ?, ?)",
            (name, base_url, version),
        )
        conn.commit()
        click.echo(f"Added: {name} ({base_url})")
    except sqlite3.IntegrityError:
        click.echo(f"Already exists: {base_url}")
    finally:
        conn.close()


def _find_installation(conn: sqlite3.Connection, target: str):
    """Return the installations row matching an integer ID or a URL, or None."""
    try:
        return conn.execute(
            "SELECT id, name FROM installations WHERE id = ?", (int(target),)
        ).fetchone()
    except ValueError:
        pass
    try:
        base_url = normalize_url(target)
        return conn.execute(
            "SELECT id, name FROM installations WHERE base_url = ?", (base_url,)
        ).fetchone()
    except ValueError:
        pass
    return None


@cli.command("remove-installation")
@click.argument("url")
def remove_installation(url: str):
    """Remove an installation and all its media."""
    try:
        base_url = normalize_url(url)
    except ValueError as e:
        click.echo(str(e), err=True)
        sys.exit(1)

    conn = db_connect()
    row = conn.execute(
        "SELECT id, name FROM installations WHERE base_url = ?", (base_url,)
    ).fetchone()
    if row is None:
        click.echo(f"Not found: {base_url}", err=True)
        conn.close()
        sys.exit(1)
    conn.execute("DELETE FROM installations WHERE id = ?", (row["id"],))
    conn.commit()
    conn.close()
    click.echo(f"Removed: {row['name']} ({base_url})")


def _crawl_one(conn: sqlite3.Connection, row: sqlite3.Row, pages: int | None) -> None:
    installation_id, name, base_url, version = row["id"], row["name"], row["base_url"], row["version"]
    click.echo(f"Crawling {name} ({version}) ...")

    try:
        if version == "v2":
            all_items = crawl_v2(base_url, max_pages=pages)
        else:
            all_items = crawl_v3(base_url, max_pages=pages)
    except ValueError as exc:
        click.echo(f"  skipped: {exc}", err=True)
        return

    click.echo(f"Storing {len(all_items)} entries ...")
    with conn:
        db_store_media(conn, installation_id, all_items)
        conn.execute(
            "UPDATE installations SET last_crawled = ? WHERE id = ?",
            (datetime.now(timezone.utc).isoformat(), installation_id),
        )
    click.echo("Updating statistics cache ...")
    STATS_CACHE_PATH.write_bytes(_compute_statistics())
    click.echo(f"Done. Preview (first 50):")
    for item in all_items[:50]:
        click.echo(f"  [{item['media_type']}] {item['title']} · {item['author']}")


@cli.command("list-installations")
def list_installations():
    """List installations with IDs and account flags."""
    conn = db_connect()
    rows = conn.execute(
        "SELECT id, name, base_url, has_account, last_crawled FROM installations ORDER BY name COLLATE NOCASE"
    ).fetchall()
    conn.close()
    if not rows:
        click.echo("No installations registered yet. Run 'add-installation' first.")
        return
    name_w = max(len(row["name"]) for row in rows)
    url_w  = max(len(row["base_url"]) for row in rows)
    click.echo(f"  {'ID':>3}  {'':1}  {'Name':<{name_w}}  {'URL':<{url_w}}  {'Last crawled'}")
    click.echo(f"  {'—'*3}  {'—'}  {'—'*name_w}  {'—'*url_w}  {'—'*12}")
    for row in rows:
        mark = "★" if row["has_account"] else " "
        crawled = (row["last_crawled"] or "never")[:19]
        click.echo(f"  {row['id']:>3}  {mark}  {row['name']:<{name_w}}  {row['base_url']:<{url_w}}  {crawled}")


@cli.command("auto-add-and-mark")
@click.option("--all-file",  default="libraries-all.txt", show_default=True)
@click.option("--mine-file", default="libraries.txt",     show_default=True)
def auto_add_and_mark(all_file: str, mine_file: str):
    """Register and mark installations from config files."""
    conn = db_connect()
    reg1, _,   skip1 = _register_from_file(conn, all_file,  mark=False)
    reg2, mrk, skip2 = _register_from_file(conn, mine_file, mark=True)
    conn.close()
    total_reg  = reg1 + reg2
    total_mrk  = mrk
    total_skip = skip1 + skip2
    parts = []
    if total_reg:  parts.append(f"{total_reg} registered")
    if total_mrk:  parts.append(f"{total_mrk} marked")
    if total_skip: parts.append(f"{total_skip} skipped")
    click.echo("Done." + (f" ({', '.join(parts)})" if parts else ""))


@cli.command()
@click.option("--all", "all_installations", is_flag=True, help="Crawl all registered installations")
@click.option("--next", "pick_next", is_flag=True,
              help="Crawl the one installation with the oldest last_crawled (round-robin)")
@click.option("--pages", default=None, type=int, help="Limit number of pages (default: all)")
def crawl(all_installations: bool, pick_next: bool, pages: int | None):
    """Crawl registered installations (--next or --all)."""
    conn = db_connect()

    if pick_next:
        row = conn.execute(
            "SELECT id, name, base_url, version FROM installations "
            "ORDER BY "
            "  CASE WHEN has_account = 1 AND last_crawled IS NULL THEN 0 ELSE 1 END ASC, "
            "  last_crawled ASC NULLS FIRST "
            "LIMIT 1"
        ).fetchone()
        if row is None:
            click.echo("No installations registered yet. Run 'add-installation' first.")
            conn.close()
            return
        _crawl_one(conn, row, pages)
        conn.close()
        return

    if all_installations:
        rows = conn.execute("SELECT id, name, base_url, version FROM installations ORDER BY id").fetchall()
        if not rows:
            click.echo("No installations registered yet. Run 'add-installation' first.")
            conn.close()
            return
        for row in rows:
            _crawl_one(conn, row, pages)
        conn.close()
        return

    click.echo("Use --all to crawl everything or --next for round-robin.")
    conn.close()


@cli.command("mark-installation")
@click.argument("target")
def mark_installation(target: str):
    """Mark an installation as yours (by ID or URL)."""
    conn = db_connect()
    row = _find_installation(conn, target)
    if row is None:
        click.echo(f"No installation found for '{target}'.", err=True)
        conn.close()
        sys.exit(1)
    conn.execute("UPDATE installations SET has_account = 1 WHERE id = ?", (row["id"],))
    conn.commit()
    click.echo(f"Marked: {row['name']}")
    conn.close()


@cli.command("unmark-installation")
@click.argument("target")
def unmark_installation(target: str):
    """Remove the has-account flag (by ID or URL)."""
    conn = db_connect()
    row = _find_installation(conn, target)
    if row is None:
        click.echo(f"No installation found for '{target}'.", err=True)
        conn.close()
        sys.exit(1)
    conn.execute("UPDATE installations SET has_account = 0 WHERE id = ?", (row["id"],))
    conn.commit()
    click.echo(f"Unmarked: {row['name']}")
    conn.close()


def _compute_statistics() -> bytes:
    conn = db_connect()
    libs = conn.execute(
        "SELECT id, name, base_url, version, last_crawled FROM installations ORDER BY name COLLATE NOCASE"
    ).fetchall()
    groups = conn.execute(
        "SELECT COALESCE(media_type,'') AS mt, "
        "GROUP_CONCAT(DISTINCT installation_id) AS lib_ids "
        "FROM media "
        "GROUP BY title, COALESCE(subtitle,''), COALESCE(author,''), COALESCE(media_type,'')"
    ).fetchall()
    conn.close()
    lib_ids = [lib["id"] for lib in libs]
    lib_id_set = set(lib_ids)
    counts: dict = {lid: {"n": 0, "uniq": 0} for lid in lib_ids}
    type_counts: dict = {lid: {} for lid in lib_ids}
    overlap: dict = {}
    total = len(groups)
    for g in groups:
        ids = sorted(int(x) for x in g["lib_ids"].split(",") if int(x) in lib_id_set)
        mt = g["mt"]
        is_uniq = len(ids) == 1
        for lid in ids:
            counts[lid]["n"] += 1
            if is_uniq:
                counts[lid]["uniq"] += 1
            type_counts[lid][mt] = type_counts[lid].get(mt, 0) + 1
        for i, a in enumerate(ids):
            for b in ids[i + 1:]:
                k = (a, b)
                overlap[k] = overlap.get(k, 0) + 1
    lib_stats = [
        {"id": lib["id"], "name": lib["name"], "url": lib["base_url"],
         "version": lib["version"], "crawled": lib["last_crawled"] or "",
         "n": counts[lib["id"]]["n"],
         "unique": counts[lib["id"]]["uniq"],
         "shared": counts[lib["id"]]["n"] - counts[lib["id"]]["uniq"],
         "pct": f"{counts[lib['id']]['n'] / total * 100:.1f}" if total else "0.0"}
        for lib in libs
    ]
    all_types = sorted({mt for tc in type_counts.values() for mt in tc})
    type_rows = [
        {"mt": mt, "counts": [type_counts.get(lid, {}).get(mt, 0) for lid in lib_ids]}
        for mt in all_types
    ]
    matrix = [
        [overlap.get((min(a, b), max(a, b)), None) if j < i else None
         for j, b in enumerate(lib_ids)]
        for i, a in enumerate(lib_ids)
    ]
    return json.dumps(
        {"total": total, "libs": lib_stats, "type_rows": type_rows, "overlap": matrix},
        ensure_ascii=False,
    ).encode()


@cli.command()
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", default=8080, show_default=True, type=int)
def serve(host: str, port: int):
    """Serve the search UI with live account management."""
    import json as _json
    from http.server import BaseHTTPRequestHandler, HTTPServer

    def _libraries_with_counts() -> list:
        conn = db_connect()
        libs = conn.execute(
            "SELECT i.id, i.name, i.base_url, i.version, i.has_account, i.last_crawled, "
            "COUNT(m.id) as cnt "
            "FROM installations i LEFT JOIN media m ON m.installation_id = i.id "
            "GROUP BY i.id ORDER BY i.name COLLATE NOCASE"
        ).fetchall()
        conn.close()
        return [
            {"id": lib["id"], "name": lib["name"], "url": lib["base_url"],
             "version": lib["version"], "has_account": bool(lib["has_account"]),
             "crawled": lib["last_crawled"] or "", "count": lib["cnt"]}
            for lib in libs
        ]

    def make_html() -> str:
        libs = _libraries_with_counts()
        inject = (
            "<script>const SERVER_MODE = true;\n"
            f"const LIBRARIES = {_json.dumps(libs, ensure_ascii=False)};\n"
            "</script>"
        )
        html = _build_html("unused")
        return html.replace('<script src="database.js?t=unused"></script>', inject)

    def _api_search(params: dict) -> bytes:
        from urllib.parse import unquote_plus
        q = unquote_plus(params.get("q", [""])[0]).strip().lower()
        mt = params.get("type", [""])[0]
        mine_only = params.get("mine", ["0"])[0] == "1"
        limit = min(int(params.get("limit", ["50"])[0]), 200)
        offset = int(params.get("offset", ["0"])[0])
        conn = db_connect()
        conds, args = [], []
        if q:
            conds.append(
                "(LOWER(m.title) LIKE ? OR LOWER(COALESCE(m.subtitle,'')) LIKE ? OR LOWER(COALESCE(m.author,'')) LIKE ?)"
            )
            pq = f"%{q}%"
            args += [pq, pq, pq]
        if mt:
            conds.append("m.media_type = ?")
            args.append(mt)
        if mine_only:
            mine_ids = [r[0] for r in conn.execute(
                "SELECT id FROM installations WHERE has_account = 1"
            ).fetchall()]
            if not mine_ids:
                conn.close()
                return _json.dumps({"results": [], "total": 0}, ensure_ascii=False).encode()
            placeholders = ",".join("?" * len(mine_ids))
            conds.append(f"m.installation_id IN ({placeholders})")
            args.extend(mine_ids)
        where = ("WHERE " + " AND ".join(conds)) if conds else ""
        total = conn.execute(
            f"SELECT COUNT(DISTINCT m.title||'|'||COALESCE(m.subtitle,'')||'|'"
            f"||COALESCE(m.author,'')||'|'||COALESCE(m.media_type,'')) "
            f"FROM media m {where}",
            args,
        ).fetchone()[0]
        rows = conn.execute(
            f"SELECT m.title, m.subtitle, m.author, m.media_type, "
            f"GROUP_CONCAT(DISTINCT m.installation_id) AS lib_ids "
            f"FROM media m {where} "
            f"GROUP BY m.title, COALESCE(m.subtitle,''), COALESCE(m.author,''), COALESCE(m.media_type,'') "
            f"ORDER BY m.title LIMIT ? OFFSET ?",
            args + [limit, offset],
        ).fetchall()
        conn.close()
        results = [
            {"t": r["title"], "s": r["subtitle"] or "", "a": r["author"] or "",
             "m": r["media_type"] or "", "l": [int(x) for x in r["lib_ids"].split(",")]}
            for r in rows
        ]
        return _json.dumps({"results": results, "total": total}, ensure_ascii=False).encode()

    def _api_statistics() -> bytes:
        if STATS_CACHE_PATH.exists():
            return STATS_CACHE_PATH.read_bytes()
        data = _compute_statistics()
        STATS_CACHE_PATH.write_bytes(data)
        return data

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass  # silence per-request noise

        def log_error(self, fmt, *args):
            click.echo(f"  error: {fmt % args}", err=True)

        def _send(self, code: int, ctype: str, body: bytes) -> None:
            try:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # client cancelled the request (AbortController)

        def _route(self, path: str) -> str:
            # Routes are matched by their path suffix, so the app also works
            # behind a reverse proxy that serves it under a sub-path
            # (e.g. /onleihe/) without stripping that prefix.
            if path.endswith("/") or path.endswith("/index.html"):
                return "index"
            for name in ("search", "statistics", "libraries", "account"):
                if path.endswith("/api/" + name):
                    return name
            return ""

        def do_GET(self):
            from urllib.parse import urlparse, parse_qs
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            route = self._route(parsed.path)
            if route == "index":
                self._send(200, "text/html; charset=utf-8", make_html().encode())
            elif route == "search":
                self._send(200, "application/json; charset=utf-8", _api_search(qs))
            elif route == "statistics":
                self._send(200, "application/json; charset=utf-8", _api_statistics())
            elif route == "libraries":
                body = _json.dumps(_libraries_with_counts(), ensure_ascii=False).encode()
                self._send(200, "application/json; charset=utf-8", body)
            elif not route and "." not in parsed.path.rsplit("/", 1)[-1]:
                # Sub-path without trailing slash (e.g. /onleihe): redirect, so
                # the page's relative API URLs resolve below that sub-path.
                location = parsed.path + "/" + ("?" + parsed.query if parsed.query else "")
                try:
                    self.send_response(301)
                    self.send_header("Location", location)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                except (BrokenPipeError, ConnectionResetError):
                    pass
            else:
                self._send(404, "text/plain", b"Not found")

        def do_POST(self):
            from urllib.parse import urlparse
            if self._route(urlparse(self.path).path) == "account":
                length = int(self.headers.get("Content-Length", 0))
                data = _json.loads(self.rfile.read(length))
                inst_id = int(data["id"])
                has_account = int(bool(data["has_account"]))
                conn = db_connect()
                conn.execute(
                    "UPDATE installations SET has_account = ? WHERE id = ?",
                    (has_account, inst_id),
                )
                conn.commit()
                conn.close()
                self._send(200, "application/json", b'{"ok":true}')
            else:
                self._send(404, "text/plain", b"Not found")

    server = HTTPServer((host, port), Handler)
    click.echo(f"Serving at http://{host}:{port}/  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        click.echo("\nStopped.")


@cli.command()
@click.option("--output", "-o", default="venn.jpg", show_default=True,
              help="Output path for diagram (JPG)")
def statistics(output: str):
    """Show catalog statistics and generate a diagram."""
    import matplotlib.pyplot as plt
    import numpy as np

    conn = db_connect()
    rows = conn.execute("SELECT id, name FROM installations ORDER BY id").fetchall()
    if not rows:
        click.echo("No installations registered. Run 'add' and 'crawl' first.")
        conn.close()
        return

    lib_sets: dict[int, set] = {}
    lib_names: dict[int, str] = {}
    lib_types: dict[int, dict[str, int]] = {}

    for row in rows:
        inst_id = row["id"]
        lib_names[inst_id] = row["name"]
        items = conn.execute(
            "SELECT title, subtitle, author, media_type FROM media WHERE installation_id = ?",
            (inst_id,),
        ).fetchall()
        lib_sets[inst_id] = {
            (re.sub(r"\s+", " ", (it["title"] or "").lower().strip()),
             re.sub(r"\s+", " ", (it["subtitle"] or "").lower().strip()))
            for it in items
        }
        type_counts: dict[str, int] = {}
        for it in items:
            mt = it["media_type"] or "unknown"
            type_counts[mt] = type_counts.get(mt, 0) + 1
        lib_types[inst_id] = type_counts

    conn.close()

    ids = list(lib_sets.keys())
    all_keys = set().union(*lib_sets.values()) if lib_sets else set()

    click.echo("\nCatalog statistics")
    click.echo("=" * 70)
    click.echo(f"\nEntries across all libraries: {len(all_keys):,}\n")

    name_w = max(len(lib_names[i]) for i in ids)
    click.echo(f"  {'ID':>3}  {'Library':<{name_w}}  {'Titles':>8}  {'Unique':>8}  {'Shared':>8}  {'Share':>6}")
    click.echo(f"  {'—'*3}  {'—'*name_w}  {'—'*8}  {'—'*8}  {'—'*8}  {'—'*6}")
    for inst_id in ids:
        s = lib_sets[inst_id]
        others = set().union(*(lib_sets[k] for k in ids if k != inst_id)) if len(ids) > 1 else set()
        unique = s - others
        shared = s & others
        pct = len(s) / len(all_keys) * 100 if all_keys else 0
        click.echo(
            f"  {inst_id:>3}  {lib_names[inst_id]:<{name_w}}  "
            f"{len(s):>8,}  {len(unique):>8,}  {len(shared):>8,}  {pct:>5.1f}%"
        )

    all_types = sorted({t for d in lib_types.values() for t in d})
    if all_types:
        col_w = max(max(len(lib_names[i]) for i in ids), 8)
        click.echo(f"\nMedia types:\n")
        header = f"  {'Type':<22}" + "".join(f"{lib_names[i][:col_w]:>{col_w+2}}" for i in ids)
        click.echo(header)
        for mt in all_types:
            row_str = f"  {mt:<22}" + "".join(
                f"{lib_types[i].get(mt, 0):>{col_w+2},}" for i in ids
            )
            click.echo(row_str)

    if len(ids) >= 2:
        click.echo(f"\nPairwise overlap (shared titles):\n")
        # lower triangle only — skip first column header (no entries above it)
        header = " " * (name_w + 4) + "".join(f"{lib_names[ids[j]][:14]:>16}" for j in range(len(ids) - 1))
        click.echo(header)
        for i_idx, i in enumerate(ids):
            if i_idx == 0:
                continue  # first row has no lower-triangle cells
            row_str = f"  {lib_names[i]:<{name_w+2}}"
            for j_idx, j in enumerate(ids):
                if j_idx >= i_idx:
                    break
                row_str += f"{len(lib_sets[i] & lib_sets[j]):>16,}"
            click.echo(row_str)

    try:
        if len(ids) == 2:
            from matplotlib_venn import venn2
            fig, ax = plt.subplots(figsize=(8, 6))
            venn2(
                [lib_sets[ids[0]], lib_sets[ids[1]]],
                set_labels=(lib_names[ids[0]], lib_names[ids[1]]),
                ax=ax,
            )
            ax.set_title("Catalog overlap")
        elif len(ids) == 3:
            from matplotlib_venn import venn3
            fig, ax = plt.subplots(figsize=(8, 8))
            venn3(
                [lib_sets[ids[0]], lib_sets[ids[1]], lib_sets[ids[2]]],
                set_labels=(lib_names[ids[0]], lib_names[ids[1]], lib_names[ids[2]]),
                ax=ax,
            )
            ax.set_title("Catalog overlap")
        else:
            n = len(ids)
            # lower-triangle matrix: row i, col j only where i > j
            matrix = np.full((n, n), np.nan)
            for i_idx in range(n):
                for j_idx in range(i_idx):
                    matrix[i_idx][j_idx] = len(lib_sets[ids[i_idx]] & lib_sets[ids[j_idx]])
            fig, ax = plt.subplots(figsize=(max(6, n * 1.5), max(5, n * 1.2)))
            im = ax.imshow(matrix, cmap="YlOrRd")
            labels = [lib_names[i][:24] for i in ids]
            ax.set_xticks(range(n))
            ax.set_yticks(range(n))
            ax.set_xticklabels(labels, rotation=40, ha="right", fontsize=9)
            ax.set_yticklabels(labels, fontsize=9)
            for ii in range(n):
                for jj in range(ii):
                    ax.text(jj, ii, f"{int(matrix[ii, jj]):,}",
                            ha="center", va="center", fontsize=8)
            plt.colorbar(im, ax=ax, label="shared titles")
            ax.set_title("Pairwise catalog overlap")

        plt.tight_layout()
        plt.savefig(output, dpi=150, format="jpeg")
        plt.close()
        click.echo(f"\nDiagram saved to: {output}")
    except ImportError as exc:
        click.echo(f"\nDiagram skipped (missing dependency: {exc})")
    except Exception as exc:
        click.echo(f"\nDiagram generation failed: {exc}")


@cli.command("find")
@click.argument("query")
@click.option("--type", "media_type", default=None,
              help="Restrict to a media type, e.g. ebook, eaudio, emagazin")
def find_cmd(query: str, media_type: str | None):
    """Search media across all catalogs directly in CLI."""
    conn = db_connect()

    sql = """
        SELECT m.title, m.subtitle, m.author, m.media_type, i.name AS lib_name
        FROM media m
        JOIN installations i ON i.id = m.installation_id
    """
    params: list = []
    if media_type:
        sql += " WHERE m.media_type = ?"
        params.append(normalize_media_type(media_type))

    rows = conn.execute(sql, params).fetchall()
    conn.close()

    pattern = re.compile(re.escape(query), re.IGNORECASE)

    groups: dict[tuple[str, str, str, str], list[str]] = {}
    for row in rows:
        if not pattern.search(f"{row['title']} {row['subtitle'] or ''} {row['author'] or ''}"):
            continue
        key = (row["title"], row["subtitle"] or "", row["author"] or "", row["media_type"] or "")
        groups.setdefault(key, []).append(row["lib_name"])

    if not groups:
        click.echo("No results.")
        return

    for (title, subtitle, author, mt), libs in sorted(groups.items()):
        sub_str    = f": {subtitle}" if subtitle else ""
        author_str = f" · {author}" if author else ""
        click.echo(f"  [{mt}] {title}{sub_str}{author_str}  ({', '.join(sorted(libs, key=str.casefold))})")

    click.echo(f"\n{len(groups)} result(s).")


_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>onleihe-search</title>
<style>
*, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
body { font-family: system-ui, sans-serif; font-size: 15px; color: #1a1a1a; background: #f5f5f5; }
h1 { padding: 1rem 1.5rem 0.5rem; font-size: 1.4rem; color: #222; }
.tabs { display: flex; padding: 0 1.5rem; border-bottom: 2px solid #ddd; margin-bottom: 1rem; }
.tab { padding: 0.5rem 1.2rem; border: none; background: none; cursor: pointer; font-size: 15px; color: #555; border-bottom: 3px solid transparent; margin-bottom: -2px; }
.tab.active { color: #0057a8; border-bottom-color: #0057a8; font-weight: 600; }
.tab.loading::after { content: ''; display: inline-block; width: 0.55em; height: 0.55em; border: 2px solid currentColor; border-top-color: transparent; border-radius: 50%; margin-left: 0.4em; vertical-align: middle; animation: spin 0.7s linear infinite; }
@keyframes spin { to { transform: rotate(360deg); } }
.pane { padding: 0 1.5rem 2rem; }
.controls { display: flex; gap: 0.75rem; margin-bottom: 1rem; flex-wrap: wrap; align-items: center; }
#query { flex: 1; min-width: 200px; padding: 0.5rem 0.75rem; border: 1px solid #ccc; border-radius: 4px; font-size: 15px; }
#query:focus { outline: 2px solid #0057a8; border-color: transparent; }
select { padding: 0.5rem 0.75rem; border: 1px solid #ccc; border-radius: 4px; font-size: 15px; background: white; }
.toggle-label { display: flex; align-items: center; gap: 0.4rem; font-size: 15px; cursor: pointer; white-space: nowrap; user-select: none; }
.toggle-label input[type=checkbox] { cursor: pointer; width: 1rem; height: 1rem; accent-color: #0057a8; }
.info { color: #555; font-size: 0.9rem; margin-bottom: 0.75rem; min-height: 1.3em; }
table { width: 100%; border-collapse: collapse; background: white; border-radius: 6px; overflow: hidden; box-shadow: 0 1px 3px rgba(0,0,0,.1); }
th { background: #e8eef5; text-align: left; padding: 0.6rem 0.75rem; font-size: 0.85rem; color: #444; white-space: nowrap; position: sticky; top: 0; z-index: 1; box-shadow: 0 1px 0 #c8d8e8; }
#loading-more { text-align: center; padding: 0.75rem; color: #666; font-size: 0.9rem; display: none; }
td { padding: 0.5rem 0.75rem; border-top: 1px solid #eee; vertical-align: top; }
tr:hover td { background: #fafcff; }
.badge { display: inline-block; padding: 0.1rem 0.4rem; border-radius: 3px; font-size: 0.8rem; background: #dde8f4; color: #224; }
.libs { font-size: 0.85rem; color: #555; }
.sub  { font-size: 0.85rem; color: #666; }
.stat-section { margin-bottom: 2rem; }
.stat-section h2 { font-size: 1rem; font-weight: 600; margin-bottom: 0.6rem; color: #333; }
/* Scrolls in both directions so the sticky header stays visible inside it */
.stat-scroll { overflow: auto; max-height: calc(100vh - 2rem); border-radius: 6px; box-shadow: 0 1px 3px rgba(0,0,0,.1); -webkit-overflow-scrolling: touch; }
.stat-scroll table { width: auto; min-width: 100%; overflow: visible; border-radius: 0; box-shadow: none; }
.summary { font-size: 1.1rem; margin-bottom: 1rem; }
.meta { color: #666; font-size: 0.85rem; margin-bottom: 1.5rem; }
th.sortable { cursor: pointer; user-select: none; }
th.sortable:hover { background: #dbe5f0; }
th.sortable::after { content: '⇅'; margin-left: 0.3em; color: #aaa; }
th.sortable.asc::after  { content: '▲'; color: #0057a8; }
th.sortable.desc::after { content: '▼'; color: #0057a8; }
a { color: #0057a8; text-decoration: none; }
a:hover { text-decoration: underline; }
</style>
</head>
<body>
<h1>onleihe-search</h1>
<div class="tabs">
  <button id="tab-search" class="tab active" onclick="showTab('search',this)">Search</button>
  <button id="tab-stats"  class="tab" onclick="showTab('stats',this)">Statistics</button>
</div>
<div id="pane-search" class="pane">
  <div class="controls">
    <input id="query" type="search" placeholder="Title or author …" oninput="scheduleSearch()" autofocus autocomplete="off">
    <select id="type-filter" onchange="search()"><option value="">All media types</option></select>
    <label class="toggle-label">
      <input type="checkbox" id="mine-only" onchange="search()" checked>
      My libraries only
    </label>
  </div>
  <div id="info" class="info"></div>
  <table>
    <thead><tr><th>Title</th><th>Author</th><th>Type</th><th>Libraries</th></tr></thead>
    <tbody id="tbody"></tbody>
  </table>
  <div id="loading-more">Loading more…</div>
  <div id="scroll-sentinel" style="height:1px"></div>
</div>
<div id="pane-stats" class="pane" style="display:none"></div>
<script src="database.js?t=__TIMESTAMP__"></script>
<script>
const LIB = Object.fromEntries(LIBRARIES.map(l => [l.id, l.name]));
const MAX = 100;
let _searchTimer  = null;
let _searchCtrl   = null;
let _searchState  = null;  // {q, mt, mineOnly, offset, total, hits?}
let _loadingMore  = false;
let _scrollObs    = null;
let _statsPromise = null;  // prefetch in background on page load

document.getElementById('query').value = '';
document.getElementById('type-filter').value = '';
document.getElementById('mine-only').checked = true;

if (typeof SERVER_MODE !== 'undefined') {
  document.getElementById('tab-stats').classList.add('loading');
  _statsPromise = fetch('api/statistics').then(r => r.json()).catch(() => null)
    .finally(() => document.getElementById('tab-stats').classList.remove('loading'));
}

function isMyLib(id) {
  return !!(LIBRARIES.find(l => l.id === id) || {}).has_account;
}
function toggleAccount(id, val) {
  if (typeof SERVER_MODE === 'undefined') return;
  const lib = LIBRARIES.find(l => l.id === id);
  if (lib) lib.has_account = val;
  fetch('api/account', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({id, has_account: val}),
  }).catch(() => { alert('Failed to save. Please try again.'); });
  if (document.getElementById('mine-only').checked) search();
}

function showTab(name, btn) {
  document.querySelectorAll('.tab').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  ['search', 'stats'].forEach(n =>
    document.getElementById('pane-' + n).style.display = n === name ? '' : 'none'
  );
  if (name === 'stats' && !document.getElementById('pane-stats').dataset.built) buildStats();
}

(function initFilter() {
  const types = typeof MEDIA !== 'undefined'
    ? [...new Set(MEDIA.map(m => m.m).filter(Boolean))].sort()
    : ['eaudio', 'ecomic', 'ebook', 'elearning', 'emagazin', 'emusic', 'epaper', 'evideo'];
  const sel = document.getElementById('type-filter');
  types.forEach(t => { const o = document.createElement('option'); o.value = t; o.textContent = t; sel.appendChild(o); });
})();

function scheduleSearch() {
  if (typeof SERVER_MODE === 'undefined') { search(); return; }
  clearTimeout(_searchTimer);
  _searchTimer = setTimeout(search, 300);
}

async function search() {
  const q        = document.getElementById('query').value.trim();
  const mt       = document.getElementById('type-filter').value;
  const mineOnly = document.getElementById('mine-only').checked;
  const info     = document.getElementById('info');
  const tbody    = document.getElementById('tbody');
  if (!q && !mt && !mineOnly) { tbody.innerHTML = ''; info.textContent = ''; _searchState = null; return; }

  if (typeof SERVER_MODE !== 'undefined') {
    if (_searchCtrl) _searchCtrl.abort();
    _searchCtrl = new AbortController();
    _searchState = {q, mt, mineOnly, offset: 0, total: 0};
    info.textContent = 'Searching…';
    document.getElementById('tab-search').classList.add('loading');
    try {
      const params = new URLSearchParams({q, type: mt, mine: mineOnly ? '1' : '0', limit: MAX, offset: 0});
      const data = await fetch('api/search?' + params, {signal: _searchCtrl.signal}).then(r => r.json());
      _searchState.total = data.total;
      _searchState.offset = data.results.length;
      _renderResults(data.results, data.total, false);
    } catch (err) {
      if (err.name !== 'AbortError') info.textContent = 'Search failed.';
    } finally {
      document.getElementById('tab-search').classList.remove('loading');
    }
  } else {
    const ql = q.toLowerCase();
    const hits = MEDIA.filter(m =>
      (!q        || m.t.toLowerCase().includes(ql) || (m.s && m.s.toLowerCase().includes(ql)) || (m.a||'').toLowerCase().includes(ql)) &&
      (!mt       || m.m === mt) &&
      (!mineOnly || m.l.some(id => isMyLib(id)))
    );
    _searchState = {hits, offset: Math.min(MAX, hits.length), total: hits.length};
    _renderResults(hits.slice(0, MAX), hits.length, false);
  }
}

async function loadMore() {
  if (!_searchState || _loadingMore) return;
  if (_searchState.offset >= _searchState.total) return;
  _loadingMore = true;
  document.getElementById('loading-more').style.display = 'block';
  if (typeof SERVER_MODE !== 'undefined') {
    document.getElementById('tab-search').classList.add('loading');
    try {
      const {q, mt, mineOnly, offset} = _searchState;
      const ctrl = new AbortController();
      const params = new URLSearchParams({q, type: mt, mine: mineOnly ? '1' : '0', limit: MAX, offset});
      const data = await fetch('api/search?' + params, {signal: ctrl.signal}).then(r => r.json());
      _searchState.offset += data.results.length;
      _renderResults(data.results, _searchState.total, true);
    } catch (err) { /* ignore */ } finally {
      document.getElementById('tab-search').classList.remove('loading');
    }
  } else {
    const {hits, offset, total} = _searchState;
    const next = hits.slice(offset, offset + MAX);
    _searchState.offset = Math.min(offset + MAX, total);
    _renderResults(next, total, true);
  }
  document.getElementById('loading-more').style.display = 'none';
  _loadingMore = false;
}

function _setupScrollObserver(hasMore) {
  if (_scrollObs) { _scrollObs.disconnect(); _scrollObs = null; }
  if (!hasMore) return;
  const sentinel = document.getElementById('scroll-sentinel');
  if (!sentinel) return;
  _scrollObs = new IntersectionObserver(entries => {
    if (entries[0].isIntersecting) loadMore();
  }, {rootMargin: '200px'});
  _scrollObs.observe(sentinel);
}

function _renderResults(hits, total, append) {
  const info  = document.getElementById('info');
  const tbody = document.getElementById('tbody');
  if (!append && !hits.length) {
    info.textContent = 'No results.';
    tbody.innerHTML = '';
    _setupScrollObserver(false);
    return;
  }
  const rows = hits.map(m => {
    const title = e(m.t) + (m.s ? '<br><span class="sub">' + e(m.s) + '</span>' : '');
    return '<tr><td>' + title + '</td><td>' + e(m.a) + '</td><td><span class="badge">' + e(m.m) +
      '</span></td><td class="libs">' +
      m.l.map(id => ({id, name: LIB[id] || String(id)}))
         .sort((a,b) => a.name.localeCompare(b.name, undefined, {sensitivity:'base'}))
         .map(({id, name}) => isMyLib(id) ? '<strong>' + e(name) + '</strong>' : e(name))
         .join(', ') +
      '</td></tr>';
  }).join('');
  if (append) tbody.insertAdjacentHTML('beforeend', rows);
  else        tbody.innerHTML = rows;
  const loaded = tbody.querySelectorAll('tr').length;
  info.textContent = loaded >= total
    ? fmt(total) + ' result' + (total === 1 ? '' : 's')
    : 'Showing ' + fmt(loaded) + ' of ' + fmt(total);
  _setupScrollObserver(loaded < total);
}

function e(s) { return String(s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }
function fmt(n) { return Number(n).toLocaleString('en'); }


async function buildStats() {
  const pane = document.getElementById('pane-stats');
  pane.dataset.built = '1';
  let data;
  if (typeof SERVER_MODE !== 'undefined') {
    pane.innerHTML = '<p class="info">Loading…</p>';
    document.getElementById('tab-stats').classList.add('loading');
    data = await (_statsPromise || fetch('api/statistics').then(r => r.json()));
    document.getElementById('tab-stats').classList.remove('loading');
  } else {
    const total = MEDIA.length;
    const libStats = LIBRARIES.map(lib => {
      const mine   = MEDIA.filter(m => m.l.includes(lib.id));
      const unique = mine.filter(m => m.l.length === 1).length;
      return {id: lib.id, name: lib.name, crawled: lib.crawled, n: mine.length, unique,
              shared: mine.length - unique, pct: total ? (mine.length/total*100).toFixed(1) : '0.0'};
    });
    const allTypes = [...new Set(MEDIA.map(m => m.m).filter(Boolean))].sort();
    data = {
      total,
      libs: libStats,
      type_rows: allTypes.map(mt => ({mt, counts: LIBRARIES.map(lib =>
        MEDIA.filter(m => m.m === mt && m.l.includes(lib.id)).length)})),
      overlap: LIBRARIES.map((libI, i) => LIBRARIES.map((libJ, j) =>
        j < i ? MEDIA.filter(m => m.l.includes(libI.id) && m.l.includes(libJ.id)).length : null)),
    };
  }
  _renderStats(data);
}

function _libLink(l) {
  const label = l.url
    ? '<a href="' + e(l.url) + '" target="_blank" rel="noopener">' + e(l.name) + '</a>'
    : e(l.name);
  return label + (l.version ? ' <span class="meta">(' + e(l.version) + ')</span>' : '');
}

// ---- Sortable tables ------------------------------------------------------
// A table is registered under an id with its columns and rows. Each column:
//   {key, label (HTML), align, numeric, value(row) -> sort key, cell(row) -> inner HTML}
// The sort state is kept per table id (by column key), so it survives re-renders.
// Header clicks are handled by one delegated listener (see bottom of script).
const _tables = {};

function _sortedRows(t) {
  const col = t.cols.find(c => c.key === t.sort.key) || t.cols[0];
  const byName = (a, b) => a.name.localeCompare(b.name, undefined, {sensitivity: 'base'});
  return [...t.rows].sort((a, b) => {
    const va = col.value(a), vb = col.value(b);
    const cmp = col.numeric ? va - vb : String(va).localeCompare(String(vb), undefined, {sensitivity: 'base'});
    return (cmp * t.sort.dir) || byName(a, b);
  });
}

function _tableHeadHtml(id) {
  const t = _tables[id];
  return t.cols.map(c => {
    const state = t.sort.key === c.key ? (t.sort.dir > 0 ? ' asc' : ' desc') : '';
    return '<th class="sortable' + state + '" style="text-align:' + c.align + '"'
         + ' data-table="' + id + '" data-col="' + c.key + '">' + c.label + '</th>';
  }).join('');
}

function _tableBodyHtml(id) {
  const t = _tables[id];
  return _sortedRows(t).map(r => '<tr>' + t.cols.map(c =>
    '<td style="text-align:' + c.align + '">' + c.cell(r) + '</td>').join('') + '</tr>').join('');
}

function sortableTableHtml(id, cols, rows, defaultKey) {
  const prev = _tables[id];
  _tables[id] = {cols, rows, sort: prev ? prev.sort : {key: defaultKey, dir: 1}};
  return '<table><thead><tr id="' + id + '-head">' + _tableHeadHtml(id) + '</tr></thead>'
       + '<tbody id="' + id + '-body">' + _tableBodyHtml(id) + '</tbody></table>';
}

function sortTable(id, key) {
  const t = _tables[id];
  const col = t.cols.find(c => c.key === key);
  if (t.sort.key === key) t.sort.dir = -t.sort.dir;
  else t.sort = {key, dir: col.numeric ? -1 : 1};  // numbers: largest first
  document.getElementById(id + '-head').innerHTML = _tableHeadHtml(id);
  document.getElementById(id + '-body').innerHTML = _tableBodyHtml(id);
}

document.addEventListener('click', ev => {
  const th = ev.target.closest('th[data-table]');
  if (th && !ev.target.closest('a')) sortTable(th.dataset.table, th.dataset.col);
});

// ---- Statistics -----------------------------------------------------------
function _accountCell(s) {
  const editable = typeof SERVER_MODE !== 'undefined';
  return '<input type="checkbox"' + (isMyLib(s.id) ? ' checked' : '')
       + (editable ? ' onchange="toggleAccount(' + s.id + ',this.checked)"'
                   : ' disabled title="Start serve to enable editing"') + '>';
}

// Overview: account, library, one column per media type, then the library stats.
function _overviewHtml(data) {
  const typeCols = data.type_rows.map((row, t) => ({
    key: 'type:' + row.mt, label: '<span class="badge">' + e(row.mt) + '</span>',
    align: 'right', numeric: true, value: s => s.types[t], cell: s => fmt(s.types[t]),
  }));
  const cols = [
    {key: 'account', label: 'My account',   align: 'center', numeric: true,  value: s => isMyLib(s.id) ? 1 : 0, cell: _accountCell},
    {key: 'name',    label: 'Library',      align: 'left',   numeric: false, value: s => s.name,                cell: _libLink},
    ...typeCols,
    {key: 'n',       label: 'Titles',       align: 'right',  numeric: true,  value: s => s.n,                   cell: s => fmt(s.n)},
    {key: 'unique',  label: 'Exclusive',    align: 'right',  numeric: true,  value: s => s.unique,              cell: s => fmt(s.unique)},
    {key: 'shared',  label: 'Shared',       align: 'right',  numeric: true,  value: s => s.shared,              cell: s => fmt(s.shared)},
    {key: 'pct',     label: 'Share',        align: 'right',  numeric: true,  value: s => parseFloat(s.pct) || 0, cell: s => s.pct + ' %'},
    {key: 'crawled', label: 'Last crawled', align: 'left',   numeric: false, value: s => s.crawled || '',
     cell: s => s.crawled ? s.crawled.slice(0, 10) : '–'},
  ];
  const rows = data.libs.map((s, i) => ({...s, types: data.type_rows.map(r => r.counts[i])}));
  return '<div class="stat-section"><div class="stat-scroll">'
       + sortableTableHtml('overview', cols, rows, 'name') + '</div></div>';
}

function _renderStats(data) {
  const pane = document.getElementById('pane-stats');
  let h = '<p class="summary">' + fmt(data.total) + ' entries across ' + data.libs.length + ' libraries</p>';
  h += _overviewHtml(data);
  if (data.libs.length >= 2) {
    const flatVals = data.overlap.flat().filter(v => v !== null && v > 0);
    const maxOv = flatVals.length ? Math.max(...flatVals) : 1;
    const ovStyle = (val) => {
      if (val === null) return 'background:#f5f5f5';
      if (val === 0)    return 'text-align:right';
      const t = val / maxOv;
      const r = Math.round(255 - t * (255 - 37));
      const g = Math.round(255 - t * (255 - 99));
      const b = Math.round(255 - t * (255 - 235));
      const fg = t > 0.55 ? '#fff' : '#000';
      return `text-align:right;background:rgb(${r},${g},${b});color:${fg}`;
    };
    h += '<div class="stat-section"><h2>Overlap</h2><div class="stat-scroll"><table><thead><tr><th></th>';
    data.libs.slice(0, -1).forEach(l => { h += '<th style="text-align:right">' + _libLink(l) + '</th>'; });
    h += '</tr></thead><tbody>';
    data.libs.forEach((lib, i) => {
      if (i === 0) return;
      h += '<tr><td>' + _libLink(lib) + '</td>';
      for (let j = 0; j < data.libs.length - 1; j++) {
        if (j < i) h += '<td style="' + ovStyle(data.overlap[i][j]) + '">' + fmt(data.overlap[i][j]) + '</td>';
        else       h += '<td style="background:#f5f5f5"></td>';
      }
      h += '</tr>';
    });
    h += '</tbody></table></div></div>';
  }
  pane.innerHTML = h;
}
</script>
</body>
</html>"""


def _build_html(timestamp: str) -> str:
    return _HTML_TEMPLATE.replace("__TIMESTAMP__", timestamp)


@cli.command("export")
@click.argument("output_dir", default=".", metavar="DIR")
def export_cmd(output_dir: str):
    """Export catalog to a static web page (account checkboxes are read-only; use 'serve' for interactive management)."""
    import json as _json

    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    conn = db_connect()
    libs = conn.execute(
        "SELECT id, name, base_url, has_account, last_crawled FROM installations ORDER BY name COLLATE NOCASE"
    ).fetchall()
    rows = conn.execute(
        "SELECT title, subtitle, author, media_type, installation_id FROM media ORDER BY title, subtitle"
    ).fetchall()
    conn.close()

    groups: dict[tuple, set] = {}
    for row in rows:
        key = (row["title"], row["subtitle"] or "", row["author"] or "", row["media_type"] or "")
        groups.setdefault(key, set()).add(row["installation_id"])

    libraries_data = [
        {"id": lib["id"], "name": lib["name"], "url": lib["base_url"],
         "version": lib["version"], "has_account": bool(lib["has_account"]),
         "crawled": lib["last_crawled"] or ""}
        for lib in libs
    ]
    media_data = [
        {"t": title, "s": subtitle, "a": author, "m": mtype, "l": sorted(lib_ids)}
        for (title, subtitle, author, mtype), lib_ids in sorted(groups.items())
    ]

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")

    db_js = (
        f"const DB_VERSION={_json.dumps(timestamp)};\n"
        f"const LIBRARIES={_json.dumps(libraries_data, ensure_ascii=False)};\n"
        f"const MEDIA={_json.dumps(media_data, ensure_ascii=False, separators=(',', ':'))};\n"
    )
    (out / "database.js").write_text(db_js, encoding="utf-8")
    (out / "index.html").write_text(_build_html(timestamp), encoding="utf-8")

    click.echo(f"Exported {len(groups):,} titles from {len(libs)} libraries.")
    click.echo(f"  {out / 'database.js'}")
    click.echo(f"  {out / 'index.html'}")


if __name__ == "__main__":
    cli()
