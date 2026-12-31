#!/usr/bin/env python3
"""
Server health checker with persistent memory.
- Checks sports + Arab-country channels first.
- Working servers move to the front, dead ones to the back.
- Fail counts live in state/server_state.json, so they survive
  the daily catalog rebuild.
- A server is deleted after 3 failed checks in a row.
- 401/403 = "blocked", never deleted for that.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CATALOG_DIR = ROOT / "catalog"
STATE_FILE = ROOT / "state" / "server_state.json"

MAX_CHECKS = int(os.environ.get("MAX_CHECKS", "1500"))
WORKERS = 20
TIMEOUT = 8
MAX_FAILS = 3
TODAY = date.today().isoformat()

ARAB_COUNTRIES = {
    "ma", "dz", "tn", "eg", "sa", "ae", "qa", "kw", "jo", "lb",
    "iq", "ly", "sd", "sy", "ye", "om", "bh", "ps", "mr",
}
SPORT_WORDS = ("sport", "sports", "football", "soccer", "رياضة", "كورة")

def load_state() -> dict[str, Any]:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}

def save_state(state: dict[str, Any]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

def is_priority(country_id: str, channel: dict[str, Any]) -> bool:
    if country_id in ARAB_COUNTRIES:
        return True
    text = (channel.get("group", "") + " " + channel.get("name", "")).lower()
    return any(w in text for w in SPORT_WORDS)

def check_server(server: dict[str, Any]) -> str:
    url = server.get("url", "")
    if not url.startswith(("http://", "https://")):
        return "dead"
    headers = {
        "User-Agent": server.get("userAgent") or "Mozilla/5.0",
        "Range": "bytes=0-2047",
    }
    if server.get("referrer"):
        headers["Referer"] = server["referrer"]
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            resp.read(2048)
            return "ok" if resp.status in (200, 206) else "blocked"
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403, 405, 416):
            return "blocked"
        return "dead"
    except Exception:
        return "dead"

def quality_rank(q: str) -> int:
    order = {"4K": 1, "2160p": 1, "UHD": 1, "1080p": 2, "FHD": 2,
             "720p": 3, "HD": 3, "480p": 4, "SD": 4}
    return order.get(q or "", 99)

def main() -> int:
    if not CATALOG_DIR.exists():
        print("[ERROR] catalog/ not found", file=sys.stderr)
        return 1

    state = load_state()
    files = [p for p in sorted(CATALOG_DIR.glob("*.json")) if p.name != "index.json"]
    catalog: dict[str, dict[str, Any]] = {}
    jobs: list[dict[str, Any]] = []

    for path in files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"[WARN] Skipping {path.name}: {exc}")
            continue
        catalog[path.stem] = data
        for channel in data.get("channels", []):
            if is_priority(path.stem, channel):
                jobs.extend(channel.get("servers", []))

    jobs = jobs[:MAX_CHECKS]
    print(f"[CHECK] Checking {len(jobs)} priority server(s)...")

    results: dict[int, str] = {}
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {pool.submit(check_server, srv): id(srv) for srv in jobs}
        for future in as_completed(futures):
            results[futures[future]] = future.result()

    ok = blocked = dead = removed = 0
    seen_urls: set[str] = set()

    for server in jobs:
        url = server.get("url", "")
        seen_urls.add(url)
        status = results.get(id(server), "dead")
        entry = state.get(url, {"failCount": 0})

        if status == "ok":
            entry = {"status": "ok", "failCount": 0, "lastChecked": TODAY}
            ok += 1
        elif status == "blocked":
            entry = {"status": "blocked",
                     "failCount": int(entry.get("failCount", 0)),
                     "lastChecked": TODAY}
            blocked += 1
        else:
            entry = {"status": "dead",
                     "failCount": int(entry.get("failCount", 0)) + 1,
                     "lastChecked": TODAY}
            dead += 1

        state[url] = entry
        server["status"] = entry["status"]
        server["failCount"] = entry["failCount"]
        server["lastChecked"] = TODAY

    # Forget state for URLs no longer checked/present in priority set
    # only if they vanished from the whole catalog.
    all_urls = {
        srv.get("url", "")
        for data in catalog.values()
        for ch in data.get("channels", [])
        for srv in ch.get("servers", [])
    }
    state = {u: e for u, e in state.items() if u in all_urls}

    index_countries = []
    for cid, data in sorted(catalog.items()):
        channels_out = []
        for channel in data.get("channels", []):
            servers = []
            for srv in channel.get("servers", []):
                entry = state.get(srv.get("url", ""), {})
                if (entry.get("status") == "dead"
                        and int(entry.get("failCount", 0)) >= MAX_FAILS
                        and not srv.get("manual")):
                    removed += 1
                    continue
                servers.append(srv)
            if not servers and not channel.get("manual"):
                continue
            rank = {"ok": 0, "blocked": 1, "dead": 2}
            servers.sort(key=lambda s: (rank.get(s.get("status", ""), 1),
                                        quality_rank(s.get("quality", ""))))
            for i, srv in enumerate(servers, start=1):
                q = srv.get("quality", "Auto")
                srv["label"] = f"سيرفر {i} ({q})" if q and q != "Auto" else f"سيرفر {i}"
            channel["servers"] = servers
            channels_out.append(channel)

        data["channels"] = channels_out
        (CATALOG_DIR / f"{cid}.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        index_countries.append({
            "id": cid,
            "name": data.get("name", cid.upper()),
            "count": len(channels_out),
            "file": f"catalog/{cid}.json",
        })

    (CATALOG_DIR / "index.json").write_text(
        json.dumps({"countries": index_countries}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    save_state(state)

    print(f"[DONE] ok={ok} blocked={blocked} dead={dead} removed={removed}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
