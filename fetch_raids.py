import os
import json
import time
import urllib.request
import urllib.error
import base64
from datetime import datetime, timezone, timedelta

CLIENT_ID = os.environ["WCL_CLIENT_ID"]
CLIENT_SECRET = os.environ["WCL_CLIENT_SECRET"]

BASE_HOST = "https://www." + "warcraftlogs.com"
TOKEN_URL = BASE_HOST + "/oauth/token"
API_URL = BASE_HOST + "/api/v2/client"

DIFF_MAP = {1: "LFR", 3: "Normal", 4: "Heroic", 5: "Mythic"}
# Aligned to Tuesday 15:00 UTC (NA Retail weekly reset)
EPOCH_START = datetime(2026, 12, 15, 15, 0, 0, tzinfo=timezone.utc)
CHUNK_MS = 12 * 60 * 60 * 1000       # Start with 12-hour windows
MIN_CHUNK_MS = 15 * 60 * 1000        # Safety floor: 15 minutes (12h -> 6h -> 3h -> 1.5h -> 45m -> 22.5m)
GRACE_PERIOD_HOURS = 47              # Locks Thursday at 14:00 UTC (7:00 AM MST / Phoenix time)
DATA_DIR = "data"
STATE_DIR = "state"
LEGACY_STATE = "scan_state.json"

os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(STATE_DIR, exist_ok=True)

def build_week_windows(start_ms, end_ms):
    windows = []
    cur = start_ms
    while cur < end_ms:
        nxt = min(cur + CHUNK_MS - 1, end_ms)
        windows.append([cur, nxt])
        cur += CHUNK_MS
    return windows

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
def get_all_weeks():
    now = datetime.now(timezone.utc)
    weeks = []
    cur = EPOCH_START
    while cur <= now:
        w_end = cur + timedelta(days=7) - timedelta(seconds=1)
        is_past = now > (w_end + timedelta(hours=GRACE_PERIOD_HOURS))
        start_ms = int(cur.timestamp() * 1000)
        end_ms = int(w_end.timestamp() * 1000)
        label = f"{cur.strftime('%b %d')} – {(cur + timedelta(days=6)).strftime('%b %d, %Y')}"
        weeks.append({
            "id": cur.strftime("%Y-%m-%d"),
            "label": label,
            "start_dt": cur,
            "end_dt": cur + timedelta(days=6),
            "start_ms": start_ms,
            "end_ms": end_ms,
            "is_past": is_past
        })
        cur += timedelta(days=7)
    return weeks

def normalize_zone_state(zdata, week):
    if "char_windows" not in zdata:
        zdata["char_windows"] = build_week_windows(week["start_ms"], week["end_ms"])
        if zdata.get("chars_done"):
            zdata["char_win"] = len(zdata["char_windows"])
        else:
            zdata["char_win"] = 0
            zdata["next_page"] = 1
    if "diff_windows" not in zdata:
        zdata["diff_windows"] = build_week_windows(week["start_ms"], week["end_ms"])
        if zdata.get("diffs_done"):
            zdata["diff_win"] = len(zdata["diff_windows"])
        else:
            zdata["diff_win"] = 0
            zdata["diff_page"] = 1
    zdata.setdefault("next_page", 1)
    zdata.setdefault("diff_page", 1)
    zdata.setdefault("total_pages_scanned", 0)
    zdata.setdefault("last_page", 0)
    zdata.setdefault("chars_done", False)
    zdata.setdefault("diffs_done", False)
    zdata.setdefault("truncated", False)
    zdata.setdefault("done", zdata["chars_done"] and zdata["diffs_done"])
    zdata.setdefault("unique", list())
    for d in ["LFR", "Normal", "Heroic", "Mythic"]:
        zdata.setdefault(d, list())

def migrate_legacy_state():
    first_state_path = os.path.join(STATE_DIR, "2026-12-15.json")
    if os.path.exists(LEGACY_STATE) and not os.path.exists(first_state_path):
        with open(LEGACY_STATE, "r") as f:
            old = json.load(f)
        w_start = int(EPOCH_START.timestamp() * 1000)
        w_end = int((EPOCH_START + timedelta(days=7) - timedelta(seconds=1)).timestamp() * 1000)
        dummy_week = {"start_ms": w_start, "end_ms": w_end}

        clean_zones = {}
        for zid, zdata in old.get("zones", {}).items():
            z_lower = zdata["name"].lower()
            if "venomous abyss" in z_lower and "(ptr)" not in z_lower and "complete raid" not in z_lower:
                normalize_zone_state(zdata, dummy_week)
                if not zdata.get("chars_done", False):
                    zdata["char_win"] = 0
                    zdata["next_page"] = 1
                if not zdata.get("diffs_done", False):
                    zdata["diff_win"] = 0
                    zdata["diff_page"] = 1
                clean_zones[zid] = zdata

        if clean_zones:
            chars_all_done = all(z.get("chars_done") for z in clean_zones.values())
            diffs_all_done = all(z.get("diffs_done") for z in clean_zones.values())
            with open(first_state_path, "w") as f:
                json.dump({
                    "chars_completed": chars_all_done,
                    "completed": chars_all_done and diffs_all_done,
                    "backfill_v2_done": False,
                    "zones": clean_zones
                }, f)
def write_week_dashboard(week, w_state, now_ms):
    grand_unique = set()
    grand_regions = {}
    grand_servers = {}
    raids_output = []

    for z_id, z_data in w_state["zones"].items():
        raid_chars = set(z_data["unique"])
        c_done = z_data.get("chars_done", False)
        d_done = z_data.get("diffs_done", False)
        c_total = len(z_data.get("char_windows", [])) or 14
        d_total = len(z_data.get("diff_windows", [])) or 14

        if c_done and d_done:
            phase = "Done"
        elif c_done:
            w = min(z_data.get("diff_win", 0) + 1, d_total)
            p = z_data.get("diff_page", 1)
            phase = f"Diffs w.{w}/{d_total} p.{p}"
        else:
            w = min(z_data.get("char_win", 0) + 1, c_total)
            p = z_data.get("next_page", 1)
            phase = f"Chars w.{w}/{c_total} p.{p}"

        raids_output.append({
            "name": z_data["name"],
            "done": c_done and d_done,
            "charsDone": c_done,
            "diffsDone": d_done,
            "truncated": z_data.get("truncated", False),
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

    if w_state.get("completed") and w_state.get("backfill_v2_done"):
        status_text = "Complete"
    elif week["is_past"] and not w_state.get("backfill_v2_done"):
        status_text = "Final Audit (verifying 15m split & late uploads)"
    elif not week["is_past"] and now_ms > week["end_ms"]:
        status_text = "Grace Period (catching late uploads hourly)"
    elif not week["is_past"]:
        status_text = "Active Week (updates hourly)"
    elif w_state.get("chars_completed"):
        status_text = "Totals Complete (backfilling difficulties hourly)"
    else:
        status_text = "Pass 1: Scanning Raiders (resumes hourly)"

    output = {
        "weekId": week["id"],
        "window": week["label"],
        "status": status_text,
        "updatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "raids": raids_output,
        "grandTotalUnique": len(grand_unique),
        "regions": sorted(grand_regions.items(), key=lambda x: x[1], reverse=True),
        "servers": sorted(grand_servers.items(), key=lambda x: x[1], reverse=True)
    }
    with open(os.path.join(DATA_DIR, f"{week['id']}.json"), "w") as f:
        json.dump(output, f, indent=2)

def rebuild_all_existing(weeks, now_ms):
    weeks_index = []
    for w in reversed(weeks):
        s_path = os.path.join(STATE_DIR, f"{w['id']}.json")
        done = False
        raids_names = []
        if os.path.exists(s_path):
            with open(s_path, "r") as f:
                st = json.load(f)
            for zdata in st.get("zones", {}).values():
                normalize_zone_state(zdata, w)
            done = st.get("completed", False) and st.get("backfill_v2_done", False)
            raids_names = [z["name"] for z in st.get("zones", {}).values()]
            write_week_dashboard(w, st, now_ms)
        entry = {
            "id": w["id"],
            "label": w["label"],
            "completed": done,
            "isCurrent": not w["is_past"],
            "raids": raids_names
        }
        weeks_index.append(entry)
    with open(os.path.join(DATA_DIR, "weeks.json"), "w") as f:
        json.dump(weeks_index, f, indent=2)

migrate_legacy_state()
weeks = get_all_weeks()
now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

token = get_token()

zones_q = """
query {
  worldData {
    expansions {
      name
      zones { id name }
    }
  }
}
"""
zones_data = gql_query(token, zones_q)
if "errors" in zones_data:
    print("API paused:", zones_data["errors"])
    exit(0)

# Strictly match ONLY "The Venomous Abyss" (excluding PTR / Complete Raid variants)
venomous_abyss_zones = []
for exp in zones_data["data"]["worldData"]["expansions"]:
    for z in exp["zones"]:
        z_lower = z["name"].lower()
        if "venomous abyss" in z_lower and "(ptr)" not in z_lower and "complete raid" not in z_lower:
            venomous_abyss_zones.append(z)

valid_zone_ids = {str(z["id"]) for z in venomous_abyss_zones}

def purge_other_raids(weeks_list):
    for w in weeks_list:
        s_path = os.path.join(STATE_DIR, f"{w['id']}.json")
        if not os.path.exists(s_path):
            continue
        with open(s_path, "r") as f:
            st = json.load(f)

        zones = st.get("zones", {})
        cleaned = {
            zid: zdata for zid, zdata in zones.items()
            if zid in valid_zone_ids
        }

        if len(cleaned) != len(zones):
            st["zones"] = cleaned
            st["chars_completed"] = bool(cleaned) and all(z.get("chars_done") for z in cleaned.values())
            st["completed"] = bool(cleaned) and all(z.get("chars_done") and z.get("diffs_done") for z in cleaned.values())
            with open(s_path, "w") as f:
                json.dump(st, f)

purge_other_raids(weeks)
rebuild_all_existing(weeks, now_ms)

def get_zones_for_week(week):
    return venomous_abyss_zones

def ensure_week_state(week):
    s_path = os.path.join(STATE_DIR, f"{week['id']}.json")
    if os.path.exists(s_path):
        with open(s_path, "r") as f:
            w_state = json.load(f)
    else:
        w_state = {
            "chars_completed": False,
            "completed": False,
            "backfill_v2_done": not week["is_past"],
            "zones": dict()
        }

    w_state.setdefault("chars_completed", w_state.get("completed", False))
    w_state.setdefault("backfill_v2_done", False)

    if not w_state["zones"]:
        for z in get_zones_for_week(week):
            w_state["zones"][str(z["id"])] = {
                "name": z["name"],
                "char_windows": build_week_windows(week["start_ms"], week["end_ms"]),
                "char_win": 0,
                "next_page": 1,
                "diff_windows": build_week_windows(week["start_ms"], week["end_ms"]),
                "diff_win": 0,
                "diff_page": 1,
                "total_pages_scanned": 0,
                "last_page": 0,
                "chars_done": False,
                "diffs_done": False,
                "truncated": False,
                "done": False,
                "unique": list(),
                "LFR": list(),
                "Normal": list(),
                "Heroic": list(),
                "Mythic": list()
            }

    for z_data in w_state["zones"].values():
        normalize_zone_state(z_data, week)

    # One-time audit trigger: if an older past week hasn't been verified under v2 (15m floor + 15:00 UTC),
    # reset its window cursors (while keeping all saved character sets) so it re-verifies once and locks.
    if week["is_past"] and not w_state.get("backfill_v2_done", False) and not w_state.get("v2_audit_queued", False):
        w_state["chars_completed"] = False
        w_state["completed"] = False
        w_state["v2_audit_queued"] = True
        for z_data in w_state["zones"].values():
            z_data["char_windows"] = build_week_windows(week["start_ms"], week["end_ms"])
            z_data["char_win"] = 0
            z_data["next_page"] = 1
            z_data["chars_done"] = False

            z_data["diff_windows"] = build_week_windows(week["start_ms"], week["end_ms"])
            z_data["diff_win"] = 0
            z_data["diff_page"] = 1
            z_data["diffs_done"] = False
            z_data["truncated"] = False
            z_data["done"] = False
        with open(s_path, "w") as f:
            json.dump(w_state, f)

    return s_path, w_state
def split_window_in_place(windows_list, idx):
    win_start, win_end = windows_list[idx]
    span = win_end - win_start
    if span <= MIN_CHUNK_MS:
        return False
    mid = win_start + (span // 2)
    windows_list[idx:idx + 1] = [[win_start, mid], [mid + 1, win_end]]
    return True

def get_rewind_index(wins, week, current_now_ms):
    if current_now_ms > week["end_ms"]:
        # Week ended, but still inside the 47h grace period: re-check the final 47h of the raid week
        grace_cutoff = week["end_ms"] - (GRACE_PERIOD_HOURS * 60 * 60 * 1000)
        return next(
            (i for i, (ws, we) in enumerate(wins) if we >= grace_cutoff),
            0
        )
    # Active week: rewind to the currently live time window
    return next(
        (i for i, (ws, we) in enumerate(wins) if ws <= current_now_ms <= we),
        len(wins) - 1
    )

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

# PASS 1: Scan unique characters oldest week -> newest week with cascading auto-split
for week in weeks:
    s_path, w_state = ensure_week_state(week)

    if not week["is_past"]:
        w_state["chars_completed"] = False
        w_state["completed"] = False
        for z_data in w_state["zones"].values():
            wins = z_data["char_windows"]
            target_idx = get_rewind_index(wins, week, now_ms)
            z_data["chars_done"] = False
            if z_data["char_win"] > target_idx:
                z_data["char_win"] = target_idx
                z_data["next_page"] = 1

    if w_state["chars_completed"]:
        continue

    for zid, z_data in w_state["zones"].items():
        if z_data["chars_done"]:
            continue

        raid_unique = set(z_data["unique"])
        wins = z_data["char_windows"]

        while z_data["char_win"] < len(wins) and not hit_limit:
            idx = z_data["char_win"]
            win_start, win_end = wins[idx]
            if win_start > now_ms:
                break

            page = z_data["next_page"]
            reached_live_edge = False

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
                    chars_list = report.get("rankedCharacters") or list()
                    for char in chars_list:
                        srv = char["server"]["slug"]
                        reg = char["server"]["region"]["slug"].upper()
                        raid_unique.add(f"{char['name']}-{srv}-{reg}")

                z_data["unique"] = list(raid_unique)

                if page >= 25 and rep_block["has_more_pages"]:
                    if split_window_in_place(wins, idx):
                        z_data["next_page"] = 1
                        break
                    else:
                        print(f"WARNING: Chars window {win_start}-{win_end} hit MIN_CHUNK_MS at page 25!")
                        z_data["truncated"] = True

                if not rep_block["has_more_pages"] or page >= 25:
                    if win_end < now_ms:
                        z_data["char_win"] += 1
                        z_data["next_page"] = 1
                    else:
                        z_data["next_page"] = 1
                        reached_live_edge = True
                    break

                page += 1
                z_data["next_page"] = page

                if rate["pointsSpentThisHour"] > (rate["limitPerHour"] - 150):
                    hit_limit = True
                    break

                time.sleep(0.25)

            if reached_live_edge:
                break

        if z_data["char_win"] >= len(wins):
            z_data["chars_done"] = True

        with open(s_path, "w") as f:
            json.dump(w_state, f)
        write_week_dashboard(week, w_state, now_ms)
        if hit_limit:
            break

    if all(z["chars_done"] for z in w_state["zones"].values()) and len(w_state["zones"]) > 0 and week["is_past"]:
        w_state["chars_completed"] = True
        with open(s_path, "w") as f:
            json.dump(w_state, f)
        write_week_dashboard(week, w_state, now_ms)

    if hit_limit:
        break
# PASS 2: Backfill difficulties oldest week -> newest week with cascading auto-split
if not hit_limit:
    for week in weeks:
        s_path, w_state = ensure_week_state(week)

        if not week["is_past"]:
            for z_data in w_state["zones"].values():
                wins = z_data["diff_windows"]
                target_idx = get_rewind_index(wins, week, now_ms)
                z_data["diffs_done"] = False
                if z_data["diff_win"] > target_idx:
                    z_data["diff_win"] = target_idx
                    z_data["diff_page"] = 1

        if w_state.get("completed"):
            continue

        for zid, z_data in w_state["zones"].items():
            if z_data["diffs_done"]:
                continue

            raid_unique = set(z_data["unique"])
            diff_sets = {d: set(z_data.get(d, list())) for d in ["LFR", "Normal", "Heroic", "Mythic"]}
            wins = z_data["diff_windows"]

            while z_data["diff_win"] < len(wins) and not hit_limit:
                idx = z_data["diff_win"]
                win_start, win_end = wins[idx]
                if win_start > now_ms:
                    break

                page = z_data["diff_page"]
                reached_live_edge = False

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
                        chars = report.get("rankedCharacters") or list()
                        if not chars:
                            continue
                        fights_list = report.get("fights") or list()
                        report_diffs = set()
                        for f in fights_list:
                            d_id = f.get("difficulty")
                            if d_id in DIFF_MAP:
                                report_diffs.add(DIFF_MAP[d_id])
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

                    if page >= 25 and rep_block["has_more_pages"]:
                        if split_window_in_place(wins, idx):
                            z_data["diff_page"] = 1
                            break
                        else:
                            print(f"WARNING: Diffs window {win_start}-{win_end} hit MIN_CHUNK_MS at page 25!")
                            z_data["truncated"] = True

                    if not rep_block["has_more_pages"] or page >= 25:
                        if win_end < now_ms:
                            z_data["diff_win"] += 1
                            z_data["diff_page"] = 1
                        else:
                            z_data["diff_page"] = 1
                            reached_live_edge = True
                        break

                    page += 1
                    z_data["diff_page"] = page

                    if rate["pointsSpentThisHour"] > (rate["limitPerHour"] - 250):
                        hit_limit = True
                        break

                    time.sleep(0.35)

                if reached_live_edge:
                    break

            if z_data["diff_win"] >= len(wins):
                z_data["diffs_done"] = True
                z_data["done"] = True

            with open(s_path, "w") as f:
                json.dump(w_state, f)
            write_week_dashboard(week, w_state, now_ms)
            if hit_limit:
                break

        if all(z["chars_done"] and z["diffs_done"] for z in w_state["zones"].values()) and len(w_state["zones"]) > 0 and week["is_past"]:
            w_state["completed"] = True
            w_state["backfill_v2_done"] = True
            with open(s_path, "w") as f:
                json.dump(w_state, f)
            write_week_dashboard(week, w_state, now_ms)

        if hit_limit:
            break

# Rebuild master weeks.json index after run
rebuild_all_existing(weeks, now_ms)
