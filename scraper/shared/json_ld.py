"""One JSON-LD parse for a page, shared by the crawler (orchestrator) and api/page_structure.py.

Must run on the soup BEFORE content analysis (seo.extract_content_analysis) removes <script> tags.
Each entry: (raw_content, schemas, is_valid_json). A top-level @graph is flattened into schemas.
"""
import json
from typing import List, Tuple

from bs4 import BeautifulSoup


def parse_json_ld_entries(soup: BeautifulSoup) -> List[Tuple[str, list, bool]]:
    entries = []
    for script in soup.find_all('script', type='application/ld+json'):
        content = (script.string or script.get_text() or '').strip()
        if not content:
            continue
        try:
            parsed = json.loads(content)
        except (json.JSONDecodeError, TypeError, ValueError):
            entries.append((content, [], False))
            continue
        if isinstance(parsed, dict):
            if '@graph' in parsed:
                g = parsed['@graph']
                schemas = g if isinstance(g, list) else [g]
            else:
                schemas = [parsed]
        elif isinstance(parsed, list):
            schemas = parsed
        else:
            schemas = []
        entries.append((content, schemas, True))
    return entries
