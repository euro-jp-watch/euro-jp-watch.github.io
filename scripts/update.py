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
    return data["teams"], data.get("team_names_ja", {})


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


def main():
    token = os.environ.get("FOOTBALL_DATA_TOKEN")
    if not token:
        print("FOOTBALL_DATA_TOKEN が未設定", file=sys.stderr)
        return 1
    teams, names_ja = load_players()
    now = datetime.now(JST)
    date_from = now.strftime("%Y-%m-%d")
    date_to = (now + timedelta(days=14)).strftime("%Y-%m-%d")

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
                "likely": 0.7,
                "league": league,
                "jp": bool(players),
                "note": "出場は未確定。直近の出場状況は公式情報を確認。" if players else "",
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
