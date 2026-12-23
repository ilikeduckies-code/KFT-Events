import hashlib, json, os, sys, time, requests
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

ORGANIZER_ID = "01a11d4d-6e30-7436-9b8e-c2a2966ebff6"   # Kung Fu Tea Huntington Hills
LAT, LNG = 51.1566, -114.0568
RADIUS_M = 32187
PAGE_SIZE = 20
MAX_PAGES = 15
API = "https://playriftbound.com/api/gql"
HASH = "868030f676276bec926c740aada7129713d4097f6e2dd7c3a0451c4fb43852eb"
TZ = ZoneInfo("America/Edmonton")
STATE_FILE = "state.json"
ONEPIECE_FILE = "onepiece_events.json"   # edited by hand; Bandai does not allow bots to read its event data
ONEPIECE_POST_DAYS = 14   # post to Discord this many days ahead, so a season of events does not flood the channel
SIG_KEYS = ["name", "start", "price", "capacity", "format", "type", "url"]
POST_HOURS = range(9, 21)   # new Discord posts only 9am to 9pm Calgary time; edits and removals notify nobody, so they run any time
MISSES_BEFORE_CANCELLED = 3   # runs hourly, so ~3 hours unlisted before we say "cancelled"

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "KFT-Huntington-Events/1.0"})

def warm_up():
    r = SESSION.get("https://playriftbound.com/en-US/events",
                    params={"lat": LAT, "lng": LNG}, timeout=30)
    print("Warm-up status:", r.status_code, "| cookies received:", list(SESSION.cookies.keys()))

def fetch_page(after=None):
    variables = {
        "sport": "rb",
        "first": PAGE_SIZE,
        "filter": {"rb": {
            "coords": {"latitude": LAT, "longitude": LNG},
            "startDate": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "distanceMeters": RADIUS_M,
        }},
        "sortBy": {"rb": "DATE"},
    }
    if after:
        variables["after"] = after
    extensions = {
        "clientLibrary": {"name": "@apollo/client", "version": "4.1.9"},
        "persistedQuery": {"version": 1, "sha256Hash": HASH},
    }
    r = SESSION.get(
        API,
        params={
            "operationName": "CompeteTournamentSearch",
            "variables": json.dumps(variables, separators=(",", ":")),
            "extensions": json.dumps(extensions, separators=(",", ":")),
        },
        headers={
            "apollo-require-preflight": "true",
            "x-apollo-operation-name": "CompeteTournamentSearch",
            "apollographql-client-name": "kft-events",
            "apollographql-client-version": "1.0",
            "Accept": "application/json",
            "Referer": "https://playriftbound.com/en-US/events",
            "Origin": "https://playriftbound.com",
        },
        timeout=30,
    )
    if r.status_code >= 400:
        print("API refused:", r.status_code,
              "| www-authenticate:", r.headers.get("www-authenticate"),
              "| body:", r.text[:300])
    r.raise_for_status()
    body = r.json()
    if body.get("errors"):
        raise RuntimeError(f"API returned errors: {body['errors']}")
    return body["data"]

def find_connection(obj):
    if isinstance(obj, dict):
        if "edges" in obj:
            return obj
        for v in obj.values():
            found = find_connection(v)
            if found:
                return found
    return None

def pretty(s):
    return s.replace("_", " ").title() if s else None

def parse_utc(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))

def format_price(pricing, fee):
    if isinstance(fee, dict) and fee.get("minorUnits") is not None:
        amount = fee["minorUnits"] / 100
        if amount == 0:
            return "Free"
        cur = fee.get("currency") or ""
        symbol = "$" if cur in ("CAD", "USD") else ""
        return f"{symbol}{amount:,.2f} {cur}".strip()
    if pricing == "FREE":
        return "Free"
    return pretty(pricing) if pricing else None

# ---------- Discord helpers ----------

def call(method, url, **kw):
    r = requests.request(method, url, timeout=30, **kw)
    if r.status_code == 429:
        time.sleep(float(r.json().get("retry_after", 2)) + 0.5)
        r = requests.request(method, url, timeout=30, **kw)
    return r

def send(hook, payload, mid=None):
    """Edit message mid if it exists, otherwise post a new one. Returns the message id."""
    if mid:
        r = call("PATCH", f"{hook}/messages/{mid}", json=payload)
        if r.status_code != 404:
            r.raise_for_status()
            return mid
    r = call("POST", hook, params={"wait": "true"}, json=payload)
    r.raise_for_status()
    return r.json()["id"]

def delete_msg(hook, mid):
    r = call("DELETE", f"{hook}/messages/{mid}")
    if r.status_code not in (200, 204, 404):
        r.raise_for_status()

def event_embed(e):
    fields = [{"name": "When", "value": e["startLocal"], "inline": True},
              {"name": "Price", "value": e["price"] or "See event page", "inline": True}]
    if e.get("capacity"):
        fields.append({"name": "Spots", "value": str(e["capacity"]), "inline": True})
    extra = " | ".join(x for x in [pretty(e.get("type")), pretty(e.get("format"))] if x)
    return {
        "title": e["name"],
        "url": e["url"],
        "description": (extra + "\n" if extra else "") + f"[Details and sign up]({e['url']})",
        "color": 0x2ECC71,
        "fields": fields,
        "footer": {"text": "Kung Fu Tea Huntington Hills"},
    }

def cancelled_embed(name, url):
    return {
        "title": f"{name}",
        "url": url,
        "description": "This event is no longer listed. It may have been cancelled or changed. Check the event page or ask in the channel.",
        "color": 0xE74C3C,
        "footer": {"text": "Kung Fu Tea Huntington Hills"},
    }

def discord_sync(events, state):
    hook = os.environ.get("DISCORD_WEBHOOK")
    if not hook:
        print("No DISCORD_WEBHOOK set; skipping Discord")
        return state
    # Updated in place after every Discord call, so a crash mid-sync still leaves accurate state to save.
    known = state.setdefault("events", {})
    current = {e["id"]: e for e in events}
    now = datetime.now(timezone.utc)
    posted = edited = deleted = cancelled = held = 0

    for eid, e in current.items():
        sig = hashlib.sha256(json.dumps({k: e[k] for k in SIG_KEYS}, sort_keys=True).encode()).hexdigest()
        prev = known.get(eid, {})
        mid = prev.get("message_id")
        keep = {"name": e["name"], "url": e["url"], "start": e["start"]}
        if mid and prev.get("hash") == sig and not prev.get("cancelled"):
            known[eid] = {**keep, "hash": sig, "message_id": mid, "missing": 0}
            continue
        if not mid and now.astimezone(TZ).hour not in POST_HOURS:
            held += 1   # not recorded in state, so the first run after 9am posts it
            continue
        new_mid = send(hook, {"embeds": [event_embed(e)]}, mid)
        posted += 0 if mid and new_mid == mid else 1
        edited += 1 if mid and new_mid == mid else 0
        known[eid] = {**keep, "hash": sig, "message_id": new_mid, "missing": 0}
        time.sleep(1)

    for eid in list(known):
        if eid in current:
            continue
        prev = known[eid]
        mid = prev.get("message_id")
        if parse_utc(prev["start"]) < now:
            if mid:
                delete_msg(hook, mid)
                deleted += 1
                time.sleep(1)
            del known[eid]
            continue
        prev["missing"] = prev.get("missing", 0) + 1
        if prev["missing"] >= MISSES_BEFORE_CANCELLED and not prev.get("cancelled") and mid:
            send(hook, {"embeds": [cancelled_embed(prev["name"], prev["url"])]}, mid)
            prev["cancelled"] = True
            cancelled += 1
            time.sleep(1)

    print(f"Discord: {posted} posted, {edited} edited, {deleted} deleted, {cancelled} marked cancelled, {held} held until 9am")
    return state

# ---------- Sources ----------

def riftbound_events(state):
    warm_up()

    edges, seen, after = [], set(), None
    for _ in range(MAX_PAGES):
        conn = find_connection(fetch_page(after))
        if not conn or not conn["edges"]:
            break
        new = [e for e in conn["edges"] if e["node"]["tournament"]["id"] not in seen]
        if not new:
            break
        for e in new:
            seen.add(e["node"]["tournament"]["id"])
        edges += new
        info = conn.get("pageInfo") or {}
        if info.get("hasNextPage") is False or len(conn["edges"]) < PAGE_SIZE:
            break
        after = info.get("endCursor") or conn["edges"][-1].get("cursor")

    if not edges:
        sys.exit("No events came back from the API; leaving them unchanged.")

    events = []
    for e in edges:
        n = e["node"]
        if n["organizer"]["id"] != ORGANIZER_ID:
            continue
        t = n["tournament"]
        cfg = t.get("config") or {}
        registered = sum(c["count"] for c in t.get("registrantCounts", []) if c["status"] == "REGISTERED")
        price = format_price(t.get("pricing"), t.get("entryFee"))
        events.append({
            "id": t["id"],
            "name": t["name"],
            "start": t["startsAt"],
            "startLocal": parse_utc(t["startsAt"]).astimezone(TZ).strftime("%a %b %d, %-I:%M %p"),
            "price": str(price) if price else None,
            "registered": registered,
            "capacity": cfg.get("participantCapacity"),
            "format": cfg.get("format"),
            "type": cfg.get("tournamentType"),
            "url": f"https://playriftbound.com/en-US/events/{t['id']}",
        })

    upcoming = [v for k, v in state.get("events", {}).items()
                if not k.startswith("op-") and not v.get("cancelled") and parse_utc(v["start"]) > datetime.now(timezone.utc)]
    if not events and upcoming:
        sys.exit(f"API returned {len(edges)} events but none for this store, while {len(upcoming)} "
                 "upcoming ones are on record; likely a filter/API change. Leaving them unchanged.")
    return events

def onepiece_events():
    with open(ONEPIECE_FILE, encoding="utf-8") as f:
        rows = json.load(f)
    if len({r["url"] for r in rows}) != len(rows):
        raise ValueError(f"two events in {ONEPIECE_FILE} have the same url")
    events = []
    for r in rows:
        start = datetime.strptime(r["start"], "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
        events.append({
            "id": "op-" + r["url"].rsplit("/", 1)[1],
            "game": "One Piece",
            "name": r["name"],
            "start": start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "startLocal": start.strftime("%a %b %d, %-I:%M %p"),
            "price": r["price"],
            "capacity": r["capacity"],
            "format": r["format"],
            "type": r["type"],
            "url": r["url"],
        })
    return events

# ---------- Main ----------

try:
    with open(STATE_FILE) as f:
        state = json.load(f)   # a corrupt file must fail loudly, not repost everything
except FileNotFoundError:
    state = {}
with open("events.json") as f:
    previous = json.load(f)

# If one game's source fails, keep its last known events so the other game still updates.
events, failures = [], []
for game, load in (("Riftbound", lambda: riftbound_events(state)), ("One Piece", onepiece_events)):
    try:
        events += load()
    except (Exception, SystemExit) as err:
        failures.append(f"{game}: {err!r}")
        events += [e for e in previous if e.get("game", "Riftbound") == game]

now = datetime.now(timezone.utc)
events = sorted((e for e in events if parse_utc(e["start"]) > now), key=lambda x: x["start"])
with open("events.json", "w") as f:
    json.dump(events, f, indent=2)
print(f"Saved {len(events)} Kung Fu Tea events")

to_post = [e for e in events if e.get("game") != "One Piece" or e["id"] in state.get("events", {})
           or parse_utc(e["start"]) < now + timedelta(days=ONEPIECE_POST_DAYS)]
try:
    discord_sync(to_post, state)
finally:
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)

if failures:
    sys.exit("Kept the last known events for: " + "; ".join(failures))
