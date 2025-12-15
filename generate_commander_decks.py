#!/usr/bin/env python3
"""
generate_commander_decks.py

Usage:
    py generate_commander_decks.py

Behavior:
- Calls https://api2.moxfield.com/v2/decks/search?pageNumber=N
- Filters to format == "commander"
- Builds/updates commander_decks.json with up to 5 newest decks per commander.
- For new commanders, also resolves:
    - main.scryfall_id   via /v2/decks/all/{publicId}
    - card name + image  via Scryfall /cards/{scryfall_id}
- JSON is "sticky": existing commanders remain; we just merge / trim decks.
"""

import json
import os
import time
from typing import Dict, Any, List, Optional

import requests

MOX_BASE = "https://api2.moxfield.com"
SCRYFALL_BASE = "https://api.scryfall.com"
DECK_SEARCH_ENDPOINT = "/v2/decks/search"   # ?pageNumber=...
DECK_DETAILS_ENDPOINT = "/v2/decks/all"     # /{publicId}
OUTPUT_FILE = "commander_decks.json"

# Be polite-ish
MOX_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:115.0) "
        "Gecko/20100101 Firefox/115.0 CommanderRoulette/0.1"
    ),
    "Accept": "application/json",
}
SCRY_HEADERS = {
    "User-Agent": MOX_HEADERS["User-Agent"],
    "Accept": "application/json",
}

MAX_PAGES = 30              # 400 * 25 = 10,000 newest decks
SLEEP_BETWEEN_DECK_PAGES = 2
SLEEP_BETWEEN_DETAIL_CALLS = 2
DECKS_PER_COMMANDER = 2


# ---------- JSON load/save ----------

def load_existing(path: str) -> Dict[str, Any]:
    if not os.path.exists(path):
        return {"commanders": {}}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError:
        print(f"Warning: {path} invalid JSON; starting fresh.")
        return {"commanders": {}}

    if "commanders" not in data or not isinstance(data["commanders"], dict):
        data = {"commanders": {}}
    return data


def save_data(path: str, data: Dict[str, Any]) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, sort_keys=True)
    os.replace(tmp, path)


# ---------- HTTP helpers ----------

def mox_get(endpoint: str, params=None, delay: float = 0.0) -> Dict[str, Any]:
    if delay:
        time.sleep(delay)
    url = f"{MOX_BASE}{endpoint}"
    resp = requests.get(url, headers=MOX_HEADERS, params=params, timeout=20)

    if resp.status_code == 403:
        print("\n--- 403 details ---")
        print("URL:", resp.url)
        print("Content-Type:", resp.headers.get("Content-Type"))
        print("Server:", resp.headers.get("Server"))
        print("CF-RAY:", resp.headers.get("CF-RAY"))
        print("Body (first 400 chars):")
        print(resp.text[:400])
        print("--- end ---\n")

    resp.raise_for_status()
    return resp.json()


def scryfall_get(path: str, params=None, delay: float = 0.0) -> Dict[str, Any]:
    if delay:
        time.sleep(delay)
    url = f"{SCRYFALL_BASE}{path}"
    resp = requests.get(url, headers=SCRY_HEADERS, params=params, timeout=20)
    resp.raise_for_status()
    return resp.json()


# ---------- Commander metadata resolution ----------

def fetch_commander_metadata(
    public_id: str,
    main_card_id: str,
) -> Dict[str, Optional[str]]:
    """
    Given a deck publicId and its mainCardId, resolve:
      - scryfall_id
      - commander card name
      - commander image URL (art_crop preferred)
    Returns a dict with keys: name, scryfall_id, image (values may be None).
    """

    meta: Dict[str, Optional[str]] = {
        "name": None,
        "scryfall_id": None,
        "image": None,
    }

    # 1) Get deck details from Moxfield
    try:
        detail = mox_get(f"{DECK_DETAILS_ENDPOINT}/{public_id}",
                         delay=SLEEP_BETWEEN_DETAIL_CALLS)
    except Exception as e:
        print(f"\n[WARN] Failed to fetch deck details for {public_id}: {e}")
        return meta

    main = detail.get("main") or {}
    scry_id = main.get("scryfall_id")

    if not scry_id:
        # Fallback: some deck variants store commanders under boards/commanders
        boards = detail.get("boards", {}) or {}
        commanders_board = boards.get("commanders", {}) or {}
        cards = commanders_board.get("cards", {}) or {}
        for entry in cards.values():
            card = entry.get("card") or {}
            if card.get("id") == main_card_id:
                scry_id = card.get("scryfall_id") or card.get("scryfallId")
                break

    if not scry_id:
        # Can't proceed to Scryfall if we don't know the UUID
        return meta

    meta["scryfall_id"] = scry_id

    # 2) Get card details from Scryfall
    try:
        card_json = scryfall_get(f"/cards/{scry_id}",
                                 delay=SLEEP_BETWEEN_DETAIL_CALLS)
    except Exception as e:
        print(f"\n[WARN] Failed to fetch Scryfall card {scry_id}: {e}")
        return meta

    meta["name"] = card_json.get("name")

    # Choose an image URI
    image_url = None
    image_uris = card_json.get("image_uris") or {}
    # For commanders, art_crop is a nice choice for a roulette tile
    image_url = (
        image_uris.get("large")
        or image_uris.get("normal")
        or image_uris.get("art_crop")
    )

    meta["image"] = image_url
    return meta


# ---------- Deck processing ----------

def upsert_deck_for_commander(
    commanders: Dict[str, Any],
    deck: Dict[str, Any],
) -> None:
    # Only commander format
    if deck.get("format") != "commander":
        return

    main_card_id = deck.get("mainCardId")
    if not main_card_id:
        return

    deck_info = {
        "name": deck.get("name"),
        "publicUrl": deck.get("publicUrl"),
        "publicId": deck.get("publicId"),
        "lastUpdatedAtUtc": deck.get("lastUpdatedAtUtc"),
    }

    commander = commanders.get(main_card_id)
    if commander is None:
        commander = {
            "mainCardId": main_card_id,
            "name": None,
            "scryfall_id": None,
            "image": None,
            "decks": [],
        }
        commanders[main_card_id] = commander

        # Resolve metadata for this new commander
        public_id = deck.get("publicId")
        if public_id:
            meta = fetch_commander_metadata(public_id, main_card_id)
            if meta.get("name"):
                commander["name"] = meta["name"]
            if meta.get("scryfall_id"):
                commander["scryfall_id"] = meta["scryfall_id"]
            if meta.get("image"):
                commander["image"] = meta["image"]

    decks: List[Dict[str, Any]] = commander.get("decks", [])

    # De-dup by publicUrl
    existing_idx = next(
        (i for i, d in enumerate(decks) if d.get("publicUrl") == deck_info["publicUrl"]),
        None,
    )

    if existing_idx is not None:
        old = decks[existing_idx]
        # Replace if this deck is newer
        new_ts = deck_info.get("lastUpdatedAtUtc") or ""
        old_ts = old.get("lastUpdatedAtUtc") or ""
        if new_ts > old_ts:
            decks[existing_idx] = deck_info
    else:
        decks.append(deck_info)

    # Keep only the newest N decks for this commander
    decks.sort(key=lambda d: d.get("lastUpdatedAtUtc") or "", reverse=True)
    commander["decks"] = decks[:DECKS_PER_COMMANDER]


def fetch_deck_page(page_number: int) -> Dict[str, Any]:
    params = {"pageNumber": page_number}
    return mox_get(DECK_SEARCH_ENDPOINT, params=params)


# ---------- Main ----------

def main() -> None:
    data = load_existing(OUTPUT_FILE)
    commanders = data["commanders"]

    total_processed = 0
    total_commander_decks = 0

    print(f"Starting Moxfield crawl, existing commanders: {len(commanders)}")

    for page in range(1, MAX_PAGES + 1):
        try:
            page_json = fetch_deck_page(page)
        except Exception as e:
            print(f"\nError fetching page {page}: {e}")
            break

        decks = page_json.get("data") or []
        if not decks:
            print(f"\nPage {page} returned no data, stopping.")
            break

        for deck in decks:
            total_processed += 1
            if deck.get("format") == "commander":
                total_commander_decks += 1
                upsert_deck_for_commander(commanders, deck)

        total_results = page_json.get("totalResults")
        total_pages = page_json.get("totalPages")

        print(
            f"\rPage {page}/{total_pages or '?'} | "
            f"total decks seen: {total_processed} | "
            f"commander decks: {total_commander_decks} | "
            f"unique commanders: {len(commanders)}",
            end="",
            flush=True,
        )

        if total_pages and page >= int(total_pages):
            break

        time.sleep(SLEEP_BETWEEN_DECK_PAGES)

    print("\nSaving commander_decks.json …")
    save_data(OUTPUT_FILE, data)
    print(
        f"Done. {len(commanders)} commanders in JSON "
        f"(file: {os.path.abspath(OUTPUT_FILE)})"
    )


if __name__ == "__main__":
    main()