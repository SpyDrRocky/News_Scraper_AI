# News_Scraper_AI

**Bring-Your-Own-AI (BYO-AI)** multi-source news scraper built with **Scrapling**, **Trafilatura**, **feedparser**, and **waybackpy**.

> **Important:** This repository intentionally keeps **no AI model weights or local databases** in Git. Anyone cloning this repo can plug in their own local model (Ollama, `llama.cpp`, Hugging Face) or API, and use/customize the prompt templates in [`instructions/`](instructions/README.md).

## What the Scraper Does

1. **Multi-Source Live Scraping (`main.py scrape`)**
   - Scrapes **18 outlets** configured in `sources.json` (12 major international outlets + 6 Indian national English outlets).
   - Stores outlet metadata alongside each article: country, editorial leaning (`which winged`), corporate owners/funding, and key people.
   - Extracts embedded video/player URLs and splits article bodies into citation-indexed sentences (`DOC-<id>-S<n>`).
2. **Structured Output Document (`data/formatted_news.txt`)**
   - Automatically formats scraped articles into a consistent template with blank slots (`[ai1 output]`, `[ai2 output]`, `[names mentioned in news and background of the people]`) ready for your AI stages to populate.

## Setup (Scraper Only)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
scrapling install
```

*(On Arch / CachyOS Linux, if `scrapling install` fails at the final `apt-get` `install-deps` step, the Chromium binaries are already downloaded—only install missing system libs via `pacman` if `StealthyFetcher` asks for them.)*

## Usage

See [`SCRAPER_USAGE.md`](SCRAPER_USAGE.md) for full CLI options, or run:

```bash
# Scrape up to 3 latest articles per outlet and update data/formatted_news.txt
python main.py scrape --perlatestlimit 3

# Scrape only Indian national outlets
python main.py scrape --country India --perlatestlimit 5

# Historical Wayback Machine scrape
python main.py wayback --keyword "cuba" --from-date 20220101 --to-date 20251231 --limit 3

# Inspect scraped database
python main.py inspectlatest --limit 5
python main.py inspectall

# Export JSON or re-render the formatted document
python main.py export --out data/export.json
python main.py render --out data/formatted_news.txt
```

## AI Instructions (`instructions/`)

Prompt templates and stage specs for your own AI models live in [`instructions/`](instructions/README.md):
- `01_ai1_psychology_framing.md` — `[ai1 output]` (framing, intent, rhetoric, omitted context)
- `02_ai2_data_connections.md` — `[ai2 output]` (entities, relationships, cross-article connections)
- `03_people_background.md` — `[names mentioned in news and background of the people]`
- `04_video_social_intent.md` — Video transcript/clip + social post analysis
- `05_final_report.md` — Comprehensive final report with verbatim quotes & clip timestamps

## FEATURES TO BE ADDED:

1. **Historical Lookup via Wayback Machine (`main.py wayback`)**
   - Queries the Internet Archive CDX API (`waybackpy`) across past years for archived URLs matching target keywords/entities.
2. **Multiple LLMs/localLLMs**
   - Local run LLMs each with their instructions on what to do on the data such as seeing what intention the text has and what emotions the aritcle conveys
   - compares the data from two different sites to see how the data is put together
   - compares global and local news site reports to compare framing of situations.
