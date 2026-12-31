#!/usr/bin/env python3
"""
EduStream Catalog Builder (fixed schema + country detection + manual preservation)
Output:
  - catalog/index.json -> { "countries": [{ "id": "ma", "name": "المغرب", "count": 14, "file": "catalog/ma.json" }] }
  - catalog/{code}.json -> { "id": "ma", "name": "المغرب", "channels": [...] }

Rules:
  1. Country order: source URL (/countries/ma.m3u) -> tvg-country -> tvg-id suffix (.ma) -> "intl".
  2. group-title stays strictly in channel["group"] (never used as country).
  3. Manual channels/servers (manual: true) are ALWAYS preserved even when all sources succeed.
  4. Partial failure -> keeps old channels/servers, merges new ones safely.
  5. Total failure -> exits 1 without touching catalog/.
  6. Deterministic JSON (no timestamps) so Git commits only real changes.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SOURCES_FILE = ROOT / "sources.txt"
CATALOG_DIR = ROOT / "catalog"
REQUEST_TIMEOUT = 30
USER_AGENT = "Mozilla/5.0 (compatible; EduStreamCatalogBot/1.0)"

COUNTRY_NAMES = {
    "ma": "المغرب",
    "dz": "الجزائر",
    "tn": "تونس",
    "eg": "مصر",
    "sa": "السعودية",
    "ae": "الإمارات",
    "qa": "قطر",
    "kw": "الكويت",
    "jo": "الأردن",
    "lb": "لبنان",
    "iq": "العراق",
    "ly": "ليبيا",
    "sd": "السودان",
    "sy": "سوريا",
    "ye": "اليمن",
    "om": "عُمان",
    "bh": "البحرين",
    "ps": "فلسطين",
    "mr": "موريتانيا",
    "fr": "فرنسا",
    "es": "إسبانيا",
    "gb": "بريطانيا",
    "uk": "بريطانيا",
    "us": "أمريكا",
    "de": "ألمانيا",
    "it": "إيطاليا",
    "tr": "تركيا",
    "nl": "هولندا",
    "be": "بلجيكا",
    "ch": "سويسرا",
    "pt": "البرتغال",
    "ca": "كندا",
    "br": "البرازيل",
    "ru": "روسيا",
    "cn": "الصين",
    "jp": "اليابان",
    "kr": "كوريا الجنوبية",
    "in": "الهند",
    "intl": "دولي",
}

ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')
URL_COUNTRY_RE = re.compile(r"/countries/([a-z]{2})\.m3u", re.IGNORECASE)
TVG_ID_COUNTRY_RE = re.compile(r"\.([a-z]{2})(?:@.*)?$", re.IGNORECASE)
QUALITY_RE = re.compile(r"\b(4K|2160p|1440p|1080p|720p|576p|540p|480p|360p|240p|UHD|FHD|HD|SD)\b", re.IGNORECASE)
STRIP_TAGS_RE = re.compile(
    r"(\s*[\(\[]\s*(?:4K|2160p|1440p|1080p|720p|576p|540p|480p|360p|240p|UHD|FHD|HD|SD|HEVC|H\.?264|H\.?265|Geo-?blocked|Not\s*24/7|24/7|Backup|Alt|Live|Auto)\s*[\)\]])+",
    re.IGNORECASE,
)


def read_sources(path: Path) -> list[str]:
    if not path.exists():
        print(f"[ERROR] Missing {path}", file=sys.stderr)
        return []
    urls: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        urls.append(line)
    return urls


def fetch_text(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
        data = resp.read()
    return data.decode("utf-8", errors="replace")


def extract_quality(name: str) -> str:
    m = QUALITY_RE.search(name)
    return m.group(1).upper().replace("P", "p") if m else "Auto"


def clean_channel_name(name: str) -> str:
    cleaned = STRIP_TAGS_RE.sub("", name)
    cleaned = re.sub(r"\s*[-–|]+\s*$", "", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    return cleaned or name.strip()


def normalize_key(name: str) -> str:
    cleaned = clean_channel_name(name).lower()
    cleaned = re.sub(r"[^\w\u0600-\u06FF]+", " ", cleaned).strip()
    return cleaned or name.strip().lower()


def slugify(text: str) -> str:
    t = text.strip().lower()
    ascii_slug = re.sub(r"[^a-z0-9]+", "_", t).strip("_")
    if ascii_slug:
        return ascii_slug
    return "ch_" + hashlib.md5(t.encode("utf-8")).hexdigest()[:8]


def detect_country(source_url: str, tvg_country: str, tvg_id: str) -> str:
    # 1. From source URL: /countries/ma.m3u
    m = URL_COUNTRY_RE.search(source_url)
    if m:
        code = m.group(1).lower()
        return "gb" if code == "uk" else code

    # 2. From tvg-country attribute
    if tvg_country:
        first = tvg_country.split(";", 1)[0].strip().lower()
        if len(first) == 2 and first.isalpha():
            return "gb" if first == "uk" else first

    # 3. From tvg-id suffix: e.g. "2M.ma" or "2M.ma@SD"
    if tvg_id:
        m = TVG_ID_COUNTRY_RE.search(tvg_id.strip())
        if m:
            code = m.group(1).lower()
            return "gb" if code == "uk" else code

    return "intl"


def country_display_name(code: str) -> str:
    return COUNTRY_NAMES.get(code, code.upper())


def parse_m3u(content: str, source_url: str) -> list[dict[str, Any]]:
    lines = content.splitlines()
    entries: list[dict[str, Any]] = []

    pending_meta: dict[str, str] | None = None
    pending_ua = ""
    pending_ref = ""

    for raw in lines:
        line = raw.strip()
        if not line:
            continue

        if line.startswith("#EXTINF:"):
            attrs = {k.lower(): v.strip() for k, v in ATTR_RE.findall(line)}
            raw_name = line.split(",", 1)[1].strip() if "," in line else attrs.get("tvg-name", "Channel")
            tvg_id = attrs.get("tvg-id", "")
            tvg_country = attrs.get("tvg-country", "")
            group = attrs.get("group-title", "").strip() or "General"
            country_code = detect_country(source_url, tvg_country, tvg_id)

            pending_meta = {
                "raw_name": raw_name,
                "name": clean_channel_name(raw_name),
                "tvg_id": tvg_id,
                "logo": attrs.get("tvg-logo", ""),
                "country": country_code,
                "group": group,
                "quality": extract_quality(raw_name),
            }
            pending_ua = ""
            pending_ref = ""
            continue

        if line.startswith("#EXTVLCOPT:"):
            opt = line[len("#EXTVLCOPT:"):].strip()
            if opt.lower().startswith("http-user-agent="):
                pending_ua = opt.split("=", 1)[1].strip()
            elif opt.lower().startswith("http-referrer="):
                pending_ref = opt.split("=", 1)[1].strip()
            continue

        if line.startswith("#"):
            continue

        if line.startswith(("http://", "https://", "rtmp://", "rtsp://")) and pending_meta is not None:
            entries.append({
                **pending_meta,
                "url": line,
                "userAgent": pending_ua,
                "referrer": pending_ref,
            })
            pending_meta = None
            pending_ua = ""
            pending_ref = ""

    return entries


def quality_rank(q: str) -> int:
    order = {
        "4K": 1, "2160p": 1, "UHD": 1,
        "1440p": 2,
        "1080p": 3, "FHD": 3,
        "720p": 4, "HD": 4,
        "576p": 5, "540p": 5,
        "480p": 6, "SD": 6,
        "360p": 7, "240p": 8,
    }
    return order.get(q, 99)


def load_existing_catalog() -> dict[str, dict[str, Any]]:
    existing: dict[str, dict[str, Any]] = {}
    if not CATALOG_DIR.exists():
        return existing
    for file_path in sorted(CATALOG_DIR.glob("*.json")):
        if file_path.name == "index.json":
            continue
        try:
            data = json.loads(file_path.read_text(encoding="utf-8"))
            cid = (data.get("id") or file_path.stem).lower()
            existing[cid] = data
        except Exception as exc:
            print(f"[WARN] Could not read existing {file_path.name}: {exc}")
    return existing


def extract_manual_only(existing: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Keeps channels/servers marked with manual=True so full rebuilds never wipe manual edits."""
    preserved: dict[str, dict[str, Any]] = {}
    for cid, data in existing.items():
        manual_channels: list[dict[str, Any]] = []
        for ch in data.get("channels", []):
            is_manual_ch = bool(ch.get("manual"))
            manual_servers = [s for s in ch.get("servers", []) if s.get("manual")]
            if is_manual_ch:
                manual_channels.append(ch)
            elif manual_servers:
                cloned = dict(ch)
                cloned["servers"] = manual_servers
                manual_channels.append(cloned)
        if manual_channels:
            preserved[cid] = {
                "id": cid,
                "name": data.get("name") or country_display_name(cid),
                "channels": manual_channels,
            }
    return preserved


def merge_entries_into_catalog(
    catalog: dict[str, dict[str, Any]],
    entries: list[dict[str, Any]],
) -> None:
    for entry in entries:
        cid = entry["country"]
        if cid not in catalog:
            catalog[cid] = {
                "id": cid,
                "name": country_display_name(cid),
                "channels": [],
            }

        cat = catalog[cid]
        ch_key = normalize_key(entry["name"])
        target = None
        for ch in cat["channels"]:
            if normalize_key(ch.get("name", "")) == ch_key:
                target = ch
                break

        if target is None:
            ch_id = slugify(f"{cid}_{entry['name']}")
            target = {
                "id": ch_id,
                "name": entry["name"],
                "logo": entry["logo"],
                "group": entry["group"],
                "servers": [],
            }
            cat["channels"].append(target)
        else:
            if not target.get("logo") and entry.get("logo"):
                target["logo"] = entry["logo"]
            if not target.get("group") and entry.get("group"):
                target["group"] = entry["group"]

        existing_urls = {s.get("url") for s in target["servers"]}
        if entry["url"] not in existing_urls:
            target["servers"].append({
                "label": f"سيرفر {len(target['servers']) + 1}",
                "url": entry["url"],
                "quality": entry["quality"],
                "userAgent": entry["userAgent"],
                "referrer": entry["referrer"],
            })


def finalize_and_write(catalog: dict[str, dict[str, Any]]) -> None:
    CATALOG_DIR.mkdir(parents=True, exist_ok=True)
    countries_index: list[dict[str, Any]] = []

    for cid in sorted(catalog.keys()):
        cat = catalog[cid]
        channels = cat.get("channels", [])
        if not channels:
            continue

        channels.sort(key=lambda c: c.get("name", "").lower())
        for ch in channels:
            servers = ch.get("servers", [])
            servers.sort(key=lambda s: (quality_rank(s.get("quality", "")), s.get("url", "")))
            for idx, srv in enumerate(servers, start=1):
                q = srv.get("quality", "Auto")
                srv["label"] = f"سيرفر {idx} ({q})" if q and q != "Auto" else f"سيرفر {idx}"

        display_name = cat.get("name") or country_display_name(cid)
        out_obj = {
            "id": cid,
            "name": display_name,
            "channels": channels,
        }
        out_path = CATALOG_DIR / f"{cid}.json"
        out_path.write_text(json.dumps(out_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        countries_index.append({
            "id": cid,
            "name": display_name,
            "count": len(channels),
            "file": f"catalog/{cid}.json",
        })

    index_obj = {"countries": countries_index}
    (CATALOG_DIR / "index.json").write_text(
        json.dumps(index_obj, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"[DONE] Wrote {len(countries_index)} country file(s) to {CATALOG_DIR}/")


def main() -> int:
    urls = read_sources(SOURCES_FILE)
    if not urls:
        print("[ERROR] No URLs found in sources.txt. Aborting without changes.", file=sys.stderr)
        return 1

    all_entries: list[dict[str, Any]] = []
    succeeded = 0
    failed = 0

    for url in urls:
        print(f"[FETCH] {url}")
        try:
            content = fetch_text(url)
            parsed = parse_m3u(content, url)
            if not parsed:
                print(f"[WARN] Source returned 0 valid channels: {url}")
                failed += 1
                continue
            print(f"[OK] Parsed {len(parsed)} stream(s) from {url}")
            all_entries.extend(parsed)
            succeeded += 1
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            print(f"[WARN] Failed to fetch {url}: {exc}")
            failed += 1

    if succeeded == 0 or not all_entries:
        print("[ERROR] All sources failed or returned empty. Keeping existing catalog untouched.", file=sys.stderr)
        return 1

    existing = load_existing_catalog()
    if failed > 0:
        print(f"[SAFE MERGE] {failed} source(s) failed; merging into existing catalog to protect old channels.")
        catalog = existing
    else:
        # Preserve any manually added channels/servers even on full refresh
        catalog = extract_manual_only(existing)
        if catalog:
            print(f"[PRESERVE] Kept manual entries across {len(catalog)} country file(s).")

    merge_entries_into_catalog(catalog, all_entries)
    finalize_and_write(catalog)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
