#!/usr/bin/env python3
"""
Server health checker.
- Checks sports + Arab-country channels first (daily priority).
- Working servers move to the front, dead ones move to the back.
- A server is only deleted after 3 failed checks in a row.
- 401/403 = "blocked" (may work for users), never deleted for that.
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

def is_priority(country_id: str, channel: dict[str, Any]) -> bool:
    if country_id in ARAB_COUNTRIES:
        return True
    text = (channel.get("group", "") + " " + channel.get("name", "")).lower()
    return any(w in text for w in SPORT_WORDS)

def check_server(server: dict[str, Any]) -> str:
    """Returns: ok / blocked / dead"""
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

    files = [p for p in sorted(CATALOG_DIR.glob("*.json")) if p.name != "index.json"]
    catalog: dict[str, dict[str, Any]] = {}
    jobs: list[tuple[dict[str, Any], dict[str, Any]]] = []  # (channel, server)

    for path in files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"[WARN] Skipping {path.name}: {exc}")
            continue
        catalog[path.stem] = data
        for channel in data.get("channels", []):
            if is_priority(path.stem, channel):
                for server in channel.get("servers", []):
                    jobs.append((channel, server))

    jobs = jobs[:MAX_CHECKS]
    print(f"[CHECK] Checking {len(jobs)} priority server(s)...")

    results: dict[int, str] = {}
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {pool.submit(check_server, srv): id(srv) for _, srv in jobs}
        for future in as_completed(futures):
            results[futures[future]] = future.result()

    ok = blocked = dead = removed = 0
    for _, server in jobs:
        status = results.get(id(server), "dead")
        server["lastChecked"] = TODAY
        if status == "ok":
            server["status"] = "ok"
            server["failCount"] = 0
            ok += 1
        elif status == "blocked":
            server["status"] = "blocked"
            blocked += 1
        else:
            server["status"] = "dead"
            server["failCount"] = int(server.get("failCount", 0)) + 1
            dead += 1

    # Clean, reorder, relabel, write back
    index_countries = []
    for cid, data in sorted(catalog.items()):
        channels_out = []
        for channel in data.get("channels", []):
            servers = []
            for srv in channel.get("servers", []):
                if (srv.get("status") == "dead"
                        and int(srv.get("failCount", 0)) >= MAX_FAILS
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

    print(f"[DONE] ok={ok} blocked={blocked} dead={dead} removed={removed}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
