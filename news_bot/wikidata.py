"""Wikidata SPARQL helper to look up outlet country, owners, and alignment."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlencode
from urllib.request import Request, urlopen

WIKIDATA_SPARQL_ENDPOINT = "https://query.wikidata.org/sparql"


def fetch_outlet_metadata(
    outlet_name: str,
    user_agent: str = "NewsResearchBot/1.0",
    timeout: int = 15,
) -> list[dict[str, Any]]:
    """Query Wikidata SPARQL for a news outlet's country, owners, and alignment."""
    escaped = outlet_name.replace('"', '\\"')
    query = f"""
    SELECT ?item ?itemLabel ?countryLabel ?ownerLabel ?alignmentLabel WHERE {{
      ?item rdfs:label "{escaped}"@en .
      OPTIONAL {{ ?item wdt:P17 ?country . }}
      OPTIONAL {{ ?item wdt:P127 ?owner . }}
      OPTIONAL {{ ?item wdt:P1387 ?alignment . }}
      SERVICE wikibase:label {{ bd:serviceParam wikibase:language "en". }}
    }}
    LIMIT 10
    """
    params = urlencode({"query": query, "format": "json"})
    request = Request(
        f"{WIKIDATA_SPARQL_ENDPOINT}?{params}",
        headers={
            "Accept": "application/sparql-results+json",
            "User-Agent": user_agent,
        },
    )
    with urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))

    rows = []
    for binding in payload.get("results", {}).get("bindings", []):
        rows.append(
            {
                "wikidata_uri": binding.get("item", {}).get("value"),
                "label": binding.get("itemLabel", {}).get("value"),
                "country": binding.get("countryLabel", {}).get("value"),
                "owner": binding.get("ownerLabel", {}).get("value"),
                "political_alignment": binding.get("alignmentLabel", {}).get("value"),
            }
        )
    return rows
