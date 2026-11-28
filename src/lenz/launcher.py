from __future__ import annotations

import os
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path
import tkinter as tk
from tkinter import messagebox, ttk

from .config import SOURCES
from .ui_layout import (
    ScrollablePage,
    apply_lenz_windows_identity,
    build_workspace_header,
    configure_lenz_theme,
    set_preferred_window_size,
)


PROJECT_ROOT = Path(__file__).resolve().parents[2]
QUICK_START_PATH = PROJECT_ROOT / "START_HERE.html"


class LENZLauncher(tk.Tk):
    def __init__(self) -> None:
        apply_lenz_windows_identity()
        super().__init__()
        self.title("LENZ")
        set_preferred_window_size(self, 760, 660)
        self.minsize(560, 420)
        self.resizable(True, True)
        self._live_warm_started = False
        self._live_warm_after_id: str | None = None
        self._configure_styles()
        self._build()
        if SOURCES["live"].kind == "live-ip21":
            self._live_warm_after_id = self.after_idle(
                self._start_live_warmup
            )

    def _configure_styles(self) -> None:
        configure_lenz_theme(self)

    def _build(self) -> None:
        source = SOURCES["live"]
        test_mode = source.kind != "live-ip21"
        source_description = (
            source.label
            if test_mode
            else "live, read-only Aspen IP.21 data"
        )
        tag_description = (
            f"Search {source.label} tags" if test_mode else "Search live IP.21 tags"
        )
        self.page = ScrollablePage(
            self,
            padding=22,
            minimum_content_width=540,
        )
        self.page.pack(fill="both", expand=True)
        root = self.page.content
        header, _action = build_workspace_header(
            root,
            title="LENZ",
            subtitle=f"Simple engineering tools using {source_description}.",
            title_style="PL.Hero.TLabel",
            padding=(0, 0, 0, 8 if not test_mode else 18),
        )
        header.pack(fill="x")
        self.live_status_var = tk.StringVar(
            value=(
                "Preparing the searchable Aspen tag list…"
                if not test_mode
                else ""
            )
        )
        if not test_mode:
            ttk.Label(
                root,
                textvariable=self.live_status_var,
                style="PL.Subtitle.TLabel",
                wraplength=650,
            ).pack(anchor="w", pady=(0, 16))

        u_value = ttk.LabelFrame(root, text="Heat exchanger performance", padding=12)
        u_value.pack(fill="x")
        ttk.Button(
            u_value,
            text="Analyze Heat Exchanger U-Value",
            style="PL.Card.TButton",
            command=lambda: self._launch("lenz.u_value.app"),
        ).pack(fill="x")
        ttk.Label(
            u_value,
            text=(
                "Open a fictional demo exchanger or configure your own, apply operating conditions, "
                "compare U before and after cleaning, and review duty balance. "
                "Areas, tags, Cp values, and glycerine handling remain editable."
            ),
            style="PL.Subtitle.TLabel",
            wraplength=650,
        ).pack(anchor="w", pady=(6, 0))

        pull = ttk.LabelFrame(
            root,
            text="Explore and analyze process data",
            padding=12,
        )
        pull.pack(fill="x", pady=(10, 0))
        ttk.Button(
            pull,
            text="Explore and Analyze Tags",
            style="PL.Card.TButton",
            command=lambda: self._launch("lenz.app"),
        ).pack(fill="x")
        ttk.Label(
            pull,
            text=(
                f"{tag_description}, add configured U-values or one-time data, "
                "add timestamped events, apply same-time or pre-process "
                "conditions, preview trends, and export from one Explore workflow."
            ),
            style="PL.Subtitle.TLabel",
            wraplength=650,
        ).pack(anchor="w", pady=(6, 0))

        ttk.Button(
            root,
            text="Run a Wash Event Study",
            style="PL.Card.TButton",
            command=lambda: self._launch("lenz.event_study.app"),
        ).pack(fill="x", pady=(10, 0))

        links = ttk.Frame(root)
        links.pack(fill="x", pady=(14, 0))
        ttk.Button(links, text="Open quick start", command=self._open_guide).pack(
            side="left"
        )
        self.exit_button = ttk.Button(
            links,
            text="Exit",
            command=self.destroy,
        )
        self.exit_button.pack(side="right")

    def _start_live_warmup(self) -> None:
        self._live_warm_after_id = None
        if self._live_warm_started:
            return
        self._live_warm_started = True
        self.live_status_var.set(
            "Connecting to live Aspen and preparing the searchable tag list…"
        )
        threading.Thread(
            target=self._warm_live_worker,
            daemon=True,
        ).start()

    def _warm_live_worker(self) -> None:
        try:
            from .live_ip21 import warm_live_ip21

            result = warm_live_ip21()
        except Exception as exc:  # noqa: BLE001 - launcher warm-up is nonblocking
            message = (
                "Aspen warm-up was deferred; a section will retry when opened. "
                f"{exc}"
            )
        else:
            if getattr(result, "catalog_stale", False):
                message = (
                    f"Aspen ready for all sections: {len(result.tags):,} "
                    "cached tags available immediately; the tag list is being "
                    "refreshed in the background."
                )
            else:
                source = (
                    "shared cache"
                    if result.catalog_from_cache
                    else "live IP.21"
                )
                message = (
                    f"Aspen ready for all sections: {len(result.tags):,} tags "
                    f"loaded from {source}."
                )
        try:
            self.after(
                0,
                lambda value=message: self.live_status_var.set(value),
            )
        except (tk.TclError, RuntimeError):
            pass

    def _launch(
        self, module: str, environment_overrides: dict[str, str] | None = None
    ) -> None:
        try:
            env = os.environ.copy()
            env["PYTHONPATH"] = str(PROJECT_ROOT / "src")
            env.update(environment_overrides or {})
            subprocess.Popen(
                [sys.executable, "-m", module],
                cwd=PROJECT_ROOT,
                env=env,
            )
        except Exception as error:
            messagebox.showerror("LENZ", str(error), parent=self)

    def _open_guide(self) -> None:
        guide = QUICK_START_PATH
        if guide.exists():
            webbrowser.open(guide.as_uri())
        else:
            messagebox.showwarning(
                "LENZ",
                "START_HERE.html was not found.",
                parent=self,
            )

def main() -> None:
    from .synthetic_data import ensure_default_demo

    ensure_default_demo(SOURCES["live"])
    LENZLauncher().mainloop()


if __name__ == "__main__":
    main()
