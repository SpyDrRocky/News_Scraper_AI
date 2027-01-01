# News_Scraper_AI

**Bring-Your-Own-AI (BYO-AI)** multi-source news scraper built with **Scrapling**, **Trafilatura**, **feedparser**, and **waybackpy**.

> **Important:** This repository intentionally keeps **no AI model weights or local databases** in Git. Anyone cloning this repo can plug in their own local model (Ollama, `llama.cpp`, Hugging Face) or API, and use/customize the prompt templates in [`instructions/`](instructions/README.md).

## What the Scraper Does

1. **Global + Home-Country Live Scraping (`main.py setcountry`, `main.py scrape`)**
   - Comes with **12 global/international outlets** configured in `sources.json`.
   - **Choose your own home country:** Run `python main.py setcountry "<Your Country>"` to automatically look up national news websites for any country via **Wikidata SPARQL**, probe their RSS feeds, and save them locally in `home_sources.json` (gitignored, so each user configures their own country).
   - Stores outlet metadata alongside each article: country, editorial leaning (`which winged`), corporate owners/funding, and key people.
   - Extracts embedded video/player URLs, outbound links, and splits article bodies into citation-indexed sentences (`DOC-<id>-S<n>`).
   - **Smart Checkpoint Window:** On first run, scrapes from `00:00` today (local timezone) up to the exact start time of the scrape. That start time is saved per outlet so every future run automatically fetches from your last scrape up to the new start time—even if you skip a day.
2. **Silent-Edit & Revision Tracking (`main.py checkchanges`, `waybackdiff`, `showdiffs`)**
   - Compares saved articles against their oldest Wayback Machine snapshot (`waybackdiff`) or re-fetches live URLs later against your local Version 1 (`checkchanges`).
   - Generates **side-by-side Old vs. New diffs** with exact citation IDs (`[DOC-x-WB-OLD-n]` / `[DOC-x-REV-OLD-n]`) for changed headlines, sentences, and links.
3. **Structured Output Document (`data/formatted_news.txt`)**
   - Automatically formats scraped articles (and detected diffs) into a consistent template with blank slots (`[ai1 output]`, `[ai2 output]`, `[names mentioned in news and background of the people]`) ready for your AI stages to populate.
4. **BYO-AI Terminal Runner (`main.py ask`)**
   - Feed any slice of `data/news.db` (or any text file) into your own local Ollama model with your custom prompt or instruction file—automatically sizing the context window (`num_ctx`) to fit the entire input without silently truncating data.
   - Displays a live terminal progress bar during prefill & generation (pass `--bar-only` for a clean single-line progress bar) and automatically saves responses into `./outputs/ask_<timestamp>_<model>.txt`.

## Setup (Scraper Only)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
scrapling install
```

*(On Arch / CachyOS Linux, if `scrapling install` fails at the final `apt-get` `install-deps` step, the Chromium binaries are already downloaded—only install missing system libs via `pacman` if `StealthyFetcher` asks for them.)*

## Usage

```bash
# Show all commands, every --flag with descriptions, and quick examples
python main.py /help

# Optional: auto-discover national outlets for your home country (e.g. Germany, Japan, India, Brazil)
python main.py setcountry "<Your Country>" --limit 6
python main.py setcountry "<Your Country>" --lang en --limit 6   # optional language filter

# Scrape all new articles since last scrape (or 00:00 local today on first run)
python main.py scrape

# Scrape only your configured home-country outlets (or filter by country / cap per outlet)
python main.py scrape --home-only --perlatestlimit 5
python main.py scrape --country "<Your Country>" --perlatestlimit 5

# Inspect or export scraped database
python main.py inspectlatest --limit 5
python main.py inspectall
python main.py export --out data/export.json
python main.py render --out data/formatted_news.txt

# Check for silent edits & view side-by-side diffs
python main.py waybackdiff --limit 10
python main.py checkchanges --limit 20
python main.py showdiffs

# Clear latest run or wipe all scraped/processed data
python main.py clearlatestdat
python main.py clearalldat

# Ask your own local Ollama model about any data slice or text file (auto-sizes num_ctx)
python main.py ask --model <your-ollama-model> --keyword "tariff" --include-diffs --prompt "Compare the framing across outlets."
python main.py ask --model <your-ollama-model> --data-file data/formatted_news.txt --prompt-file instructions/01_ai1_psychology_framing.md --chat
```

## AI Instructions (`instructions/`)

Prompt templates and stage specs for your own AI models live in [`instructions/`](instructions/README.md):
- `01_ai1_psychology_framing.md` — `[ai1 output]` (framing, intent, rhetoric, omitted context)
- `02_ai2_data_connections.md` — `[ai2 output]` (entities, relationships, cross-article connections)
- `03_people_background.md` — `[names mentioned in news and background of the people]`
- `04_video_social_intent.md` — Video transcript/clip + social post analysis
- `05_final_report.md` — Comprehensive final report with verbatim quotes & clip timestamps

## FEATURES TO BE ADDED:

1. **Historical Multi-Year Search via Wayback Machine (`main.py wayback`)**
   - Broad multi-year CDX keyword discovery across archived news domains (in progress alongside revision diffing).
2. **Automated Multi-Stage Local LLM Pipeline**
   - Local run LLMs each with their instructions on what to do on the data such as seeing what intention the text has and what emotions the article conveys
   - Compares the data from two different sites to see how the data is put together
   - Compares global and home-country news site reports to compare framing of situations
