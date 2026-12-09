"""Client for the GDDL (Geometry Dash Demon Ladder) API."""

import asyncio
import os
import httpx
from models import Level, LevelInfo

BASE_URL = "https://gdladder.com/api"
PAGE_SIZE = 25  # Maximum allowed by the API

# Static mapping of GDDL tag IDs to tag names (from /api/tags)
_TAG_ID_TO_NAME: dict[str, str] = {
    "1": "Cube", "2": "Ship", "3": "Ball", "4": "UFO", "5": "Wave",
    "6": "Robot", "7": "Spider", "20": "Swing", "8": "Nerve Control",
    "9": "Memory", "10": "Learny", "11": "Duals", "12": "Chokepoints",
    "13": "High CPS", "14": "Timings", "15": "Flow", "16": "Overall",
    "17": "Gimmicky", "18": "Fast-Paced", "19": "Slow-Paced",
}
# Stay safely under the 100 req/min limit
_REQUEST_DELAY = 0.7  # seconds between paginated requests
_MAX_RETRIES = 5


def _get_headers() -> dict:
    api_key = os.getenv("GDDL_API_KEY", "")
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


async def _get_with_retry(client: httpx.AsyncClient, url: str, **kwargs) -> httpx.Response:
    """GET with exponential backoff on 429 Too Many Requests."""
    for attempt in range(_MAX_RETRIES):
        response = await client.get(url, **kwargs)
        if response.status_code != 429:
            response.raise_for_status()
            return response
        retry_after = response.headers.get("Retry-After")
        wait = float(retry_after) if retry_after else 2 ** attempt
        await asyncio.sleep(wait)
    # Final attempt — let raise_for_status surface the error
    response = await client.get(url, **kwargs)
    response.raise_for_status()
    return response


def _parse_level(raw: dict) -> Level:
    """Map a raw /api/levels item to a Level model.

    Response shape (confirmed):
      {
        "id": int,
        "rating": float,      # community difficulty rating — used as tier
        "enjoyment": float,
        "name": str,
        "publisherName": {"name": str} | null
      }
    Tags are NOT included here; fetch them separately with fetch_level_tags().
    """
    return Level(
        # /api/levels no longer returns RatingCount or Difficulty; sync.py fills it in from the
        # stored DB value or via fetch_level_rating_count() on a tag refresh.
        id=str(raw.get("id", "")),
        name=raw.get("name", "Unknown"),
        tier=float(raw.get("rating") or 0),
        difficulty="Unknown",
        tags={},
        enjoyment=raw.get("enjoyment"),
        creator=raw.get("publisherName"),
        rating_count=None,
    )


async def fetch_all_levels(limit: int | None = None) -> list[Level]:
    """Fetch every level on the GDDL via paginated /api/levels (max 25/page).

    If `limit` is given, stop once that many levels have been fetched.
    """
    levels: list[Level] = []
    page = 0
    async with httpx.AsyncClient(headers=_get_headers(), timeout=30.0) as client:
        while True:
            if page > 0:
                await asyncio.sleep(_REQUEST_DELAY)
            response = await _get_with_retry(
                client,
                f"{BASE_URL}/levels",
                params={"limit": PAGE_SIZE, "page": page, "sort": "ID", "sortDirection": "asc"},
            )
            data = response.json()
            items: list[dict] = data.get("data", [])
            if not items:
                break
            levels.extend(_parse_level(item) for item in items)
            if limit is not None and len(levels) >= limit:
                del levels[limit:]
                break
            if len(levels) >= data.get("total", 0):
                break
            page += 1
    return levels


async def fetch_level_info(level_id: str) -> LevelInfo | None:
    """Fetch a single level via /api/levels/{id} and return its RatingCount."""
    async with httpx.AsyncClient(headers=_get_headers(), timeout=10.0) as client:
        raw = await _get_with_retry(client, f"{BASE_URL}/levels/{level_id}")
        response = raw.json()
        meta = response.get("Meta") or {}
        return LevelInfo(
            difficulty=meta.get("Difficulty", "Unknown"),
            rating_count=response.get("RatingCount")
        )
        

async def fetch_level_tags(level_id: str) -> dict[str, float]:
    """Fetch tags for a level and return each tag's share of total ReactCount.

    Returns a dict mapping tag name -> fraction (0.0–1.0) of total community
    votes, so that the most-voted skillset has the highest weight.
    """
    async with httpx.AsyncClient(headers=_get_headers(), timeout=10.0) as client:
        response = await _get_with_retry(client, f"{BASE_URL}/levels/{level_id}/tags")
        print(response)
        items: list[dict] = [item for item in response.json()]
        print(items)
        # Items look like {"TagID": 9, "ReactCount": 16, "HasVoted": 0};
        # map TagID -> name via _TAG_ID_TO_NAME, skipping unknown IDs.
        counts: dict[str, int] = {}
        for item in items:
            name = _TAG_ID_TO_NAME.get(str(item.get("TagID")))
            if name is None:
                print(f"  Warning: unknown TagID {item.get('TagID')} for level {level_id}")
                continue
            counts[name] = counts.get(name, 0) + (item.get("ReactCount") or 0)
        if not counts:
            return {}
        total = sum(counts.values())
        if total == 0:
            equal_share = 1.0 / len(counts)
            return {name: equal_share for name in counts}
        return {name: count / total for name, count in counts.items()}
