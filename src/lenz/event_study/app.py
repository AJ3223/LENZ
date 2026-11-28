from __future__ import annotations

import os
import queue
import re
import subprocess
import sys
import threading
import webbrowser
from datetime import datetime, time
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Any

from lenz.config import SOURCES
from lenz.database import HistorianRepository
from lenz.models import TagIdentity
from lenz.tag_input import resolve_tag_import
from lenz.ui_layout import (
    NO_SAVED_CONFIG_LABEL,
    ScrollablePage,
    build_workspace_header,
    configure_lenz_theme,
    saved_config_selector_values,
    set_preferred_window_size,
)

from .analysis import run_analysis
from .models import AnalysisRequest, AnalysisSettings, StudyMetadata
from .study_config import (
    ROLE_NAMES,
    STUDY_CONFIG_DIR,
    available_studies,
    identity_from_dict,
    load_study,
    metadata_from_dict,
    save_study,
    settings_from_dict,
)


PROJECT_ROOT = Path(__file__).resolve().parents[3]
RESULTS_ROOT = PROJECT_ROOT / "outputs" / "studies"
ROLE_DEFINITIONS = (
    ("inlet_temperature", "Side 1 temperature in *"),
    ("outlet_temperature", "Side 1 temperature out *"),
    ("process_flow", "Flow 1 *"),
    ("wash_signal", "Wash on / off *"),
    ("demand_signal", "Side 2 condition"),
    ("production_signal", "Flow 2"),
    ("run_signal", "Running on / off"),
    ("utility_pressure", "Side 2 pressure"),
    ("controller_output", "Side 2 control"),
    ("utility_path_signal", "Side 2 path open"),
)


def parse_datetime(value: str, *, end_of_day: bool = False) -> datetime:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("Enter both a start and end date/time.")
    try:
        if len(cleaned) == 10:
            parsed_date = datetime.strptime(cleaned, "%Y-%m-%d").date()
            return datetime.combine(
                parsed_date, time.max if end_of_day else time.min
            )
        return datetime.fromisoformat(cleaned)
    except ValueError as error:
        raise ValueError(
            f"Invalid date/time {value!r}. Use YYYY-MM-DD or "
            "YYYY-MM-DD HH:MM[:SS]."
        ) from error


def _safe_name(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", value.strip())
    return cleaned.strip("_.") or "event_study"


class EventStudyApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("LENZ — Side 1 / Side 2 Analysis")
        set_preferred_window_size(self, 1100, 720)
        self.minsize(600, 420)

        self.source_by_label = {source.label: source for source in SOURCES.values()}
        self.repository = HistorianRepository(SOURCES["live"])
        self.tags: list[TagIdentity] = []
        self.filtered_tags: list[TagIdentity] = []
        self.selected_tags: list[TagIdentity] = []
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._filter_after_id: str | None = None
        self.last_output_directory: Path | None = None
        self.pending_study: dict[str, Any] | None = None
        self.study_paths: dict[str, Path] = {}
        self.start_new_study = (
            os.environ.get("LENZ_NEW_STUDY", "").strip() == "1"
        )

        self._configure_styles()
        self._build_ui()
        self._refresh_study_list()
        self.after(100, self._initial_load)
        self.after(150, self._poll_events)

    def _configure_styles(self) -> None:
        configure_lenz_theme(self)

    def _build_ui(self) -> None:
        self.page = ScrollablePage(
            self,
            padding=14,
            minimum_content_width=900,
        )
        self.page.pack(fill="both", expand=True)
        root = self.page.content
        header, _action = build_workspace_header(
            root,
            title="Side 1 / Side 2 Analysis",
            subtitle=(
                "Choose saved Side 1 and Side 2 measurements, then analyze them. "
                "LENZ creates a clear report, CSV files, and an Excel workbook."
            ),
        )
        header.pack(fill="x")

        preset = ttk.LabelFrame(root, text="1. Choose saved equipment", padding=9)
        preset.pack(fill="x")
        preset.columnconfigure(0, weight=1)
        self.study_var = tk.StringVar(value=NO_SAVED_CONFIG_LABEL)
        self.study_combo = ttk.Combobox(
            preset, textvariable=self.study_var, state="readonly"
        )
        self.study_combo.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        self.study_combo.bind(
            "<<ComboboxSelected>>",
            self._study_selection_changed,
        )
        self.reload_study_button = ttk.Button(
            preset,
            text="Reload",
            command=self._load_selected_study,
            state="disabled",
        )
        self.reload_study_button.grid(
            row=0,
            column=1,
            padx=3,
        )
        ttk.Button(
            preset, text="Set up new equipment…", command=self._new_study
        ).grid(row=0, column=2, padx=(3, 0))
        self.setup_button = ttk.Button(
            preset, text="Review or change setup", command=self._toggle_setup
        )
        self.setup_button.grid(row=0, column=3, padx=(7, 0))
        ttk.Button(
            preset, text="Save configuration…", command=self._save_study
        ).grid(row=0, column=4, padx=(7, 0))
        self.study_summary_var = tk.StringVar(
            value="Loading the saved setup…"
        )
        ttk.Label(
            preset,
            textvariable=self.study_summary_var,
            style="Sub.TLabel",
        ).grid(row=1, column=0, columnspan=5, sticky="w", pady=(5, 0))

        self.notebook = ttk.Notebook(root)
        self.context_tab = ttk.Frame(self.notebook, padding=10)
        self.tags_tab = ttk.Frame(self.notebook, padding=10)
        self.rules_tab = ttk.Frame(self.notebook, padding=10)
        self.notebook.add(self.context_tab, text="Equipment and Dates")
        self.notebook.add(self.tags_tab, text="Measurements")
        self.notebook.add(self.rules_tab, text="Wash and Operating Rules")
        self._build_context_tab()
        self._build_tags_tab()
        self._build_rules_tab()

        quick = ttk.LabelFrame(root, text="2. Choose the history to analyze", padding=10)
        quick.pack(fill="x", pady=(10, 0))
        self.quick_frame = quick
        quick.columnconfigure(0, weight=1)
        quick.columnconfigure(1, weight=1)
        ttk.Label(quick, text="Start").grid(row=0, column=0, sticky="w")
        ttk.Label(quick, text="End").grid(row=0, column=1, sticky="w")
        ttk.Entry(quick, textvariable=self.start_var).grid(
            row=1, column=0, sticky="ew", padx=(0, 8)
        )
        ttk.Entry(quick, textvariable=self.end_var).grid(row=1, column=1, sticky="ew")
        ttk.Label(
            quick,
            text=(
                "The saved tags and valid-operation rules are applied automatically. "
                "Open the setup only when the saved measurements or rules need to change."
            ),
            style="Sub.TLabel",
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(5, 0))

        actions = ttk.Frame(root)
        actions.pack(fill="x", pady=(12, 0))
        self.actions_frame = actions
        self.run_button = ttk.Button(
            actions,
            text="Analyze and Open Results",
            style="PL.Primary.TButton",
            command=self._start_analysis,
        )
        self.run_button.pack(side="left")
        self.progress = ttk.Progressbar(actions, mode="indeterminate", length=220)
        self.progress.pack(side="left", padx=12)
        self.status_var = tk.StringVar(value="Loading…")
        ttk.Label(actions, textvariable=self.status_var, style="Status.TLabel").pack(
            side="left"
        )
        self.open_button = ttk.Button(
            actions,
            text="Open Latest Report",
            command=self._open_report,
            state="disabled",
        )
        self.open_button.pack(side="right")
        self.excel_button = ttk.Button(
            actions,
            text="Open Excel Workbook",
            command=self._open_excel,
            state="disabled",
        )
        self.excel_button.pack(side="right", padx=(0, 8))

        result_frame = ttk.LabelFrame(root, text="Latest conclusion", padding=8)
        result_frame.pack(fill="both", expand=True, pady=(9, 0))
        self.result_frame = result_frame
        self.result_text = tk.Text(
            result_frame,
            height=8,
            wrap="word",
            font=("Segoe UI", 10),
            relief="flat",
            padx=8,
            pady=7,
        )
        self.result_text.pack(fill="both", expand=True)
        self._set_result(
            "Choose saved equipment and click Analyze and Open Results. "
            "The saved setup remains unchanged unless you explicitly edit and save it."
        )

    def _build_context_tab(self) -> None:
        tab = self.context_tab
        for column in range(4):
            tab.columnconfigure(column, weight=1)
        ttk.Label(tab, text="Historian source").grid(row=0, column=0, sticky="w")
        self.source_var = tk.StringVar(value=SOURCES["live"].label)
        self.source_combo = ttk.Combobox(
            tab,
            textvariable=self.source_var,
            values=list(self.source_by_label),
            state="readonly",
        )
        self.source_combo.grid(row=1, column=0, columnspan=2, sticky="ew", padx=(0, 10))
        self.source_combo.bind("<<ComboboxSelected>>", lambda _event: self._load_source())
        ttk.Label(tab, text="Start").grid(row=0, column=2, sticky="w")
        self.start_var = tk.StringVar()
        ttk.Entry(tab, textvariable=self.start_var).grid(
            row=1, column=2, sticky="ew", padx=(0, 10)
        )
        ttk.Label(tab, text="End").grid(row=0, column=3, sticky="w")
        self.end_var = tk.StringVar()
        ttk.Entry(tab, textvariable=self.end_var).grid(row=1, column=3, sticky="ew")
        self.coverage_var = tk.StringVar(value="Loading historian coverage…")
        ttk.Label(tab, textvariable=self.coverage_var, style="Sub.TLabel").grid(
            row=2, column=0, columnspan=4, sticky="w", pady=(5, 14)
        )

        fields = (
            ("Equipment ID *", "asset_id"),
            ("Study name *", "study_name"),
            ("Process purpose", "process_purpose"),
            ("What happens when performance drops", "consequence"),
            ("Operating note", "operating_note"),
            ("Engineer / analyst note", "analyst_note"),
        )
        self.metadata_vars: dict[str, tk.StringVar] = {}
        for index, (label, key) in enumerate(fields):
            row = 3 + (index // 2) * 2
            column = (index % 2) * 2
            ttk.Label(tab, text=label).grid(row=row, column=column, columnspan=2, sticky="w")
            variable = tk.StringVar()
            ttk.Entry(tab, textvariable=variable).grid(
                row=row + 1,
                column=column,
                columnspan=2,
                sticky="ew",
                padx=(0, 10 if column == 0 else 0),
                pady=(2, 9),
            )
            self.metadata_vars[key] = variable
        ttk.Label(
            tab,
            text=(
                "Write the context in plain language. LENZ cannot know product "
                "changes, maintenance work, or what a change means to the unit."
            ),
            style="Sub.TLabel",
            wraplength=940,
        ).grid(row=9, column=0, columnspan=4, sticky="w", pady=(8, 0))

    def _build_tags_tab(self) -> None:
        tab = self.tags_tab
        tab.columnconfigure(0, weight=3)
        tab.columnconfigure(1, weight=2)
        tab.rowconfigure(1, weight=1)

        selector = ttk.Frame(tab)
        selector.grid(row=0, column=0, rowspan=2, sticky="nsew", padx=(0, 8))
        selector.columnconfigure(0, weight=1)
        selector.columnconfigure(2, weight=1)
        selector.rowconfigure(2, weight=1)
        source_name = (
            "live IP.21"
            if self.repository.is_live
            else self.repository.source.label
        )
        ttk.Label(selector, text=f"Search {source_name} tags").grid(row=0, column=0, sticky="w")
        self.filter_var = tk.StringVar()
        self.filter_var.trace_add("write", self._schedule_filter)
        ttk.Entry(selector, textvariable=self.filter_var).grid(
            row=1, column=0, sticky="ew", pady=(3, 5)
        )
        ttk.Label(selector, text="Selected").grid(row=0, column=2, rowspan=2, sticky="sw", pady=(0, 5))

        available_box = ttk.Frame(selector)
        available_box.grid(row=2, column=0, sticky="nsew")
        self.available_list = tk.Listbox(
            available_box, selectmode="extended", exportselection=False
        )
        scroll = ttk.Scrollbar(available_box, command=self.available_list.yview)
        self.available_list.configure(yscrollcommand=scroll.set)
        self.available_list.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.available_list.bind("<Double-Button-1>", lambda _event: self._add_selected())

        move = ttk.Frame(selector)
        move.grid(row=2, column=1, padx=7)
        ttk.Button(move, text="Add →", command=self._add_selected).pack(pady=3)
        ttk.Button(move, text="← Remove", command=self._remove_selected).pack(pady=3)

        selected_box = ttk.Frame(selector)
        selected_box.grid(row=2, column=2, sticky="nsew")
        self.selected_list = tk.Listbox(
            selected_box, selectmode="extended", exportselection=False
        )
        selected_scroll = ttk.Scrollbar(selected_box, command=self.selected_list.yview)
        self.selected_list.configure(yscrollcommand=selected_scroll.set)
        self.selected_list.pack(side="left", fill="both", expand=True)
        selected_scroll.pack(side="right", fill="y")

        ttk.Label(
            selector,
            text="Paste exact identities: tag [Tab] server [Tab] map — one per line",
            style="Sub.TLabel",
        ).grid(row=3, column=0, columnspan=3, sticky="w", pady=(8, 2))
        self.paste_text = tk.Text(selector, height=2, wrap="none")
        self.paste_text.grid(row=4, column=0, columnspan=2, sticky="ew")
        ttk.Button(selector, text="Add pasted tags", command=self._add_pasted).grid(
            row=4, column=2, sticky="ew", padx=(7, 0)
        )

        roles = ttk.LabelFrame(tab, text="Name what each measurement does", padding=9)
        roles.grid(row=0, column=1, rowspan=2, sticky="nsew")
        roles.columnconfigure(1, weight=1)
        self.role_vars: dict[str, tk.StringVar] = {}
        self.role_combos: dict[str, ttk.Combobox] = {}
        for row, (role, label) in enumerate(ROLE_DEFINITIONS):
            ttk.Label(roles, text=label).grid(row=row, column=0, sticky="w", padx=(0, 7), pady=3)
            variable = tk.StringVar()
            combo = ttk.Combobox(roles, textvariable=variable, state="readonly")
            combo.grid(row=row, column=1, sticky="ew", pady=3)
            self.role_vars[role] = variable
            self.role_combos[role] = combo
        ttk.Label(
            roles,
            text=(
                "* Required. Use Side 1 and Side 2. "
                "Flows are simply Flow 1, Flow 2, and so on."
            ),
            style="Sub.TLabel",
            wraplength=390,
        ).grid(row=len(ROLE_DEFINITIONS), column=0, columnspan=2, sticky="w", pady=(7, 0))

    def _build_rules_tab(self) -> None:
        tab = self.rules_tab
        for column in range(4):
            tab.columnconfigure(column, weight=1)
        self.service_var = tk.StringVar(value="Heating")
        self.minimum_flow_var = tk.StringVar(value="0")
        self.full_wash_var = tk.StringVar(value="10")
        self.demand_operator_var = tk.StringVar(value=">=")
        self.demand_value_var = tk.StringVar()
        self.production_operator_var = tk.StringVar(value=">=")
        self.production_value_var = tk.StringVar()
        self.wash_active_var = tk.StringVar(value="High (1)")
        self.run_active_var = tk.StringVar(value="High (1)")
        self.utility_active_var = tk.StringVar(value="High (1)")
        self.candidate_min_var = tk.StringVar(value="0")
        self.candidate_max_var = tk.StringVar(value="20")
        self.candidate_step_var = tk.StringVar(value="1")
        self.recovery_var = tk.StringVar(value="1")
        self.warning_hours_var = tk.StringVar(value="2")
        self.persistence_var = tk.StringVar(value="15")
        self.minimum_cycle_var = tk.StringVar(value="30")
        self.minimum_comparable_var = tk.StringVar(value="30")
        self.minimum_candidate_washes_var = tk.StringVar(value="5")
        fields = (
            ("Does Side 1 get warmer or cooler?", self.service_var, ("Heating", "Cooling")),
            ("Analyze only above this Flow 1 value", self.minimum_flow_var, None),
            ("A complete wash lasts at least (minutes)", self.full_wash_var, None),
            ("Side 2 condition", self.demand_operator_var, (">", ">=", "<", "<=")),
            ("Side 2 condition value", self.demand_value_var, None),
            ("Flow 2 comparison", self.production_operator_var, (">", ">=", "<", "<=")),
            ("Flow 2 value", self.production_value_var, None),
            ("The wash signal means ON when", self.wash_active_var, ("High (1)", "Low (0)")),
            ("The running signal means ON when", self.run_active_var, ("High (1)", "Low (0)")),
            ("The Side 2 path means OPEN when", self.utility_active_var, ("High (1)", "Low (0)")),
            ("Lowest performance candidate to test", self.candidate_min_var, None),
            ("Highest performance candidate to test", self.candidate_max_var, None),
            ("Candidate increment", self.candidate_step_var, None),
            ("Recovery that counts as useful", self.recovery_var, None),
            ("Desired planning warning (hours)", self.warning_hours_var, None),
            ("Threshold must persist (minutes)", self.persistence_var, None),
            ("Ignore operating periods shorter than (minutes)", self.minimum_cycle_var, None),
            ("Comparable data required per period (minutes)", self.minimum_comparable_var, None),
            ("Minimum washes below and above a candidate", self.minimum_candidate_washes_var, None),
        )
        for index, (label, variable, choices) in enumerate(fields):
            row = (index // 3) * 2
            column = index % 3
            ttk.Label(tab, text=label).grid(row=row, column=column, sticky="w")
            if choices:
                widget = ttk.Combobox(
                    tab, textvariable=variable, values=choices, state="readonly"
                )
            else:
                widget = ttk.Entry(tab, textvariable=variable)
            widget.grid(
                row=row + 1, column=column, sticky="ew", padx=(0, 10), pady=(2, 9)
            )
        ttk.Label(
            tab,
            text=(
                "Use the drawing, normal data, and actual wash times for these values. "
                "Save the setup after an engineer confirms it."
            ),
            style="Sub.TLabel",
            wraplength=930,
        ).grid(
            row=((len(fields) + 2) // 3) * 2,
            column=0,
            columnspan=4,
            sticky="w",
            pady=(12, 0),
        )

    def _initial_load(self) -> None:
        if self.start_new_study:
            self._load_source()
        elif self.study_var.get() in self.study_paths:
            self._load_selected_study()
        else:
            self._load_source()

    def _refresh_study_list(self) -> None:
        self.study_paths.clear()
        for path in available_studies():
            try:
                payload = load_study(path)
                metadata = payload["metadata"]
                label = f"{metadata.get('asset_id', path.stem)} — {metadata.get('study_name', path.stem)}"
            except Exception:
                label = path.stem
            self.study_paths[label] = path
        if hasattr(self, "study_combo"):
            current = self.study_var.get()
            self.study_combo.configure(
                values=saved_config_selector_values(self.study_paths)
            )
            if current not in self.study_paths:
                self.study_var.set(NO_SAVED_CONFIG_LABEL)
            self._update_study_selection_actions()

    def _study_selection_changed(
        self,
        _event: tk.Event | None = None,
    ) -> None:
        self._update_study_selection_actions()
        if self.study_var.get() in self.study_paths:
            self._load_selected_study()
        else:
            self.pending_study = None
            self.study_summary_var.set(
                "No saved configuration selected. Choose one to load it, "
                "or set up and save a new configuration."
            )

    def _update_study_selection_actions(self) -> None:
        self.reload_study_button.configure(
            state=(
                "normal"
                if self.study_var.get() in self.study_paths
                else "disabled"
            )
        )

    def _toggle_setup(self, *, show: bool | None = None) -> None:
        visible = bool(self.notebook.winfo_manager())
        should_show = (not visible) if show is None else show
        if should_show and not visible:
            self.notebook.pack(
                fill="both",
                expand=True,
                pady=10,
                before=self.actions_frame,
            )
            self.setup_button.configure(text="Hide setup")
            set_preferred_window_size(self, 1260, 870)
        elif not should_show and visible:
            self.notebook.pack_forget()
            self.setup_button.configure(text="Review or change setup")
            set_preferred_window_size(self, 1100, 720)

    def _new_study(self) -> None:
        self.study_var.set(NO_SAVED_CONFIG_LABEL)
        self._update_study_selection_actions()
        for variable in self.metadata_vars.values():
            variable.set("")
        self.service_var.set("Heating")
        self.minimum_flow_var.set("0")
        self.full_wash_var.set("10")
        self.demand_operator_var.set(">=")
        self.demand_value_var.set("")
        self.production_operator_var.set(">=")
        self.production_value_var.set("")
        self.wash_active_var.set("High (1)")
        self.run_active_var.set("High (1)")
        self.utility_active_var.set("High (1)")
        self.candidate_min_var.set("0")
        self.candidate_max_var.set("20")
        self.candidate_step_var.set("1")
        self.recovery_var.set("1")
        self.warning_hours_var.set("2")
        self.persistence_var.set("15")
        self.minimum_cycle_var.set("30")
        self.minimum_comparable_var.set("30")
        self.minimum_candidate_washes_var.set("5")
        self.selected_tags = []
        self._refresh_selected()
        for variable in self.role_vars.values():
            variable.set("")
        self.study_summary_var.set(
            "New setup — complete the three plain-language tabs, "
            "preview the tag assignments, then choose Save configuration."
        )
        self.notebook.select(self.context_tab)
        self._toggle_setup(show=True)

    def _update_study_summary(self) -> None:
        asset = self.metadata_vars["asset_id"].get().strip() or "Unnamed equipment"
        assigned = sum(bool(variable.get()) for variable in self.role_vars.values())
        required_ready = all(
            self.role_vars[role].get()
            for role in (
                "inlet_temperature",
                "outlet_temperature",
                "process_flow",
                "wash_signal",
            )
        )
        state = "Ready to analyze" if required_ready else "Setup incomplete"
        self.study_summary_var.set(
            f"{state}: {asset} • {assigned} measurements assigned • "
            f"wash ≥ {self.full_wash_var.get() or '?'} min • "
            f"flow ≥ {self.minimum_flow_var.get() or '?'}"
        )

    def _load_selected_study(self) -> None:
        path = self.study_paths.get(self.study_var.get())
        if path is None:
            return
        try:
            payload = load_study(path)
            source = SOURCES["live"]
        except Exception as error:
            messagebox.showerror("Saved study", str(error), parent=self)
            return
        self.pending_study = payload
        self.source_var.set(source.label)
        self._load_source()

    def _load_source(self) -> None:
        source = self.source_by_label[self.source_var.get()]
        self.repository = HistorianRepository(source)
        self.tags = []
        self.filtered_tags = []
        self.selected_tags = []
        self._refresh_selected()
        if self.repository.is_live:
            self.coverage_var.set("Connecting to live IP.21 and reading its tags…")
            self.status_var.set("Connecting to live IP.21…")
        else:
            self.coverage_var.set(f"Opening {self.repository.source.label}…")
            self.status_var.set(f"Loading {self.repository.source.label}…")
        threading.Thread(target=self._source_worker, daemon=True).start()

    def _source_worker(self) -> None:
        try:
            coverage = self.repository.coverage()
            tags = self.repository.list_tags()
            self.events.put(("source_loaded", (coverage, tags)))
        except Exception as error:
            self.events.put(("error", error))

    def _source_loaded(
        self,
        coverage: tuple[datetime | None, datetime | None, int],
        tags: list[TagIdentity],
    ) -> None:
        first, last, rows = coverage
        self.tags = tags
        self.filtered_tags = tags[:5000]
        if first and last:
            self.start_var.set(first.strftime("%Y-%m-%d %H:%M:%S"))
            self.end_var.set(last.strftime("%Y-%m-%d %H:%M:%S"))
            if self.repository.is_live:
                self.coverage_var.set(
                    f"Live IP.21 is ready • {len(tags):,} exact tag identities • "
                    "last 24 hours selected by default"
                )
            else:
                self.coverage_var.set(
                    f"Read-only snapshot is ready • {len(tags):,} exact tag identities • "
                    f"{first:%Y-%m-%d %H:%M} through {last:%Y-%m-%d %H:%M}"
                )
        self._apply_filter()
        if self.pending_study:
            self._apply_study(self.pending_study)
            self.pending_study = None
        elif self.start_new_study:
            self.start_new_study = False
            self._new_study()
        else:
            self.study_summary_var.set(
                "No saved configuration selected. Choose one to load it, "
                "or set up and save a new configuration."
            )
        self.status_var.set("Ready")

    def _apply_study(self, payload: dict[str, Any]) -> None:
        metadata = metadata_from_dict(payload["metadata"])
        self.metadata_vars["asset_id"].set(metadata.asset_id)
        self.metadata_vars["study_name"].set(metadata.study_name)
        self.metadata_vars["process_purpose"].set(metadata.process_purpose)
        self.metadata_vars["consequence"].set(metadata.consequence_of_degradation)
        self.metadata_vars["operating_note"].set(metadata.operating_note)
        self.metadata_vars["analyst_note"].set(metadata.analyst_note)
        settings = settings_from_dict(payload["settings"])
        self.service_var.set(settings.service.title())
        self.minimum_flow_var.set(f"{settings.minimum_process_flow:g}")
        self.full_wash_var.set(f"{settings.full_wash_minutes:g}")
        self.demand_operator_var.set(settings.demand_operator)
        self.demand_value_var.set(
            "" if settings.demand_value is None else f"{settings.demand_value:g}"
        )
        self.production_operator_var.set(settings.production_operator)
        self.production_value_var.set(
            "" if settings.production_value is None else f"{settings.production_value:g}"
        )
        self.wash_active_var.set(
            "High (1)" if settings.wash_active_when == "high" else "Low (0)"
        )
        self.run_active_var.set(
            "High (1)" if settings.run_active_when == "high" else "Low (0)"
        )
        self.utility_active_var.set(
            "High (1)"
            if settings.utility_path_active_when == "high"
            else "Low (0)"
        )
        self.candidate_min_var.set(f"{settings.candidate_minimum:g}")
        self.candidate_max_var.set(f"{settings.candidate_maximum:g}")
        self.candidate_step_var.set(f"{settings.candidate_step:g}")
        self.recovery_var.set(f"{settings.meaningful_recovery:g}")
        self.warning_hours_var.set(f"{settings.warning_target_hours:g}")
        self.persistence_var.set(f"{settings.persistence_minutes:g}")
        self.minimum_cycle_var.set(f"{settings.minimum_cycle_minutes:g}")
        self.minimum_comparable_var.set(f"{settings.minimum_comparable_minutes:g}")
        self.minimum_candidate_washes_var.set(
            f"{settings.minimum_candidate_washes:g}"
        )

        catalog = {
            tuple(part.casefold() for part in tag.key): tag
            for tag in self.tags
        }
        selected: list[TagIdentity] = []
        role_identities: dict[str, TagIdentity | None] = {}
        missing: list[str] = []
        for role in ROLE_NAMES:
            role_payload = payload["roles"].get(role)
            if not role_payload:
                role_identities[role] = None
                continue
            expected = identity_from_dict(role_payload)
            identity = catalog.get(tuple(part.casefold() for part in expected.key))
            if identity is None:
                missing.append(
                    f"{expected.tag} [{expected.server} | {expected.map_name}]"
                )
                role_identities[role] = None
            else:
                identity = TagIdentity(
                    tag=identity.tag,
                    server=identity.server,
                    map_name=identity.map_name,
                    area=identity.area or expected.area,
                    description=identity.description or expected.description,
                    units=identity.units or expected.units,
                )
                role_identities[role] = identity
                if identity not in selected:
                    selected.append(identity)
        self.selected_tags = selected
        self._refresh_selected()
        for role, identity in role_identities.items():
            self.role_vars[role].set(identity.display if identity else "")
        self._update_study_summary()
        if missing:
            messagebox.showwarning(
                "Saved study",
                "These exact tag identities were not found in the selected source:\n\n"
                + "\n".join(missing),
                parent=self,
            )

    def _schedule_filter(self, *_args) -> None:
        if self._filter_after_id:
            self.after_cancel(self._filter_after_id)
        self._filter_after_id = self.after(150, self._apply_filter)

    def _apply_filter(self) -> None:
        needle = self.filter_var.get().strip().casefold()
        self.filtered_tags = [
            tag
            for tag in self.tags
            if not needle
            or needle in tag.tag.casefold()
            or needle in tag.description.casefold()
            or needle in tag.area.casefold()
            or needle in tag.units.casefold()
        ][:5000]
        self.available_list.delete(0, "end")
        selected_keys = {tag.key for tag in self.selected_tags}
        for tag in self.filtered_tags:
            if tag.key not in selected_keys:
                self.available_list.insert("end", tag.display)

    def _available_visible(self) -> list[TagIdentity]:
        selected_keys = {tag.key for tag in self.selected_tags}
        return [tag for tag in self.filtered_tags if tag.key not in selected_keys]

    def _add_selected(self) -> None:
        visible = self._available_visible()
        existing = {tag.key for tag in self.selected_tags}
        for index in self.available_list.curselection():
            tag = visible[index]
            if tag.key not in existing:
                self.selected_tags.append(tag)
                existing.add(tag.key)
        self._refresh_selected()
        self._apply_filter()

    def _remove_selected(self) -> None:
        indexes = set(self.selected_list.curselection())
        self.selected_tags = [
            tag for index, tag in enumerate(self.selected_tags) if index not in indexes
        ]
        self._refresh_selected()
        self._apply_filter()

    def _add_pasted(self) -> None:
        result = resolve_tag_import(
            self.paste_text.get("1.0", "end"), self.tags, self.selected_tags
        )
        self.selected_tags.extend(result.additions)
        self.paste_text.delete("1.0", "end")
        self._refresh_selected()
        self._apply_filter()
        issues = []
        if result.not_found:
            issues.append(f"Not found: {len(result.not_found)}")
        if result.malformed:
            issues.append(f"Malformed: {len(result.malformed)}")
        if issues:
            messagebox.showwarning("Paste tags", "\n".join(issues), parent=self)

    def _refresh_selected(self) -> None:
        if hasattr(self, "selected_list"):
            self.selected_list.delete(0, "end")
            for tag in self.selected_tags:
                self.selected_list.insert("end", tag.display)
        if hasattr(self, "role_combos"):
            values = [""] + [tag.display for tag in self.selected_tags]
            for role, combo in self.role_combos.items():
                current = self.role_vars[role].get()
                combo.configure(values=values)
                if current not in values:
                    self.role_vars[role].set("")

    def _role_identity(self, role: str, *, required: bool) -> TagIdentity | None:
        selected = self.role_vars[role].get()
        if not selected:
            if required:
                label = dict(ROLE_DEFINITIONS)[role].replace(" *", "")
                raise ValueError(f"Assign the {label} role.")
            return None
        by_display = {tag.display: tag for tag in self.selected_tags}
        return by_display[selected]

    @staticmethod
    def _number(variable: tk.StringVar, label: str) -> float:
        try:
            return float(variable.get().replace(",", ""))
        except ValueError as error:
            raise ValueError(f"{label} must be numeric.") from error

    def _collect(self) -> tuple[AnalysisSettings, StudyMetadata, dict[str, TagIdentity | None]]:
        asset_id = self.metadata_vars["asset_id"].get().strip()
        study_name = self.metadata_vars["study_name"].get().strip()
        if not asset_id or not study_name:
            raise ValueError("Enter both Equipment ID and Study name.")
        roles = {
            "inlet_temperature": self._role_identity("inlet_temperature", required=True),
            "outlet_temperature": self._role_identity("outlet_temperature", required=True),
            "process_flow": self._role_identity("process_flow", required=True),
            "wash_signal": self._role_identity("wash_signal", required=True),
            "demand_signal": self._role_identity("demand_signal", required=False),
            "production_signal": self._role_identity("production_signal", required=False),
            "run_signal": self._role_identity("run_signal", required=False),
            "utility_pressure": self._role_identity("utility_pressure", required=False),
            "controller_output": self._role_identity("controller_output", required=False),
            "utility_path_signal": self._role_identity("utility_path_signal", required=False),
        }
        demand_value = (
            self._number(self.demand_value_var, "Side 2 condition value")
            if roles["demand_signal"] is not None
            and self.demand_value_var.get().strip()
            else None
        )
        production_value = (
            self._number(self.production_value_var, "Flow 2 value")
            if roles["production_signal"] is not None
            and self.production_value_var.get().strip()
            else None
        )
        settings = AnalysisSettings(
            service=self.service_var.get().lower(),
            minimum_process_flow=self._number(self.minimum_flow_var, "Minimum Flow 1"),
            full_wash_minutes=self._number(self.full_wash_var, "Full wash duration"),
            candidate_minimum=self._number(self.candidate_min_var, "Candidate minimum"),
            candidate_maximum=self._number(self.candidate_max_var, "Candidate maximum"),
            candidate_step=self._number(self.candidate_step_var, "Candidate step"),
            meaningful_recovery=self._number(self.recovery_var, "Useful recovery"),
            warning_target_hours=self._number(self.warning_hours_var, "Warning time"),
            persistence_minutes=self._number(self.persistence_var, "Persistence"),
            minimum_cycle_minutes=self._number(
                self.minimum_cycle_var, "Minimum operating cycle"
            ),
            minimum_comparable_minutes=self._number(
                self.minimum_comparable_var, "Minimum comparable data"
            ),
            minimum_candidate_washes=int(
                self._number(
                    self.minimum_candidate_washes_var,
                    "Minimum washes below and above a candidate",
                )
            ),
            demand_operator=self.demand_operator_var.get(),
            demand_value=demand_value,
            production_operator=self.production_operator_var.get(),
            production_value=production_value,
            wash_active_when=(
                "high" if self.wash_active_var.get().startswith("High") else "low"
            ),
            run_active_when=(
                "high" if self.run_active_var.get().startswith("High") else "low"
            ),
            utility_path_active_when=(
                "high" if self.utility_active_var.get().startswith("High") else "low"
            ),
        )
        metadata = StudyMetadata(
            asset_id=asset_id,
            study_name=study_name,
            process_purpose=self.metadata_vars["process_purpose"].get().strip(),
            consequence_of_degradation=self.metadata_vars["consequence"].get().strip(),
            operating_note=self.metadata_vars["operating_note"].get().strip(),
            analyst_note=self.metadata_vars["analyst_note"].get().strip(),
        )
        return settings, metadata, roles

    def _save_study(self) -> None:
        try:
            settings, metadata, roles = self._collect()
        except Exception as error:
            messagebox.showerror("Save study", str(error), parent=self)
            return
        destination = filedialog.asksaveasfilename(
            parent=self,
            title="Save reusable event study",
            initialdir=STUDY_CONFIG_DIR,
            initialfile=f"{_safe_name(metadata.asset_id)}_{_safe_name(metadata.study_name)}.json",
            defaultextension=".json",
            filetypes=[("LENZ study", "*.json")],
        )
        if not destination:
            return
        source = self.source_by_label[self.source_var.get()]
        save_study(
            Path(destination),
            source_key=source.key,
            metadata=metadata,
            settings=settings,
            roles=roles,
        )
        self._refresh_study_list()
        self._update_study_summary()
        messagebox.showinfo(
            "Save study",
            f"Reusable study saved:\n{destination}",
            parent=self,
        )

    def _start_analysis(self) -> None:
        try:
            settings, metadata, roles = self._collect()
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            output = RESULTS_ROOT / _safe_name(metadata.asset_id) / stamp
            request = AnalysisRequest(
                start=parse_datetime(self.start_var.get()),
                end=parse_datetime(self.end_var.get(), end_of_day=True),
                inlet_temperature=roles["inlet_temperature"],
                outlet_temperature=roles["outlet_temperature"],
                process_flow=roles["process_flow"],
                wash_signal=roles["wash_signal"],
                demand_signal=roles["demand_signal"],
                production_signal=roles["production_signal"],
                run_signal=roles["run_signal"],
                utility_pressure=roles["utility_pressure"],
                controller_output=roles["controller_output"],
                utility_path_signal=roles["utility_path_signal"],
                settings=settings,
                metadata=metadata,
                output_directory=output,
            )
        except Exception as error:
            messagebox.showerror("Event study", str(error), parent=self)
            return
        self.run_button.configure(state="disabled")
        self.open_button.configure(state="disabled")
        self.excel_button.configure(state="disabled")
        self.progress.start(12)
        self.status_var.set("Analyzing historian data…")
        self._set_result("The event study is running.")
        source = self.source_by_label[self.source_var.get()]
        threading.Thread(
            target=self._analysis_worker, args=(source, request), daemon=True
        ).start()

    def _analysis_worker(self, source, request: AnalysisRequest) -> None:
        try:
            summary = run_analysis(source, request)
            self.events.put(("analysis_complete", (summary, request.output_directory)))
        except Exception as error:
            self.events.put(("analysis_error", error))

    def _poll_events(self) -> None:
        try:
            while True:
                event, payload = self.events.get_nowait()
                if event == "source_loaded":
                    self._source_loaded(*payload)
                elif event == "analysis_complete":
                    self._analysis_complete(*payload)
                elif event == "analysis_error":
                    self._analysis_failed(payload)
                else:
                    self.status_var.set("Could not load historian source")
                    messagebox.showerror("LENZ", str(payload), parent=self)
        except queue.Empty:
            pass
        self.after(150, self._poll_events)

    def _analysis_complete(
        self, summary: dict[str, Any], output_directory: Path
    ) -> None:
        self.progress.stop()
        self.run_button.configure(state="normal")
        self.open_button.configure(state="normal")
        self.excel_button.configure(state="normal")
        self.status_var.set("Study complete")
        self.last_output_directory = output_directory
        if summary["status"] == "threshold_found":
            evidence = summary["selected_clean_evidence"]
            recovery = summary.get("recovery_statistics") or {}
            degradation = summary.get("degradation_statistics") or {}
            unit = summary["tags"]["outlet_temperature"].get("units") or "temperature units"
            text = (
                f"ENGINEERING-REVIEW CANDIDATES\n"
                f"Plan: {summary['selected_warning_threshold']:g} {unit} temperature change\n"
                f"Clean: {summary['selected_clean_threshold']:g} {unit} temperature change\n"
                f"Median warning time: {summary['median_warning_lead_hours']:.2f} hours\n\n"
                f"Evidence: {evidence['washes_below']} comparable washes below the "
                f"candidate recovered a median {evidence['median_recovery_below']:.2f} {unit}. "
                f"Across {recovery.get('count', 0)} comparable wash pairs, average recovery "
                f"was {(recovery.get('average') or 0):.2f} {unit}. "
                f"Median cycle degradation was {(degradation.get('median') or 0):.2f} {unit}/day.\n\n"
                "Open the report for candidate-by-candidate reasoning, individual washes, "
                "degradation ranges, exclusions, and limitations. Open the Excel workbook "
                "to inspect raw values and live formulas."
            )
        else:
            text = (
                f"FULL WASHES FOUND: {summary['full_washes']}\n\n"
                "No threshold candidate was issued because the selected history did "
                "not contain enough contrasting comparable washes. Open the report "
                "for the exact data gaps and events."
            )
        self._set_result(text)
        self._open_report()

    def _analysis_failed(self, error: Exception) -> None:
        self.progress.stop()
        self.run_button.configure(state="normal")
        self.status_var.set("Study failed")
        self._set_result(str(error))
        messagebox.showerror("Event study", str(error), parent=self)

    def _set_result(self, text: str) -> None:
        self.result_text.configure(state="normal")
        self.result_text.delete("1.0", "end")
        self.result_text.insert("1.0", text)
        self.result_text.configure(state="disabled")

    def _open_report(self) -> None:
        if self.last_output_directory:
            report = self.last_output_directory / "report.html"
            if report.exists():
                webbrowser.open(report.resolve().as_uri())

    def _open_excel(self) -> None:
        if not self.last_output_directory:
            return
        workbooks = sorted(self.last_output_directory.glob("*_event_study.xlsx"))
        if workbooks:
            workbook = workbooks[0].resolve()
            try:
                startfile = getattr(os, "startfile", None)
                if startfile is not None:
                    startfile(workbook)
                else:
                    opener = "open" if sys.platform == "darwin" else "xdg-open"
                    subprocess.Popen([opener, str(workbook)])
            except OSError as exc:
                messagebox.showwarning("Excel workbook", str(exc), parent=self)
        else:
            messagebox.showwarning(
                "Excel workbook",
                "The latest study does not contain an Excel workbook.",
                parent=self,
            )


def main() -> None:
    from lenz.synthetic_data import ensure_default_demo

    ensure_default_demo(SOURCES["live"])
    EventStudyApp().mainloop()


if __name__ == "__main__":
    main()
