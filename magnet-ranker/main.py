"""
Media Release Aggregator & Quality Scorer (CLI -> PikPak Offline Workflow)
==========================================================================

Replaces manual searching across multiple public torrent indexers when hunting
for high-efficiency 1080p x265 10-bit movies and TV series. The user picks a
ranked result by number and its magnet URI is copied to the clipboard for
direct paste into PikPak cloud offline caching (bypassing dead public swarms
and ISP throttling), targeting trustworthy Chinese-subtitled encodes without
low-bitrate re-encodes, hardcoded watermark traps, or fake release group tags.

Pipeline: three concurrent fetchers (BT4G RSS, Knaben JSON POST, APIBay JSON
GET; see their docstrings for the probed API contracts) -> infohash
    dedup/merge (earliest posted/upload date wins) -> query relevance gate ->
    rule-based scoring/filtering with a strict 1080p-first resolution policy
    (non-1080p releases take heavy penalties and surface only as labeled
    fallbacks; see score_release and RESOLUTION_PENALTY) -> ranked CLI output
    with posted-date freshness column -> interactive numeric selection ->
    clipboard handoff via pyperclip.

Extension points for future iterations:
- Dual-Script Chinese Query Expansion: query both Simplified and Traditional
  variants (via `opencc` or `zhconv`) for BT4G, as Hong Kong/Taiwan BluRay
  releases often index under Traditional titles.
- Anime Support: a concurrent `fetch_nyaa()` worker querying
  `https://nyaa.si/?page=rss&q={query}` with a Tier 0/1 rule for
  `VCB-Studio`, `LittleBakas!`, and `mawen1250`.

Tiering reference sources (re-check when revising TIERS/BLACKLIST):
- TRaSH-Guides HD-BD tiers & LQ lists; QxR roster (Radarr issue #3550);
  r/trackers / r/Piracy / r/sonarr consensus; live probes of the indexers this
  tool queries (see tier comments).
- MoviePilot official wiki (github.com/jxxghp/MoviePilot-Wiki, advanced.md):
  the community priority-rule token system (SPECSUB/CNSUB/releaseGroup/HQ,
  movie/series size caps, !BLU remux exclusion).
- Community "官组优先" config (hi.keba.host/archives/MOVIEPILOT-Rules, 2025-12):
  site->official-group mapping (HDSky->HDS/HDSWEB, HDDolby->QHstudIo/DBTV,
  OurBits->OurTV, UBits->UBWEB, M-Team->FRDS/MWeb); its 优先候补组
  "QHstudIo|OurTV|UBWEB|HDSWEB|CMCTV" directly endorses the T2-CN-WebDL tier;
  its group-recognition roster confirms ALT/Silence/ghost/MONOLITH as real
  tags; its DVP8 rule (penalize Dolby Vision without HDR10 fallback, purple
  playback on non-DV displays) is adopted in score_release as a penalty.

Dependencies:
    pip install requests pyperclip
"""

import argparse
import concurrent.futures
import re
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import requests

# ================= CONFIGURATION =================
MIN_SIZE_GB = 2.5           # Minimum file size threshold for 1080p movies (--tv sets it to 0)
MIN_SIZE_GB_FALLBACK = 0.5  # Relaxed movie-size floor for explicit 720p/SD fallback releases
TOP_N = 10          # Number of top-ranked results to display in terminal
REQUEST_TIMEOUT = 12

# Resolution policy: this workflow targets 1080p x265 almost exclusively;
# 2160p (4K/UHD) and 720p are considered only when a niche title has no
# viable 1080p release at all. Penalties are heavier than any single tier
# bonus below T1 so a non-1080p release never outscores comparable 1080p
# candidates on group/source credentials alone; main() judges penalized
# releases on their pre-penalty quality so decent fallback encodes stay
# visible for the no-1080p case instead of being silently erased.
RESOLUTION_PENALTY = {"2160p": -300.0, "720p": -320.0, "sd": -450.0}

def _re(*names: str) -> re.Pattern[str]:
    """Word-boundary match for tags that never collide with title words
    (Tigole, NTb, HHWEB, ...). Full recall in any position/format."""
    return re.compile(rf"\b(?:{'|'.join(names)})\b", re.I)


def _slot_re(*names: str) -> re.Pattern[str]:
    """Release-slot match for tags that collide with English title words
    (Silence, ghost, BONE, MONOLITH, ...): only counts in the group-tag
    position — preceded by '-', whitespace, '[' or '(' and followed by
    end-of-title, '.', ']', ')' or '-'. Movie titles like "Ghost 1990" or
    "Bone Tomahawk" never satisfy this; a trailing "-GHOST" or "5.1 BONE" does."""
    return re.compile(
        rf"(?:(?<=-)|(?<=\s)|(?<=\[)|(?<=\())(?:{'|'.join(names)})(?=$|\.|\]|\)|-)",
        re.I,
    )


class _TierPattern:
    """Composite tier matcher: unique tags anywhere, colliding tags in-slot."""

    def __init__(self, anywhere: re.Pattern[str], slotted: re.Pattern[str] | None = None):
        self.anywhere = anywhere
        self.slotted = slotted

    def search(self, title: str) -> bool:
        return bool(
            self.anywhere.search(title)
            or (self.slotted is not None and self.slotted.search(title))
        )


# Release group hierarchy; first match wins, ordered highest to lowest.
TIERS = [
    # T1: Reference-grade Chinese PT internal encoders (hand-tuned x265/x264
    # with film grain retention and synced Simplified/Traditional softsubs).
    # HDS = the live HDSky site's encode tag; HDD (defunct HDChina, x264-era)
    # is deliberately not listed: an x265 file tagged HDD on public swarms is
    # almost certainly a stolen tag, same logic as the removed x264-era groups.
    (
        "T1-CN-Premier",
        500,
        _TierPattern(_re("MNHD-FRDS", "CMCT", "FRDS", "WiKi", "PTer", "CHD", "HDS")),
    ),
    # T2-WEB: Lossless Chinese/global WEB-DL capture arms (untouched video
    # stream + official/muxed Chinese subs). For web-only titles these are the
    # quality ceiling; the BluRay > WEB-DL source bonus in score_release keeps
    # BluRay-sourced T1/T2 encodes ahead whenever a BluRay release exists.
    # UBWEB joins the MoviePilot community's own 优先候补组
    # "QHstudIo|OurTV|UBWEB|HDSWEB|CMCTV" (see header references); NTb is the
    # Western TV WEB-DL benchmark.
    (
        "T2-CN-WebDL",
        320,
        _TierPattern(_re("PTerWEB", "CMCTV", "CHDWEB", "HDSWeb", "HHWEB", "ADWeb", "QHstudIo", "OurTV", "UBWEB", "NTb")),
    ),
    # T2-Encode: Trusted Western x265 encoders — the QxR roster (Silence/ghost/
    # ALT/Hallowed/Smurf/MONOLITH slot-anchored because their names collide with
    # movie titles), QxR-adjacent TV encoders (d3g, Vyndros, UTR), and HiDt
    # (still active: current high-bitrate x265 10-bit releases verified on live
    # swarms). x264-era scene legends (DON, EbP, D-Z0N3, CRiSC, E.N.D, MySiLU,
    # HDWinG) are deliberately omitted: an x265 file carrying their tags on
    # public swarms is almost certainly a fake/stolen tag. Requires external
    # Chinese subs.
    (
        "T2-Trusted-Encode",
        300,
        _TierPattern(
            _re(
                "QxR", "Tigole", "t3nzin", "afm72", "Sampa", "RZeroX", "ImE",
                "sshr", "ECELL", "URB", "KNORLAX", "DebajoDeLaCama", "HONE",
                "BHDStudio", "HiDt", "Vyndros", "TAoE", "SEV", "UTR", "d3g",
            ),
            _slot_re("Silence", "ghost", "MONOLITH", "ALT", "Hallowed", "Smurf"),
        ),
    ),
    # T3: Acceptable public efficiency encoders and TV captures (above micro-size
    # junk, below QxR/FRDS reference tier).
    (
        "T3-Efficiency",
        200,
        _TierPattern(_re("NAHOM", "NeoNoir", "SARTRE", "HeVK", "HDCTV")),
    ),
    # T4: Public Chinese ad-site repack tags (SSDSSE/QuickIO/SONYHD/DreamHD/
    # ParkHD/HDBTHD of the 影视之家 / hdbthd.com families) plus unvetted public
    # efficiency encoders (GalaxyRG265, BONE — slot-anchored) and the domestic
    # CTRLHD repack tag. The 影视之家 family republishes un-leaked PT internals
    # (FRDS/CMCT/WiKi remuxes, original MediaInfo titles retained) and is often
    # the only public route to T1-grade encodes — so instead of blacklisting,
    # score_release's PT-rebrand fingerprint credits their large PT-signature
    # releases as "T4-PT-Rebrand" (≈ T2) while sub-4.5 GB quick re-encodes stay
    # penalized. GalaxyRG265/BONE/CTRLHD self-encode (not conduits) and get no
    # such credit. TRaSH-LQ names the fixed-size x264 brand GalaxyRG (blacklisted
    # below), not GalaxyRG265; for obscure titles a suppressed-but-visible
    # fallback beats "no results".
    (
        "T4-Public-Repack",
        100,
        _TierPattern(
            _re("SSDSSE", "QuickIO", "SONYHD", "DreamHD", "ParkHD", "HDBTHD", "CTRLHD", "GalaxyRG265"),
            _slot_re("BONE"),
        ),
    ),
]

# PT-rebrand conduit sites (the 影视之家 / hdbthd.com families) whose large
# BluRay x265 10-bit releases are remuxes of un-leaked PT internal encodes.
PT_CONDUIT_RE = _re("SSDSSE", "QuickIO", "SONYHD", "DreamHD", "ParkHD", "HDBTHD")


def _extract_tags(pattern: re.Pattern[str]) -> list[str]:
    """Tag names from a compiled _re/_slot_re pattern (their exact source shapes)."""
    src = pattern.pattern
    if src.startswith(r"\b(?:"):
        body = src[len(r"\b(?:") : -len(r")\b")]
    else:
        body = src[: src.rindex("(?=")]
        body = body[body.rindex("(?:") + 3 :]
        if body.endswith(")"):
            body = body[:-1]
    return body.split("|")


# All known group tags, derived from TIERS so the list can never drift from the
# tier definitions; consumed by repair_truncated_tag below.
ALL_GROUP_TAGS = sorted(
    {
        tag
        for _, _, tier_pattern in TIERS
        for sub in (tier_pattern.anywhere, tier_pattern.slotted)
        if sub is not None
        for tag in _extract_tags(sub)
    }
)


def repair_truncated_tag(title: str) -> str:
    """TPB truncates torrent names upstream (~80 chars), often cutting the
    release-group tag mid-token ('...EAC3 Atmos 5.1 Ghos'); APIBay and Knaben's
    TPB origin carry the same cut name, so no cross-source repair is possible.
    If the final token of a title is a unique case-insensitive prefix of exactly
    one known group tag (and not itself a complete tag), complete it locally so
    tier matching can fire."""
    match = re.search(r"([A-Za-z][A-Za-z0-9]{2,11})$", title)
    if not match:
        return title
    raw = match.group(1)
    partial = raw.casefold()
    candidates = [t for t in ALL_GROUP_TAGS if t.casefold().startswith(partial) and len(t) > len(partial)]
    if len(candidates) == 1:
        completion = candidates[0][len(partial):]
        if raw.islower():
            completion = completion.lower()
        elif raw.isupper():
            completion = completion.upper()
        return title + completion
    return title

# Global hard-reject patterns: AI-interpolated HFR/60fps, camrips/hardcoded subs,
# bot-encoded or micro-sized public brands per TRaSH-LQ and community consensus,
# and the classic hardsub junk sites (阳光电影/电影天堂). The 影视之家 family
# (SSDSSE/HDBTHD domains) is deliberately NOT here: it republishes PT internal
# encodes as remuxes and is classified via the T4 tier plus the PT-rebrand
# fingerprint in score_release. `GalaxyRG` here is the fixed-size x264 brand;
# GalaxyRG265 is tiered T4 above instead.
BLACKLIST_RE = re.compile(
    r"\b(60fps|HFR|PSA|YTS|YIFY|MeGusta|Pahe|HC|CAM|TS|TC|TELESYNC|TELECINE|SCREENER|HDTS"
    r"|EVO|RARBG|Ganool|nhanc3|worldmkv|FGT|x0r|aXXo|GalaxyRG)\b"
    r"|[56]0帧率|阳光电影|电影天堂",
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


def parse_epoch(value: object) -> datetime | None:
    """Unix epoch seconds (int/str, e.g. APIBay `added`) -> aware UTC datetime."""
    try:
        epoch = int(float(value))
    except (TypeError, ValueError):
        return None
    if epoch <= 0:
        return None
    return datetime.fromtimestamp(epoch, tz=timezone.utc)


def parse_iso_date(value: object) -> datetime | None:
    """ISO-8601 string (Knaben `date`/`lastSeen`) -> aware UTC datetime."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def parse_rfc822_date(value: object) -> datetime | None:
    """RFC-822 pubDate (BT4G RSS; '-0000' offsets arrive naive) -> aware UTC datetime."""
    try:
        dt = parsedate_to_datetime(str(value))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def age_str(dt: datetime | None) -> str:
    """Compact relative age ('today', '5d', '3w', '14mo', '11.7y'); 'n/a' when unknown."""
    if dt is None:
        return "n/a"
    days = max((datetime.now(timezone.utc) - dt).days, 0)
    if days < 1:
        return "today"
    if days < 30:
        return f"{days}d"
    if days < 60:
        return f"{days // 7}w"
    if days < 365:
        return f"{days // 30}mo"
    return f"{days / 365:.1f}y"


# Resolution token matchers, consumed by detect_resolution in priority order.
RES_2160P_RE = re.compile(r"\b(2160[pi]?|4k|uhd)\b", re.I)
RES_1080P_RE = re.compile(r"\b(1080[pi]?|fhd)\b", re.I)
RES_720P_RE = re.compile(r"\b720[pi]\b", re.I)
RES_SD_RE = re.compile(r"\b(576[pi]|480[pi]|360p|240p|dvdrip)\b", re.I)


def detect_resolution(title: str) -> str:
    """Classify a release into a resolution bucket from explicit title tokens:
    '2160p' (2160p/4K/UHD), '1080p' (incl. FHD/1080i), '720p', 'sd' (576p and
    below, incl. DVDRip), or 'unknown' when no marker is present. Higher
    buckets are tested first, so a dual-tagged title resolves to its higher
    resolution."""
    if RES_2160P_RE.search(title):
        return "2160p"
    if RES_1080P_RE.search(title):
        return "1080p"
    if RES_720P_RE.search(title):
        return "720p"
    if RES_SD_RE.search(title):
        return "sd"
    return "unknown"


def score_release(title: str, size_bytes: int, seeders: int) -> tuple[float, str, str]:
    """
    Evaluate a single torrent release against quality rules and return
    (score, classification_tag, resolution_bucket).
    Returns a -9999 score if the release violates hard blacklist or minimum
    size constraints.

    Resolution policy: 1080p is the target profile and earns the only
    resolution bonus; explicitly non-1080p releases take RESOLUTION_PENALTY
    (heavier than any single tier bonus below T1) so they rank far below
    viable 1080p candidates. Titles without any resolution marker stay
    neutral ('unknown': no bonus, no penalty).
    """
    size_gb = size_bytes / (1024**3)
    res = detect_resolution(title)

    # 1. Hard-reject filter. The size floor is resolution-aware: 720p/SD
    # fallback releases are legitimately smaller than the 1080p micro-encode
    # junk this gate exists to block, so they use MIN_SIZE_GB_FALLBACK.
    if BLACKLIST_RE.search(title):
        return -9999.0, "Rejected: Blacklisted Tag", res
    if MIN_SIZE_GB > 0:
        size_floor = MIN_SIZE_GB_FALLBACK if res in ("720p", "sd") else MIN_SIZE_GB
        if 0 < size_gb < size_floor:
            return -9999.0, f"Rejected: Undersized ({size_gb:.2f} GB)", res

    score = 0.0
    matched_tier = "Unranked-Group"

    # 2. Match against the 4-tier release group hierarchy
    for tier_name, tier_score, pattern in TIERS:
        if pattern.search(title):
            score += tier_score
            matched_tier = tier_name
            break

    # 2b. PT-rebrand fingerprint: the 影视之家 conduit sites republish un-leaked
    # PT internal encodes (FRDS/CMCT/WiKi — verified via retained original
    # MediaInfo titles). A large (>= 8 GB) BluRay-sourced x265 10-bit remux
    # carrying a conduit tag matches the PT encode signature, so credit the
    # likely underlying quality (+200, ≈ T2) with a distinct marker instead of
    # trusting the repack name. Self-encoding tags (GalaxyRG265/BONE/CTRLHD)
    # are excluded via PT_CONDUIT_RE; small quick re-encodes fall through to
    # the size gate below.
    if (
        matched_tier == "T4-Public-Repack"
        and PT_CONDUIT_RE.search(title)
        and size_gb >= 8
        and re.search(r"Blu-?ray", title, re.I)
        and re.search(r"(x265|h\.?265|HEVC)", title, re.I)
        and re.search(r"10-?bit", title, re.I)
    ):
        score += 200
        matched_tier = "T4-PT-Rebrand"

    # 3. Technical specification & subtitle bonuses. Resolution comes from
    # the detected bucket: 1080p +40, explicit non-1080p heavily penalized
    # (RESOLUTION_PENALTY), unknown neutral.
    if res == "1080p":
        score += 40
    else:
        score += RESOLUTION_PENALTY.get(res, 0.0)
    if re.search(r"(x265|h\.?265|HEVC)", title, re.I):
        score += 30
    if re.search(r"10-?bit", title, re.I):
        score += 20
    # Source bonus: BluRay-sourced encodes (T1/T2, +150) stay above the 320-point
    # T2-CN-WebDL captures (+80) whenever a BluRay release exists, while for
    # web-only titles the untouched WEB-DL captures top every re-encode.
    if re.search(r"(Blu-?ray|REMUX|BDRemux)", title, re.I):
        score += 150
    elif re.search(r"WEB-?DL", title, re.I):
        score += 80
    if re.search(r"(简|繁|中字|中英|CHS|CHT)", title, re.I):
        score += 25
    # DV-without-HDR guard (MoviePilot community "DVP8" convention): Dolby
    # Vision Profile 5 streams without an HDR10 fallback layer play
    # purple/green on non-DV displays; rank them below HDR-compatible variants.
    if re.search(r"\bDV\b|DoVi|Dolby.Vision", title, re.I) and not re.search(r"HDR", title, re.I):
        score -= 60

    # 4. Size gate for Tier 4 repack/efficiency tags: below 4.5 GB they are
    # low-bitrate re-encodes; the -250 penalty sinks them below comparable
    # unranked releases so they surface only as last-resort fallbacks.
    if matched_tier == "T4-Public-Repack" and 0 < size_gb < 4.5:
        score -= 250

    # 5. Swarm health tie-breaker (capped at +10 points; PikPak relies mostly on cloud cache)
    score += min(seeders, 50) * 0.2
    return round(score, 1), matched_tier, res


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
    to bt4gprx.com). API contract (probed live): the RSS endpoint ignores
    pagination/sort params and caps at the first ~15 results of its default
    full-text ranking, which junk (AI model files, porn parodies) can crowd
    out — so issue the raw keyword plus quality-refined variants (10bit/x265/
    1080p, probed live to surface different result sets) and merge by infohash.
    Each RSS <link> is a complete magnet URI (btih + dn + tracker list), kept
    intact so trackers survive; <description> is "{title}<br>{Size}<br>{Category}
    <br>{infohash}". No live seeder counts are exposed (reported as -1), and
    <pubDate> is the crawler's last DHT re-verification time — NOT the original
    upload date — so it is carried as `seen` liveness context while `posted`
    stays unknown. BT4G excels at Chinese titles and domestic PT group tags
    (CMCT, FRDS, HHWEB, CTRLHD).
    """
    items: list[dict] = []
    seen: set[str] = set()
    for variant in (query, f"{query} 10bit", f"{query} x265", f"{query} 1080p"):
        url = f"https://bt4g.org/search?q={urllib.parse.quote(variant)}&page=rss"
        try:
            resp = requests.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT)
            resp.raise_for_status()
            root = ET.fromstring(resp.content)
            for entry in root.findall(".//item"):
                title = entry.findtext("title", "").strip()
                link = (entry.findtext("link") or "").strip()
                desc = entry.findtext("description") or ""
                info_hash = extract_btih(link, desc)
                if not info_hash or info_hash in seen:
                    continue
                seen.add(info_hash)
                magnet = link if link.startswith("magnet:") else (
                    f"magnet:?xt=urn:btih:{info_hash}&dn={urllib.parse.quote(title)}"
                )
                items.append(
                    {
                        "hash": info_hash,
                        "title": title,
                        "size": parse_size_to_bytes(desc),
                        "seeders": -1,
                        "posted": None,
                        "seen": parse_rfc822_date(entry.findtext("pubDate")),
                        "source": "BT4G",
                        "magnet": magnet,
                    }
                )
        except Exception as exc:
            print(f"[WARN] BT4G query skipped ({variant!r}): {exc}")
        time.sleep(0.5)
    return items


def fetch_knaben(query: str) -> list[dict]:
    """
    Query Knaben, a Cloudflare-free meta-indexer aggregating 1337x, RuTracker,
    TPB, and Nyaa. API contract (probed live): POST https://api.knaben.org/v1
    (api.knaben.eu redirects here); only the `search_field`/`query`/`order_by`/
    `order_direction`/`size` spellings are honored (`orderby`/`limit`/`page`
    are silently ignored). Response {"hits": [...]} carries `hash` (UPPERCASE),
    `magnetUrl`, `bytes`, `seeders`, `liveSeeders`, `tracker`, `cachedOrigin`,
    `date` (ISO-8601 upload time at the origin tracker, hour-rounded) and
    `lastSeen` (crawler observation time); there is no `origin` field.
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
                        "posted": parse_iso_date(hit.get("date")),
                        "seen": parse_iso_date(hit.get("lastSeen")),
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
    whose `id` is "0", checked below. Each hit carries `added` (Unix epoch
    seconds: the TPB upload time, i.e. the true posted date) alongside `status`/
    `username`/`imdb`/`category`, which are ignored.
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
                            "posted": parse_epoch(hit.get("added")),
                            "seen": None,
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
        description="Search public indexers for high-quality 1080p x265 encodes, pick a result by number, and copy its magnet for PikPak."
    )
    parser.add_argument("query", nargs="*", help="Movie or TV show title (Chinese or English)")
    parser.add_argument("--tv", action="store_true", help="Disable the minimum size gate for episodes/season packs")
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

    # Repair TPB-side truncation ('...5.1 Ghos' -> '...5.1 Ghost') before
    # scoring and dedup, so slot-anchored tier matching can see the full tag.
    for item in raw_results:
        item["title"] = repair_truncated_tag(item["title"])

    # Deduplicate by InfoHash and merge metadata: max byte size, max seeder
    # count, earliest posted date (closest to the true upload moment across
    # sources), latest crawler sighting for the liveness fallback. Prefer the
    # longest title (BT4G full names beat TPB-truncated mirrors) and the first
    # tracker-bearing magnet (BT4G embeds a tr= list; Knaben/APIBay do not).
    merged: dict[str, dict] = {}
    for item in raw_results:
        info_hash = item["hash"]
        if info_hash not in merged:
            merged[info_hash] = item
        else:
            if item["size"] > merged[info_hash]["size"]:
                merged[info_hash]["size"] = item["size"]
            if len(item["title"]) > len(merged[info_hash]["title"]):
                merged[info_hash]["title"] = item["title"]
            if "tr=" in item["magnet"] and "tr=" not in merged[info_hash]["magnet"]:
                merged[info_hash]["magnet"] = item["magnet"]
            if item["seeders"] > merged[info_hash]["seeders"]:
                merged[info_hash]["seeders"] = item["seeders"]
                merged[info_hash]["source"] = f"{merged[info_hash]['source']}+{item['source']}"
            if item.get("posted") and (
                not merged[info_hash].get("posted") or item["posted"] < merged[info_hash]["posted"]
            ):
                merged[info_hash]["posted"] = item["posted"]
            if item.get("seen") and (
                not merged[info_hash].get("seen") or item["seen"] > merged[info_hash]["seen"]
            ):
                merged[info_hash]["seen"] = item["seen"]

    ranked: list[dict] = []
    fallbacks: list[dict] = []
    for item in merged.values():
        if not is_relevant(item["title"], keyword):
            continue
        effective_seeders = max(item["seeders"], 0)
        score, tag, res = score_release(item["title"], item["size"], effective_seeders)
        if score > 0:
            item["score"] = score
            item["tag"] = tag
            ranked.append(item)
        elif res in ("2160p", "720p", "sd"):
            # Penalized non-1080p release: hold it as a labeled fallback ranked
            # by pre-penalty quality (docstring policy), surfaced only when no
            # viable 1080p candidate exists at all.
            item["score"] = score
            item["tag"] = f"{tag} [{res} fallback]"
            item["fallback_rank"] = score - RESOLUTION_PENALTY.get(res, 0.0)
            fallbacks.append(item)

    ranked.sort(key=lambda x: x["score"], reverse=True)
    top_hits = ranked[:TOP_N]
    if not top_hits and fallbacks:
        fallbacks.sort(key=lambda x: x["fallback_rank"], reverse=True)
        top_hits = fallbacks[:TOP_N]

    if not top_hits:
        print("No matching releases found above threshold. Try lowering MIN_SIZE_GB or using an alternate title.")
        return

    for idx, release in enumerate(top_hits, 1):
        size_gb = release["size"] / (1024**3)
        size_str = f"{size_gb:.2f} GB" if size_gb > 0 else "Unknown Size"
        seed_str = str(release["seeders"]) if release["seeders"] >= 0 else "N/A"
        posted = release.get("posted")
        if posted:
            posted_str = f"{posted:%Y-%m-%d} ({age_str(posted)})"
        elif release.get("seen"):
            seen = release["seen"]
            posted_str = f"n/a (DHT seen {seen:%Y-%m-%d}, {age_str(seen)})"
        else:
            posted_str = "n/a"
        print(
            f"[{idx}] Score: {release['score']} | {release['tag']} | "
            f"{size_str} | Seeders: {seed_str} | Posted: {posted_str} | Source: {release['source']}"
        )
        print(f"    Title : {release['title']}\n")

    chosen = 0
    while True:
        try:
            raw = input(f"Select rank to copy [1-{len(top_hits)}] (Enter = 1): ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n[INFO] Selection aborted; nothing copied.")
            return
        if not raw:
            break
        if raw.isdigit() and 1 <= int(raw) <= len(top_hits):
            chosen = int(raw) - 1
            break
        print(f"[WARN] Enter a number between 1 and {len(top_hits)}.")

    try:
        import pyperclip

        pyperclip.copy(top_hits[chosen]["magnet"])
        print(f">>> Rank [{chosen + 1}] full magnet URI copied to clipboard. Ready to paste into PikPak.")
    except ImportError:
        print(f"Full Rank [{chosen + 1}] Magnet URI (install `pyperclip` for auto-clipboard copy):\n" + top_hits[chosen]["magnet"])


if __name__ == "__main__":
    main()
