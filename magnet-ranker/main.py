"""
Media Release Aggregator & Quality Scorer (CLI -> PikPak Offline Workflow)
==========================================================================

Replaces manual searching across multiple public torrent indexers when hunting
for high-efficiency 1080p x265 10-bit movies and TV series. The top-ranked
magnet URI is copied to the clipboard for direct paste into PikPak cloud
offline caching (bypassing dead public swarms and ISP throttling), targeting
trustworthy Chinese-subtitled encodes without low-bitrate re-encodes,
hardcoded watermark traps, or fake release group tags.

Pipeline: three concurrent fetchers (BT4G RSS, Knaben JSON POST, APIBay JSON
GET; see their docstrings for the probed API contracts) -> infohash
dedup/merge -> query relevance gate -> rule-based scoring/filtering (see
score_release) -> ranked CLI output -> clipboard handoff via pyperclip.

Extension points for future iterations:
- Dual-Script Chinese Query Expansion: query both Simplified and Traditional
  variants (via `opencc` or `zhconv`) for BT4G, as Hong Kong/Taiwan BluRay
  releases often index under Traditional titles.
- Anime Support: a concurrent `fetch_nyaa()` worker querying
  `https://nyaa.si/?page=rss&q={query}` with a Tier 0/1 rule for
  `VCB-Studio`, `LittleBakas!`, and `mawen1250`.

Dependencies:
    pip install requests pyperclip
"""

import argparse
import concurrent.futures
import re
import sys
import urllib.parse
import xml.etree.ElementTree as ET

import requests

# ================= CONFIGURATION =================
MIN_SIZE_GB = 2.5   # Minimum file size threshold for 1080p movies (--tv sets it to 0)
TOP_N = 10          # Number of top-ranked results to display in terminal
REQUEST_TIMEOUT = 12

# Four-tier release group hierarchy; first match wins, ordered highest to lowest.
# Base weights encode domain trust, verified against community consensus
# (TRaSH-Guides HD-BD tiers & LQ lists, the QxR roster in Radarr issue #3550,
# r/trackers / r/Piracy / r/sonarr threads) and live swarm probes of the
# indexers this tool queries; refined by the codec/subtitle bonuses in
# score_release.
TIERS = [
    # Reference-grade Chinese PT (private tracker) internal encoders: hand-tuned
    # x265/x264 encodes with film grain retention and synced Simplified/
    # Traditional softsubs. HDS/HDD are the classic x264-era elites. "HDSky"
    # itself is a tracker name, not a group (titles only carry site suffixes
    # like bb@HDSky), and is deliberately not tiered.
    (
        "T1-CN-Premier",
        500,
        re.compile(r"\b(CMCT|FRDS|MNHD-FRDS|WiKi|PTer|CHD|HDS|HDD)\b", re.I),
    ),
    # Trusted quality encoders: the QxR alliance bench (Tigole, HONE, t3nzin,
    # afm72, Sampa, RZeroX, ImE, MONOLITH, SMURF, sshr, ECELL, URB, KNORLAX,
    # DebajoDeLaCama, SEV, TAoE), beloved QxR-adjacent TV encoders (Vyndros,
    # d3g), and reference Western/classic encoders (HiDt, NTb, EbP, BHDStudio,
    # Hallowed, MySiLU, HDWinG, D-Z0N3, CRiSC, E.N.D). Consistently high encode
    # quality, but usually no Chinese subtitles (requires Bazarr/manual subs).
    # Deliberately omitted: Silence/ghost (false-match ordinary movie titles),
    # MiNX/DON (collide with the show "Minx" / the word "Don"), Fractal (no
    # presence on the indexers this tool queries).
    (
        "T2-Trusted-Encode",
        300,
        re.compile(
            r"\b(QxR|Tigole|HONE|t3nzin|afm72|Sampa|RZeroX|ImE|MONOLITH|Vyndros|TAoE|SEV"
            r"|SMURF|sshr|ECELL|URB|KNORLAX|DebajoDeLaCama|d3g|HiDt|NTb|EbP"
            r"|BHDStudio|Hallowed|MySiLU|HDWinG|D-Z0N3|CRiSC|E\.N\.D)\b",
            re.I,
        ),
    ),
    # Solid efficiency tier. HHWEB/ADWeb/QHstudIo/OurTV/CHDWEB/HDCTV/CMCTV/
    # PTerWEB are lossless Chinese WEB-DL capture arms (video untouched, muxed
    # Chinese subs/audio; quality equals the source stream). GalaxyRG265 /
    # NeoNoir (its successor) / BONE / NAHOM are public efficiency encoders that
    # consensus ranks below the QxR bench (good quality-per-GB). SARTRE/HeVK are
    # probe-verified niche encoders (Criterion-catalog x265 10-bit) without any
    # community quality ranking either way.
    (
        "T3-Web-Efficiency",
        200,
        re.compile(
            r"\b(HHWEB|ADWeb|QHstudIo|OurTV|CHDWEB|HDCTV|CMCTV|PTerWEB"
            r"|SARTRE|HeVK|GalaxyRG265|NeoNoir|BONE|NAHOM)\b",
            re.I,
        ),
    ),
    # Public Chinese ad-site ("影视之家" / hdbthd.com families) repack/re-encode
    # tags: SSDSSE, QuickIO, SONYHD, DreamHD, ParkHD. Their watermarked
    # 【...发布 www.SITE.com】 title variants are hard-rejected by BLACKLIST_RE;
    # bare-tag releases survive but rank low and are size-gated (< 4.5 GB
    # penalized in score_release). All-caps `CTRLHD` in Chinese swarms is a
    # domestic repack tag, NOT the HDBits internal group `CtrlHD` (mixed-case
    # domestic re-encodes exist on public swarms, so tiering "CtrlHD" high by
    # spelling alone is unsafe).
    (
        "T4-Public-Repack",
        100,
        re.compile(r"\b(SSDSSE|QuickIO|SONYHD|DreamHD|ParkHD|CTRLHD)\b", re.I),
    ),
]

# Global hard-reject patterns, per TRaSH-Guides LQ lists and quality-focused community
# consensus: AI-interpolated 60fps, camrips (CAM/TS/TC/TELESYNC/...), micro-sized or
# junk-quality public encoders (PSA/YTS/YIFY/MeGusta/Pahe, and the bot-encode brands
# EVO/RARBG/Ganool/nhanc3/worldmkv/FGT/x0r/aXXo), and the Chinese ad-site families
# (阳光电影/电影天堂/高清影视之家/HDBTHD) whose bare encode tags are tiered as T4 below.
# CJK site names are anchored on the left only: a trailing \b never fires when followed by CJK word chars.
BLACKLIST_RE = re.compile(
    r"\b(60fps|PSA|YTS|YIFY|MeGusta|Pahe|HC|CAM|TS|TC|TELESYNC|TELECINE|SCREENER|HDTS"
    r"|EVO|RARBG|Ganool|nhanc3|worldmkv|FGT|x0r|aXXo)\b"
    r"|阳光电影|电影天堂|高清影视之家|HDBTHD",
    re.I,
)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
}
# =================================================


def parse_size_to_bytes(size_str: str) -> int:
    """Convert human-readable size strings (e.g., '4.85 GB') from RSS descriptions into integer bytes."""
    match = re.search(r"([\d.]+)\s*(TB|GB|MB|KB)", size_str, re.I)
    if not match:
        return 0
    val = float(match.group(1))
    unit = match.group(2).upper()
    multipliers = {"KB": 1024, "MB": 1024**2, "GB": 1024**3, "TB": 1024**4}
    return int(val * multipliers.get(unit, 1))


def score_release(title: str, size_bytes: int, seeders: int) -> tuple[float, str]:
    """
    Evaluate a single torrent release against quality rules and return (score, classification_tag).
    Returns a negative score (-9999) if the release violates hard blacklist or minimum size constraints.
    """
    size_gb = size_bytes / (1024**3)

    # 1. Hard-reject filter
    if BLACKLIST_RE.search(title):
        return -9999.0, "Rejected: Blacklisted Tag"
    if MIN_SIZE_GB > 0 and 0 < size_gb < MIN_SIZE_GB:
        return -9999.0, f"Rejected: Undersized ({size_gb:.2f} GB)"

    score = 0.0
    matched_tier = "Unranked-Group"

    # 2. Match against the 4-tier release group hierarchy
    for tier_name, tier_score, pattern in TIERS:
        if pattern.search(title):
            score += tier_score
            matched_tier = tier_name
            break

    # 3. Technical specification & subtitle bonuses
    if re.search(r"1080p", title, re.I):
        score += 40
    if re.search(r"(x265|h\.?265|HEVC)", title, re.I):
        score += 30
    if re.search(r"10-?bit", title, re.I):
        score += 20
    if re.search(r"(简|繁|中字|中英|CHS|CHT)", title, re.I):
        score += 25

    # 4. Size-gate penalty for Tier 4 groups (filter out low-bitrate <4.5 GB domestic re-encodes)
    if matched_tier == "T4-Public-Repack" and 0 < size_gb < 4.5:
        score -= 60

    # 5. Swarm health tie-breaker (capped at +10 points; PikPak relies mostly on cloud cache)
    score += min(seeders, 50) * 0.2
    return round(score, 1), matched_tier


def is_relevant(title: str, keyword: str) -> bool:
    """
    Relevance gate against the user's query.
    APIBay/TPB and some Knaben origins keyword-match loosely and return unrelated
    torrents whose huge seeder counts would otherwise dominate the ranking.
    CJK tokens match by substring (word boundaries do not exist between hanzi);
    ASCII tokens match on a left word boundary after normalizing release separators.
    """
    tokens = [t for t in keyword.split() if t]
    if not tokens:
        return True
    norm_title = re.sub(r"[._\-+()\[\]【】]+", " ", title).casefold()
    for tok in sorted(tokens, key=len, reverse=True):
        probe = tok.casefold()
        if re.search(r"[\u4e00-\u9fff]", probe):
            if probe in norm_title or probe in title.casefold():
                return True
        elif len(probe) >= 2 and re.search(rf"\b{re.escape(probe)}", norm_title):
            return True
    return False


def extract_btih(magnet_or_link: str, description: str = "") -> str:
    """Pull a 32/40-char BTIH hash out of a magnet URI, a URL, or a BT4G description tail."""
    match = re.search(r"xt=urn:btih:([a-zA-Z0-9]{32,40})", magnet_or_link, re.I)
    if not match:
        match = re.search(r"\b([a-fA-F0-9]{40})\b", magnet_or_link)
    if not match and description:
        tail = description.split("<br>")[-1].strip()
        match = re.search(r"\b([a-fA-F0-9]{40})\b", tail)
    return match.group(1).lower() if match else ""


def fetch_bt4g(query: str) -> list[dict]:
    """
    Query BT4G via its native RSS feed (`.../search?q={q}&page=rss`, redirects
    to bt4gprx.com). API contract (probed live): each RSS <link> is a complete
    magnet URI (btih + dn + tracker list), kept intact so trackers survive;
    <description> is "{title}<br>{Size}<br>{Category}<br>{infohash}". No live
    seeder counts are exposed (reported as -1), but BT4G excels at Chinese
    titles and domestic PT group tags (CMCT, FRDS, HHWEB, CTRLHD).
    """
    items = []
    url = f"https://bt4g.org/search?q={urllib.parse.quote(query)}&page=rss"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        root = ET.fromstring(resp.content)
        for entry in root.findall(".//item"):
            title = entry.findtext("title", "").strip()
            link = (entry.findtext("link") or "").strip()
            desc = entry.findtext("description") or ""
            info_hash = extract_btih(link, desc)
            if not info_hash:
                continue
            magnet = link if link.startswith("magnet:") else (
                f"magnet:?xt=urn:btih:{info_hash}&dn={urllib.parse.quote(title)}"
            )
            items.append(
                {
                    "hash": info_hash,
                    "title": title,
                    "size": parse_size_to_bytes(desc),
                    "seeders": -1,
                    "source": "BT4G",
                    "magnet": magnet,
                }
            )
    except Exception as exc:
        print(f"[WARN] BT4G query skipped: {exc}")
    return items


def fetch_knaben(query: str) -> list[dict]:
    """
    Query Knaben, a Cloudflare-free meta-indexer aggregating 1337x, RuTracker,
    TPB, and Nyaa. API contract (probed live): POST https://api.knaben.org/v1
    (api.knaben.eu redirects here); only the `search_field`/`query`/`order_by`/
    `order_direction`/`size` spellings are honored (`orderby`/`limit`/`page`
    are silently ignored). Response {"hits": [...]} carries `hash` (UPPERCASE),
    `magnetUrl`, `bytes`, `seeders`, `liveSeeders`, `tracker`, `cachedOrigin`;
    there is no `origin` field.
    """
    items = []
    url = "https://api.knaben.org/v1"
    payload = {
        "search_field": "title",
        "query": query,
        "order_by": "seeders",
        "order_direction": "desc",
        "size": 50,
    }
    try:
        resp = requests.post(url, json=payload, headers=HEADERS, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        for hit in resp.json().get("hits", []):
            magnet = hit.get("magnetUrl") or ""
            info_hash = (hit.get("hash") or "").lower()
            if not info_hash and magnet:
                info_hash = extract_btih(magnet)
            if info_hash and magnet:
                origin = hit.get("tracker") or hit.get("cachedOrigin") or hit.get("origin") or "Public"
                seeders = int(hit.get("seeders") or hit.get("liveSeeders") or 0)
                items.append(
                    {
                        "hash": info_hash,
                        "title": hit.get("title", ""),
                        "size": int(hit.get("bytes") or 0),
                        "seeders": seeders,
                        "source": f"Knaben({origin})",
                        "magnet": magnet,
                    }
                )
    except Exception as exc:
        print(f"[WARN] Knaben query skipped: {exc}")
    return items


def fetch_apibay(query: str) -> list[dict]:
    """
    Query The Pirate Bay public JSON endpoint (apibay.org) as a Western catalog
    fallback. API contract (probed live): multi-word queries MUST be `+`-joined
    (quote_plus) — `%20` always returns the "No results returned" dummy object
    whose `id` is "0", checked below.
    """
    items = []
    url = f"https://apibay.org/q.php?q={urllib.parse.quote_plus(query)}"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, list) and data and data[0].get("id") != "0":
            for hit in data[:40]:
                info_hash = hit.get("info_hash", "").lower()
                title = hit.get("name", "")
                if len(info_hash) == 40:
                    items.append(
                        {
                            "hash": info_hash,
                            "title": title,
                            "size": int(hit.get("size", 0) or 0),
                            "seeders": int(hit.get("seeders", 0) or 0),
                            "source": "APIBay",
                            "magnet": f"magnet:?xt=urn:btih:{info_hash}&dn={urllib.parse.quote(title)}",
                        }
                    )
    except Exception as exc:
        print(f"[WARN] APIBay query skipped: {exc}")
    return items


def main() -> None:
    # Windows consoles/redirects default to legacy codepages (cp1252/cp936); results routinely
    # contain CJK titles and emojis, which would crash printing without a UTF-8 reconfigure.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    parser = argparse.ArgumentParser(
        description="Search public indexers for high-quality 1080p x265 encodes and copy the best magnet for PikPak."
    )
    parser.add_argument("query", nargs="*", help="Movie or TV show title (Chinese or English)")
    parser.add_argument("--tv", action="store_true", help="Disable the minimum size gate for episodes/season packs")
    parser.add_argument("--pick", action="store_true", help="Interactively choose which rank's magnet to copy (default: Rank 1)")
    args = parser.parse_args()

    keyword = " ".join(args.query).strip()
    if not keyword:
        try:
            keyword = input("Enter movie or TV show title (Chinese or English): ").strip()
        except (EOFError, KeyboardInterrupt):
            keyword = ""
    if not keyword:
        print("[ERROR] Search keyword cannot be empty.")
        sys.exit(1)

    if args.tv:
        global MIN_SIZE_GB
        MIN_SIZE_GB = 0

    print(f"\nQuerying BT4G, Knaben, and APIBay concurrently for: [{keyword}] ...\n")

    raw_results: list[dict] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
        futures = [
            executor.submit(fetch_bt4g, keyword),
            executor.submit(fetch_knaben, keyword),
            executor.submit(fetch_apibay, keyword),
        ]
        for future in concurrent.futures.as_completed(futures):
            raw_results.extend(future.result())

    # Deduplicate by InfoHash and merge metadata (retaining max byte size and highest seeder count)
    merged: dict[str, dict] = {}
    for item in raw_results:
        info_hash = item["hash"]
        if info_hash not in merged:
            merged[info_hash] = item
        else:
            if item["size"] > merged[info_hash]["size"]:
                merged[info_hash]["size"] = item["size"]
            if item["seeders"] > merged[info_hash]["seeders"]:
                merged[info_hash]["seeders"] = item["seeders"]
                merged[info_hash]["source"] = f"{merged[info_hash]['source']}+{item['source']}"

    ranked: list[dict] = []
    for item in merged.values():
        if not is_relevant(item["title"], keyword):
            continue
        effective_seeders = max(item["seeders"], 0)
        score, tag = score_release(item["title"], item["size"], effective_seeders)
        if score > 0:
            item["score"] = score
            item["tag"] = tag
            ranked.append(item)

    ranked.sort(key=lambda x: x["score"], reverse=True)
    top_hits = ranked[:TOP_N]

    if not top_hits:
        print("No matching releases found above threshold. Try lowering MIN_SIZE_GB or using an alternate title.")
        return

    for idx, release in enumerate(top_hits, 1):
        size_gb = release["size"] / (1024**3)
        size_str = f"{size_gb:.2f} GB" if size_gb > 0 else "Unknown Size"
        seed_str = str(release["seeders"]) if release["seeders"] >= 0 else "N/A"
        print(
            f"[{idx}] Score: {release['score']} | {release['tag']} | "
            f"{size_str} | Seeders: {seed_str} | Source: {release['source']}"
        )
        print(f"    Title : {release['title']}")
        print(f"    Magnet: {release['magnet'][:85]}...\n")

    chosen = 0
    if args.pick:
        try:
            raw = input(f"Select rank to copy [1-{len(top_hits)}] (default 1): ").strip()
            if raw:
                candidate = int(raw)
                if 1 <= candidate <= len(top_hits):
                    chosen = candidate - 1
                else:
                    print(f"[WARN] Rank out of range; falling back to Rank 1.")
        except (EOFError, KeyboardInterrupt):
            chosen = 0

    try:
        import pyperclip

        pyperclip.copy(top_hits[chosen]["magnet"])
        print(f">>> Rank [{chosen + 1}] full magnet URI copied to clipboard. Ready to paste into PikPak.")
    except ImportError:
        print(f"Full Rank [{chosen + 1}] Magnet URI (install `pyperclip` for auto-clipboard copy):\n" + top_hits[chosen]["magnet"])


if __name__ == "__main__":
    main()
