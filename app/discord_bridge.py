from __future__ import annotations

from dataclasses import dataclass
import socket
import threading
import time
from collections.abc import Callable, Sequence

import uvicorn
from rich.console import Console

import quantum_edge


@dataclass(frozen=True)
class CommandResult:
    title: str
    text: str


class CaptureConsole(Console):
    """Rich console that records output and can satisfy scripted prompts."""

    def __init__(self, scripted_inputs: Sequence[str] | None = None):
        super().__init__(record=True, force_terminal=False, color_system=None, width=120)
        self._scripted_inputs = iter(scripted_inputs or ())

    def input(self, prompt: str = "", *, stream=None) -> str:
        if prompt:
            self.print(prompt, end="")
        try:
            return next(self._scripted_inputs)
        except StopIteration as exc:
            raise RuntimeError("This command requires interactive input that was not provided.") from exc


def _capture_command_output(
    title: str,
    callback: Callable[[], None],
    scripted_inputs: Sequence[str] | None = None,
) -> CommandResult:
    original_console = quantum_edge.console
    capture_console = CaptureConsole(scripted_inputs=scripted_inputs)
    quantum_edge.console = capture_console
    try:
        callback()
    finally:
        quantum_edge.console = original_console

    text = capture_console.export_text(styles=False).strip()
    if not text:
        text = f"{title} completed with no output."
    return CommandResult(title=title, text=text)


def run_pull_teams() -> CommandResult:
    return _capture_command_output("pull-teams", quantum_edge.pull_teams)


def run_pull_rosters() -> CommandResult:
    return _capture_command_output("pull-rosters", quantum_edge.pull_rosters)


def run_pull_player_stats() -> CommandResult:
    return _capture_command_output("pull-player-stats", quantum_edge.pull_player_stats)


def run_view_team(team_name: str) -> CommandResult:
    return _capture_command_output(f"view-team {team_name}", lambda: quantum_edge.view_team(team_name))


def run_view_player(player_name: str) -> CommandResult:
    return _capture_command_output(f"view-player {player_name}", lambda: quantum_edge.view_player(player_name))


def run_update_all() -> CommandResult:
    return _capture_command_output("update-all", quantum_edge.update_all)


def run_streaks() -> CommandResult:
    return _capture_command_output("streaks", quantum_edge.streaks)


def run_matchup_report(
    date: str,
    game_number: int | None = None,
    force_refresh: bool = False,
    selection: str | None = None,
) -> CommandResult:
    if selection is not None:
        scripted_inputs = [selection]
    elif game_number is None:
        scripted_inputs = ["all"]
    else:
        scripted_inputs = [str(game_number), "", "back"]
    title = "refresh_report" if force_refresh else "matchup_report"
    return _capture_command_output(
        f"{title} {date}",
        lambda: quantum_edge.matchup_report(date=date, force_refresh=force_refresh),
        scripted_inputs=scripted_inputs,
    )


def run_all_games(date: str, game_number: int | None = None, selection: str | None = None) -> CommandResult:
    if selection is not None:
        scripted_inputs = [selection]
    elif game_number is None:
        scripted_inputs = ["back"]
    else:
        scripted_inputs = [str(game_number), "", "back"]
    return _capture_command_output(
        f"all-games {date}",
        lambda: quantum_edge.all_games(date=date),
        scripted_inputs=scripted_inputs,
    )


def run_clear_cache() -> CommandResult:
    return _capture_command_output("clear_cache", quantum_edge.clear_cache)


def run_update_streaks() -> CommandResult:
    return _capture_command_output("update-streaks", quantum_edge.update_streaks)


_server_lock = threading.Lock()
_server_thread: threading.Thread | None = None
_server_host = "127.0.0.1"
_server_port = 8000


def _probe_host(host: str) -> str:
    return "127.0.0.1" if host in {"0.0.0.0", "::"} else host


def _is_listening(host: str, port: int) -> bool:
    probe_host = _probe_host(host)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.25)
        return sock.connect_ex((probe_host, port)) == 0


def start_web_server(host: str = "127.0.0.1", port: int = 8000) -> CommandResult:
    global _server_thread, _server_host, _server_port

    with _server_lock:
        if _server_thread and _server_thread.is_alive():
            return CommandResult(
                title="serve",
                text=f"Quantum Edge web server is already running at http://{_probe_host(_server_host)}:{_server_port}",
            )

        if _is_listening(host, port):
            return CommandResult(
                title="serve",
                text=(
                    f"Port {port} on {host} is already in use. "
                    f"If that is Quantum Edge, open http://{_probe_host(host)}:{port}. "
                    "Otherwise choose a different port."
                ),
            )

        def run_server() -> None:
            uvicorn.run("app.web_main:app", host=host, port=port, reload=False, log_level="info")

        _server_host = host
        _server_port = port
        _server_thread = threading.Thread(target=run_server, name="quantum-edge-web", daemon=True)
        _server_thread.start()

    time.sleep(1.5)
    if _is_listening(host, port):
        text = f"Quantum Edge web server started at http://{_probe_host(host)}:{port}"
    else:
        text = (
            f"Quantum Edge web server thread started for http://{_probe_host(host)}:{port}, "
            "but the port is not accepting connections yet."
        )

    return CommandResult(title="serve", text=text)
