"""Independent NBA regular-season feed. No ESPN IDs or provider credentials in snapshots."""
import base64
import gzip
import json
import os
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
                                   points_allowed=other["PTS"], points=t["PTS"]))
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


if __name__ == "__main__":
    if not store_settings():
        raise SystemExit("Configure SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY for background refresh")
    now = utcnow()
    directory, _, _ = read_snapshot(now.year + (now.month >= 9), now)
    print(json.dumps(directory["schedule_audit"]))
    if any("failed" in row["source"] for row in directory["schedule_audit"]):
        raise SystemExit("Snapshot cache write failed")
