from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import subprocess
import tkinter as tk
from tkinter import messagebox, ttk

from PIL import Image, ImageDraw
import pystray


ROOT_DIR = Path(__file__).resolve().parent
STATE_DIR = ROOT_DIR / "data" / "runtime"
PYTHON_EXE = ROOT_DIR / ".venv" / "Scripts" / "python.exe"
PYTHONW_EXE = ROOT_DIR / ".venv" / "Scripts" / "pythonw.exe"
DISCORD_STDOUT_LOG = STATE_DIR / "discord_app.stdout.log"
DISCORD_STDERR_LOG = STATE_DIR / "discord_app.stderr.log"
CREATE_NEW_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@dataclass(frozen=True)
class LaunchTarget:
    key: str
    label: str
    command: tuple[str, ...]
    hidden: bool = False
    match_terms: tuple[str, ...] = ()


TARGETS: tuple[LaunchTarget, ...] = (
    LaunchTarget(
        key="cli",
        label="CLI",
        command=(str(PYTHON_EXE), str(ROOT_DIR / "quantum_edge.py"), "menu"),
        match_terms=("quantum_edge.py", "menu"),
    ),
    LaunchTarget(
        key="discord",
        label="Discord",
        command=(
            str(PYTHONW_EXE if PYTHONW_EXE.exists() else PYTHON_EXE),
            str(ROOT_DIR / "discord_bot.py"),
        ),
        hidden=True,
        match_terms=("discord_bot.py",),
    ),
)


def _terminate_pid(pid: int) -> None:
    subprocess.run(
        ["taskkill", "/PID", str(pid), "/T", "/F"],
        check=False,
        capture_output=True,
        text=True,
    )


def _powershell_literal(value: str) -> str:
    return value.replace("'", "''")


def _list_target_pids(target: LaunchTarget) -> list[int]:
    conditions = " -and ".join(
        f"$_.CommandLine -like '*{_powershell_literal(term)}*'" for term in target.match_terms
    ) or "$true"
    script = (
        "$ErrorActionPreference='SilentlyContinue'; "
        "Get-CimInstance Win32_Process | "
        "Where-Object { "
        "($_.Name -ieq 'python.exe' -or $_.Name -ieq 'pythonw.exe') "
        "-and $_.CommandLine "
        f"-and {conditions}"
        " } | Select-Object -ExpandProperty ProcessId"
    )
    completed = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        check=False,
        capture_output=True,
        text=True,
        creationflags=CREATE_NO_WINDOW,
    )
    if completed.returncode != 0 and not completed.stdout:
        return []
    return [int(line.strip()) for line in completed.stdout.splitlines() if line.strip().isdigit()]


def _build_tray_icon_image() -> Image.Image:
    image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((6, 6, 58, 58), radius=12, fill=(15, 118, 110, 255))
    draw.rounded_rectangle((18, 18, 46, 46), radius=8, outline=(255, 255, 255, 255), width=4)
    draw.line((24, 40, 40, 24), fill=(255, 255, 255, 255), width=4)
    return image


class LauncherApp:
    def __init__(self) -> None:
        self.root = tk.Tk()
        self.root.title("Quantum Edge Launcher")
        self.root.geometry("360x190")
        self.root.resizable(False, False)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.bind("<Unmap>", self._on_window_unmap)
        self.status_labels: dict[str, ttk.Label] = {}
        self.toggle_buttons: dict[str, ttk.Button] = {}
        self.tray_icon: pystray.Icon | None = None
        self.in_tray = False
        self.exiting = False

        self._build_ui()
        self._refresh_ui()
        self.root.after(1500, self._poll_processes)

    def _build_ui(self) -> None:
        frame = ttk.Frame(self.root, padding=16)
        frame.pack(fill="both", expand=True)

        title = ttk.Label(frame, text="Quantum Edge Launcher", font=("Segoe UI", 14, "bold"))
        title.pack(anchor="w")

        subtitle = ttk.Label(
            frame,
            text="Start or stop the CLI menu and Discord bot without pasting commands.",
            wraplength=320,
        )
        subtitle.pack(anchor="w", pady=(4, 14))

        for target in TARGETS:
            row = ttk.Frame(frame)
            row.pack(fill="x", pady=6)

            label = ttk.Label(row, text=target.label, width=14)
            label.pack(side="left")

            status = ttk.Label(row, text="", width=18)
            status.pack(side="left", padx=(0, 8))
            self.status_labels[target.key] = status

            button = ttk.Button(
                row,
                text="",
                command=lambda target_key=target.key: self._toggle_target(target_key),
                width=14,
            )
            button.pack(side="right")
            self.toggle_buttons[target.key] = button

        note = ttk.Label(
            frame,
            text="Minimize this window to send it to the tray. Discord runs hidden and logs to data/runtime.",
            foreground="#555555",
            wraplength=320,
        )
        note.pack(anchor="w", pady=(14, 0))

    def _toggle_target(self, target_key: str) -> None:
        target = next((item for item in TARGETS if item.key == target_key), None)
        if target is None:
            messagebox.showerror("Unknown Target", f"Unknown launcher target: {target_key}")
            return

        running_pids = _list_target_pids(target)
        if running_pids:
            for pid in running_pids:
                _terminate_pid(pid)
            self._refresh_ui()
            return

        if not PYTHON_EXE.exists():
            messagebox.showerror(
                "Missing Python",
                f"Virtualenv Python was not found at:\n{PYTHON_EXE}",
            )
            return

        self._start_target(target)
        self.root.after(800, self._refresh_ui)

    def _start_target(self, target: LaunchTarget) -> subprocess.Popen:
        if target.hidden:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            stdout_handle = DISCORD_STDOUT_LOG.open("a", encoding="utf-8")
            stderr_handle = DISCORD_STDERR_LOG.open("a", encoding="utf-8")
            try:
                process = subprocess.Popen(
                    target.command,
                    cwd=ROOT_DIR,
                    stdin=subprocess.DEVNULL,
                    stdout=stdout_handle,
                    stderr=stderr_handle,
                    creationflags=CREATE_NO_WINDOW,
                )
            finally:
                stdout_handle.close()
                stderr_handle.close()
            return process

        return subprocess.Popen(
            target.command,
            cwd=ROOT_DIR,
            creationflags=CREATE_NEW_CONSOLE,
        )

    def _refresh_ui(self) -> None:
        for target in TARGETS:
            running_pids = _list_target_pids(target)
            is_running = bool(running_pids)
            status_text = "Stopped"
            if is_running:
                status_text = "Running" if len(running_pids) == 1 else f"Running ({len(running_pids)})"

            self.status_labels[target.key].config(
                text=status_text
            )
            self.toggle_buttons[target.key].config(
                text=f"Stop {target.label}" if is_running else f"Run {target.label}"
            )

    def _poll_processes(self) -> None:
        self._refresh_ui()
        self.root.after(1500, self._poll_processes)

    def _on_window_unmap(self, event: tk.Event) -> None:
        if self.exiting or self.in_tray:
            return
        if self.root.state() == "iconic":
            self.root.after(0, self._minimize_to_tray)

    def _minimize_to_tray(self) -> None:
        if self.exiting or self.in_tray:
            return
        self.root.withdraw()
        self._show_tray_icon()

    def _show_tray_icon(self) -> None:
        if self.tray_icon is not None:
            return

        menu = pystray.Menu(
            pystray.MenuItem(
                "Open Launcher",
                lambda icon, item: self.root.after(0, self._restore_from_tray),
                default=True,
            ),
            pystray.MenuItem(
                "Exit Launcher",
                lambda icon, item: self.root.after(0, self._exit_from_tray),
            ),
        )
        self.tray_icon = pystray.Icon(
            "quantum-edge-launcher",
            _build_tray_icon_image(),
            "Quantum Edge Launcher",
            menu,
        )
        self.in_tray = True
        self.tray_icon.run_detached()

    def _hide_tray_icon(self) -> None:
        if self.tray_icon is None:
            self.in_tray = False
            return
        icon = self.tray_icon
        self.tray_icon = None
        self.in_tray = False
        icon.stop()

    def _restore_from_tray(self) -> None:
        self._hide_tray_icon()
        self.root.deiconify()
        self.root.state("normal")
        self.root.lift()
        self.root.focus_force()

    def _exit_from_tray(self) -> None:
        self.exiting = True
        self._hide_tray_icon()
        self.root.destroy()

    def _on_close(self) -> None:
        self.exiting = True
        self._hide_tray_icon()
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


def main() -> None:
    LauncherApp().run()


if __name__ == "__main__":
    main()
