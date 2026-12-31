# News Bot Scraper (Step 1)

Multi-source news scraper built with **Scrapling**, **Trafilatura**, **feedparser**, and **waybackpy**.  
It collects live news articles across global and Indian national outlets plus historical Wayback Machine snapshots, stores outlet ownership/leaning metadata, indexes every sentence with a unique citation ID (`DOC-<article_id>-S<sentence_num>`) in SQLite, and generates a structured report document ready for downstream AI models.

## Configured News Sources (`sources.json`)

- **International (12):** BBC News, The Guardian, Sky News, Al Jazeera English, NPR News, PBS NewsHour, The New York Times, Associated Press, Deutsche Welle, France 24, CBC News, South China Morning Post.
- **India — National English Outlets (6):** The Hindu, The Indian Express, The Times of India, Hindustan Times, NDTV, Scroll.in.

## Usage

### 1. Scrape latest live news & update the formatted document (`data/formatted_news.txt`)
```bash
python main.py scrape --perlatestlimit 3
```

Filter by country (e.g. only Indian national outlets) or keywords:
```bash
python main.py scrape --country India --perlatestlimit 5
python main.py scrape --keyword "cuba,mining" --perlatestlimit 5
```

### 2. Render / refresh the formatted document anytime
```bash
python main.py render --out data/formatted_news.txt --limit 100
python main.py render --country India --out data/india_news.txt
```

Each article block uses your structured layout and leaves unpopulated AI slots (`[ai1 output]`, `[ai2 output]`, `[names mentioned in news and background of the people]`) blank until those models run:
- `[site]`, `[which winged]`, `[country]`
- `[entire news block]`
- `[ai1 output]`
- `[ai2 output]`
- `.` `.` `.` `.` (plus any extra AI outputs added later)
- `[corpos behind the websites, owners, funding people, etc]`
- `[names mentioned in news and background of the people]`

### 3. Scrape historical snapshots from the Wayback Machine
```bash
python main.py wayback --keyword "cuba" --from-date 20220101 --to-date 20251231 --limit 3
```

### 4. Inspect or export JSON for downstream AI integration
```bash
python main.py inspectlatest --limit 5
python main.py inspectall
python main.py export --out data/export.json
```

Downstream AI scripts can write results straight back into SQLite via `NewsDatabase.update_ai_fields(article_id, ai1_output=..., ai2_output=..., extra_ai_outputs=..., people_background=...)`, then re-run `python main.py render`.

## Running Tests

```bash
python -m unittest discover -s tests -v
```
