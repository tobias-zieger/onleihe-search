# onleihe-search

Downloads and compares catalogs from multiple [Onleihe](https://www.onleihe.de) library installations. Supports both the current API (v3, `slug.onleihe.de`) and the legacy system (v2, `www.onleihe.de/slug`).

## What it does

- Crawls the full catalog of one or more Onleihe libraries
- Stores everything locally in a SQLite database
- Lets you search across all libraries at once
- Shows statistics: catalog sizes, media type breakdown, overlap between libraries
- Exports a self-contained static web page (no server required)

## Local setup

Requires [uv](https://docs.astral.sh/uv/). No manual install step needed — `uv run` in the shebang handles the environment automatically.

### Add a library

Any URL from that installation works:

```bash
./onleihe.py add https://www.onleihe.de/sachsen
./onleihe.py add https://sachsen.onleihe.de
```

### Crawl

```bash
./onleihe.py crawl --all          # all registered libraries
./onleihe.py crawl                # list registered libraries with IDs
./onleihe.py crawl 2              # crawl library with ID 2
```

The crawler paces itself with random delays between pages to avoid overloading the servers. A full crawl of a large library takes several minutes.

### Search

```bash
./onleihe.py find "Kafka"
./onleihe.py find "Kafka" --type ebook
```

### Statistics

```bash
./onleihe.py statistics           # prints tables and saves a diagram as jpg
```

### Export web page

```bash
./onleihe.py export               # writes index.html + database.js to current directory
./onleihe.py export ./web         # write to a specific directory
```

Open `index.html` in a browser. The page has two tabs:

- **Search** — full-text search across all libraries (title + author), filterable by media type
- **Statistics** — catalog sizes, media type breakdown, pairwise overlap matrix

Re-run `export` after each crawl. The script tag in `index.html` contains a timestamp query parameter (`database.js?t=…`) so browsers always fetch the updated data.

## Docker (automated crawl + web server)

The included `docker-compose.yml` is a ready-to-use example: a `crawler` service that runs the crawl daily and an `nginx` serving the result on port 8080. Adapt it to your setup — different port, reverse proxy instead of nginx, external volume paths, etc.

### 1. Configure libraries

Edit `libraries.txt` — one URL per line:

```
https://www.onleihe.de/sachsen
https://thueringen.onleihe.de
```

### 2. Start

```bash
docker compose up -d
```

The crawler runs immediately on startup, then daily at **03:00 UTC**. The web interface is available at [http://localhost:8080](http://localhost:8080).

To change the schedule, edit the `RUN echo "0 3 * * * …"` line in `Dockerfile` (standard cron syntax) and rebuild:

```bash
docker compose build && docker compose up -d
```

### Logs

```bash
docker compose logs -f crawler
```

### Add a library later

Add the URL to `libraries.txt`. It will be registered automatically on the next crawl (the `add` command is idempotent).

## Media types

| Type       | Description   |
|------------|---------------|
| `ebook`    | E-book        |
| `eaudio`   | Audiobook     |
| `evideo`   | Video         |
| `emagazin` | Magazine      |
| `emusic`   | Music         |
| `ecomic`   | Comic / Manga |

