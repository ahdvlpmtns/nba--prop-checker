"""Independent NBA regular-season feed. No ESPN IDs or provider credentials in snapshots."""
import base64
import gzip
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
import threading
import time
from collections import defaultdict
from datetime import datetime, timezone

import pandas as pd
import requests

_guard = threading.Lock()
_cache = {}
_worker = None
_rows = {}


def utcnow():
    return datetime.now(timezone.utc)


def store_settings():
    url = os.getenv("SUPABASE_URL", "").rstrip("/")
    key = os.getenv("SUPABASE_SERVICE_ROLE_KEY")
    if url.startswith("https://") and key:
        return url + "/rest/v1/propiq_feed_cache", {"apikey": key, "Authorization": "Bearer " + key}


def cached_rows(key, ttl, fetch, now):
    """Cache public data only. A cache miss never extends the original fetch time."""
    settings = store_settings()
    if settings:
        url, headers = settings
        try:
            resp = requests.get(url, params={"cache_key": "eq." + key, "select": "fetched_at,payload",
                                "fetched_at": "gt." + (now - pd.Timedelta(seconds=ttl)).isoformat()},
                                headers=headers, timeout=4)
            resp.raise_for_status()
            for item in resp.json():
                stamp = pd.Timestamp(item["fetched_at"])
                if 0 <= (now - stamp).total_seconds() < ttl:
                    rows = json.loads(gzip.decompress(base64.b64decode(item["payload"])))
                    if rows and isinstance(rows, list):
                        return rows, stamp.isoformat(), "Supabase"
        except (requests.RequestException, ValueError, OSError, KeyError, TypeError):
            pass
    frame = fetch()
    if frame.empty:
        raise ValueError(f"{key}: no records")
    raw = frame.to_json(orient="records").encode()
    source = "live"
    if settings:
        try:
            resp = requests.post(url, headers={**headers, "Prefer": "resolution=merge-duplicates"},
                                 json={"cache_key": key, "fetched_at": now.isoformat(),
                                       "payload": base64.b64encode(gzip.compress(raw, compresslevel=2)).decode()},
                                 timeout=6)
            resp.raise_for_status()
            source = "live, persisted"
        except requests.RequestException:
            source = "live, cache write failed"
    return json.loads(raw), now.isoformat(), source


def team_id(value):
    if not str(value).isdigit() or int(value) <= 0:
        raise ValueError("Invalid NBA identity")
    return "nba:" + str(value)


def make_directory(schedule, roster, season, now):
    teams, games, seen = {}, [], set()
    for row in schedule:
        gid = str(row["gameId"])
        if not gid.startswith("002") or len(gid) != 10 or not gid.isdigit():
            continue
        if gid[3:5] != str(season - 1)[-2:]:
            raise ValueError("NBA schedule season mismatch")
        if gid in seen:
            raise ValueError("Duplicate NBA event")
        seen.add(gid)
        ids = []
        for prefix in ("homeTeam_", "awayTeam_"):
            if not row.get(prefix + "teamId"):
                break
            tid = team_id(row[prefix + "teamId"])
            code = row[prefix + "teamTricode"]
            if not code or teams.setdefault(tid, code) != code:
                raise ValueError("Ambiguous NBA team")
            ids.append(tid)
        if len(set(ids)) != 2 or str(row["gameStatus"]) != "1" or row.get("postponedStatus") not in (0, "0", None, False, "N"):
            continue
        if any(k in str(row.get("gameStatusText")).lower() for k in ("postpon", "delay", "cancel", "suspend", "tbd")):
            continue
        start = pd.to_datetime(row["gameDateTimeUTC"], utc=True, errors="coerce")
        if not now < start <= now + pd.Timedelta(days=15):
            continue
        for i, venue in enumerate(("home", "away")):
            tid, opp = ids[i], ids[1-i]
            prefix = venue + "Team_"
            city, name = row.get(prefix+"teamCity") or "", row.get(prefix+"teamName") or ""
            aliases = {"GSW":"GS", "NYK":"NY", "NOP":"NO", "SAS":"SA", "UTA":"UTAH", "WAS":"WSH"}
            games.append(dict(sport="NBA", provider="NBA.com", game_id="nba:"+gid, team_id=tid,
                              opponent_id=opp, team=teams[tid], opponent=teams[opp], kickoff=start.isoformat(),
                              season=season, phase=2, venue=venue, game_name=f"{teams[ids[1]]} @ {teams[ids[0]]}",
                              team_aliases=[teams[tid], aliases.get(teams[tid], ""), name, city+" "+name]))
    by_id = defaultdict(list)
    for row in roster:
        if str(row.get("ROSTER_STATUS")) != "1" or not row.get("TEAM_ID"):
            continue
        tid = team_id(row["TEAM_ID"])
        if tid not in teams or teams[tid] != row["TEAM_ABBREVIATION"]:
            continue
        pid = team_id(row["PERSON_ID"])
        name = " ".join(filter(None, [row.get("PLAYER_FIRST_NAME"), row.get("PLAYER_LAST_NAME")]))
        if name:
            # The legacy field name is shared by player matching, replay and settlement.
            by_id[pid].append(dict(name=name, label=f"{name} ({teams[tid]})", espn_id=pid, team_id=tid,
                                   team=teams[tid], image="", injuries=[], roster_status="active", provider="NBA.com"))
    players = [group[0] for group in by_id.values() if len(group) == 1]
    if not players or not games:
        raise ValueError("No verified NBA.com player pool or upcoming regular-season schedule")
    return {"players": players, "games": sorted(games, key=lambda g: g["kickoff"]), "warnings": [],
            "schedule_audit": [], "roster_audit": [], "provider": "NBA.com"}


def history(team_rows, player_rows, season, now):
    pairs, teams, logs = defaultdict(list), defaultdict(list), defaultdict(list)
    prefix = "002" + str(season - 1)[-2:]
    for row in team_rows:
        gid = str(row["GAME_ID"])
        if gid.startswith(prefix) and row["WL"] in ("W", "L"):
            pairs[gid].append(row)
    matches = {}
    for gid, pair in pairs.items():
        if len(pair) != 2 or {t["WL"] for t in pair} != {"W","L"} or pair[0]["TEAM_ID"] == pair[1]["TEAM_ID"]:
            continue
        date = pd.Timestamp(pair[0]["GAME_DATE"], tz="America/New_York").tz_convert("UTC")
        if date >= now or pair[1]["GAME_DATE"] != pair[0]["GAME_DATE"]:
            continue
        poss = sum(t["FGA"] + .44*t["FTA"] - t["OREB"] + t["TOV"] for t in pair)/2
        if poss <= 40 or any(t["MIN"] < 235 for t in pair):
            continue
        for t, other in (pair, pair[::-1]):
            tid = team_id(t["TEAM_ID"])
            event = dict(event_id="nba:"+gid, team_id=tid, opponent_id=team_id(other["TEAM_ID"]),
                         date=date, season=season, phase=2, venue="away" if "@" in t["MATCHUP"] else "home")
            matches[gid, tid] = event
            teams[tid].append(dict(**event, pace=poss*240/t["MIN"], def_rating=100*other["PTS"]/poss,
                                   points_allowed=other["PTS"], points=t["PTS"],
                                   allowed_makes=[(other.get("FGM"), other.get("FG3M"), other.get("FTM"))]))
    seen = set()
    for row in player_rows:
        gid, tid = str(row["GAME_ID"]), team_id(row["TEAM_ID"])
        event = matches.get((gid,tid))
        if not event or row.get("WL") not in ("W","L") or not row.get("MIN") or row["MIN"] <= 0:
            continue
        pid = team_id(row["PLAYER_ID"])
        if (pid,gid) in seen:
            raise ValueError("Duplicate player-game in NBA history")
        seen.add((pid,gid))
        stats = {k:row[k] for k in "MIN PTS FGA FGM FG3M FG3A FTM FTA REB AST".split()}
        if any(v is None or v < 0 for v in stats.values()) or stats["PTS"] != 2*stats["FGM"]+stats["FG3M"]+stats["FTM"]:
            continue
        logs[pid].append({**event, **stats})
    if not logs or not teams:
        raise ValueError("No paired final NBA.com games")
    return dict(teams), dict(logs)


def read_snapshot(season, now):
    from nba_api.stats.endpoints import scheduleleaguev2, playerindex, leaguegamelog
    audit = []
    def read(kind, endpoint, year, ttl, **params):
        label = f"{year-1}-{str(year)[-2:]}"
        key = f"nba-v1-{kind}-{label}"
        if key in _rows and 0 <= (now - pd.Timestamp(_rows[key][1])).total_seconds() < ttl:
            rows, stamp, source = _rows[key]
        else:
            rows, stamp, source = cached_rows(key, ttl,
                lambda: endpoint(season=label, timeout=8, **params).get_data_frames()[0], now)
            _rows[key] = rows, stamp, source
        audit.append(dict(provider="NBA.com", dataset=kind, season=label, fetched_at=stamp, source=source))
        return rows
    directory = make_directory(read("schedule", scheduleleaguev2.ScheduleLeagueV2, season, 300),
                               read("players", playerindex.PlayerIndex, season, 900, active_nullable="1"), season, now)
    directory["schedule_audit"] = audit
    seasons = {}
    for year, ttl in ((season, 1800), (season-1, 7*86400)):
        try:
            def season_logs(mode):
                return read(mode, leaguegamelog.LeagueGameLog, year, ttl, player_or_team_abbreviation=mode)
            seasons[year] = history(season_logs("T"), season_logs("P"), year, now)
        except Exception as err:
            if year == season:
                raise
            directory["warnings"].append(f"Prior season unavailable: {type(err).__name__}")
    current = seasons[season][0]
    sample = [t for rows in current.values() for t in rows]
    if now - max(t["date"] for t in sample) > pd.Timedelta(days=7):
        raise ValueError("NBA.com league logs are stale")
    league = dict(usable=len(current)==30, verified=False, teams=len(current), method="nba_box_estimate",
                  source="NBA.com league box-score estimate", checked_at=now.isoformat(),
                  pace=sum(t["pace"] for t in sample)/len(sample),
                  def_rating=sum(t["def_rating"] for t in sample)/len(sample))
    return directory, seasons, league


def _refresh():
    # Stop on failure. A background timer must not repeatedly retry a denied feed.
    while True:
        time.sleep(300)
        now = utcnow()
        try:
            snapshot(now.year + (now.month >= 9))
        except ValueError:
            return


def snapshot(season):
    global _worker
    with _guard:
        expiry, value, error = _cache.get(season, (0, None, None))
        if time.monotonic() >= expiry:
            try:
                now = utcnow()
                value = read_snapshot(season, now)
                audit = value[0]["schedule_audit"]
                remaining = min((pd.Timestamp(r["fetched_at"]) - utcnow()).total_seconds()
                                + {"schedule":300, "players":900}.get(r["dataset"],1800)
                                for r in audit if r["season"] == f"{season-1}-{str(season)[-2:]}")
                if remaining <= 0:
                    raise ValueError("Snapshot expired during refresh")
                _cache[season] = time.monotonic()+remaining, value, None
                error = None
            except Exception as err:
                status = getattr(getattr(err, "response", None), "status_code", None)
                error = f"NBA.com: {type(err).__name__}" + (f" HTTP {status}" if status else "")
                _cache[season] = time.monotonic() + (900 if status in (401,403,429) else 120), None, error
        if error:
            raise ValueError(error)
        if os.getenv("PROPIQ_REFRESH_NBA") == "1" and not (_worker and _worker.is_alive()):
            _worker = threading.Thread(target=_refresh, daemon=True, name="nba-snapshot")
            _worker.start()
        return value


def source(kind, identity, season, year):
    directory, seasons, league = snapshot(season)
    if kind == "league":
        return league
    if kind == "availability":
        return {"status":"Unknown", "verified":False, "note":"NBA roster only; game-day injury status unavailable"}
    if kind == "team":
        rows = [r for teams, _ in seasons.values() for r in teams.get(identity, [])]
        return {"teams": rows, "players": [], "provider":"NBA.com", "warnings":[]}
    if year not in seasons:
        raise ValueError("Prior-season logs unavailable")
    return seasons[year][1].get(identity, [])


_tank_host = "tank01-fantasy-stats.p.rapidapi.com"
_tank_locks = defaultdict(threading.Lock)
_tank_cache = {}
_tank_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="tank-box")
_tank_pause = 0
_tank_remaining = None
_tank_profiles = {}
_tank_metrics_lock = threading.Lock()
_lineup_lock = threading.Lock()
_lineup_cache = {}
_dunk_lock = threading.Lock()
_dunk_cache = {}
_warm_lock = threading.Lock()
_warm_after = 0


def daily_lineups(day):
    with _lineup_lock:
        saved = _lineup_cache.get(day)
        if saved and time.monotonic() < saved[0]:
            return saved[1]
        try:
            resp = requests.get(f"https://stats.nba.com/js/data/leaders/00_daily_lineups_{day}.json",
                                timeout=4, allow_redirects=False)
            resp.raise_for_status()
            games = resp.json()["games"]
            if not isinstance(games, list):
                raise ValueError("Invalid slate")
            result = games, "No confirmed game-specific lineup record"
        except (requests.RequestException, KeyError, ValueError, TypeError):
            result = [], "NBA game-specific lineup feed unavailable"
        _lineup_cache.clear()
        _lineup_cache[day] = time.monotonic() + (90 if result[0] else 600), result
        return result


_DUNK_OK = "DunkAPI HTTP 200: no matching confirmed lineup"


def _dunk_slate(day, token, seconds_to_tip=None):
    # Per-process budget: at most eight full-slate lookups per Eastern game day.
    with _dunk_lock:
        used, expires, result = _dunk_cache.get(day, (0, 0, None))
        # Share one dated slate. A new checkpoint can refresh a successful
        # response, but never bypass provider failure backoff.
        stage = None
        if seconds_to_tip is not None:
            stage = next((m for m in (10, 30, 90, 360) if seconds_to_tip <= m*60), None)
            if stage is None:
                return [], "DunkAPI preliminary check opens 6 hours before tip"
        remaining = expires - time.monotonic()
        if remaining > 0 and (stage is None or not result or
                              result[1] != _DUNK_OK or
                              600 - remaining <= stage*60 - seconds_to_tip + 1):
            return result
        if used >= 8:
            return [], "DunkAPI daily lookup budget reached"
        if stage and used >= {360:2, 90:4, 30:6, 10:8}[stage]:
            if remaining > 0:
                return result
            return [], "DunkAPI lookups reserved for closer to tip"
        ttl = 600
        try:
            response = requests.post("https://mcp.dunkapi.com/v1/get_starting_lineups",
                                     headers={"x-api-key":token}, json={"date":day},
                                     timeout=4, allow_redirects=False)
            if response.status_code != 200:
                ttl = 3600 if response.status_code in (401,402,403,429) else ttl
                result = [], f"DunkAPI HTTP {response.status_code}"
            else:
                slate = response.json()["data"]
                if slate["date"] != day or not isinstance(slate["games"], list):
                    raise ValueError("Invalid dated slate")
                result = slate["games"], _DUNK_OK
        except (requests.RequestException, ValueError, KeyError, TypeError):
            result = [], "DunkAPI lineup response unavailable or invalid"
        _dunk_cache.clear()
        _dunk_cache[day] = used+1, time.monotonic()+ttl, result
        return result


def _dunk_game_lineup(player, game, tip, now, token):
    day = tip.date().isoformat()
    rows, note = _dunk_slate(day, token, (tip-now).total_seconds())
    codes = {"GS":"GSW", "PHO":"PHX", "SA":"SAS", "NY":"NYK", "NO":"NOP",
             "UTAH":"UTA", "WSH":"WAS"}
    def code(value):
        return codes.get(value, value)

    side = game["venue"]
    other = "away" if side == "home" else "home"
    names = {n.strip().casefold() for n in [player["name"], *player.get("aliases",[])] if n}
    try:
        matches = [g for g in rows if g["date"] == day and pd.Timestamp(g["starts_at"]) == tip
                   and re.fullmatch(r"002\d{7}", str(g["nba_game_id"]))
                   and code(g[side]) == code(game["team"]) and code(g[other]) == code(game["opponent"])]
        if len(matches) != 1:
            return None, note
        teams = [t for t in matches[0]["teams"] if code(t["team"]) == code(game["team"])]
        if len(teams) != 1 or teams[0]["lineup_status"] != "Confirmed":
            return None, "DunkAPI: team lineup not confirmed"
        team = teams[0]
        def member_name(row):
            value = row if isinstance(row,str) else row.get("name") or row.get("player_name")
            if not isinstance(value,str) or len(value.strip().split()) < 2:
                raise ValueError("Incomplete player identity")
            return value.strip().casefold()
        starters, inactive = team["starters"], team["inactive"]
        if not isinstance(starters,list) or len(starters)!=5 or not isinstance(inactive,list):
            return None, "DunkAPI: incomplete team lineup"
        stamps = []
        for starter in starters:
            record = starter if isinstance(starter,dict) else {}
            if record.get("status","Confirmed") != "Confirmed":
                return None, "DunkAPI: individual starter not confirmed"
            stamp = pd.Timestamp(record.get("confirmed_at") or team.get("confirmed_at"))
            if stamp.tzinfo is None or not 0 <= (now-stamp).total_seconds() <= 6*3600:
                return None, "DunkAPI confirmation timestamp not current"
            stamps.append(stamp)
        stamp = max(stamps)
        five = {member_name(r) for r in starters}
        out = {member_name(r) for r in inactive}
        if len(five)!=5 or five & out or len(names & (five | out)) != 1:
            return None, "DunkAPI: player absent or ambiguous in confirmed lineup"
        state = "Out" if names & out else "Available"
        label = "inactive" if state == "Out" else "starter"
        return dict(status=state, verified=True, source="DunkAPI game lineup", raw_status=label,
                    reported_at=stamp.isoformat(), fetched_at=now.isoformat(),
                    note=f"DunkAPI confirmed {label} for {game['game_id']}; minutes not verified"), ""
    except (AttributeError, KeyError, TypeError, ValueError):
        return None, "DunkAPI: incomplete confirmation record"


def tank_game_lineup(player, game):
    now = pd.Timestamp(utcnow()).tz_convert("America/New_York")
    tip = pd.to_datetime(game.get("kickoff"), utc=True, errors="coerce")
    pid = str(player.get("nba_crosswalk") or "")
    if (pd.isna(tip) or tip <= now or player.get("team") != game.get("team")
            or game.get("venue") not in ("home", "away")):
        return None, "No verified pregame lineup identity"
    tip = tip.tz_convert("America/New_York")
    if tip.date() != now.date():
        return None, "Not today's lineup"
    games, note = (daily_lineups(tip.strftime("%Y%m%d")) if pid.isdigit()
                   else ([], "NBA player ID unavailable"))
    def fallback(reason):
        token = os.getenv("DUNKAPI_API_KEY","").strip()
        if not token:
            return None, reason + "; DunkAPI fallback not configured"
        if (tip-now).total_seconds() > 360*60:
            return None, reason + "; DunkAPI preliminary check opens 6 hours before tip"
        return _dunk_game_lineup(player, game, tip, now, token)
    if not games:
        return fallback(note)
    side = game["venue"] + "Team"
    other = "awayTeam" if side == "homeTeam" else "homeTeam"
    codes = {"GS":"GSW", "PHO":"PHX", "SA":"SAS", "NY":"NYK", "NO":"NOP", "UTAH":"UTA", "WSH":"WAS"}
    names = {str(n).strip().casefold() for n in [player["name"], *player.get("aliases", [])] if n}
    found = []
    try:
        for g in games:
            if (not re.fullmatch(r"002\d{7}", str(g["gameId"])) or str(g["gameStatus"]) != "1"
                    or str(g["gameStatusText"]).strip().upper() != tip.strftime("%I:%M %p ET").lstrip("0")
                    or g[side]["teamAbbreviation"] != codes.get(game["team"],game["team"])
                    or g[other]["teamAbbreviation"] != codes.get(game["opponent"],game["opponent"])):
                continue
            for row in g[side]["players"]:
                if str(row.get("personId")) != pid:
                    continue
                if (str(row.get("playerName","")).strip().casefold() not in names
                        or not g[side].get("teamId") or str(row.get("teamId")) != str(g[side]["teamId"])):
                    return None, "NBA lineup identity mismatch"
                stamp = pd.Timestamp(row["timestamp"])
                if stamp.tzinfo is None:
                    stamp = stamp.tz_localize("America/New_York")
                found.append((row["rosterStatus"], stamp, row["lineupStatus"]))
    except (KeyError, TypeError, ValueError, AttributeError):
        return None, "NBA lineup record incomplete"
    if not found:
        return fallback("NBA lineup missing for this player and game")
    if len(found) != 1:
        return None, "Ambiguous NBA lineup identity"
    state, stamp, confirmation = found[0]
    if not 0 <= (now-stamp).total_seconds() <= 6*3600:
        return fallback("NBA lineup timestamp not current")
    if confirmation != "Confirmed" or state not in ("Active","Inactive"):
        return fallback("NBA lineup not confirmed")
    return dict(status="Available" if state == "Active" else "Out", verified=True,
                source="NBA game lineup", raw_status=state, reported_at=stamp.isoformat(),
                fetched_at=now.isoformat(), note=f"NBA confirmed {state.lower()} for {game['game_id']}; minutes not verified"), ""


def lineup_health(results):
    from collections import Counter
    counts = Counter()
    seen = set()
    for result in results:
        snap = result["snapshot"]
        identity = (snap["player"]["espn_id"],snap["game"]["game_id"])
        if identity in seen:
            continue
        seen.add(identity)
        a = snap.get("availability",{})
        status = str(a.get("status","Unknown"))
        if status.lower() not in ("unknown","available","active/unlisted","probable"):
            label = "Reported risk: " + status
        elif a.get("verified"):
            label = "Verified: " + str(a.get("source","unknown source"))
        else:
            label = "Pending verification: " + str(a.get("note","No report")).split(". ")[-1]
        counts[label] += 1
    day = pd.Timestamp(utcnow()).tz_convert("America/New_York").date().isoformat()
    with _dunk_lock:
        used, _, response = _dunk_cache.get(day,(0,0,None))
    state = "not configured" if not os.getenv("DUNKAPI_API_KEY","").strip() else "configured; not queried today in this process"
    if response:
        state = f"HTTP 200, {len(response[0])} games" if response[0] else response[1]
    return [f"DunkAPI: {state} | {used}/8 daily lookups in this process",
            *[f"{n} player-games | {label}" for label,n in counts.most_common()]]


def _warm_final_boxes(keys, settings, events=None):
    url, headers = settings
    for offset in range(0,len(keys),16):
        batch = keys[offset:offset+16]
        try:
            resp = requests.get(url, params={"cache_key":"in.("+",".join(batch)+")",
                                "select":"cache_key,fetched_at,payload"}, headers=headers, timeout=5)
            resp.raise_for_status()
            rows = resp.json()
            if not isinstance(rows,list):
                return
        except (ValueError, requests.RequestException):
            return
        for row in rows:
            try:
                key = row["cache_key"]
                if key not in batch:
                    continue
                stamp = pd.Timestamp(row["fetched_at"])
                age = (utcnow()-stamp).total_seconds()
                if not 0 <= age < 180*86400:
                    continue
                body = json.loads(gzip.decompress(base64.b64decode(row["payload"])))[0]["body"]
                gid = key[len("tank-v1-"):]
                teams, logs = tank_box(body, gid)
                if events and gid in events:
                    start, _, home, away = events[gid]
                    date = pd.Timestamp(start)
                    if teams[home][2]=="home" and teams[away][2]=="away" and date < utcnow():
                        _record_final(date.year + int(date.month >= 9),gid,date,teams,logs)
                with _tank_locks[key]:
                    if _tank_cache.get(key,(0,))[0] <= time.monotonic():
                        data = body, stamp.isoformat(), "Supabase (preloaded)"
                        _tank_cache[key] = time.monotonic()+180*86400-age, data, None
            except (ValueError, KeyError, TypeError, IndexError, OSError, EOFError, AttributeError):
                continue


def warm_upcoming_games(games):
    global _warm_after
    settings = store_settings()
    if not settings:
        return
    with _warm_lock:
        if time.monotonic() < _warm_after:
            return
        events = {e[1]:e for g in games
                       for field in ("history","opponent_history") for e in g[field]
                       if re.fullmatch(r"\d{8}_[A-Z0-9]+@[A-Z0-9]+", e[1])}
        keys = ["tank-v1-"+gid for gid in sorted(events,reverse=True)
                if _tank_cache.get("tank-v1-"+gid,(0,))[0] <= time.monotonic()][:240]
        _warm_after = time.monotonic()+1800
        if keys:
            threading.Thread(target=_warm_final_boxes,args=(keys,settings,events),daemon=True,
                             name="nba-supabase-preload").start()


def tank_status():
    with _tank_metrics_lock:
        remaining = _tank_remaining
    quota = "quota not reported" if remaining is None else f"{remaining} requests remaining at last check"
    if remaining is not None and remaining <= 100:
        quota = "Low quota: " + quota
    if time.monotonic() < _tank_pause:
        quota += " (live requests paused)"
    return quota + (" · Supabase configured" if store_settings() else " · memory cache only")


def tank_read(gid=None):
    """Single-flight per game across users, lines, settlement and both analyzer paths."""
    global _tank_pause
    key = "tank-v1-" + (gid or "teams")
    ttl = 180 * 86400 if gid else 3 * 3600
    with _tank_locks[key]:
        now = utcnow()
        expiry, data, error = _tank_cache.get(key, (0, None, None))
        if time.monotonic() < expiry:
            if error:
                raise ValueError(error)
            return data

        def fetch():
            global _tank_pause, _tank_remaining
            token = os.getenv("RAPIDAPI_KEY", "").strip()
            if not token or time.monotonic() < _tank_pause:
                raise ValueError("Tank01 unavailable or quota paused")
            endpoint = "getNBABoxScore" if gid else "getNBATeams"
            params = {"gameID":gid} if gid else {"rosters":"true", "schedules":"true"}
            response = requests.get(f"https://{_tank_host}/{endpoint}", params=params,
                headers={"X-RapidAPI-Host":_tank_host, "X-RapidAPI-Key":token},
                timeout=12, allow_redirects=False)
            left = response.headers.get("x-ratelimit-requests-remaining", "")
            if left.isdigit():
                with _tank_metrics_lock:
                    _tank_remaining = int(left)
            if response.status_code in (401,403,429) or (left.isdigit() and int(left) <= 30):
                _tank_pause = time.monotonic() + 86400
            if response.status_code != 200:
                raise ValueError(f"Tank01 HTTP {response.status_code}")
            body = response.json()["body"]
            if gid:
                tank_box(body, gid)
            elif not isinstance(body, list) or len(body) != 30 or not all(t.get("Roster") and t.get("teamSchedule") for t in body):
                raise ValueError("Incomplete Tank01 directory")
            return pd.DataFrame([{"body":body}])

        try:
            rows, stamp, origin = cached_rows(key, ttl, fetch, now)
            data = rows[0]["body"], stamp, origin
        except Exception as exc:
            error = str(exc) if str(exc).startswith("Tank01 ") else f"Tank01 {key}: {type(exc).__name__}"
            _tank_cache[key] = time.monotonic()+600, None, error
            raise ValueError(error) from exc
        _tank_cache[key] = time.monotonic()+ttl-(utcnow()-pd.Timestamp(stamp)).total_seconds(), data, None
        return data


def tank_directory(season):
    teams, stamp, origin = tank_read()
    now = utcnow()
    codes = {str(t["teamID"]):t["teamAbv"] for t in teams}
    if len(codes) != 30 or len(set(codes.values())) != 30:
        raise ValueError("Ambiguous Tank01 teams")
    aliases = {"GS":"GSW","PHO":"PHX","SA":"SAS","NY":"NYK","NO":"NOP","WAS":"WSH","UTA":"UTAH"}
    players, games, schedule = defaultdict(list), [], defaultdict(list)
    for team in teams:
        code, tid = team["teamAbv"], str(team["teamID"])
        for key, p in team["Roster"].items():
            if not key.isdigit() or str(p.get("playerID")) != key or p.get("team") != code or str(p.get("teamID")) != tid or not p.get("longName"):
                continue
            name = p["longName"]
            players[key].append(dict(name=name, label=f"{name} ({code})", espn_id="tank:"+key,
                aliases=sorted({p[k] for k in ("espnName","nbaComName","bRefName") if p.get(k)}),
                espn_crosswalk=str(p.get("espnID") or ""),
                nba_crosswalk=str(p.get("nbaComID") or ""),
                team_id="tank:"+tid, team=code, image="", roster_status="active", provider="Tank01",
                injury_report=p.get("injury") or {}, fetched_at=stamp))
        for gid, row in team["teamSchedule"].items():
            if row.get("seasonType") != "Regular Season" or row.get("gameStatus") not in (None,"Scheduled","Completed"):
                continue
            home, away = str(row.get("teamIDHome")), str(row.get("teamIDAway"))
            if (tid not in (home,away) or home == away or home not in codes or away not in codes
                    or gid != row.get("gameID") or gid != f"{row.get('gameDate')}_{codes[away]}@{codes[home]}"
                    or (row.get("home"),row.get("away")) != (codes[home],codes[away])):
                continue
            start = pd.to_datetime(pd.to_numeric(row.get("gameTime_epoch"), errors="coerce"), unit="s", utc=True, errors="coerce")
            if (pd.isna(start) or start.year + (start.month >= 9) != season
                    or start.tz_convert("America/New_York").strftime("%Y%m%d") != row["gameDate"]
                    or (start > now and row.get("gameStatus") == "Completed")):
                continue
            schedule[gid].append((start, home, away, tid, team))
    past = defaultdict(list)
    for gid, pair in schedule.items():
        start, home, away = pair[0][:3]
        if len(pair)!=2 or pair[1][:3]!=pair[0][:3] or {r[3] for r in pair}!={home,away}:
            continue
        for _, _, _, tid, team in pair:
            if start < now - pd.Timedelta(hours=4):
                past[tid].append((start.isoformat(),gid,home,away))
            elif now < start <= now + pd.Timedelta(days=15):
                opp = away if tid == home else home
                code = codes[tid]
                games.append(dict(sport="NBA", provider="Tank01", game_id="tank:"+gid, team_id="tank:"+tid,
                    opponent_id="tank:"+opp, team=code, opponent=codes[opp], kickoff=start.isoformat(),
                    season=season, phase=2, venue="home" if tid==home else "away",
                    game_name=f"{codes[away]} @ {codes[home]}", team_aliases=[code, aliases.get(code,""),
                    team["teamName"], team["teamCity"]+" "+team["teamName"]]))
    for game in games:
        for field, side in (("history","team_id"),("opponent_history","opponent_id")):
            game[field] = tuple(sorted(past[game[side][5:]],reverse=True)[:12])
    pool = [v[0] for v in players.values() if len(v)==1]
    for game in games:
        game["out_teammates"] = {p["espn_id"]:p["name"] for p in pool
            if p["team_id"] == game["team_id"] and isinstance(p["injury_report"],dict)
            and str(p["injury_report"].get("designation","")).strip().lower()=="out"}
    if not games or not pool:
        raise ValueError("No verified Tank01 games or players")
    warm_upcoming_games(games)
    notice = (f"Tank01 · roster and schedule fetched {stamp} ({origin}). Last 12 team games this season only. "
              "Unverified participation limits recommendations to WATCH.")
    return dict(provider="Tank01", players=pool, games=sorted(games,key=lambda g:g["kickoff"]),
                warnings=[notice], roster_audit=[], schedule_audit=[dict(provider="Tank01",fetched_at=stamp,source=origin)])


def tank_box(box, gid):
    if (box.get("gameID") != gid or box.get("gameStatus") != "Completed"
            or gid != f"{box['gameDate']}_{box['away']}@{box['home']}"):
        raise ValueError("Tank01 final game not verified")
    teams, logs = {}, {}
    for side in ("home","away"):
        team = box["teamStats"][box[side]]
        tid = str(box["teamID"+side.title()])
        pts = int(team["pts"])
        poss = int(team["fga"])+.44*int(team["fta"])-int(team["OffReb"])+int(team["TOV"])
        if str(team["teamID"]) != tid or pts != int(box[side+"Pts"]) or not 40 < poss < 200:
            raise ValueError("Invalid team box")
        teams[tid] = (pts,poss,side)
    if len(teams)!=2:
        raise ValueError("Invalid team pair")
    fields = dict(PTS="pts", FGA="fga", FGM="fgm", FG3A="tptfga", FG3M="tptfgm", FTA="fta", FTM="ftm", AST="ast", REB="reb")
    for pid, p in box["playerStats"].items():
        tid = str(p.get("teamID"))
        if tid not in teams or p.get("gameID") != gid or str(p.get("playerID")) != pid:
            raise ValueError("Invalid player identity")
        # Tank01 sometimes lists a zero-point player with no recorded minutes.
        # Exclude the row, not the game; team point totals must still reconcile.
        if not p.get("mins") or p["mins"] == "--" or float(p["mins"]) <= 0:
            continue
        stats = {k:int(p[v]) for k,v in fields.items()}
        if (min(stats.values()) < 0 or stats["PTS"] != 2*stats["FGM"]+stats["FG3M"]+stats["FTM"]
                or not 0 < float(p["mins"]) <= 75):
            raise ValueError("Invalid player box")
        logs["tank:"+pid] = dict(stats, MIN=float(p["mins"]), team_id="tank:"+tid)
    for tid,(pts,_,_) in teams.items():
        if sum(p["PTS"] for p in logs.values() if p["team_id"]=="tank:"+tid) != pts:
            raise ValueError("Incomplete player box")
    return teams, logs


def _record_final(season,gid,date,teams,logs):
    poss = sum(t[1] for t in teams.values())/2
    with _tank_metrics_lock:
        for tid in teams:
            mins = sum(p["MIN"] for p in logs.values() if p["team_id"]=="tank:"+tid)
            if 220 <= mins <= 365:
                _tank_profiles[season,tid,gid] = (date,poss,mins,teams[tid][0])


def tank_history(identity, season, events):
    tid = identity[5:]
    rows, players, warnings = [], [], []
    futures = [_tank_pool.submit(tank_read, e[1]) for e in events]
    for (start,gid,home,away), future in zip(events,futures):
        try:
            teams, logs = tank_box(future.result()[0],gid)
            if teams[home][2]!="home" or teams[away][2]!="away":
                raise ValueError("Team mismatch")
            opp = away if tid==home else home
            event = dict(event_id="tank:"+gid, team_id=identity, opponent_id="tank:"+opp,
                         season=season, phase=2, date=pd.Timestamp(start), venue=teams[tid][2])
            poss = (teams[tid][1]+teams[opp][1])/2
            own = {pid:p for pid,p in logs.items() if p["team_id"]==identity}
            minutes = sum(p["MIN"] for p in own.values())
            if not 220 <= minutes <= 365:
                raise ValueError("Incomplete minutes")
            allowed = [(p.get("FGM"), p.get("FG3M"), p.get("FTM"))
                       for p in logs.values() if p["team_id"] == "tank:"+opp]
            rows.append(dict(event, pace=poss*240/minutes, def_rating=100*teams[opp][0]/poss,
                             points_allowed=teams[opp][0], allowed_makes=allowed))
            # Both sides of one final contribute, even if only one team has props.
            _record_final(season,gid,event["date"],teams,logs)
            players.extend(dict(event, player_id=pid, **p) for pid,p in own.items())
        except (ValueError,KeyError,TypeError) as err:
            warnings.append(f"Box {gid}: {err}")
    return dict(provider="Tank01",teams=rows,players=players,warnings=warnings)


def tank_league(season):
    """Use only paired finals already loaded, never spend quota on a league sweep."""
    now = utcnow()
    pairs = defaultdict(dict)
    with _tank_metrics_lock:
        for (year,tid,gid), (date,poss,mins,pts) in _tank_profiles.items():
            if year == season and 0 < (now-date).total_seconds() <= 30*86400:
                pairs[gid][tid] = (poss,mins,pts)
    counts = defaultdict(int)
    possessions = minutes = points = 0
    for pair in pairs.values():
        if len(pair) != 2:
            continue
        for tid,(poss,mins,pts) in pair.items():
            counts[tid] += 1
            possessions += poss
            minutes += mins
            points += pts
    games = sum(counts.values())
    pace = 240*possessions/minutes if minutes else 0
    rating = 100*points/possessions if possessions else 0
    usable = len(counts)==30 and min(counts.values())>=3 and 60 <= pace <= 160 and 50 <= rating <= 200
    source = f"Tank01 cached finals, last 30 days: {len(counts)}/30 teams, {games//2} games"
    source += f"; {sum(n>=3 for n in counts.values())}/30 teams with 3+ finals"
    return dict(usable=usable, verified=False, method="tank_box_estimate", teams=len(counts),
                team_games=games, checked_at=now.isoformat(), pace=pace if usable else 100.,
                def_rating=rating if usable else 114.,
                source=source+("; estimated league pace and rating" if usable else "; insufficient coverage, neutral matchup"))


def tank_points(event, player):
    if not re.fullmatch(r"tank:\d{8}_[A-Z]{2,3}@[A-Z]{2,3}",event) or not re.fullmatch(r"tank:\d+",player):
        return None
    gid = event[5:]
    return tank_box(tank_read(gid)[0],gid)[1].get(player,{}).get("PTS")


if __name__ == "__main__":
    if not store_settings():
        raise SystemExit("Configure SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY for background refresh")
    now = utcnow()
    directory, _, _ = read_snapshot(now.year + (now.month >= 9), now)
    print(json.dumps(directory["schedule_audit"]))
    if any("failed" in row["source"] for row in directory["schedule_audit"]):
        raise SystemExit("Snapshot cache write failed")
