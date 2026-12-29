"""
purge_uuids.py — Delete levels stored under a UUID instead of a GDDL level ID.

A GDDL API change made one sync store the API's new UUID `id` as the level ID.
Real level IDs are plain integers, so only IDs that are valid UUIDs are deleted.

Run from backend/ with the API server stopped, and back up chroma_db/ first:
    python purge_uuids.py            # preview only
    python purge_uuids.py --apply    # delete
"""

import argparse
import os
import re

from dotenv import load_dotenv

load_dotenv()

import db

UUID_RE = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
BATCH_SIZE = 500


def run(apply: bool = False) -> None:
    path = os.path.abspath(db.DB_PATH)
    # Chroma would silently create an empty database at a wrong path.
    if not os.path.exists(os.path.join(path, "chroma.sqlite3")):
        raise SystemExit(f"No ChromaDB found at {path}. Run this from backend/.")
    print(f"Database: {path}")

    collection = db.get_collection()
    ids = collection.get(include=[])["ids"]
    uuids = [i for i in ids if UUID_RE.fullmatch(i)]
    integers = sum(i.isdecimal() for i in ids)
    print(f"  {len(ids)} levels: {integers} integer IDs, {len(uuids)} UUIDs, "
          f"{len(ids) - integers - len(uuids)} other (left alone).")

    if not uuids:
        print("Nothing to purge.")
        return
    if not apply:
        sample = collection.get(ids=uuids[:5], include=["metadatas"])
        for level_id, meta in zip(sample["ids"], sample["metadatas"]):
            print(f"  Sample: {level_id} | {meta.get('name')!r} | tags={meta.get('tags')}")
        print("Preview only. Re-run with --apply to delete the UUID levels.")
        return

    for i in range(0, len(uuids), BATCH_SIZE):
        collection.delete(ids=uuids[i : i + BATCH_SIZE])
        print(f"  Deleted {min(i + BATCH_SIZE, len(uuids))}/{len(uuids)}")
    print(f"Done. DB now contains {db.count()} levels.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Delete levels stored under a UUID.")
    parser.add_argument("--apply", action="store_true", help="Actually delete (default: preview).")
    run(apply=parser.parse_args().apply)
