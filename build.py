"""Build the penalty dashboard into _site/. Use --update to fetch new games from the NHL API first."""
import array, base64, csv, datetime, gzip, json, shutil, sys, time, urllib.error, urllib.request
from pathlib import Path

ROOT = Path(__file__).parent
API = "https://api-web.nhle.com/v1"
GAME_FIELDS = "id,season,date,type,home,away".split(",")
PEN_FIELDS = "id,event,side,player,drawer,type,code,min,period,time".split(",")

# Current franchise name -> team codes it has used (relocations and renames combined)
FRANCHISES = {
 "Anaheim Ducks":"ANA", "Arizona Coyotes (inactive)":"WIN PHX ARI", "Boston Bruins":"BOS", "Brooklyn Americans (defunct)":"NYA BRK",
 "Buffalo Sabres":"BUF", "Calgary Flames":"AFM CGY", "Carolina Hurricanes":"HFD CAR", "Chicago Blackhawks":"CHI",
 "Cleveland Barons (defunct)":"OAK CGS CLE", "Colorado Avalanche":"QUE COL", "Columbus Blue Jackets":"CBJ", "Dallas Stars":"MNS DAL",
 "Detroit Red Wings":"DCG DFL DET", "Edmonton Oilers":"EDM", "Florida Panthers":"FLA", "Hamilton Tigers (defunct)":"QBD HAM",
 "Los Angeles Kings":"LAK", "Minnesota Wild":"MIN", "Montréal Canadiens":"MTL", "Montreal Maroons (defunct)":"MMR",
 "Montreal Wanderers (defunct)":"MWN", "Nashville Predators":"NSH", "New Jersey Devils":"KCS CLR NJD", "New York Islanders":"NYI",
 "New York Rangers":"NYR", "Ottawa Senators":"OTT", "Ottawa Senators / St. Louis Eagles (original)":"SEN SLE",
 "Philadelphia Flyers":"PHI", "Pittsburgh Penguins":"PIT", "Pittsburgh Pirates / Philadelphia Quakers (defunct)":"PIR QUA",
 "San Jose Sharks":"SJS", "Seattle Kraken":"SEA", "St. Louis Blues":"STL", "Tampa Bay Lightning":"TBL",
 "Toronto Maple Leafs":"TAN TSP TOR", "Utah Mammoth":"UTA", "Vancouver Canucks":"VAN", "Vegas Golden Knights":"VGK",
 "Washington Capitals":"WSH", "Winnipeg Jets":"ATL WPG",
 # Non-NHL clubs that met NHL teams in early Stanley Cup Finals
 "Calgary Tigers (non-NHL)":"CAT", "Edmonton Eskimos (non-NHL)":"EDE", "Seattle Metropolitans (non-NHL)":"SMT",
 "Vancouver Millionaires / Maroons (non-NHL)":"VMI VMA", "Victoria Cougars (non-NHL)":"VIC",
}
CODE = {c: name for name, codes in FRANCHISES.items() for c in codes.split()}

def get(url):
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "nhl-dashboard"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or attempt == 3:
                raise
            time.sleep(5 * (attempt + 1))

def old_logos():
    """Newest logo for each franchise that the NHL has a season-specific file for.
    A failure here only costs the old logos; the rest of the dashboard still builds."""
    try:
        teams = get("https://api.nhle.com/stats/rest/en/team?include=logos")["data"]
        by_code = {}
        for t in teams:
            light = [l for l in t.get("logos") or [] if l.get("background") == "light"]
            if light:
                by_code[t["triCode"]] = max(light, key=lambda l: l["endSeason"])["secureUrl"]
        found = {}
        for name, codes in FRANCHISES.items():
            # Latest code first, e.g. SLE before SEN
            for code in reversed(codes.split()):
                if code in by_code:
                    found[name] = by_code[code]
                    break
        print(f"Found logos for {len(found)} of {len(FRANCHISES)} franchises")
        return found
    except Exception as e:
        print(f"::warning::Couldn't load the NHL logo list: {e}")
        return {}

def read(pattern):
    rows = []
    for path in sorted(ROOT.glob(pattern)):
        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "rt", newline="", encoding="utf-8") as f:
            rows.extend(csv.DictReader(f))
    return rows

def write(path, fields, rows):
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fields, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)

def parse_penalties(game_id, data):
    """Same rules as the Google Apps Script importer."""
    text = lambda v: v.get("default", "") if isinstance(v, dict) else (v or "")
    names = {p["playerId"]: f'{text(p.get("firstName"))} {text(p.get("lastName"))}'.strip() for p in data.get("rosterSpots", [])}
    out = []
    for play in data.get("plays", []):
        if play.get("typeDescKey") != "penalty":
            continue
        d, pd = play.get("details", {}), play.get("periodDescriptor", {})
        out.append({"id": game_id, "event": play.get("eventId", ""),
            "side": "H" if d.get("eventOwnerTeamId") == data["homeTeam"]["id"] else "A",
            "player": names.get(d.get("committedByPlayerId"), ""), "drawer": names.get(d.get("drawnByPlayerId"), ""),
            "type": d.get("descKey") or d.get("typeCode") or "Unknown", "code": d.get("typeCode", ""),
            "min": d.get("duration", 0), "period": pd.get("number", 0), "time": play.get("timeInPeriod", "")})
    return out

def finished_games(year, teams):
    """Every finished regular season and playoff game of one season."""
    found = {}
    for team in sorted(teams):
        try:
            data = get(f"{API}/club-schedule-season/{team}/{year}{year+1}")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                continue
            raise
        for g in data.get("games", []):
            if g.get("gameType") in (2, 3) and g.get("gameState") in ("OFF", "FINAL"):
                found[str(g["id"])] = {"id": str(g["id"]), "season": str(year), "date": g["gameDate"], "type": str(g["gameType"]),
                    "home": g["homeTeam"]["abbrev"], "away": g["awayTeam"]["abbrev"]}
        time.sleep(0.3)
    return found

def update():
    today = datetime.date.today()
    start = today.year if today.month >= 9 else today.year - 1
    stored = read("games-*.csv*")
    have = {g["id"] for g in stored}
    teams = {t for g in stored if int(g["season"]) >= start - 1 for t in (g["home"], g["away"])}
    recent = str(today - datetime.timedelta(days=3))
    for year in (start - 1, start):
        # Fetch games we don't have, plus the last few days in case the NHL corrected them
        todo = [g for g in finished_games(year, teams).values() if g["id"] not in have or g["date"] >= recent]
        if not todo:
            continue
        games_path, pens_path = ROOT / f"games-{year}.csv", ROOT / f"penalties-{year}.csv"
        games = {g["id"]: g for g in read(games_path.name)}
        pens = {}
        for row in read(pens_path.name):
            pens.setdefault(row["id"], []).append(row)
        added = 0
        for g in todo:
            try:
                data = get(f"{API}/gamecenter/{g['id']}/play-by-play")
            except urllib.error.HTTPError as e:
                print(f"::warning::No play-by-play for game {g['id']} (HTTP {e.code})")
                continue
            if not data.get("plays"):
                continue  # not published yet; try again next run
            games[g["id"]] = g
            pens[g["id"]] = parse_penalties(g["id"], data)
            added += 1
            time.sleep(0.2)
        print(f"{year}: fetched {added} games")
        write(games_path, GAME_FIELDS, sorted(games.values(), key=lambda g: (g["date"], g["id"])))
        write(pens_path, PEN_FIELDS, [r for k in sorted(pens) for r in pens[k]])

def build(standalone=False):
    games = sorted({g["id"]: g for g in read("games-*.csv*")}.values(), key=lambda g: (g["date"], g["id"]))
    game_index = {g["id"]: i for i, g in enumerate(games)}
    pens = [r for r in read("penalties-*.csv*") if r["id"] in game_index]
    pens.sort(key=lambda r: game_index[r["id"]])
    # Old games often record every penalty at 0:00, which means the time is unknown
    timed = {r["id"] for r in pens if r["time"] != "0:00"}

    names = sorted({CODE.get(t, t) for g in games for t in (g["home"], g["away"])})
    team_ix = {n: i for i, n in enumerate(names)}
    players, types, codes = {"": 0}, {}, {}
    ix = lambda table, key: table.setdefault(key, len(table))
    cols = {k: array.array(t) for k, t in (("game", "I"), ("sec", "H"), ("player", "H"), ("drawer", "H"),
            ("period", "B"), ("side", "B"), ("type", "B"), ("code", "B"), ("min", "B"))}
    for r in pens:
        period = int(float(r["period"] or 0))
        try:
            m, s = r["time"].split(":")
            sec = (period - 1) * 1200 + int(m) * 60 + int(s) if r["id"] in timed and period else 65535
        except ValueError:
            sec = 65535
        for key, value in (("game", game_index[r["id"]]), ("sec", min(sec, 65535)), ("player", ix(players, r["player"])),
                ("drawer", ix(players, r["drawer"])), ("period", period), ("side", 0 if r["side"] == "H" else 1),
                ("type", ix(types, r["type"])), ("code", ix(codes, r["code"])), ("min", int(float(r["min"] or 0)))):
            cols[key].append(value)
    meta = {"n": len(pens), "teams": names, "logos": old_logos(), "players": list(players), "types": list(types),
        "codes": list(codes), "updated": games[-1]["date"], "games": [
        [int(g["season"]), int(g["type"]), g["date"], team_ix[CODE.get(g["home"], g["home"])], team_ix[CODE.get(g["away"], g["away"])]]
        for g in games]}
    if sys.byteorder == "big":
        for c in cols.values():
            c.byteswap()
    blob = gzip.compress(b"".join(c.tobytes() for c in cols.values()), 6, mtime=0)
    meta_blob = gzip.compress(json.dumps(meta, separators=(",", ":")).encode(), 6, mtime=0)

    out = ROOT / "_site"
    out.mkdir(exist_ok=True)
    (out / "data.bin.gz").write_bytes(blob)
    (out / "meta.json.gz").write_bytes(meta_blob)
    shutil.copy(ROOT / "template.html", out / "index.html")
    if standalone:
        inline = "<script>window.INLINE=" + json.dumps({"data.bin.gz": base64.b64encode(blob).decode(),
            "meta.json.gz": base64.b64encode(meta_blob).decode()}) + "</script>"
        html = (ROOT / "template.html").read_text(encoding="utf-8")
        (out / "preview.html").write_text(html.replace("<!--INLINE-->", inline), encoding="utf-8")
    print(f"{len(games)} games and {len(pens)} penalties through {meta['updated']}")

if __name__ == "__main__":
    if "--update" in sys.argv:
        update()
    build("--standalone" in sys.argv)
