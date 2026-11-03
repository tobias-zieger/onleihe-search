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

DB_PATH = Path("onleihe.db")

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
        CREATE INDEX IF NOT EXISTS media_title  ON media(title);
        CREATE INDEX IF NOT EXISTS media_author ON media(author);
    """)
    return conn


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
        click.echo(f"  Fetching page {page} ...")
        html = v2_fetch_page(base_url, page)
        items = v2_parse_page(html)
        if not items:
            break
        all_items.extend(items)
        click.echo(f"    {len(items)} entries (total so far: {len(all_items)})")
        delay = random.randint(10, 60)
        click.echo(f"  Waiting {delay}s ...")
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
        click.echo(f"No domain record found for '{host}'.", err=True)
        sys.exit(1)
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
    page = 0

    while True:
        if max_pages is not None and page >= max_pages:
            break
        click.echo(f"  Fetching page {page} ...")
        try:
            data = v3_search_page(onleihe_id, page=page, token=token)
        except requests.exceptions.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 403:
                click.echo("  Token expired, refreshing ...")
                token = v3_guest_login(onleihe_id, base_url)
                data = v3_search_page(onleihe_id, page=page, token=token)
            else:
                raise

        total_pages = data.get("totalPages", 0)
        total_items = data.get("totalItems", 0)
        if page == 0 and total_items:
            click.echo(f"  Total catalog size: {total_items} entries ({total_pages} pages)")

        items = v3_parse_page(data)
        if not items:
            break
        all_items.extend(items)
        click.echo(f"    {len(items)} entries (total so far: {len(all_items)})")
        if page + 1 >= total_pages:
            break
        delay = random.randint(10, 60)
        click.echo(f"  Waiting {delay}s ...")
        time.sleep(delay)
        page += 1

    return all_items


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

@click.group()
def cli():
    """onleihe-search – download and compare Onleihe library catalogs"""


@cli.command()
@click.argument("url")
def add(url: str):
    """Add a new Onleihe installation. URL can be any page from that installation."""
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


def _crawl_one(conn: sqlite3.Connection, row: sqlite3.Row, pages: int | None) -> None:
    installation_id, name, base_url, version = row["id"], row["name"], row["base_url"], row["version"]
    click.echo(f"Crawling {name} ({version}) ...")

    if version == "v2":
        all_items = crawl_v2(base_url, max_pages=pages)
    else:
        all_items = crawl_v3(base_url, max_pages=pages)

    click.echo(f"Storing {len(all_items)} entries ...")
    db_store_media(conn, installation_id, all_items)
    conn.execute(
        "UPDATE installations SET last_crawled = ? WHERE id = ?",
        (datetime.now(timezone.utc).isoformat(), installation_id),
    )
    conn.commit()
    click.echo(f"Done. Preview (first 50):")
    for item in all_items[:50]:
        click.echo(f"  [{item['media_type']}] {item['title']} · {item['author']}")


@cli.command()
@click.argument("id", type=int, required=False)
@click.option("--all", "all_installations", is_flag=True, help="Crawl all registered installations")
@click.option("--pages", default=None, type=int, help="Limit number of pages (default: all)")
def crawl(id: int | None, all_installations: bool, pages: int | None):
    """Crawl one installation by ID, or all with --all."""
    conn = db_connect()

    if all_installations:
        rows = conn.execute("SELECT id, name, base_url, version FROM installations ORDER BY id").fetchall()
        if not rows:
            click.echo("No installations registered yet. Run 'add' first.")
            conn.close()
            return
        for row in rows:
            _crawl_one(conn, row, pages)
        conn.close()
        return

    if id is None:
        rows = conn.execute("SELECT id, name, base_url, last_crawled FROM installations").fetchall()
        if not rows:
            click.echo("No installations registered yet. Run 'add' first.")
        else:
            for row in rows:
                crawled = row["last_crawled"] or "never"
                click.echo(f"  {row['id']:>3}  {row['name']}  ({row['base_url']})  last crawled: {crawled}")
        conn.close()
        return

    row = conn.execute(
        "SELECT id, name, base_url, version FROM installations WHERE id = ?", (id,)
    ).fetchone()

    if row is None:
        click.echo(f"No installation with id {id}.", err=True)
        conn.close()
        sys.exit(1)

    _crawl_one(conn, row, pages)
    conn.close()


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
            "SELECT title, author, media_type FROM media WHERE installation_id = ?",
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
    """Search titles and authors across all downloaded catalogs."""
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
        click.echo(f"  [{mt}] {title}{sub_str}{author_str}  ({', '.join(libs)})")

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
.pane { padding: 0 1.5rem 2rem; }
.controls { display: flex; gap: 0.75rem; margin-bottom: 1rem; flex-wrap: wrap; }
#query { flex: 1; min-width: 200px; padding: 0.5rem 0.75rem; border: 1px solid #ccc; border-radius: 4px; font-size: 15px; }
#query:focus { outline: 2px solid #0057a8; border-color: transparent; }
select { padding: 0.5rem 0.75rem; border: 1px solid #ccc; border-radius: 4px; font-size: 15px; background: white; }
.info { color: #555; font-size: 0.9rem; margin-bottom: 0.75rem; min-height: 1.3em; }
table { width: 100%; border-collapse: collapse; background: white; border-radius: 6px; overflow: hidden; box-shadow: 0 1px 3px rgba(0,0,0,.1); }
th { background: #e8eef5; text-align: left; padding: 0.6rem 0.75rem; font-size: 0.85rem; color: #444; white-space: nowrap; }
td { padding: 0.5rem 0.75rem; border-top: 1px solid #eee; vertical-align: top; }
tr:hover td { background: #fafcff; }
.badge { display: inline-block; padding: 0.1rem 0.4rem; border-radius: 3px; font-size: 0.8rem; background: #dde8f4; color: #224; }
.libs { font-size: 0.85rem; color: #555; }
.sub  { font-size: 0.85rem; color: #666; }
.stat-section { margin-bottom: 2rem; }
.stat-section h2 { font-size: 1rem; font-weight: 600; margin-bottom: 0.6rem; color: #333; }
.summary { font-size: 1.1rem; margin-bottom: 1rem; }
.meta { color: #666; font-size: 0.85rem; margin-bottom: 1.5rem; }
</style>
</head>
<body>
<h1>onleihe-search</h1>
<div class="tabs">
  <button class="tab active" onclick="showTab('search',this)">Search</button>
  <button class="tab" onclick="showTab('stats',this)">Statistics</button>
</div>
<div id="pane-search" class="pane">
  <div class="controls">
    <input id="query" type="search" placeholder="Title or author …" oninput="search()" autofocus>
    <select id="type-filter" onchange="search()"><option value="">All media types</option></select>
  </div>
  <div id="info" class="info"></div>
  <table>
    <thead><tr><th>Title</th><th>Author</th><th>Type</th><th>Libraries</th></tr></thead>
    <tbody id="tbody"></tbody>
  </table>
</div>
<div id="pane-stats" class="pane" style="display:none"></div>
<script src="database.js?t=__TIMESTAMP__"></script>
<script>
const LIB = Object.fromEntries(LIBRARIES.map(l => [l.id, l.name]));
const MAX = 500;

function showTab(name, btn) {
  document.querySelectorAll('.tab').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  document.getElementById('pane-search').style.display = name === 'search' ? '' : 'none';
  document.getElementById('pane-stats').style.display  = name === 'stats'  ? '' : 'none';
  if (name === 'stats' && !document.getElementById('pane-stats').dataset.built) buildStats();
}

(function initFilter() {
  const types = [...new Set(MEDIA.map(m => m.m).filter(Boolean))].sort();
  const sel = document.getElementById('type-filter');
  types.forEach(t => { const o = document.createElement('option'); o.value = t; o.textContent = t; sel.appendChild(o); });
})();

function search() {
  const q  = document.getElementById('query').value.trim().toLowerCase();
  const mt = document.getElementById('type-filter').value;
  const info  = document.getElementById('info');
  const tbody = document.getElementById('tbody');
  if (!q && !mt) { tbody.innerHTML = ''; info.textContent = ''; return; }
  const hits = MEDIA.filter(m =>
    (!q  || m.t.toLowerCase().includes(q) || (m.s && m.s.toLowerCase().includes(q)) || m.a.toLowerCase().includes(q)) &&
    (!mt || m.m === mt)
  );
  if (!hits.length) { info.textContent = 'No results.'; tbody.innerHTML = ''; return; }
  info.textContent = hits.length <= MAX
    ? hits.length + ' result' + (hits.length === 1 ? '' : 's')
    : 'Showing ' + MAX + ' of ' + hits.length.toLocaleString('en') + ' results';
  tbody.innerHTML = hits.slice(0, MAX).map(m => {
    const title = e(m.t) + (m.s ? '<br><span class="sub">' + e(m.s) + '</span>' : '');
    return '<tr><td>' + title + '</td><td>' + e(m.a) + '</td><td><span class="badge">' + e(m.m) +
      '</span></td><td class="libs">' + e(m.l.map(id => LIB[id] || id).join(', ')) + '</td></tr>';
  }).join('');
}

function e(s) { return String(s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }
function fmt(n) { return Number(n).toLocaleString('en'); }

function buildStats() {
  const pane = document.getElementById('pane-stats');
  pane.dataset.built = '1';
  const total = MEDIA.length;

  const libStats = LIBRARIES.map(lib => {
    const mine   = MEDIA.filter(m => m.l.includes(lib.id));
    const unique = mine.filter(m => m.l.length === 1).length;
    return { id: lib.id, name: lib.name, crawled: lib.crawled, n: mine.length, unique, shared: mine.length - unique,
             pct: total ? (mine.length / total * 100).toFixed(1) : '0.0' };
  });

  const allTypes = [...new Set(MEDIA.map(m => m.m).filter(Boolean))].sort();
  const typeRows = allTypes.map(mt => ({
    mt, counts: LIBRARIES.map(lib => MEDIA.filter(m => m.m === mt && m.l.includes(lib.id)).length)
  }));

  // precompute overlap[i][j] for the lower-triangle matrix
  const overlap = LIBRARIES.map((libI, i) =>
    LIBRARIES.map((libJ, j) =>
      j < i ? MEDIA.filter(m => m.l.includes(libI.id) && m.l.includes(libJ.id)).length : null
    )
  );

  const crawlDates = LIBRARIES.map(l => e(l.name) + ': ' + (l.crawled ? l.crawled.slice(0,10) : '–')).join(' · ');
  let h = '<p class="summary">' + fmt(total) + ' entries across ' + LIBRARIES.length + ' libraries</p>';
  h += '<p class="meta">' + crawlDates + '</p>';

  h += '<div class="stat-section"><h2>Libraries</h2><table>' +
    '<thead><tr><th>Library</th><th style="text-align:right">Titles</th>' +
    '<th style="text-align:right">Exclusive</th><th style="text-align:right">Shared</th>' +
    '<th style="text-align:right">Share</th></tr></thead><tbody>';
  libStats.forEach(s => {
    h += '<tr><td>' + e(s.name) + '</td><td style="text-align:right">' + fmt(s.n) +
         '</td><td style="text-align:right">' + fmt(s.unique) +
         '</td><td style="text-align:right">' + fmt(s.shared) +
         '</td><td style="text-align:right">' + s.pct + ' %</td></tr>';
  });
  h += '</tbody></table></div>';

  if (allTypes.length) {
    h += '<div class="stat-section"><h2>Media types</h2><table><thead><tr><th>Type</th>';
    LIBRARIES.forEach(l => { h += '<th style="text-align:right">' + e(l.name) + '</th>'; });
    h += '</tr></thead><tbody>';
    typeRows.forEach(row => {
      h += '<tr><td><span class="badge">' + e(row.mt) + '</span></td>';
      row.counts.forEach(c => { h += '<td style="text-align:right">' + fmt(c) + '</td>'; });
      h += '</tr>';
    });
    h += '</tbody></table></div>';
  }

  if (LIBRARIES.length >= 2) {
    // lower-triangle matrix: column headers are libs 0..n-2, rows start at lib 1
    h += '<div class="stat-section"><h2>Overlap</h2><table><thead><tr><th></th>';
    LIBRARIES.slice(0, -1).forEach(l => { h += '<th style="text-align:right">' + e(l.name) + '</th>'; });
    h += '</tr></thead><tbody>';
    LIBRARIES.forEach((lib, i) => {
      if (i === 0) return;
      h += '<tr><td>' + e(lib.name) + '</td>';
      for (let j = 0; j < LIBRARIES.length - 1; j++) {
        if (j < i) h += '<td style="text-align:right">' + fmt(overlap[i][j]) + '</td>';
        else       h += '<td style="background:#f5f5f5"></td>';
      }
      h += '</tr>';
    });
    h += '</tbody></table></div>';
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
    """Export catalog to a static web page."""
    import json as _json

    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    conn = db_connect()
    libs = conn.execute(
        "SELECT id, name, last_crawled FROM installations ORDER BY id"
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
        {"id": lib["id"], "name": lib["name"], "crawled": lib["last_crawled"] or ""}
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
