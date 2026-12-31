# AI Stage Instructions (Bring Your Own AI)

This folder defines **what each AI stage must do** when processing articles scraped into `data/news.db` and `data/formatted_news.txt`.

No AI models are bundled in this repository—plug in any local model (e.g., via Ollama, `llama.cpp`, or Hugging Face) or API you prefer, feed it the scraped articles (`data/export.json` or `data/formatted_news.txt`), and write outputs back via `NewsDatabase.update_ai_fields(...)`.

## Stage Map

| File | Target Field in `formatted_news.txt` | Responsibility |
| :--- | :--- | :--- |
| `01_ai1_psychology_framing.md` | `[ai1 output]` | Audience targeting, framing, emotional triggers, omitted context |
| `02_ai2_data_connections.md` | `[ai2 output]` | Fact/entity extraction & cross-article connection mapping |
| `03_people_background.md` | `[names mentioned in news and background of the people]` | People/org profiles & roles mentioned in the story |
| `04_video_social_intent.md` | `extra_ai_outputs` (optional) | Timestamped video speech/clips + social post context |
| `05_final_report.md` | Final synthesis report | Multi-source comparison with verbatim quotes & clip timestamps |

## Grounding Rule (Applies to All Stages)
- Every factual claim must cite an exact sentence ID (e.g., `[DOC-14-S3]`) or video timestamp (e.g., `[VID-02 01:12-01:25]`) and quote verbatim text.
- Any speculative scenario or hypothesis must be explicitly labeled **Hypothesis / Speculation** and list the observed facts/links it is based on.
