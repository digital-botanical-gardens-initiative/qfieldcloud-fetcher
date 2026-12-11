from collections.abc import Iterator
from typing import Any

import requests


def iter_items(session: requests.Session, url: str, query: dict[str, str]) -> Iterator[dict[str, Any]]:
    """Read all matching items, including when Directus caps the size of a response."""
    offset = 0
    previous_last_id = None
    while True:
        response = session.get(url, params={**query, "sort": "id", "limit": -1, "offset": offset}, timeout=(10, 60))
        if response.status_code != 200:
            raise RuntimeError(f"GET {url} failed: {response.status_code} {response.text[:500]}")
        rows = response.json()["data"]
        if not rows:
            return
        last_id = rows[-1]["id"]
        if offset and last_id == previous_last_id:
            raise RuntimeError(f"Directus returned a repeated page from {url} at offset {offset}")
        yield from rows
        previous_last_id = last_id
        offset += len(rows)
