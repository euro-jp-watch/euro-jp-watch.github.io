#!/usr/bin/env python3
"""football-data.org から今後14日間の試合を取得し、日本人選手がいる試合を data.json に書き出す。

環境変数 FOOTBALL_DATA_TOKEN にAPIトークンを設定すること。
"""
import json
import re
import os
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone

JST = timezone(timedelta(hours=9))
COMPETITIONS = {
    "PL": "プレミア",
    "BL1": "ブンデスリーガ",
    "PD": "ラ・リーガ",
    "SA": "セリエA",
    "FL1": "リーグ・アン",
    "CL": "チャンピオンズリーグ",
    "DED": "エールディヴィジ",
    "PPL": "プリメイラ・リーガ",
    "ELC": "チャンピオンシップ",
}
BIG6_KEYWORDS = ["arsenal", "chelsea", "liverpool",
                 "manchester city", "manchester united", "tottenham"]
# 日本人がいなくても参考表示する注目クラブ（レアル・バルサ）
NOTABLE = {"PL": BIG6_KEYWORDS, "PD": ["real madrid", "barcelona"]}
WEEKDAYS = ["月", "火", "水", "木", "金", "土", "日"]


def load_players():
    with open(os.path.join(os.path.dirname(__file__), "..", "players.json"),
              encoding="utf-8") as f:
        data = json.load(f)
    return data["teams"], data.get("team_names_ja", {}), data.get("surnames", {})


def keyword_match(keyword, name):
    if len(keyword) <= 3:
        return re.search(r"\b" + re.escape(keyword) + r"\b", name) is not None
    return keyword in name


def find_players(team_name, teams):
    name = team_name.lower()
    for keyword, players in teams.items():
        if keyword_match(keyword, name):
            return players
    return []


def ja_name(team_name, names_ja):
    name = team_name.lower()
    for keyword, ja in names_ja.items():
        if keyword_match(keyword, name):
            return ja
    return team_name


def fetch_matches(token, code, date_from, date_to):
    url = (f"https://api.football-data.org/v4/competitions/{code}/matches"
           f"?dateFrom={date_from}&dateTo={date_to}")
    req = urllib.request.Request(url, headers={"X-Auth-Token": token})
    with urllib.request.urlopen(req, timeout=30) as res:
        return json.load(res).get("matches", [])


def sportapi_get(key, path):
    req = urllib.request.Request(
        f"https://sportapi.ai/api{path}", headers={"X-Api-Key": key})
    with urllib.request.urlopen(req, timeout=30) as res:
        return json.load(res)


def as_list(payload, *keys):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for k in keys + ("data", "fixtures", "results", "items"):
            if isinstance(payload.get(k), list):
                return payload[k]
    return []


def fixture_team_names(f):
    def name_of(v):
        if isinstance(v, dict):
            return v.get("name") or v.get("team_name") or ""
        return v or ""
    home = name_of(f.get("home_team") or f.get("homeTeam") or
                   (f.get("teams") or {}).get("home"))
    away = name_of(f.get("away_team") or f.get("awayTeam") or
                   (f.get("teams") or {}).get("away"))
    return home, away


def lineup_names(payload):
    """(先発名リスト, 控え名リスト) を構造に依存しすぎず抽出する。"""
    starters, bench = [], []

    def walk(node, ctx):
        if isinstance(node, dict):
            name = node.get("player_name") or (
                node.get("player", {}).get("name")
                if isinstance(node.get("player"), dict) else None)
            if name:
                (bench if ctx == "bench" else starters).append(name.lower())
            for k, v in node.items():
                lk = k.lower()
                nctx = ctx
                if any(w in lk for w in ("substitut", "bench", "reserve")):
                    nctx = "bench"
                elif any(w in lk for w in ("start", "lineup", "xi")):
                    nctx = "start"
                walk(v, nctx)
        elif isinstance(node, list):
            for v in node:
                walk(v, ctx)

    walk(payload, "start")
    return starters, bench


def compute_likely(teams, surnames, now):
    """SportAPIの直近21日間のラインナップから選手ごとの出場期待値を計算する。
    戻り値: {選手名(日本語): 0.05〜0.95}。失敗時は空dict。"""
    key = os.environ.get("SPORTAPI_KEY")
    if not key:
        return {}
    # 対象チームの直近試合を日付別に集める
    team_fixtures = {}  # keyword -> [fixture_id,...] 新しい順
    try:
        for delta in range(1, 22):
            day = (now - timedelta(days=delta)).strftime("%Y-%m-%d")
            payload = sportapi_get(key, f"/fixtures/date/{day}")
            if delta == 1:
                print("DEBUG fixtures sample:",
                      json.dumps(payload)[:1500], file=sys.stderr)
            for f in as_list(payload):
                home, away = fixture_team_names(f)
                fid = f.get("id") or f.get("fixture_id")
                if not fid:
                    continue
                for keyword in teams:
                    if (keyword_match(keyword, home.lower()) or
                            keyword_match(keyword, away.lower())):
                        team_fixtures.setdefault(keyword, []).append(fid)
    except Exception as e:
        print(f"SportAPI fixtures取得失敗: {e}", file=sys.stderr)
        return {}
    # 試合ごとにラインナップを取得（重複排除）
    lineup_cache = {}
    for keyword, fids in team_fixtures.items():
        for fid in fids[:5]:
            if fid in lineup_cache:
                continue
            try:
                payload = sportapi_get(key, f"/fixtures/{fid}/lineups")
                if payload.get("available") and not getattr(
                        compute_likely, "_dbg", False):
                    compute_likely._dbg = True
                    print("DEBUG lineups available sample:",
                          json.dumps(payload)[:2000], file=sys.stderr)
                lineup_cache[fid] = lineup_names(payload)
            except Exception as e:
                print(f"SportAPI lineups {fid} 失敗: {e}", file=sys.stderr)
                lineup_cache[fid] = ([], [])
    result = {}
    for keyword, players in teams.items():
        fids = team_fixtures.get(keyword, [])[:5]
        if not fids:
            continue
        for player in players:
            surname = surnames.get(player)
            if not surname:
                continue
            score = 0.0
            for fid in fids:
                starters, bench = lineup_cache.get(fid, ([], []))
                if any(surname in n for n in starters):
                    score += 1.0
                elif any(surname in n for n in bench):
                    score += 0.3
            result[player] = round(min(0.95, max(0.05, score / len(fids))), 2)
    avail = sum(1 for v in lineup_cache.values() if v[0])
    print(f"DEBUG lineups available: {avail}/{len(lineup_cache)}",
          file=sys.stderr)
    print(f"出場期待値: {result}", file=sys.stderr)
    return result


def main():
    token = os.environ.get("FOOTBALL_DATA_TOKEN")
    if not token:
        print("FOOTBALL_DATA_TOKEN が未設定", file=sys.stderr)
        return 1
    teams, names_ja, surnames = load_players()
    now = datetime.now(JST)
    date_from = now.strftime("%Y-%m-%d")
    date_to = (now + timedelta(days=14)).strftime("%Y-%m-%d")

    likely_map = compute_likely(teams, surnames, now)
    games = []
    for code, league in COMPETITIONS.items():
        time.sleep(7)  # 無料枠のレート制限（10回/分）対策
        try:
            matches = fetch_matches(token, code, date_from, date_to)
        except Exception as e:  # 無料枠外の大会などはスキップ
            print(f"{code}: 取得失敗 {e}", file=sys.stderr)
            continue
        for m in matches:
            if m.get("status") in ("FINISHED", "CANCELLED", "POSTPONED"):
                continue
            home = m["homeTeam"]["name"]
            away = m["awayTeam"]["name"]
            home_players = find_players(home, teams)
            away_players = find_players(away, teams)
            is_big6 = any(
                k in (home + " " + away).lower()
                for k in NOTABLE.get(code, []))
            if not home_players and not away_players and not is_big6:
                continue
            kickoff = datetime.fromisoformat(
                m["utcDate"].replace("Z", "+00:00")).astimezone(JST)
            # 深夜0〜6時は前夜の続きとして 24+ 時に換算（ページの就寝スライダー用）
            start = kickoff.hour + kickoff.minute / 60
            if start < 12:
                start += 24
            players = home_players + away_players
            view_day = kickoff.date() - timedelta(days=1) if kickoff.hour < 12 else kickoff.date()
            games.append({
                "day": view_day.isoformat(),
                "date": f"{kickoff.month}/{kickoff.day}({WEEKDAYS[kickoff.weekday()]}) "
                        f"{kickoff.hour}:{kickoff.minute:02d}",
                "start": round(start, 2),
                "home": ja_name(home, names_ja),
                "away": ja_name(away, names_ja),
                "players": "・".join(players),
                "derby": bool(home_players and away_players),
                "likely": max([likely_map.get(p, 0.7) for p in players], default=0.7),
                "league": league,
                "jp": bool(players),
                "note": "",
                "_sort": kickoff.isoformat(),
            })

    games.sort(key=lambda g: g["_sort"])
    for g in games:
        del g["_sort"]
    out = {
        "updated": now.strftime("%Y-%m-%d %H:%M"),
        "period": f"{now.month}/{now.day}〜{(now + timedelta(days=14)).month}/{(now + timedelta(days=14)).day}",
        "games": games,
    }
    path = os.path.join(os.path.dirname(__file__), "..", "data.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print(f"{len(games)}試合を書き出した")
    return 0


if __name__ == "__main__":
    sys.exit(main())
