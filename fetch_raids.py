import os
import json
import time
import urllib.request
import urllib.error
import base64
from datetime import datetime, timezone

CLIENT_ID = os.environ["WCL_CLIENT_ID"]
CLIENT_SECRET = os.environ["WCL_CLIENT_SECRET"]

BASE_HOST = "https://www." + "warcraftlogs.com"
TOKEN_URL = BASE_HOST + "/oauth/token"
API_URL = BASE_HOST + "/api/v2/client"

DIFF_MAP = {1: "LFR", 3: "Normal", 4: "Heroic", 5: "Mythic"}

# Fixed window: Dec 15, 2026 00:00:00 UTC to Dec 21, 2026 23:59:59 UTC
START_MS = int(datetime(2026, 12, 15, 0, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
END_MS = int(datetime(2026, 12, 21, 23, 59, 59, tzinfo=timezone.utc).timestamp() * 1000)

# Slice into 12-hour chunks and reverse so we scan newest (Dec 21) to oldest (Dec 15)
CHUNK_MS = 12 * 60 * 60 * 1000
WINDOWS = []
cur = START_MS
while cur < END_MS:
    nxt = min(cur + CHUNK_MS - 1, END_MS)
    WINDOWS.append((cur, nxt))
    cur += CHUNK_MS
WINDOWS.reverse()

STATE_FILE = "scan_state.json"

def get_token():
    auth = base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
    req = urllib.request.Request(
        TOKEN_URL,
        data=b"grant_type=client_credentials",
        headers={"Authorization": f"Basic {auth}"}
    )
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read().decode())["access_token"]

def gql_query(token, query, variables=None):
    payload = json.dumps({"query": query, "variables": variables or {}}).encode()
    req = urllib.request.Request(
        API_URL,
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json"
        }
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        if e.code == 429:
            return {"errors": ["Rate limited (429) — waiting for hourly reset"]}
        raise

def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r") as f:
            return json.load(f)
    return {"completed": False, "zones": {}}

def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f)

def build_dashboard_json(state):
    grand_unique = set()
    grand_regions = {}
    grand_servers = {}
    raids_output = []
    total_wins = len(WINDOWS)

    for z_id, z_data in state["zones"].items():
        raid_chars = set(z_data["unique"])
        chars_done = z_data.get("chars_done", False)
        diffs_done = z_data.get("diffs_done", False)

        if chars_done and diffs_done:
            phase = "Done"
        elif chars_done:
            w = min(z_data.get("diff_win", 0) + 1, total_wins)
            p = z_data.get("diff_page", 1)
            phase = f"Diffs w.{w}/{total_wins} p.{p}"
        else:
            w = min(z_data.get("char_win", 0) + 1, total_wins)
            p = z_data.get("next_page", 1)
            phase = f"Chars w.{w}/{total_wins} p.{p}"

        raids_output.append({
            "name": z_data["name"],
            "done": chars_done and diffs_done,
            "phase": phase,
            "pagesScanned": z_data.get("total_pages_scanned", 0),
            "lastPage": z_data.get("last_page", 0),
            "LFR": len(z_data.get("LFR", [])),
            "Normal": len(z_data.get("Normal", [])),
            "Heroic": len(z_data.get("Heroic", [])),
            "Mythic": len(z_data.get("Mythic", [])),
            "totalUnique": len(raid_chars)
        })
        for key in raid_chars:
            if key not in grand_unique:
                grand_unique.add(key)
                _, rest = key.split("-", 1)
                srv, reg = rest.rsplit("-", 1)
                grand_regions[reg] = grand_regions.get(reg, 0) + 1
                label = f"{srv.replace('-', ' ').title()} ({reg})"
                grand_servers[label] = grand_servers.get(label, 0) + 1

    all_chars_done = all(z.get("chars_done", False) for z in state["zones"].values()) and len(state["zones"]) > 0
    all_diffs_done = all(z.get("diffs_done", False) for z in state["zones"].values()) and len(state["zones"]) > 0

    if all_chars_done and all_diffs_done:
        status_label = "Complete"
    elif all_chars_done:
        status_label = "Totals Complete (backfilling difficulties hourly)"
    else:
        status_label = "Pass 1: Scanning Raiders (resumes hourly)"

    output = {
        "window": "Dec 15 – Dec 21, 2026",
        "status": status_label,
        "updatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "raids": raids_output,
        "grandTotalUnique": len(grand_unique),
        "regions": sorted(grand_regions.items(), key=lambda x: x[1], reverse=True),
        "servers": sorted(grand_servers.items(), key=lambda x: x[1], reverse=True)
    }
    with open("raid_data.json", "w") as f:
        json.dump(output, f, indent=2)

state = load_state()

state["zones"] = {
    zid: zdata for zid, zdata in state.get("zones", {}).items()
    if "venomous abyss" in zdata["name"].lower()
    and "(ptr)" not in zdata["name"].lower()
    and "complete raid" not in zdata["name"].lower()
}

# Migrate existing zones cleanly so stuck page >= 26 resets into windowed scanning
for zdata in state["zones"].values():
    if "char_win" not in zdata:
        zdata["char_win"] = 0
        if not zdata.get("chars_done", False):
            zdata["next_page"] = 1
    if "diff_win" not in zdata:
        zdata["diff_win"] = 0
        if not zdata.get("diffs_done", False):
            zdata["diff_page"] = 1
    zdata.setdefault("total_pages_scanned", 0)
    zdata.setdefault("chars_done", False)
    zdata.setdefault("diffs_done", False)

save_state(state)
build_dashboard_json(state)

if all(z.get("chars_done") and z.get("diffs_done") for z in state["zones"].values()) and len(state["zones"]) > 0:
    print("Both Pass 1 (characters) and Pass 2 (difficulties) 100% complete!")
    exit(0)

token = get_token()

zones_q = """
query {
  worldData {
    expansions {
      zones { id name }
    }
  }
}
"""
zones_data = gql_query(token, zones_q)
if "errors" in zones_data:
    print("API paused:", zones_data["errors"])
    exit(0)

for exp in zones_data["data"]["worldData"]["expansions"]:
    for z in exp["zones"]:
        z_lower = z["name"].lower()
        if "(ptr)" in z_lower or "complete raid" in z_lower:
            continue
        if "venomous abyss" in z_lower:
            zid = str(z["id"])
            if zid not in state["zones"]:
                state["zones"][zid] = {
                    "name": z["name"],
                    "char_win": 0,
                    "next_page": 1,
                    "diff_win": 0,
                    "diff_page": 1,
                    "total_pages_scanned": 0,
                    "last_page": 0,
                    "chars_done": False,
                    "diffs_done": False,
                    "done": False,
                    "unique": [],
                    "LFR": [],
                    "Normal": [],
                    "Heroic": [],
                    "Mythic": []
                }

fast_chars_q = """
query($zoneID: Int, $startTime: Float, $endTime: Float, $page: Int) {
  reportData {
    reports(zoneID: $zoneID, startTime: $startTime, endTime: $endTime, page: $page, limit: 100) {
      has_more_pages
      last_page
      data {
        rankedCharacters {
          name
          server { slug region { slug } }
        }
      }
    }
  }
  rateLimitData {
    pointsSpentThisHour
    limitPerHour
  }
}
"""

diff_backfill_q = """
query($zoneID: Int, $startTime: Float, $endTime: Float, $page: Int) {
  reportData {
    reports(zoneID: $zoneID, startTime: $startTime, endTime: $endTime, page: $page, limit: 100) {
      has_more_pages
      last_page
      data {
        rankedCharacters {
          name
          server { slug region { slug } }
        }
        fights(killType: Encounters) {
          difficulty
        }
      }
    }
  }
  rateLimitData {
    pointsSpentThisHour
    limitPerHour
  }
}
"""

hit_limit = False

# PASS 1: Fast scan for unique characters across 12-hour windows (newest to oldest)
for zid, z_data in state["zones"].items():
    if z_data["chars_done"]:
        continue

    raid_unique = set(z_data["unique"])

    while z_data["char_win"] < len(WINDOWS) and not hit_limit:
        win_start, win_end = WINDOWS[z_data["char_win"]]
        page = z_data["next_page"]

        while True:
            res = gql_query(token, fast_chars_q, {
                "zoneID": int(zid),
                "startTime": win_start,
                "endTime": win_end,
                "page": page
            })
            if "errors" in res:
                print("API Error:", res["errors"])
                hit_limit = True
                break

            rep_block = res["data"]["reportData"]["reports"]
            rate = res["data"]["rateLimitData"]
            z_data["last_page"] = rep_block.get("last_page", 0)
            z_data["total_pages_scanned"] = z_data.get("total_pages_scanned", 0) + 1

            for report in rep_block["data"]:
                for char in (report.get("rankedCharacters") or []):
                    srv = char["server"]["slug"]
                    reg = char["server"]["region"]["slug"].upper()
                    raid_unique.add(f"{char['name']}-{srv}-{reg}")

            z_data["unique"] = list(raid_unique)

            if not rep_block["has_more_pages"] or page >= 25:
                z_data["char_win"] += 1
                z_data["next_page"] = 1
                break

            page += 1
            z_data["next_page"] = page

            if rate["pointsSpentThisHour"] > (rate["limitPerHour"] - 150):
                hit_limit = True
                break

            time.sleep(0.25)

    if z_data["char_win"] >= len(WINDOWS):
        z_data["chars_done"] = True

    save_state(state)
    build_dashboard_json(state)
    if hit_limit:
        break

# PASS 2: Backfill difficulties across 12-hour windows (newest to oldest)
if not hit_limit:
    for zid, z_data in state["zones"].items():
        if z_data["diffs_done"]:
            continue

        raid_unique = set(z_data["unique"])
        diff_sets = {d: set(z_data.get(d, [])) for d in ["LFR", "Normal", "Heroic", "Mythic"]}

        while z_data["diff_win"] < len(WINDOWS) and not hit_limit:
            win_start, win_end = WINDOWS[z_data["diff_win"]]
            page = z_data["diff_page"]

            while True:
                res = gql_query(token, diff_backfill_q, {
                    "zoneID": int(zid),
                    "startTime": win_start,
                    "endTime": win_end,
                    "page": page
                })
                if "errors" in res:
                    print("API Error:", res["errors"])
                    hit_limit = True
                    break

                rep_block = res["data"]["reportData"]["reports"]
                rate = res["data"]["rateLimitData"]
                z_data["total_pages_scanned"] = z_data.get("total_pages_scanned", 0) + 1

                for report in rep_block["data"]:
                    chars = report.get("rankedCharacters") or []
                    if not chars:
                        continue
                    report_diffs = {
                        DIFF_MAP[f["difficulty"]]
                        for f in (report.get("fights") or [])
                        if f.get("difficulty") in DIFF_MAP
                    }
                    for char in chars:
                        srv = char["server"]["slug"]
                        reg = char["server"]["region"]["slug"].upper()
                        key = f"{char['name']}-{srv}-{reg}"
                        raid_unique.add(key)
                        for d_name in report_diffs:
                            diff_sets[d_name].add(key)

                z_data["unique"] = list(raid_unique)
                for d in ["LFR", "Normal", "Heroic", "Mythic"]:
                    z_data[d] = list(diff_sets[d])

                if not rep_block["has_more_pages"] or page >= 25:
                    z_data["diff_win"] += 1
                    z_data["diff_page"] = 1
                    break

                page += 1
                z_data["diff_page"] = page

                if rate["pointsSpentThisHour"] > (rate["limitPerHour"] - 250):
                    hit_limit = True
                    break

                time.sleep(0.35)

        if z_data["diff_win"] >= len(WINDOWS):
            z_data["diffs_done"] = True
            z_data["done"] = True

        save_state(state)
        build_dashboard_json(state)
        if hit_limit:
            break

if all(z.get("chars_done") and z.get("diffs_done") for z in state["zones"].values()) and len(state["zones"]) > 0:
    state["completed"] = True
    save_state(state)
    build_dashboard_json(state)
