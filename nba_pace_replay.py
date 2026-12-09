"""Replay NBA pace against frozen Predictions rows. See --help for inputs."""
import argparse
import csv
import json
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import mean
from urllib.request import urlopen

from backtesting_service import _aware_datetime, _eligible_snapshot, _finite_float

BASE = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/"
PACE_WEIGHTS = (0, 0.25, 0.5, 0.75, 1)
PAPER_MIN_EDGE = 4


def load_games(start, end, cache):
    cache.mkdir(exist_ok=True, parents=True)

    def fetch(endpoint, key):
        path = cache / (key + ".json")
        if not path.exists():
            with urlopen(BASE + endpoint + key, timeout=30) as response:
                payload = json.load(response)
            path.write_text(json.dumps(payload), encoding="utf8")
        return json.loads(path.read_text(encoding="utf8"))

    days = [(start + timedelta(days=i)).strftime("%Y%m%d") for i in range((end-start).days+1)]
    with ThreadPoolExecutor(4) as pool:
        boards = pool.map(lambda day: fetch("scoreboard?dates=", day), days)
        ids = {e["id"] for board in boards for e in board["events"]
               if e["season"]["type"] == 2 and e["status"]["type"]["completed"]}
        return [parse_box(box) for box in pool.map(lambda i: fetch("summary?event=", i), sorted(ids))]


def parse_box(box):
    comp = box["header"]["competitions"][0]
    teams = {t["team"]["displayName"]: int(t["score"]) for t in comp["competitors"]}
    estimates = []
    for team in box["boxscore"]["teams"]:
        stats = {x["name"]: x["displayValue"] for x in team["statistics"]}
        fga = int(stats["fieldGoalsMade-fieldGoalsAttempted"].split("-")[1])
        fta = int(stats["freeThrowsMade-freeThrowsAttempted"].split("-")[1])
        estimates.append(fga + 0.44 * fta - int(stats["offensiveRebounds"]) + int(stats["totalTurnovers"]))
    if len(teams) != 2 or len(estimates) != 2 or min(estimates) <= 0:
        raise ValueError(f"Incomplete team box score for game {comp['id']}")
    # Require the final play's wall clock so an unfinished game cannot enter a snapshot.
    end = datetime.fromisoformat(box["plays"][-1]["wallclock"].replace("Z", "+00:00"))
    return teams, mean(estimates), end, datetime.fromisoformat(comp["date"].replace("Z", "+00:00"))


def compare(rows, games, start, end):
    results = []
    seen = set()
    observations = [(_eligible_snapshot(row)[0], row) for row in rows]
    eligible = ((obs, row) for obs, row in observations if obs is not None)
    for obs, row in sorted(eligible, key=lambda item: item[0]["snapshot_at"]):
        if (obs["league"] != "NBA" or obs["model_version"] != "nba_regular_season_blend_v1"
                or not start <= date.fromisoformat(obs["game_date"]) <= end):
            continue
        away, home = row["away_team_raw"], row["home_team_raw"]
        key = (obs["game_date"], away, home)
        if key in seen:
            continue
        kickoff = _aware_datetime(row["game_time_ct"])
        matches = [scores for scores, _, _, tip in games if set(scores) == {away, home}
                   and abs(tip - kickoff) < timedelta(hours=1)]
        if len(matches) != 1 or sum(matches[0].values()) != obs["actual_total"]:
            continue
        history = defaultdict(list)
        for scores, poss, finished, _ in games:
            if finished >= obs["snapshot_at"]:
                continue
            for team in (away, home):
                if team in scores:
                    history[team].append((scores[team], sum(scores.values())-scores[team], poss))
        # At ten games the production baseline uses only the current season.
        # Restrict both models to that regime rather than substitute a different prior.
        if min(len(history[away]), len(history[home])) < 10:
            continue

        def rates(team):
            scored, allowed, possessions = map(sum, zip(*history[team]))
            return possessions / len(history[team]), scored / possessions, allowed / possessions

        a, h = rates(away), rates(home)
        pace = (a[0]+h[0])/2
        total = pace * (a[1]+h[2]+h[1]+a[2])/2
        results.append(dict(date=key[0], away=away, home=home, actual=obs["actual_total"],
                            baseline=obs["bz_total"], pace=round(total, 1), market=obs["market_total"],
                            quote_side=row.get("pick"), quote_book=row.get("quote_book"),
                            quote_line=row.get("quote_line"), quote_price=row.get("quote_price")))
        seen.add(key)
    return results


def blend(game, weight):
    return round(game["baseline"] + weight * (game["pace"] - game["baseline"]), 1)


def paper_return(game, forecast):
    """Grade one unit only when the selected side has a recorded offer."""
    edge = forecast - game["market"]
    if round(abs(edge), 8) < PAPER_MIN_EDGE:
        return None
    side = "OVER" if edge > 0 else "UNDER"
    if game["quote_side"] != side or not game["quote_book"]:
        return None
    line = _finite_float(game["quote_line"])
    price = _finite_float(game["quote_price"])
    if line is None or line <= 0 or price is None or abs(price) < 100:
        return None
    direction = 1 if side == "OVER" else -1
    if (forecast - line) * direction <= 0:
        return None
    margin = (game["actual"] - line) * direction
    if margin == 0:
        return 0.0
    if margin < 0:
        return -1.0
    return price / 100 if price > 0 else -100 / price


def evaluate_holdout(results, holdout_start):
    development = [game for game in results if game["date"] < holdout_start.isoformat()]
    holdout = [game for game in results if game["date"] >= holdout_start.isoformat()]
    if not development or not holdout:
        raise ValueError("Need matched games before and on or after the holdout start.")

    def development_mae(weight):
        return mean(abs(blend(game, weight) - game["actual"]) for game in development)

    # A tie favors the simpler model. Later games never participate in selection.
    weight = min(PACE_WEIGHTS, key=lambda value: (development_mae(value), value))
    report = {"development_games": len(development), "holdout_games": len(holdout),
              "pace_weight": weight, "models": {}}
    for name, forecast in (
        ("baseline", lambda game: game["baseline"]),
        ("pace", lambda game: game["pace"]),
        ("blend", lambda game: blend(game, weight)),
        ("market", lambda game: game["market"]),
    ):
        returns = [] if name == "market" else [
            outcome for game in holdout
            if (outcome := paper_return(game, forecast(game))) is not None
        ]
        report["models"][name] = {
            "development_mae": mean(abs(forecast(game) - game["actual"]) for game in development),
            "holdout_mae": mean(abs(forecast(game) - game["actual"]) for game in holdout),
            "paper_picks": len(returns),
            "paper_roi_pct": 100 * mean(returns) if returns else None,
        }
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Replay one NBA regular season. Input is a Predictions CSV export or JSON list of header-keyed rows.")
    parser.add_argument("archive", type=Path)
    for field in ("season-start", "test-start", "test-end"):
        parser.add_argument("--"+field, type=date.fromisoformat, required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--holdout-start", type=date.fromisoformat,
                        help="First holdout game date. Earlier replay dates select the pace blend by MAE.")
    args = parser.parse_args()
    if not args.season_start <= args.test_start <= args.test_end:
        parser.error("Expected season start <= test start <= test end.")
    if args.holdout_start and not args.test_start < args.holdout_start <= args.test_end:
        parser.error("Expected test start < holdout start <= test end.")
    with args.archive.open(encoding="utf-8-sig", newline="") as f:
        rows = json.load(f) if args.archive.suffix == ".json" else list(csv.DictReader(f))
    results = compare(rows, load_games(args.season_start, args.test_end, args.cache), args.test_start, args.test_end)
    with args.output.open("w", newline="", encoding="utf8") as f:
        writer = csv.DictWriter(f, fieldnames=["date","away","home","actual","baseline","pace","market"],
                                extrasaction="ignore")
        writer.writeheader()
        writer.writerows(results)
    if args.holdout_start:
        try:
            print(json.dumps(evaluate_holdout(results, args.holdout_start), indent=2))
        except ValueError as exc:
            parser.error(str(exc))
    else:
        for model in ("baseline", "pace", "market"):
            errors = [r[model]-r["actual"] for r in results]
            if errors:
                print(f"{model}: {len(errors)} games, MAE {mean(map(abs,errors)):.2f}, bias {mean(errors):+.2f}")
        if not results:
            print("No eligible matched games.")
