from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from functools import lru_cache
import json
from pathlib import Path
from zoneinfo import ZoneInfo
from zoneinfo import ZoneInfoNotFoundError

import requests

from app.services.loader import fetch_player_stats, fetch_roster, fetch_team_stats
from app.services.mlb_api import BASE_URL, classify_hitter, fetch_games_for_date, is_weak_pitcher


ROOT_DIR = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT_DIR / "data"
PLAYERS_DIR = DATA_DIR / "players"
ROSTERS_DIR = DATA_DIR / "rosters"
TEAMS_FILE = DATA_DIR / "teams.json"
HIT_STREAKS_FILE = DATA_DIR / "hit_streaks_cache.json"
DETAILED_STREAKS_FILE = DATA_DIR / "detailed_streaks_cache.json"
try:
    EASTERN_TIMEZONE = ZoneInfo("America/New_York")
except ZoneInfoNotFoundError:
    EASTERN_TIMEZONE = None


@dataclass(frozen=True)
class PlayerOption:
    player_id: int
    name: str
    position: str
    team_name: str

    @property
    def label(self) -> str:
        if self.team_name and self.team_name != "Unknown Team":
            return f"{self.name} ({self.team_name})"
        return self.name


@dataclass(frozen=True)
class TeamOption:
    team_id: int
    name: str
    abbreviation: str
    season: int | None


@dataclass(frozen=True)
class StatLine:
    label: str
    value: str


@dataclass(frozen=True)
class RecentGame:
    date: str
    opponent: str
    result: str
    summary: str


@dataclass(frozen=True)
class PlayerCard:
    player_id: int
    name: str
    team_name: str
    position: str
    is_pitcher: bool
    summary: str
    stats: tuple[StatLine, ...]
    full_stats: tuple[StatLine, ...]
    recent_games: tuple[RecentGame, ...]


@dataclass(frozen=True)
class TeamCard:
    team_id: int
    name: str
    abbreviation: str
    season: int | None
    summary: str
    stats: tuple[StatLine, ...]
    top_hitters: tuple[str, ...]
    top_pitchers: tuple[str, ...]


@dataclass(frozen=True)
class GameSummary:
    game_pk: int
    away_team: str
    home_team: str
    away_team_id: int | None
    home_team_id: int | None
    status: str
    start_time: str
    away_pitcher: str
    home_pitcher: str
    weak_pitchers: tuple[str, ...]

    @property
    def matchup(self) -> str:
        return f"{self.away_team} @ {self.home_team}"


@dataclass(frozen=True)
class PitcherReport:
    team_name: str
    pitcher_name: str
    status: str
    stats: tuple[StatLine, ...]


@dataclass(frozen=True)
class OffenseReport:
    team_name: str
    opponent_pitcher: str
    outlook: str
    roster_summary: str
    top_hitters: tuple[str, ...]


@dataclass(frozen=True)
class GameDetail:
    summary: GameSummary
    pitchers: tuple[PitcherReport, ...]
    offenses: tuple[OffenseReport, ...]


def clear_data_caches() -> None:
    _load_team_options.cache_clear()
    _load_player_team_map.cache_clear()
    _load_player_options.cache_clear()
    _load_streak_map.cache_clear()


def _load_json(path: Path, default):
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return default


def _safe_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _format_decimal(value, digits: int = 3, default: str = "N/A") -> str:
    if value in {None, "", "N/A"}:
        return default
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return str(value)
    return f"{numeric:.{digits}f}"


def _format_value(value, default: str = "N/A") -> str:
    if value in {None, ""}:
        return default
    return str(value)


def _classify_bucket(stats: dict) -> str:
    avg_value = _safe_float(stats.get("avg"), default=-1.0)
    if avg_value < 0:
        return "Unknown"
    if avg_value >= 0.280:
        return "Strong"
    if avg_value >= 0.225:
        return "Bubble"
    return "Weak"


def _match_sort_key(query: str, candidate: str) -> tuple[int, int, str]:
    normalized_query = query.lower().strip()
    normalized_candidate = candidate.lower()
    if not normalized_query:
        return (3, 0, normalized_candidate)
    if normalized_candidate == normalized_query:
        return (0, 0, normalized_candidate)
    if normalized_candidate.startswith(normalized_query):
        return (1, 0, normalized_candidate)
    location = normalized_candidate.find(normalized_query)
    if location >= 0:
        return (2, location, normalized_candidate)
    return (3, 0, normalized_candidate)


@lru_cache(maxsize=1)
def _load_team_options() -> tuple[TeamOption, ...]:
    raw_teams = _load_json(TEAMS_FILE, [])
    teams: list[TeamOption] = []
    for raw_team in raw_teams:
        try:
            team_id = int(raw_team.get("id"))
        except (TypeError, ValueError):
            continue
        teams.append(
            TeamOption(
                team_id=team_id,
                name=raw_team.get("name", "Unknown Team"),
                abbreviation=raw_team.get("abbreviation", ""),
                season=raw_team.get("season"),
            )
        )
    return tuple(sorted(teams, key=lambda team: team.name.lower()))


@lru_cache(maxsize=1)
def _load_player_team_map() -> dict[int, str]:
    teams_by_id = {team.team_id: team.name for team in _load_team_options()}
    player_teams: dict[int, str] = {}
    for roster_path in ROSTERS_DIR.glob("*.json"):
        try:
            team_id = int(roster_path.stem)
        except ValueError:
            continue
        team_name = teams_by_id.get(team_id, "Unknown Team")
        roster = _load_json(roster_path, [])
        for player in roster:
            player_id = player.get("person", {}).get("id")
            if player_id is None:
                continue
            player_teams[int(player_id)] = team_name
    return player_teams


@lru_cache(maxsize=1)
def _load_player_options() -> tuple[PlayerOption, ...]:
    player_teams = _load_player_team_map()
    players: dict[int, PlayerOption] = {}

    for player_path in PLAYERS_DIR.glob("*.json"):
        player_data = _load_json(player_path, {})
        try:
            player_id = int(player_data.get("id", player_path.stem))
        except (TypeError, ValueError):
            continue
        name = player_data.get("fullName")
        if not name:
            continue
        position = player_data.get("position") or player_data.get("primaryPosition", {}).get("abbreviation", "")
        team_name = player_data.get("currentTeam", {}).get("name") or player_teams.get(player_id, "Unknown Team")
        players[player_id] = PlayerOption(
            player_id=player_id,
            name=name,
            position=position,
            team_name=team_name,
        )

    if not players:
        for roster_path in ROSTERS_DIR.glob("*.json"):
            roster = _load_json(roster_path, [])
            for player in roster:
                player_id = player.get("person", {}).get("id")
                if player_id is None:
                    continue
                players[int(player_id)] = PlayerOption(
                    player_id=int(player_id),
                    name=player.get("person", {}).get("fullName", "Unknown Player"),
                    position=player.get("position", {}).get("abbreviation", ""),
                    team_name=player_teams.get(int(player_id), "Unknown Team"),
                )

    return tuple(sorted(players.values(), key=lambda player: player.name.lower()))


@lru_cache(maxsize=1)
def _load_streak_map() -> dict[int, int]:
    detailed = _load_json(DETAILED_STREAKS_FILE, [])
    if detailed:
        return {
            int(entry["player_id"]): int(entry.get("streak", 0))
            for entry in detailed
            if entry.get("player_id") is not None
        }

    basic = _load_json(HIT_STREAKS_FILE, [])
    if not basic:
        return {}

    player_lookup = {player.name.lower(): player.player_id for player in _load_player_options()}
    streak_map: dict[int, int] = {}
    for entry in basic:
        player_id = player_lookup.get(str(entry.get("name", "")).lower())
        if player_id is None:
            continue
        streak_map[player_id] = int(entry.get("streak", 0))
    return streak_map


def data_snapshot() -> dict[str, int]:
    return {
        "teams": len(_load_team_options()),
        "rosters": len(list(ROSTERS_DIR.glob("*.json"))),
        "players": len(list(PLAYERS_DIR.glob("*.json"))),
        "matchup_cache_files": len(list((DATA_DIR / "matchup_cache").glob("*.json"))) if (DATA_DIR / "matchup_cache").exists() else 0,
    }


def search_team_options(query: str, limit: int = 25) -> list[TeamOption]:
    teams = list(_load_team_options())
    teams.sort(key=lambda team: _match_sort_key(query, team.name))
    if query:
        normalized_query = query.lower().strip()
        teams = [team for team in teams if normalized_query in team.name.lower()]
    return teams[:limit]


def search_player_options(query: str, limit: int = 25) -> list[PlayerOption]:
    players = list(_load_player_options())
    players.sort(key=lambda player: _match_sort_key(query, player.name))
    if query:
        normalized_query = query.lower().strip()
        players = [player for player in players if normalized_query in player.name.lower()]
    return players[:limit]


def _resolve_team(team_name: str) -> TeamOption | None:
    matches = search_team_options(team_name, limit=25)
    if not matches:
        return None
    normalized = team_name.lower().strip()
    for match in matches:
        if match.name.lower() == normalized:
            return match
    return matches[0]


def _resolve_player(player_name: str) -> PlayerOption | None:
    matches = search_player_options(player_name, limit=25)
    if not matches:
        return None
    normalized = player_name.lower().strip()
    for match in matches:
        if match.name.lower() == normalized:
            return match
    return matches[0]


def _resolve_player_by_id(player_id: int) -> PlayerOption | None:
    for player in _load_player_options():
        if player.player_id == player_id:
            return player
    return None


def _resolve_team_by_id(team_id: int) -> TeamOption | None:
    for team in _load_team_options():
        if team.team_id == team_id:
            return team
    return None


def _player_stats_path(player_id: int) -> Path:
    return PLAYERS_DIR / f"{player_id}.json"


def _save_player_stats(player: PlayerOption) -> Path:
    group = "pitching" if player.position == "P" else "hitting"
    stats_response = fetch_player_stats(player.player_id, group)
    extracted_stats: dict = {}

    if stats_response and len(stats_response) > 0:
        splits = stats_response[0].get("splits", [])
        if splits and len(splits) > 0:
            extracted_stats = dict(splits[0].get("stat", {}))

    if not extracted_stats:
        raise LookupError(f"No {group} stats were returned for {player.name}.")

    extracted_stats["id"] = player.player_id
    extracted_stats["fullName"] = player.name
    extracted_stats["position"] = player.position
    extracted_stats["currentTeam"] = {"name": player.team_name}

    player_path = _player_stats_path(player.player_id)
    player_path.parent.mkdir(parents=True, exist_ok=True)
    with player_path.open("w", encoding="utf-8") as handle:
        json.dump(extracted_stats, handle, indent=4)

    return player_path


def _stringify_player_stat_value(key: str, value, team_name: str) -> str:
    if key == "currentTeam":
        if isinstance(value, dict):
            return value.get("name", team_name)
        return team_name
    return _format_value(value)


def _build_full_player_stats(player_data: dict, team_name: str, streak: int) -> tuple[StatLine, ...]:
    full_stats: list[StatLine] = []
    for key, value in player_data.items():
        if key == "currentTeam":
            continue
        full_stats.append(StatLine(key, _stringify_player_stat_value(key, value, team_name)))

    if not any(stat.label.lower() == "streak" for stat in full_stats):
        full_stats.append(StatLine("streak", str(streak)))

    return tuple(full_stats)


def _build_recent_games(player_id: int, group: str, limit: int = 5) -> tuple[RecentGame, ...]:
    try:
        season = datetime.now().year
        response = requests.get(
            f"{BASE_URL}/people/{player_id}/stats",
            params={"stats": "gameLog", "group": group, "season": season},
            timeout=20,
        )
        response.raise_for_status()
        stats = response.json().get("stats", [])
        if not stats:
            return ()

        today = date.today()
        games = []
        for split in stats[0].get("splits", []):
            game_date = split.get("date")
            if not game_date:
                continue
            try:
                parsed_date = datetime.strptime(game_date, "%Y-%m-%d").date()
            except ValueError:
                continue
            if parsed_date > today:
                continue
            games.append(split)

        games.sort(key=lambda split: split.get("date", ""), reverse=True)
        recent_games: list[RecentGame] = []
        for split in games[:limit]:
            opponent = split.get("opponent", {}).get("name") or "Unknown"
            result = "W" if split.get("isWin") else "L"
            stat = split.get("stat", {})
            if group == "pitching":
                summary = (
                    f"{_format_value(stat.get('inningsPitched'))} IP | "
                    f"{_format_value(stat.get('strikeOuts'))} K | "
                    f"{_format_value(stat.get('earnedRuns'))} ER | "
                    f"{_format_value(stat.get('baseOnBalls'))} BB"
                )
            else:
                summary = (
                    f"{_format_value(stat.get('hits'))} H | "
                    f"{_format_value(stat.get('homeRuns'))} HR | "
                    f"{_format_value(stat.get('rbi'))} RBI | "
                    f"{_format_value(stat.get('runs'))} R"
                )
            recent_games.append(
                RecentGame(
                    date=split.get("date", "N/A"),
                    opponent=opponent,
                    result=result,
                    summary=summary,
                )
            )
        return tuple(recent_games)
    except requests.RequestException:
        return ()


def build_player_card(player_name: str) -> PlayerCard:
    player = _resolve_player(player_name)
    if player is None:
        raise LookupError(f"Player '{player_name}' was not found in local player data.")
    return build_player_card_by_id(player.player_id)


def refresh_player_card(player_name: str) -> PlayerCard:
    player = _resolve_player(player_name)
    if player is None:
        raise LookupError(f"Player '{player_name}' was not found in local player data.")
    return refresh_player_card_by_id(player.player_id)


def refresh_player_card_by_id(player_id: int) -> PlayerCard:
    player = _resolve_player_by_id(player_id)
    if player is None:
        raise LookupError(f"Player ID {player_id} was not found in local player data.")

    _save_player_stats(player)
    return build_player_card_by_id(player_id)


def build_player_card_by_id(player_id: int) -> PlayerCard:
    player = _resolve_player_by_id(player_id)
    if player is None:
        raise LookupError(f"Player ID {player_id} was not found in local player data.")

    player_data = _load_json(_player_stats_path(player.player_id), {})
    if not player_data:
        raise LookupError(
            f"Local stats for '{player.name}' are missing. Run pull-player-stats or update-all first."
        )

    position = player.position or player_data.get("position", "")
    team_name = player.team_name or player_data.get("currentTeam", {}).get("name", "Unknown Team")
    is_pitcher = position == "P"
    streak = _load_streak_map().get(player.player_id, 0)

    if is_pitcher:
        stats = (
            StatLine("ERA", _format_value(player_data.get("era"))),
            StatLine("WHIP", _format_value(player_data.get("whip"))),
            StatLine("IP", _format_value(player_data.get("inningsPitched"))),
            StatLine("K/9", _format_value(player_data.get("strikeoutsPer9Inn"))),
            StatLine("BB/9", _format_value(player_data.get("walksPer9Inn"))),
            StatLine("W-L", f"{_format_value(player_data.get('wins'), '0')}-{_format_value(player_data.get('losses'), '0')}"),
        )
        summary = f"{team_name} | Pitcher | Player ID {player.player_id}"
        recent_games = _build_recent_games(player.player_id, "pitching")
    else:
        stats = (
            StatLine("AVG", _format_value(player_data.get("avg"))),
            StatLine("OBP", _format_value(player_data.get("obp"))),
            StatLine("SLG", _format_value(player_data.get("slg"))),
            StatLine("OPS", _format_value(player_data.get("ops"))),
            StatLine("HR", _format_value(player_data.get("homeRuns"))),
            StatLine("RBI", _format_value(player_data.get("rbi"))),
            StatLine("Streak", str(streak)),
        )
        summary = f"{team_name} | {position or 'Hitter'} | Player ID {player.player_id}"
        recent_games = _build_recent_games(player.player_id, "hitting")

    return PlayerCard(
        player_id=player.player_id,
        name=player.name,
        team_name=team_name,
        position=position or "N/A",
        is_pitcher=is_pitcher,
        summary=summary,
        stats=stats,
        full_stats=_build_full_player_stats(player_data, team_name, streak),
        recent_games=recent_games,
    )


def _build_team_roster_lines(team_id: int) -> tuple[list[str], list[str]]:
    streak_map = _load_streak_map()
    roster_path = ROSTERS_DIR / f"{team_id}.json"
    roster = _load_json(roster_path, [])
    if not roster:
        roster = fetch_roster(team_id)

    hitters: list[tuple[float, str]] = []
    pitchers: list[tuple[float, str]] = []
    for roster_player in roster:
        player_id = roster_player.get("person", {}).get("id")
        if player_id is None:
            continue
        name = roster_player.get("person", {}).get("fullName", "Unknown Player")
        position = roster_player.get("position", {}).get("abbreviation", "")
        stats = _load_json(_player_stats_path(int(player_id)), {})

        if position == "P":
            era = _safe_float(stats.get("era"), default=99.99)
            whip = _format_value(stats.get("whip"))
            line = f"{name} ({position}) - ERA {_format_value(stats.get('era'))}, WHIP {whip}"
            pitchers.append((era, line))
            continue

        avg_value = _safe_float(stats.get("avg"), default=-1.0)
        tier = _classify_bucket(stats) if stats else "Unknown"
        streak = streak_map.get(int(player_id), 0)
        line = (
            f"{name} ({position}) - AVG {_format_value(stats.get('avg'))}, "
            f"OPS {_format_value(stats.get('ops'))}, HR {_format_value(stats.get('homeRuns'))}, "
            f"Streak {streak}, Tier {tier}"
        )
        hitters.append((avg_value, line))

    hitters.sort(key=lambda entry: entry[0], reverse=True)
    pitchers.sort(key=lambda entry: entry[0])
    return ([line for _, line in hitters[:5]], [line for _, line in pitchers[:4]])


def build_team_card(team_name: str) -> TeamCard:
    team = _resolve_team(team_name)
    if team is None:
        raise LookupError(f"Team '{team_name}' was not found in local team data.")
    return build_team_card_by_id(team.team_id)


def build_team_card_by_id(team_id: int) -> TeamCard:
    team = _resolve_team_by_id(team_id)
    if team is None:
        raise LookupError(f"Team ID {team_id} was not found in local team data.")

    stats = fetch_team_stats(team.team_id)
    stat_lines = (
        StatLine("AVG", _format_value(stats.get("avg"))),
        StatLine("OBP", _format_value(stats.get("obp"))),
        StatLine("SLG", _format_value(stats.get("slg"))),
        StatLine("OPS", _format_value(stats.get("ops"))),
        StatLine("HR", _format_value(stats.get("homeRuns"))),
        StatLine("RBI", _format_value(stats.get("rbi"))),
        StatLine("SB", _format_value(stats.get("stolenBases"))),
    )
    top_hitters, top_pitchers = _build_team_roster_lines(team.team_id)
    summary = f"Team ID {team.team_id} | Season {team.season or 'N/A'}"
    return TeamCard(
        team_id=team.team_id,
        name=team.name,
        abbreviation=team.abbreviation,
        season=team.season,
        summary=summary,
        stats=stat_lines,
        top_hitters=tuple(top_hitters),
        top_pitchers=tuple(top_pitchers),
    )


def _format_game_time(game_datetime: str) -> str:
    if not game_datetime:
        return "TBD"
    try:
        parsed = datetime.fromisoformat(game_datetime.replace("Z", "+00:00"))
        if EASTERN_TIMEZONE is not None:
            return parsed.astimezone(EASTERN_TIMEZONE).strftime("%I:%M %p ET")
        return parsed.strftime("%I:%M %p UTC")
    except ValueError:
        return "TBD"


def _summarize_games(date_text: str, force_refresh: bool = False) -> list[tuple[GameSummary, dict]]:
    games = fetch_games_for_date(date_text, use_cache=not force_refresh)
    summaries: list[tuple[GameSummary, dict]] = []
    for game in games:
        home_team = game.get("teams", {}).get("home", {}).get("team", {})
        away_team = game.get("teams", {}).get("away", {}).get("team", {})
        home_pitcher = game.get("home_pitcher", {})
        away_pitcher = game.get("away_pitcher", {})
        weak_pitchers = []
        for pitcher in (home_pitcher, away_pitcher):
            if pitcher and pitcher.get("fullName") != "TBD" and is_weak_pitcher(pitcher.get("stats", {})):
                weak_pitchers.append(pitcher.get("fullName", "Unknown"))

        summary = GameSummary(
            game_pk=int(game.get("gamePk")),
            away_team=away_team.get("name", "Unknown"),
            home_team=home_team.get("name", "Unknown"),
            away_team_id=away_team.get("id"),
            home_team_id=home_team.get("id"),
            status=game.get("status", {}).get("detailedState", "Unknown"),
            start_time=_format_game_time(game.get("gameDate", "")),
            away_pitcher=away_pitcher.get("fullName", "TBD"),
            home_pitcher=home_pitcher.get("fullName", "TBD"),
            weak_pitchers=tuple(weak_pitchers),
        )
        summaries.append((summary, game))
    return summaries


def get_matchup_summaries(date_text: str, force_refresh: bool = False) -> list[GameSummary]:
    return [summary for summary, _ in _summarize_games(date_text, force_refresh=force_refresh) if summary.weak_pitchers]


def get_all_game_summaries(date_text: str, force_refresh: bool = False) -> list[GameSummary]:
    return [summary for summary, _ in _summarize_games(date_text, force_refresh=force_refresh)]


def _build_pitcher_report(team_name: str, pitcher: dict) -> PitcherReport:
    stats = pitcher.get("stats", {})
    return PitcherReport(
        team_name=team_name,
        pitcher_name=pitcher.get("fullName", "TBD"),
        status="Weak" if pitcher and pitcher.get("fullName") != "TBD" and is_weak_pitcher(stats) else "Strong",
        stats=(
            StatLine("ERA", _format_value(stats.get("era"))),
            StatLine("WHIP", _format_value(stats.get("whip"))),
            StatLine("K/9", _format_value(stats.get("strikeoutsPer9Inn"))),
            StatLine("BB/9", _format_value(stats.get("walksPer9Inn"))),
            StatLine("IP", _format_value(stats.get("inningsPitched"))),
        ),
    )


def _rank_hitter_line(player_name: str, position: str, stats: dict, streak: int) -> tuple[float, str]:
    avg_value = _safe_float(stats.get("avg"), default=-1.0)
    tier = classify_hitter(stats).encode("ascii", "ignore").decode() if stats else "N/A"
    line = (
        f"{player_name} ({position}) - AVG {_format_value(stats.get('avg'))}, "
        f"OPS {_format_value(stats.get('ops'))}, HR {_format_value(stats.get('homeRuns'))}, "
        f"Streak {streak}, Tier {tier}"
    )
    return avg_value, line


def _build_offense_report(team_id: int | None, team_name: str, opponent_pitcher: dict) -> OffenseReport:
    if team_id is None:
        return OffenseReport(
            team_name=team_name,
            opponent_pitcher=opponent_pitcher.get("fullName", "TBD"),
            outlook="No team ID available for this matchup.",
            roster_summary="Roster data unavailable.",
            top_hitters=(),
        )

    streak_map = _load_streak_map()
    roster = fetch_roster(team_id)
    ranked_hitters: list[tuple[float, str]] = []
    strong_count = 0
    bubble_count = 0
    weak_count = 0

    for player in roster:
        position = player.get("position", {}).get("abbreviation", "")
        if position == "P":
            continue
        player_id = player.get("person", {}).get("id")
        player_name = player.get("person", {}).get("fullName", "Unknown Player")
        if player_id is None:
            continue
        stats = _load_json(_player_stats_path(int(player_id)), {})
        tier = _classify_bucket(stats) if stats else "Unknown"
        if tier == "Strong":
            strong_count += 1
        elif tier == "Bubble":
            bubble_count += 1
        else:
            weak_count += 1
        ranked_hitters.append(_rank_hitter_line(player_name, position, stats, streak_map.get(int(player_id), 0)))

    ranked_hitters.sort(key=lambda entry: entry[0], reverse=True)
    total_hitters = len(ranked_hitters)
    weak_pitcher = opponent_pitcher and opponent_pitcher.get("fullName") != "TBD" and is_weak_pitcher(opponent_pitcher.get("stats", {}))
    if weak_pitcher and strong_count >= 3:
        outlook = "Strong opportunity against a weak probable pitcher."
    elif weak_pitcher:
        outlook = "Weak probable pitcher, but the lineup data is mixed."
    else:
        outlook = "More balanced matchup against a stronger probable pitcher."

    roster_summary = (
        f"{total_hitters} hitters tracked | "
        f"Strong {strong_count} | Bubble {bubble_count} | Weak/Unknown {weak_count}"
    )
    return OffenseReport(
        team_name=team_name,
        opponent_pitcher=opponent_pitcher.get("fullName", "TBD"),
        outlook=outlook,
        roster_summary=roster_summary,
        top_hitters=tuple(line for _, line in ranked_hitters[:5]),
    )


def build_game_detail(date_text: str, game_pk: int, force_refresh: bool = False) -> GameDetail:
    for summary, raw_game in _summarize_games(date_text, force_refresh=force_refresh):
        if summary.game_pk != game_pk:
            continue

        home_pitcher = raw_game.get("home_pitcher", {})
        away_pitcher = raw_game.get("away_pitcher", {})
        pitchers = (
            _build_pitcher_report(summary.home_team, home_pitcher),
            _build_pitcher_report(summary.away_team, away_pitcher),
        )
        offenses = (
            _build_offense_report(summary.away_team_id, summary.away_team, home_pitcher),
            _build_offense_report(summary.home_team_id, summary.home_team, away_pitcher),
        )
        return GameDetail(summary=summary, pitchers=pitchers, offenses=offenses)

    raise LookupError(f"Game {game_pk} was not found for {date_text}.")


def get_streak_leaders(limit: int = 10) -> list[dict[str, str | int]]:
    streaks = _load_json(HIT_STREAKS_FILE, [])
    if not streaks:
        return []
    return sorted(streaks, key=lambda entry: int(entry.get("streak", 0)), reverse=True)[:limit]
