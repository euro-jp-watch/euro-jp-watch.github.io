#!/usr/bin/env python3
"""football-data.org から今後14日間の試合を取得し、日本人選手がいる試合を data.json に書き出す。

環境変数 FOOTBALL_DATA_TOKEN にAPIトークンを設定すること。
"""
import hashlib
import json
import re
import os
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone

JST = timezone(timedelta(hours=9))
UTC = timezone.utc
SITE_URL = "https://euro-jp-watch.github.io/"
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
# リーグランク（UEFA係数ベース。index.html の LRANK と一致させる）
LEAGUE_RANK = {"PL": 1, "SA": 2, "PD": 3, "BL1": 4, "FL1": 5,
               "DED": 6, "PPL": 7, "ELC": 8, "CL": 0}
# 各リーグの欧州カップ圏: (CL圏の順位上限, EL圏の順位上限)
EUROPE_ZONES = {"PL": (4, 5), "BL1": (4, 6), "PD": (4, 6), "SA": (4, 6),
                "FL1": (3, 5), "DED": (2, 4), "PPL": (1, 3), "ELC": (0, 0)}
# 日本人がいなくても参考表示する注目クラブ（レアル・バルサ）
NOTABLE = {"PL": BIG6_KEYWORDS, "PD": ["real madrid", "barcelona"]}
WEEKDAYS = ["月", "火", "水", "木", "金", "土", "日"]


def load_players():
    with open(os.path.join(os.path.dirname(__file__), "..", "players.json"),
              encoding="utf-8") as f:
        data = json.load(f)
    return (data["teams"], data.get("team_names_ja", {}),
            data.get("surnames", {}), data.get("caps", {}))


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


def fetch_standings(token, code):
    url = f"https://api.football-data.org/v4/competitions/{code}/standings"
    req = urllib.request.Request(url, headers={"X-Auth-Token": token})
    with urllib.request.urlopen(req, timeout=30) as res:
        return json.load(res).get("standings", [])


def europe_zone_teams(token, code):
    """順位表から {チーム名(小文字): 'CL'|'EL'} を作る。失敗時は空dict。"""
    zones = EUROPE_ZONES.get(code)
    if not zones or zones == (0, 0):
        return {}
    cl_max, el_max = zones
    try:
        standings = fetch_standings(token, code)
    except Exception as e:
        print(f"{code}: standings取得失敗 {e}", file=sys.stderr)
        return {}
    result = {}
    for s in standings:
        if s.get("type") != "TOTAL":
            continue
        for row in s.get("table", []):
            pos = row.get("position") or 0
            name = (row.get("team") or {}).get("name", "").lower()
            if not name:
                continue
            if pos <= cl_max:
                result[name] = "CL"
            elif pos <= el_max:
                result[name] = "EL"
    return result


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
                if isinstance(node.get("player"), dict) else None) or (
                node.get("name") if "shirt" in node or "position" in node
                else None)
            if name:
                (bench if ctx == "bench" else starters).append(name.lower())
            for k, v in node.items():
                lk = k.lower()
                nctx = ctx
                if any(w in lk for w in ("substitut", "subs", "bench", "reserve")):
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


def game_kickoff_utc(g):
    """試合dictからキックオフ時刻（UTC aware datetime）を得る。
    kickoff フィールドがあればそれを使い、無ければ day（表示上の日付）+
    start（深夜は24+時）から復元する。"""
    if g.get("kickoff"):
        return datetime.fromisoformat(
            g["kickoff"].replace("Z", "+00:00")).astimezone(UTC)
    if g.get("day"):
        day = datetime.fromisoformat(g["day"]).replace(tzinfo=JST)
        return (day + timedelta(hours=g["start"])).astimezone(UTC)
    # 旧形式: date "12/13(日) 0:00"（実日付・JST）から復元。年は現在から推定。
    m = re.match(r"(\d+)/(\d+)\(.\)\s*(\d+):(\d+)", g["date"])
    now = datetime.now(JST)
    dt = datetime(now.year, int(m.group(1)), int(m.group(2)),
                  int(m.group(3)), int(m.group(4)), tzinfo=JST)
    if dt < now - timedelta(days=180):
        dt = dt.replace(year=dt.year + 1)
    elif dt > now + timedelta(days=180):
        dt = dt.replace(year=dt.year - 1)
    return dt.astimezone(UTC)


def ics_escape(text):
    return (str(text).replace("\\", "\\\\").replace(";", "\\;")
            .replace(",", "\\,").replace("\r\n", "\\n").replace("\n", "\\n"))


def ics_fold(line):
    """RFC 5545: 1行75オクテット以内に折り返す（継続行は先頭に空白）。"""
    out, cur = [], ""
    for ch in line:
        if len((cur + ch).encode("utf-8")) > 75:
            out.append(cur)
            cur = " " + ch
        else:
            cur += ch
    out.append(cur)
    return out


def build_ics(games, now=None):
    """日本人選手が出る試合（jp=true）だけの iCalendar 文字列を作る。"""
    now = now or datetime.now(UTC)
    stamp = now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//euro-jp-watch//Japanese Players Watch//JA",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:欧州サッカー 日本人選手ウォッチ",
        "X-WR-CALDESC:日本人選手が出る欧州サッカーの試合予定（毎週金曜更新）",
        "REFRESH-INTERVAL;VALUE=DURATION:P1D",
        "X-PUBLISHED-TTL:P1D",
    ]
    for g in games:
        if not g.get("jp"):
            continue
        kickoff = game_kickoff_utc(g)
        end = kickoff + timedelta(hours=2)
        uid_src = f"{kickoff.isoformat()}|{g['home']}|{g['away']}"
        uid = hashlib.sha1(uid_src.encode("utf-8")).hexdigest()[:20]
        title = f"{g['home']} × {g['away']}"
        if g.get("players"):
            title += f"（{g['players']}）"
        desc = f"{g.get('league', '')}\n{SITE_URL}"
        lines += [
            "BEGIN:VEVENT",
            f"UID:{uid}@euro-jp-watch.github.io",
            f"DTSTAMP:{stamp}",
            f"DTSTART:{kickoff.strftime('%Y%m%dT%H%M%SZ')}",
            f"DTEND:{end.strftime('%Y%m%dT%H%M%SZ')}",
            f"SUMMARY:{ics_escape(title)}",
            f"DESCRIPTION:{ics_escape(desc)}",
            f"URL:{SITE_URL}",
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    folded = []
    for line in lines:
        folded.extend(ics_fold(line))
    return "\r\n".join(folded) + "\r\n"


def write_ics(games, path=None):
    path = path or os.path.join(os.path.dirname(__file__), "..", "calendar.ics")
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(build_ics(games))
    return sum(1 for g in games if g.get("jp"))


def ics_only():
    """既存 data.json から calendar.ics だけ生成する（APIキー不要のテスト用）。"""
    base = os.path.join(os.path.dirname(__file__), "..")
    with open(os.path.join(base, "data.json"), encoding="utf-8") as f:
        games = json.load(f)["games"]
    n = write_ics(games)
    print(f"calendar.ics に{n}試合を書き出した")
    return 0


def main():
    if "--ics-only" in sys.argv:
        return ics_only()
    token = os.environ.get("FOOTBALL_DATA_TOKEN")
    if not token:
        print("FOOTBALL_DATA_TOKEN が未設定", file=sys.stderr)
        return 1
    teams, names_ja, surnames, caps_map = load_players()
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
        time.sleep(7)
        zone_map = europe_zone_teams(token, code) if code != "CL" else {}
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
            # 選手名の並びは日本代表キャップ数の多い順（2026-12-31 ユーザー決定。
            # 同じ試合内は同一リーグなのでキャップ数のみで並べる）
            players = sorted(home_players + away_players,
                               key=lambda p: -caps_map.get(p, 0))
            view_day = kickoff.date() - timedelta(days=1) if kickoff.hour < 12 else kickoff.date()
            # 実効リーグランク: CL/EL圏のチームがいる試合は上位リーグと同等（=1）
            # に繰り上げる（2026-12-31 ユーザー補足ルール）
            in_europe = (zone_map.get(home.lower()) or
                         zone_map.get(away.lower()))
            effrank = 1 if in_europe else LEAGUE_RANK.get(code, 9)
            # 対決判定とキャップ数は「出る見込みのある選手」だけで見る
            # （likely 0.3未満＝ベンチ外続き・負傷中は数えない。2026-12-31決定）
            def active(ps):
                return [p for p in ps if likely_map.get(p, 0.7) >= 0.3]
            home_active, away_active = active(home_players), active(away_players)
            capped = (home_active + away_active) or players
            games.append({
                "day": view_day.isoformat(),
                "date": f"{kickoff.month}/{kickoff.day}({WEEKDAYS[kickoff.weekday()]}) "
                        f"{kickoff.hour}:{kickoff.minute:02d}",
                "start": round(start, 2),
                "home": ja_name(home, names_ja),
                "away": ja_name(away, names_ja),
                "players": "・".join(players),
                "derby": bool(home_active and away_active),
                "likely": max([likely_map.get(p, 0.7) for p in players], default=0.7),
                "maxcaps": max([caps_map.get(p, 0) for p in capped], default=0),
                "effrank": effrank,
                "league": league,
                "jp": bool(players),
                "note": "",
                "kickoff": kickoff.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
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
    n = write_ics(games)
    print(f"{len(games)}試合を書き出した（calendar.ics: {n}試合）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
