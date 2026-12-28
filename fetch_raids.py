import os
import json
import time
import urllib.request
import base64
from datetime import datetime, timezone

CLIENT_ID = os.environ["WCL_CLIENT_ID"]
CLIENT_SECRET = os.environ["WCL_CLIENT_SECRET"]

TARGET_KEYWORDS = ["venomous abyss", "kith'ix", "kithix", "sporefall"]
DIFF_MAP = {1: "LFR", 3: "Normal", 4: "Heroic", 5: "Mythic"}

def get_token():
    auth = base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
    req = urllib.request.Request(
        "https://warcraftlogs.com",
        data=b"grant_type=client_credentials",
        headers={"Authorization": f"Basic {auth}"}
    )
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read().decode())["access_token"]

def gql_query(token, query, variables=None):
    payload = json.dumps({"query": query, "variables": variables or {}}).encode()
    req = urllib.request.Request(
        "https://warcraftlogs.com",
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json"
        }
    )
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read().decode())

token = get_token()

# 1. Find the Zone IDs for The Venomous Abyss, Kith'ix, and Sporefall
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
matched_zones = []
for exp in zones_data["data"]["worldData"]["expansions"]:
    for z in exp["zones"]:
        if any(kw in z["name"].lower() for kw in TARGET_KEYWORDS):
            matched_zones.append(z)

end_ms = int(time.time() * 1000)
start_ms = end_ms - (7 * 24 * 60 * 60 * 1000)

reports_q = """
query($zoneID: Int, $startTime: Float, $endTime: Float, $page: Int) {
  reportData {
    reports(zoneID: $zoneID, startTime: $startTime, endTime: $endTime, page: $page, limit: 100) {
      has_more_pages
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

grand_unique = set()
grand_regions = {}
grand_servers = {}
raids_output = []

for z in matched_zones:
    raid_unique = set()
    diff_sets = {"LFR": set(), "Normal": set(), "Heroic": set(), "Mythic": set()}
    page = 1

    print(f"Scanning {z['name']} (Zone ID {z['id']})...")
    while True:
        res = gql_query(token, reports_q, {
            "zoneID": z["id"],
            "startTime": start_ms,
            "endTime": end_ms,
            "page": page
        })
        if "errors" in res:
            print("API Error:", res["errors"])
            break

        rep_block = res["data"]["reportData"]["reports"]
        rate = res["data"]["rateLimitData"]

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

                if key not in grand_unique:
                    grand_unique.add(key)
                    grand_regions[reg] = grand_regions.get(reg, 0) + 1
                    label = f"{srv.replace('-', ' ').title()} ({reg})"
                    grand_servers[label] = grand_servers.get(label, 0) + 1

        if rate["pointsSpentThisHour"] > (rate["limitPerHour"] - 250):
            print("Stopping early to stay under hourly API point limit.")
            break

        if not rep_block["has_more_pages"]:
            break
        page += 1
        time.sleep(0.35)

    raids_output.append({
        "name": z["name"],
        "LFR": len(diff_sets["LFR"]),
        "Normal": len(diff_sets["Normal"]),
        "Heroic": len(diff_sets["Heroic"]),
        "Mythic": len(diff_sets["Mythic"]),
        "totalUnique": len(raid_unique)
    })

output = {
    "updatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
    "days": 7,
    "raids": raids_output,
    "grandTotalUnique": len(grand_unique),
    "regions": sorted(grand_regions.items(), key=lambda x: x[1], reverse=True),
    "servers": sorted(grand_servers.items(), key=lambda x: x[1], reverse=True)
}

with open("raid_data.json", "w") as f:
    json.dump(output, f, indent=2)
