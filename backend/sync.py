"""
sync.py — Pull all levels from the GDDL API and upsert them into ChromaDB.

Run manually or on a weekly schedule:
    python sync.py

Optional flags:
    --dry-run   Fetch and print level count without writing to the database.
    --limit N   Stop after fetching N levels (for quick testing). Limited runs
                neither read nor write the checkpoint file, so they can't
                interfere with a full sync.

Resumable sync
--------------
A checkpoint file (sync_checkpoint.json) is written after every batch of tag
fetches.  If the script is interrupted (Ctrl-C or crash), re-running it will
resume from where it left off — the level list will NOT be re-fetched and any
tags already retrieved will be reused.  The checkpoint is deleted automatically
on a successful full sync.

The checkpoint path can be overridden with the SYNC_CHECKPOINT_FILE env var.
"""

import asyncio
import argparse
import json
import math
import os
import time
from datetime import datetime, timezone
from dotenv import load_dotenv

load_dotenv()

import gddl_client
import embedder
import db
from models import Level


TAGS_CONCURRENCY = 1       # Max simultaneous tag-fetch requests
CHECKPOINT_SAVE_INTERVAL = 50  # Save checkpoint after every N tag fetches
CHECKPOINT_FILE = os.getenv("SYNC_CHECKPOINT_FILE", "sync_checkpoint.json")
LOG_FILE = os.getenv("SYNC_LOG_FILE", "sync.log")


def _log(message: str) -> None:
    """Print to stdout and append a timestamped line to the log file."""
    print(message)
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with open(LOG_FILE, "a") as f:
        f.write(f"[{ts}] {message}\n")


# ---------------------------------------------------------------------------
# Checkpoint helpers
# ---------------------------------------------------------------------------

def _load_checkpoint() -> dict | None:
    if os.path.exists(CHECKPOINT_FILE):
        with open(CHECKPOINT_FILE) as f:
            data = json.load(f)
        # Detect old checkpoint format where tags_fetched stored lists instead of dicts.
        tags = data.get("tags_fetched", {})
        if tags and isinstance(next(iter(tags.values())), list):
            print("  Old checkpoint format detected (tags as list); discarding and starting fresh.")
            return None
        return data
    return None


def _save_checkpoint(levels: list[Level], tags_fetched: dict[str, dict[str, float]]) -> None:
    """Write checkpoint atomically so a crash mid-write can't corrupt it."""
    tmp = CHECKPOINT_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(
            {
                "levels": [lvl.model_dump() for lvl in levels],
                "tags_fetched": tags_fetched,
            },
            f,
        )
    os.replace(tmp, CHECKPOINT_FILE)


def _clear_checkpoint() -> None:
    if os.path.exists(CHECKPOINT_FILE):
        os.remove(CHECKPOINT_FILE)
        print(f"  Checkpoint cleared: {CHECKPOINT_FILE}")


# ---------------------------------------------------------------------------
# Tag fetching with batched progress saves
# ---------------------------------------------------------------------------

async def _fetch_tags_with_progress(
    needs_tags: list[Level],
    tags_fetched: dict[str, dict[str, float]],
    all_levels: list[Level],
    semaphore: asyncio.Semaphore,
    use_checkpoint: bool = True,
) -> None:
    """Fetch tags in batches, saving a checkpoint after each batch.

    On CancelledError (Ctrl-C), any completed fetches in the interrupted batch
    are saved before re-raising so progress is not lost.
    """
    total = len(needs_tags)
    completed = 0

    async def _fetch_one(level: Level) -> None:
        async with semaphore:
            try:
                level.tags = await gddl_client.fetch_level_tags(level.id)
            except Exception as exc:
                print(f"  Warning: failed to fetch tags for {level.id} ({exc})")
            # Two requests per level now — space them out to respect the rate limit.
            await asyncio.sleep(gddl_client._REQUEST_DELAY)
            try:
                level_info = await gddl_client.fetch_level_info(level.id)
                if level_info is not None:
                    level.difficulty = level_info.difficulty
                    level.rating_count = level_info.rating_count
            except Exception as exc:
                print(f"  Warning: failed to fetch rating count for {level.id} ({exc})")

    for i in range(0, total, CHECKPOINT_SAVE_INTERVAL):
        batch = needs_tags[i : i + CHECKPOINT_SAVE_INTERVAL]
        interrupted = False
        try:
            await asyncio.gather(*(_fetch_one(lvl) for lvl in batch))
        except asyncio.CancelledError:
            interrupted = True

        # Record whatever tags were set (even if the batch was only partially done)
        for lvl in batch:
            if lvl.tags:
                tags_fetched[lvl.id] = lvl.tags

        completed = min(i + CHECKPOINT_SAVE_INTERVAL, total)
        if use_checkpoint:
            _save_checkpoint(all_levels, tags_fetched)
        print(f"  Tags fetched: {completed}/{total}")

        if interrupted:
            if use_checkpoint:
                print(f"\nInterrupted. Progress saved to checkpoint — re-run to continue.")
            else:
                print(f"\nInterrupted.")
            raise asyncio.CancelledError


# ---------------------------------------------------------------------------
# Main sync
# ---------------------------------------------------------------------------

async def run(dry_run: bool = False, limit: int | None = None) -> None:
    sync_start = time.monotonic()
    use_checkpoint = limit is None
    _log(f"Sync started." + (f" (limit={limit}, checkpoint disabled)" if limit is not None else ""))

    # --- Step 1: get levels (from checkpoint or API) -----------------------
    checkpoint = _load_checkpoint() if use_checkpoint else None
    if checkpoint:
        _log(f"Resuming from checkpoint: {CHECKPOINT_FILE}")
        levels = [Level(**lvl) for lvl in checkpoint["levels"]]
        tags_fetched: dict[str, dict[str, float]] = checkpoint.get("tags_fetched", {})
        _log(f"  Loaded {len(levels)} levels, {len(tags_fetched)} already have tags.")
        level_fetch_duration = None
    else:
        _log("Fetching levels from GDDL API...")
        t0 = time.monotonic()
        levels = await gddl_client.fetch_all_levels(limit=limit)
        level_fetch_duration = time.monotonic() - t0
        _log(f"  Fetched {len(levels)} levels in {level_fetch_duration:.1f}s.")
        tags_fetched = {}
        if use_checkpoint:
            _save_checkpoint(levels, tags_fetched)
            _log(f"  Level list saved to checkpoint: {CHECKPOINT_FILE}")

    if dry_run:
        for lvl in levels[:5]:
            print(f"  Sample: {lvl.name!r} | tier={lvl.tier} | rating_count={lvl.rating_count}")
        print("Dry run — no data written.")
        return

    # --- Step 2: decide which levels need a tag refresh --------------------
    _log("Loading cached rating counts from DB...")
    stored = db.get_stored_level_cache()

    # The level list no longer includes RatingCount, so a change in the
    # community rating (tier) is the signal that a level needs a refresh.
    needs_tags: list[Level] = []
    for lvl in levels:
        cached = stored.get(lvl.id)
        # Carry over the stored rating_count so it isn't wiped on upsert; a
        # refresh below overwrites it with the fresh value.
        if lvl.rating_count is None and cached is not None and cached["rating_count"] >= 0:
            lvl.rating_count = cached["rating_count"]

        if lvl.id in tags_fetched:
            lvl.tags = tags_fetched[lvl.id]
        elif (
            cached is None
            or cached["tier"] is None
            or not math.isclose(cached["tier"], lvl.tier, abs_tol=1e-9)
        ):
            needs_tags.append(lvl)
        else:
            lvl.tags = json.loads(cached["tags"]) if cached.get("tags") else {}

    already_done = len(levels) - len(needs_tags)
    _log(f"  {len(needs_tags)} levels need tag fetch, {already_done} use cached/checkpoint tags.")

    # --- Step 3: fetch tags for changed/new levels -------------------------
    tag_fetch_duration = 0.0
    if needs_tags:
        _log("Fetching tags for changed/new levels...")
        semaphore = asyncio.Semaphore(TAGS_CONCURRENCY)
        t0 = time.monotonic()
        await _fetch_tags_with_progress(
            needs_tags, tags_fetched, levels, semaphore, use_checkpoint=use_checkpoint
        )
        tag_fetch_duration = time.monotonic() - t0
        _log(f"  Done fetching tags in {tag_fetch_duration:.1f}s.")

    # --- Step 4: embed and upsert ------------------------------------------
    _log("Generating embeddings and upserting to DB...")
    batch_size = 128
    for i in range(0, len(levels), batch_size):
        batch = levels[i : i + batch_size]
        embeddings = embedder.embed_levels(batch)
        db.upsert_levels(batch, embeddings)
        print(f"  Upserted levels {i + 1}–{min(i + batch_size, len(levels))}")

    if use_checkpoint:
        _clear_checkpoint()
    total_duration = time.monotonic() - sync_start
    _log(f"Sync complete. DB now contains {db.count()} levels.")
    _log(
        f"Timing summary — "
        + (f"level fetch: {level_fetch_duration:.1f}s, " if level_fetch_duration is not None else "level fetch: resumed from checkpoint, ")
        + f"tag fetch: {tag_fetch_duration:.1f}s, "
        + f"total: {total_duration:.1f}s."
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Sync GDDL data to ChromaDB.")
    parser.add_argument("--dry-run", action="store_true", help="Fetch only, do not write to DB.")
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        metavar="N",
        help="Stop after fetching N levels (for testing). Disables the checkpoint file.",
    )
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be a positive integer")
    try:
        asyncio.run(run(dry_run=args.dry_run, limit=args.limit))
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
