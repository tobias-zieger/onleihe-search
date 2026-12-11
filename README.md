# onleihe-search

Downloads and compares catalogs from multiple [Onleihe](https://www.onleihe.de) library installations. Supports both the current API (v3, `slug.onleihe.de`) and the legacy system (v2, `www.onleihe.de/slug`).

## What it does

- Crawls the full catalog of one or more Onleihe libraries
- Stores everything locally in a SQLite database
- Lets you search across all libraries at once — or only the ones where you have an account
- Shows statistics: catalog sizes, media type breakdown, overlap between libraries
- Serves a local web UI with live account management, or exports a static page for sharing

## Local setup

Requires [uv](https://docs.astral.sh/uv/). No manual install step needed — `uv run` in the shebang handles the environment automatically.

### Add or remove a library

Any URL from that installation works:

```bash
./onleihe.py add-installation https://www.onleihe.de/slug
./onleihe.py add-installation https://slug.onleihe.de
./onleihe.py remove-installation https://slug.onleihe.de   # also deletes all its media
```

### List installations

```bash
./onleihe.py list-installations   # shows ID, ★ if you have an account there, name, last crawled
```

### Crawl

```bash
./onleihe.py crawl --all          # all registered libraries (one after another)
./onleihe.py crawl --next         # one library: the one with the oldest crawl date
```

`--next` uses a priority order: libraries marked as *my account* that have never been crawled come first, then everything else ordered by crawl date (oldest/never first). This makes it suitable for round-robin scheduling.

The crawler paces itself with random delays between pages to avoid overloading the servers.

### Mark your libraries

```bash
./onleihe.py mark-installation https://berlin.onleihe.de   # by URL
./onleihe.py mark-installation 3                           # or by ID
./onleihe.py unmark-installation https://berlin.onleihe.de
```

The flag is used to prioritize crawling and to filter search results. You can mark multiple installations because you can have multiple accounts.

### Search (CLI)

```bash
./onleihe.py find "Kafka"
./onleihe.py find "Kafka" --type ebook
```

### Statistics

```bash
./onleihe.py statistics           # prints tables and saves a diagram as jpg
```

### Local web UI (recommended)

```bash
./onleihe.py serve                # http://127.0.0.1:8080
./onleihe.py serve --port 9000    # custom port
```

The web UI has two tabs:

- **Search** — full-text search across all libraries (title + author), filterable by media type; toggle *My libraries only* to restrict results to libraries where you have an account; libraries that you have an account with are shown in bold
- **Statistics** — catalog sizes, media type breakdown, pairwise overlap matrix

### Export static page

```bash
./onleihe.py export               # writes index.html + database.js to current directory
./onleihe.py export ./web         # write to a specific directory
```

The exported page works without a server and is suitable for sharing. Account checkboxes are read-only in the static export — use `serve` or `mark-installation` / `unmark-installation` to manage them.

Re-run `export` after each crawl. The `<script>` tag includes a timestamp query parameter (`database.js?t=…`) so browsers always fetch the updated data. For Docker, use `serve` instead — no export step needed.

## Docker (automated crawl + web server)

The included `docker-compose.yml` runs a `crawler` service and a `serve` service on port 8080. Both share a data volume containing the SQLite database.

### 1. Get the files

Create a directory for the deployment and put `docker-compose.yml`, `libraries-all.txt` and `libraries.txt` next to each other in it. The compose file mounts both lists from its own directory (`./libraries-all.txt`, `./libraries.txt`).

```bash
mkdir onleihe-search && cd onleihe-search
curl -fLO https://raw.githubusercontent.com/tobias-zieger/onleihe-search/master/docker-compose.yml
curl -fLO https://raw.githubusercontent.com/tobias-zieger/onleihe-search/master/libraries-all.txt
curl -fLO https://raw.githubusercontent.com/tobias-zieger/onleihe-search/master/libraries.txt
```

Both list files must exist before the first `docker compose up`, even if you do not need one of them. Otherwise Docker creates an empty *directory* in its place and the libraries from that list are not registered. An empty file is fine (`touch libraries.txt`).

### 2. Configure libraries

The two files contain one URL per line, `#` for comments:

**`libraries-all.txt`** — all installations to crawl (no account flag):
```
# use libraries-all.txt from this repo as a starting point
https://berlin.onleihe.de
https://hamburg.onleihe.de
```

**`libraries.txt`** — only the libraries where you have an account; these get registered *and* automatically marked:
```
https://berlin.onleihe.de
```

Both files are read on every crawl run, so adding a URL takes effect within the hour.

### 3. Start

```bash
docker compose up -d
```

On startup the crawler immediately fetches the highest-priority library (account libraries not yet crawled come first). After that, a cron job runs **every hour** and crawls one library — always the one with the oldest crawl date. This spreads the load evenly across the day and avoids hitting any single Onleihe all at once.

A random delay (0–59 minutes) is added before each hourly crawl so that multiple independent instances of this tool do not synchronise. If a previous crawl is still running when cron fires, the new run exits immediately (via `flock`).

### Logs

```bash
docker compose logs -f crawler
```

### Add a library later

Add the URL to `libraries-all.txt` (or `libraries.txt` if it is one where you have an account). It will be registered automatically on the next crawl (`add-installation` is idempotent).

### Mark your libraries (in Docker)

The recommended way is to put your libraries in `libraries.txt` — they get marked automatically on every crawl. For manual overrides:

```bash
docker compose exec crawler onleihe mark-installation https://berlin.onleihe.de
docker compose exec crawler onleihe unmark-installation https://berlin.onleihe.de
```

Account checkboxes are also editable live in the web UI (the `serve` service runs in interactive mode).

## Media types

| Type        | Description   |
|-------------|---------------|
| `eaudio`    | Audiobook     |
| `ecomic`    | Comic / Manga |
| `ebook`     | E-book        |
| `elearning` | E-learning    |
| `emagazin`  | Magazine      |
| `emusic`    | Music         |
| `epaper`    | Newspaper     |
| `evideo`    | Video         |

## Discovering Onleihe installations

The Onleihe help page at https://hilfe.onleihe.de/faq-onleihe-3/c-3739 lists all installations that have migrated or are scheduled to migrate to v3, with direct links. Run this in the browser console on that page to extract all installation URLs:

```javascript
copy(
  [...document.querySelectorAll('a[href]')]
    .filter(a => (/^https?:\/\/[a-z0-9-]+\.onleihe\.de/.test(a.href)
                  && !/hilfe\.|meine\.|api\.|www\./.test(a.href))
              || /^https?:\/\/www\.onleihe\.de\/[a-z0-9-]+\//.test(a.href)
              || /^https?:\/\/[a-z0-9-]+\.onleihe\.com/.test(a.href))
    .map(a => a.textContent.trim() + '\t' + a.href)
    .join('\n')
)
```

This copies a tab-separated `Name\tURL` list to the clipboard. Paste it into `libraries-all.txt` (URLs only, one per line). Links in `www.onleihe.de/slug` format are automatically resolved to their v3 URL on first registration.

Alternatively, the public Onleihe API lists all 2493 member libraries with their `onleiheId`. There are currently 135 distinct installations:

```bash
curl -s 'https://api.onleihe.de/user-application/v2/auth/libraries?searchValue=&page=1&size=10000' \
  | jq -r '.content | unique_by(.onleiheId)[] | "\(.onleiheId)\t\(.name)\t\(.city)"'
```

This gives 135 lines of `onleiheId`, a representative library name, and city — useful for cross-referencing which installations are already in your database.

