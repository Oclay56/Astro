from app.services.loader import fetch_teams, fetch_roster, fetch_player_stats
from app.services.mlb_api import (
    get_all_teams as api_get_all_teams,
    get_team_roster as api_get_team_roster,
    get_player_stats as api_get_player_stats,
)


def get_all_teams():
    """Compatibility wrapper used by the Typer CLI."""
    return api_get_all_teams()


def get_team_roster(team_id):
    """Compatibility wrapper used by the Typer CLI."""
    return api_get_team_roster(team_id)


def get_player_hitting_stats(player_id, season=2025):
    """Return hitting season stats for a player."""
    return api_get_player_stats(player_id, group="hitting", season=season)


def get_player_pitching_stats(player_id, season=2025):
    """Return pitching season stats for a player."""
    return api_get_player_stats(player_id, group="pitching", season=season)

# Example usage of the updated API logic
def collect_team_data():
    """Collect data for all teams."""
    teams = fetch_teams()
    for team in teams:
        team_id = team.get("id")
        team_name = team.get("name")
        print(f"Fetching roster for {team_name}...")
        roster = fetch_roster(team_id)
        for player in roster:
            player_id = player.get("person", {}).get("id")
            player_name = player.get("person", {}).get("fullName")
            print(f"Fetching stats for {player_name}...")
            stats = fetch_player_stats(player_id, group="hitting")
            print(stats)
