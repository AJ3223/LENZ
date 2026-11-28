from __future__ import annotations

import math
import re
import tkinter as tk
from tkinter import messagebox, ttk
from uuid import uuid4

from .formulas import (
    FormulaDefinition,
    FormulaVariable,
    HeatCapacity,
    HeatExchangerArea,
    PLOT_STYLE_LABELS,
    PLOT_STYLE_LINE,
    compile_formula,
    load_heat_capacities,
    load_heat_exchanger_areas,
    load_saved_equations,
    normalize_plot_style,
    save_heat_capacities,
    save_heat_exchanger_areas,
    save_saved_equations,
    validate_formula_definitions,
)
from .models import TagIdentity
from .session_config import SavedIdentityResolver
from .ui_layout import configure_lenz_theme


def _wait_for_modal_child(parent: tk.Misc, child: tk.Misc) -> None:
    """Wait for a nested dialog, then restore the surviving parent's modality."""
    parent.wait_window(child)
    try:
        if parent.winfo_exists():
            parent.grab_set()
            parent.focus_force()
    except tk.TclError:
        pass


class HeatCapacityEntryDialog(tk.Toplevel):
    def __init__(self, parent: tk.Misc) -> None:
        super().__init__(parent)
        configure_lenz_theme(self)
        self.title("Add specific heat capacity")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()
        self.result: HeatCapacity | None = None
        self.name_var = tk.StringVar()
        self.value_var = tk.StringVar()
        self.units_var = tk.StringVar(value="Btu/lbm-°F")
        self.note_var = tk.StringVar()

        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)
        body.columnconfigure(1, weight=1)
        self.name_entry: ttk.Entry | None = None
        for row, (label, variable) in enumerate(
            (
                ("Material", self.name_var),
                ("Cp value", self.value_var),
                ("Units", self.units_var),
                ("Reference temperature or note", self.note_var),
            )
        ):
            ttk.Label(body, text=label).grid(row=row, column=0, sticky="w", pady=3)
            entry = ttk.Entry(body, textvariable=variable, width=42)
            entry.grid(
                row=row,
                column=1,
                sticky="ew",
                padx=(10, 0),
                pady=3,
            )
            if row == 0:
                self.name_entry = entry
        buttons = ttk.Frame(body)
        buttons.grid(row=4, column=0, columnspan=2, sticky="e", pady=(12, 0))
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(
            buttons,
            text="Add value",
            command=self._accept,
            style="PL.Primary.TButton",
        ).pack(side="right", padx=(0, 6))
        self.bind("<Return>", lambda _event: self._accept())
        self.bind("<Escape>", lambda _event: self.destroy())
        if self.name_entry is not None:
            self.name_entry.focus_set()

    def _accept(self) -> None:
        name = self.name_var.get().strip()
        units = self.units_var.get().strip()
        value_text = self.value_var.get().strip()
        try:
            if "," in value_text and not re.fullmatch(
                r"[+-]?\d{1,3}(?:,\d{3})+(?:\.\d*)?(?:[eE][+-]?\d+)?",
                value_text,
            ):
                raise ValueError
            value = float(value_text.replace(",", ""))
        except ValueError:
            messagebox.showwarning(
                "Specific heat capacity",
                "Enter a numeric Cp value.",
                parent=self,
            )
            return
        if not math.isfinite(value) or value <= 0:
            messagebox.showwarning(
                "Specific heat capacity",
                "Enter a positive finite Cp value.",
                parent=self,
            )
            return
        if not name or not units:
            messagebox.showwarning(
                "Specific heat capacity",
                "Enter both a material name and units.",
                parent=self,
            )
            return
        self.result = HeatCapacity(name, value, units, self.note_var.get().strip())
        self.destroy()


class HeatCapacityDialog(tk.Toplevel):
    def __init__(self, parent: tk.Misc):
        super().__init__(parent)
        configure_lenz_theme(self)
        self.title("Saved specific heat capacities")
        self.geometry("720x420")
        self.minsize(560, 320)
        self.transient(parent)
        self.grab_set()
        self.values = load_heat_capacities()

        body = ttk.Frame(self, padding=10)
        body.pack(fill="both", expand=True)
        body.rowconfigure(1, weight=1)
        body.columnconfigure(0, weight=1)
        ttk.Label(
            body,
            text=(
                "Reference values are editable. Confirm units and operating "
                "temperature before using a value in an engineering calculation."
            ),
            wraplength=680,
        ).grid(row=0, column=0, sticky="w", pady=(0, 8))
        self.tree = ttk.Treeview(
            body,
            columns=("name", "value", "units", "note"),
            show="headings",
        )
        for column, label, width in (
            ("name", "Material", 220),
            ("value", "Cp", 80),
            ("units", "Units", 100),
            ("note", "Note", 260),
        ):
            self.tree.heading(column, text=label)
            self.tree.column(column, width=width, anchor="w")
        self.tree.grid(row=1, column=0, sticky="nsew")
        buttons = ttk.Frame(body)
        buttons.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        ttk.Button(buttons, text="Add…", command=self._add).pack(side="left")
        ttk.Button(
            buttons,
            text="Remove",
            command=self._remove,
            style="PL.Danger.TButton",
        ).pack(
            side="left", padx=(6, 0)
        )
        ttk.Button(
            buttons,
            text="Save and close",
            command=self._save,
            style="PL.Primary.TButton",
        ).pack(side="right")
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(
            side="right", padx=(0, 6)
        )
        self._refresh()

    def _refresh(self) -> None:
        self.tree.delete(*self.tree.get_children())
        for index, item in enumerate(self.values):
            self.tree.insert(
                "",
                "end",
                iid=str(index),
                values=(item.name, f"{item.value:g}", item.units, item.note),
            )

    def _add(self) -> None:
        dialog = HeatCapacityEntryDialog(self)
        _wait_for_modal_child(self, dialog)
        if dialog.result is None:
            return
        self.values.append(dialog.result)
        self._refresh()

    def _remove(self) -> None:
        selected = {int(item) for item in self.tree.selection()}
        self.values = [
            item for index, item in enumerate(self.values) if index not in selected
        ]
        self._refresh()

    def _save(self) -> None:
        try:
            save_heat_capacities(self.values)
        except Exception as exc:
            messagebox.showerror("Heat capacities", str(exc), parent=self)
            return
        self.destroy()


class HeatCapacityPickerDialog(tk.Toplevel):
    def __init__(
        self,
        parent: tk.Misc,
        values: list[HeatCapacity],
    ) -> None:
        super().__init__(parent)
        configure_lenz_theme(self)
        self.title("Insert specific heat")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()
        self.values = values
        self.result: HeatCapacity | None = None
        self.value_by_label = {
            f"{item.name} — {item.value:g} {item.units}": item
            for item in values
        }
        labels = tuple(self.value_by_label)
        self.selection_var = tk.StringVar(value=labels[0] if labels else "")

        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)
        ttk.Label(
            body,
            text="Choose a saved reference value to insert into the formula.",
            style="PL.Subtitle.TLabel",
        ).pack(anchor="w")
        picker = ttk.Combobox(
            body,
            textvariable=self.selection_var,
            values=labels,
            state="readonly",
            width=52,
        )
        picker.pack(fill="x", pady=(10, 14))
        buttons = ttk.Frame(body)
        buttons.pack(fill="x")
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(
            buttons,
            text="Insert value",
            command=self._accept,
            style="PL.Primary.TButton",
        ).pack(side="right", padx=(0, 6))
        self.bind("<Return>", lambda _event: self._accept())
        self.bind("<Escape>", lambda _event: self.destroy())
        picker.focus_set()

    def _accept(self) -> None:
        self.result = self.value_by_label.get(self.selection_var.get())
        if self.result is None:
            messagebox.showwarning(
                "Heat capacities",
                "Choose a saved material.",
                parent=self,
            )
            return
        self.destroy()


class HeatExchangerAreaEntryDialog(tk.Toplevel):
    def __init__(
        self,
        parent: tk.Misc,
        value: HeatExchangerArea | None = None,
    ):
        super().__init__(parent)
        configure_lenz_theme(self)
        self.title("Heat exchanger area")
        self.transient(parent)
        self.grab_set()
        self.resizable(False, False)
        self.result: HeatExchangerArea | None = None
        self.equipment_var = tk.StringVar(
            value=value.equipment_number if value else ""
        )
        self.area_var = tk.StringVar(
            value=f"{value.area_ft2:g}" if value else ""
        )
        self.service_var = tk.StringVar(value=value.service if value else "")
        self.note_var = tk.StringVar(value=value.note if value else "")

        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)
        body.columnconfigure(1, weight=1)
        for row, (label, variable) in enumerate(
            (
                ("Equipment number", self.equipment_var),
                ("Area (ft²)", self.area_var),
                ("Service", self.service_var),
                ("Note", self.note_var),
            )
        ):
            ttk.Label(body, text=label).grid(row=row, column=0, sticky="w", pady=3)
            ttk.Entry(body, textvariable=variable, width=42).grid(
                row=row, column=1, sticky="ew", padx=(8, 0), pady=3
            )
        buttons = ttk.Frame(body)
        buttons.grid(row=4, column=0, columnspan=2, sticky="e", pady=(10, 0))
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(
            buttons,
            text="Save",
            command=self._save,
            style="PL.Primary.TButton",
        ).pack(
            side="right", padx=(0, 6)
        )
        self.bind("<Return>", lambda _event: self._save())
        self.bind("<Escape>", lambda _event: self.destroy())

    def _save(self) -> None:
        equipment = self.equipment_var.get().strip().upper()
        try:
            area = float(self.area_var.get().replace(",", "").strip())
        except ValueError:
            messagebox.showerror(
                "Heat exchanger area",
                "Enter a numeric area in ft².",
                parent=self,
            )
            return
        if not equipment:
            messagebox.showerror(
                "Heat exchanger area",
                "Enter an equipment number, such as TEST-HX-013.",
                parent=self,
            )
            return
        if area <= 0:
            messagebox.showerror(
                "Heat exchanger area",
                "Area must be greater than zero.",
                parent=self,
            )
            return
        self.result = HeatExchangerArea(
            equipment,
            area,
            self.service_var.get().strip(),
            self.note_var.get().strip(),
        )
        self.destroy()


class HeatExchangerAreaDialog(tk.Toplevel):
    def __init__(self, parent: tk.Misc, *, select_mode: bool = False):
        super().__init__(parent)
        configure_lenz_theme(self)
        self.title("Heat exchanger area library")
        self.geometry("820x500")
        self.minsize(640, 380)
        self.transient(parent)
        self.grab_set()
        self.select_mode = select_mode
        self.selected_area: HeatExchangerArea | None = None
        self.values = load_heat_exchanger_areas()
        self.visible_indexes: list[int] = []

        body = ttk.Frame(self, padding=10)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(2, weight=1)
        ttk.Label(
            body,
            text=(
                "Areas are saved by equipment number in ft². Search, add, or edit "
                "the library as new exchangers are documented."
            ),
            wraplength=780,
        ).grid(row=0, column=0, sticky="w")
        search = ttk.Frame(body)
        search.grid(row=1, column=0, sticky="ew", pady=(8, 6))
        search.columnconfigure(1, weight=1)
        ttk.Label(search, text="Search").grid(row=0, column=0, sticky="w")
        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", lambda *_args: self._refresh())
        ttk.Entry(search, textvariable=self.search_var).grid(
            row=0, column=1, sticky="ew", padx=(8, 0)
        )
        self.tree = ttk.Treeview(
            body,
            columns=("equipment", "area", "service", "note"),
            show="headings",
            selectmode="browse",
        )
        for column, label, width in (
            ("equipment", "Equipment number", 160),
            ("area", "Area (ft²)", 100),
            ("service", "Service", 220),
            ("note", "Note", 280),
        ):
            self.tree.heading(column, text=label)
            self.tree.column(column, width=width, anchor="w")
        self.tree.grid(row=2, column=0, sticky="nsew")
        self.tree.bind("<Double-Button-1>", self._double_click)
        buttons = ttk.Frame(body)
        buttons.grid(row=3, column=0, sticky="ew", pady=(8, 0))
        ttk.Button(buttons, text="Add exchanger…", command=self._add).pack(side="left")
        ttk.Button(buttons, text="Edit selected…", command=self._edit).pack(
            side="left", padx=(6, 0)
        )
        ttk.Button(
            buttons,
            text="Remove selected",
            command=self._remove,
            style="PL.Danger.TButton",
        ).pack(
            side="left", padx=(6, 0)
        )
        if select_mode:
            ttk.Button(
                buttons,
                text="Use selected area",
                command=self._use_selected,
                style="PL.Primary.TButton",
            ).pack(side="right")
        else:
            ttk.Button(
                buttons,
                text="Save and close",
                command=self._save_and_close,
                style="PL.Primary.TButton",
            ).pack(side="right")
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(
            side="right", padx=(0, 6)
        )
        self._refresh()

    def _refresh(self) -> None:
        query = self.search_var.get().strip().casefold()
        self.tree.delete(*self.tree.get_children())
        self.visible_indexes = []
        for index, item in enumerate(self.values):
            haystack = " ".join(
                (item.equipment_number, item.service, item.note)
            ).casefold()
            if query and query not in haystack:
                continue
            iid = str(len(self.visible_indexes))
            self.visible_indexes.append(index)
            self.tree.insert(
                "",
                "end",
                iid=iid,
                values=(
                    item.equipment_number,
                    f"{item.area_ft2:,.3f}".rstrip("0").rstrip("."),
                    item.service,
                    item.note,
                ),
            )

    def _selected_index(self) -> int | None:
        selection = self.tree.selection()
        if not selection:
            return None
        visible_index = int(selection[0])
        return self.visible_indexes[visible_index]

    def _add(self) -> None:
        dialog = HeatExchangerAreaEntryDialog(self)
        _wait_for_modal_child(self, dialog)
        if dialog.result is None:
            return
        if any(
            item.equipment_number.casefold()
            == dialog.result.equipment_number.casefold()
            for item in self.values
        ):
            messagebox.showerror(
                "Heat exchanger area",
                f"{dialog.result.equipment_number} is already saved.",
                parent=self,
            )
            return
        self.values.append(dialog.result)
        self.values.sort(key=lambda item: item.equipment_number.casefold())
        self._refresh()

    def _edit(self) -> None:
        index = self._selected_index()
        if index is None:
            messagebox.showwarning(
                "Heat exchanger area",
                "Choose an exchanger first.",
                parent=self,
            )
            return
        dialog = HeatExchangerAreaEntryDialog(self, self.values[index])
        _wait_for_modal_child(self, dialog)
        if dialog.result is None:
            return
        if any(
            other_index != index
            and item.equipment_number.casefold()
            == dialog.result.equipment_number.casefold()
            for other_index, item in enumerate(self.values)
        ):
            messagebox.showerror(
                "Heat exchanger area",
                f"{dialog.result.equipment_number} is already saved.",
                parent=self,
            )
            return
        self.values[index] = dialog.result
        self.values.sort(key=lambda item: item.equipment_number.casefold())
        self._refresh()

    def _remove(self) -> None:
        index = self._selected_index()
        if index is None:
            return
        item = self.values[index]
        if not messagebox.askyesno(
            "Remove heat exchanger",
            f"Remove {item.equipment_number} from the area library?",
            parent=self,
        ):
            return
        del self.values[index]
        self._refresh()

    def _persist(self) -> bool:
        try:
            save_heat_exchanger_areas(self.values)
        except Exception as exc:
            messagebox.showerror("Heat exchanger areas", str(exc), parent=self)
            return False
        return True

    def _save_and_close(self) -> None:
        if self._persist():
            self.destroy()

    def _use_selected(self) -> None:
        index = self._selected_index()
        if index is None:
            messagebox.showwarning(
                "Heat exchanger area",
                "Choose an exchanger first.",
                parent=self,
            )
            return
        if not self._persist():
            return
        self.selected_area = self.values[index]
        self.destroy()

    def _double_click(self, _event=None) -> None:
        if self.select_mode:
            self._use_selected()
        else:
            self._edit()


class SavedEquationDialog(tk.Toplevel):
    def __init__(self, parent: tk.Misc) -> None:
        super().__init__(parent)
        configure_lenz_theme(self)
        self.title("Saved equation library")
        self.geometry("960x480")
        self.minsize(720, 360)
        self.transient(parent)
        self.grab_set()
        self.result: FormulaDefinition | None = None
        try:
            self.equations = load_saved_equations()
        except ValueError as exc:
            self.equations = []
            messagebox.showerror("Saved equations", str(exc), parent=self)

        body = ttk.Frame(self, padding=10)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(1, weight=1)
        ttk.Label(
            body,
            text=(
                "Saved equations are reusable across Explore studies. Tag bindings "
                "are retained, and known historian server/map aliases are resolved; "
                "select the required process values before loading an equation."
            ),
            wraplength=920,
        ).grid(row=0, column=0, sticky="w", pady=(0, 8))
        self.tree = ttk.Treeview(
            body,
            columns=("name", "expression", "units", "inputs"),
            show="headings",
            selectmode="browse",
        )
        for column, label, width in (
            ("name", "Equation", 210),
            ("expression", "Expression", 300),
            ("units", "Output units", 110),
            ("inputs", "Bound process values", 300),
        ):
            self.tree.heading(column, text=label)
            self.tree.column(column, width=width, anchor="w")
        self.tree.grid(row=1, column=0, sticky="nsew")
        self.tree.bind("<Double-Button-1>", lambda _event: self._use_selected())

        buttons = ttk.Frame(body)
        buttons.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        ttk.Button(
            buttons,
            text="Delete selected",
            command=self._delete_selected,
            style="PL.Danger.TButton",
        ).pack(side="left")
        ttk.Button(
            buttons,
            text="Use selected equation",
            command=self._use_selected,
            style="PL.Primary.TButton",
        ).pack(side="right")
        ttk.Button(buttons, text="Close", command=self.destroy).pack(
            side="right", padx=(0, 6)
        )
        self._refresh()

    def _refresh(self) -> None:
        self.tree.delete(*self.tree.get_children())
        for index, equation in enumerate(self.equations):
            inputs = ", ".join(
                f"{item.symbol}={item.identity.tag}" for item in equation.variables
            )
            self.tree.insert(
                "",
                "end",
                iid=str(index),
                values=(equation.name, equation.expression, equation.units, inputs),
            )

    def _selected_index(self) -> int | None:
        selection = self.tree.selection()
        if not selection:
            messagebox.showwarning(
                "Saved equations",
                "Choose a saved equation first.",
                parent=self,
            )
            return None
        return int(selection[0])

    def _use_selected(self) -> None:
        index = self._selected_index()
        if index is None:
            return
        self.result = self.equations[index]
        self.destroy()

    def _delete_selected(self) -> None:
        index = self._selected_index()
        if index is None:
            return
        equation = self.equations[index]
        if not messagebox.askyesno(
            "Delete saved equation",
            f"Delete {equation.name!r} from the saved-equation library?",
            parent=self,
        ):
            return
        updated = [
            item for item_index, item in enumerate(self.equations)
            if item_index != index
        ]
        try:
            save_saved_equations(updated)
        except Exception as exc:
            messagebox.showerror("Saved equations", str(exc), parent=self)
            return
        self.equations = updated
        self._refresh()


class FormulaDialog(tk.Toplevel):
    def __init__(
        self,
        parent: tk.Misc,
        tags: list[TagIdentity],
        definitions: list[FormulaDefinition],
    ):
        super().__init__(parent)
        configure_lenz_theme(self)
        self.title("Calculated values and engineering formulas")
        self.geometry("1120x700")
        self.minsize(900, 600)
        self.transient(parent)
        self.grab_set()
        self.external_tags = [
            tag for tag in tags if tag.source_kind != "formula"
        ]
        self.definitions = list(definitions)
        self.tags: list[TagIdentity] = []
        self._refresh_tag_choices()
        self.result: list[FormulaDefinition] | None = None
        self.editing_index: int | None = None
        self.bindings: list[FormulaVariable] = []

        body = ttk.Frame(self, padding=10)
        body.pack(fill="both", expand=True)
        body.columnconfigure(1, weight=1)
        body.rowconfigure(1, weight=1)
        ttk.Label(
            body,
            text=(
                "Combine selected historian, imported, or manual values with +, -, *, /, "
                "constants, powers (^ or **), log/ln/log10, exp, sqrt, LMTD, and U-value helpers. "
                "Built-in Cp values use Btu/lbm-°F. For U in Btu/hr-ft²-°F, use Q in "
                "Btu/hr, area in ft², and temperature differences in °F."
            ),
            wraplength=1050,
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))

        left = ttk.LabelFrame(body, text="Calculated values", padding=6)
        left.grid(row=1, column=0, sticky="nsw", padx=(0, 8))
        left.rowconfigure(0, weight=1)
        self.formula_list = tk.Listbox(left, width=32, exportselection=False)
        self.formula_list.grid(row=0, column=0, columnspan=3, sticky="nsew")
        self.formula_list.bind("<<ListboxSelect>>", self._load_selected)
        ttk.Button(left, text="New", command=self._new).grid(
            row=1, column=0, sticky="ew", pady=(6, 0)
        )
        ttk.Button(left, text="Duplicate", command=self._duplicate).grid(
            row=1, column=1, sticky="ew", padx=4, pady=(6, 0)
        )
        ttk.Button(left, text="Delete", command=self._delete).grid(
            row=1, column=2, sticky="ew", pady=(6, 0)
        )
        ttk.Button(
            left,
            text="Load saved equation…",
            command=self._load_saved_equation,
        ).grid(
            row=2,
            column=0,
            columnspan=3,
            sticky="ew",
            pady=(6, 0),
        )

        editor = ttk.LabelFrame(body, text="Formula editor", padding=8)
        editor.grid(row=1, column=1, sticky="nsew")
        editor.columnconfigure(1, weight=1)
        editor.rowconfigure(6, weight=1)
        self.name_var = tk.StringVar()
        self.units_var = tk.StringVar()
        self.style_var = tk.StringVar(value=PLOT_STYLE_LABELS[PLOT_STYLE_LINE])
        ttk.Label(editor, text="Name").grid(row=0, column=0, sticky="w")
        ttk.Entry(editor, textvariable=self.name_var).grid(
            row=0, column=1, sticky="ew", pady=2
        )
        ttk.Label(editor, text="Output units").grid(row=1, column=0, sticky="w")
        ttk.Entry(editor, textvariable=self.units_var).grid(
            row=1, column=1, sticky="ew", pady=2
        )
        ttk.Label(editor, text="Default plot style").grid(row=2, column=0, sticky="w")
        ttk.Combobox(
            editor,
            textvariable=self.style_var,
            values=tuple(PLOT_STYLE_LABELS.values()),
            state="readonly",
        ).grid(row=2, column=1, sticky="ew", pady=2)

        bind_frame = ttk.LabelFrame(editor, text="Formula variables", padding=6)
        bind_frame.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(6, 4))
        bind_frame.columnconfigure(1, weight=1)
        self.symbol_var = tk.StringVar(value="x1")
        self.tag_var = tk.StringVar()
        ttk.Label(bind_frame, text="Symbol").grid(row=0, column=0, sticky="w")
        ttk.Entry(bind_frame, textvariable=self.symbol_var, width=9).grid(
            row=1, column=0, sticky="w"
        )
        ttk.Label(bind_frame, text="Selected value").grid(row=0, column=1, sticky="w")
        self.tag_combo = ttk.Combobox(
            bind_frame,
            textvariable=self.tag_var,
            values=[tag.display for tag in self.tags],
            state="readonly",
        )
        self.tag_combo.grid(row=1, column=1, sticky="ew", padx=6)
        ttk.Button(bind_frame, text="Add / replace", command=self._add_binding).grid(
            row=1, column=2
        )
        ttk.Button(bind_frame, text="Remove", command=self._remove_binding).grid(
            row=1, column=3, padx=(6, 0)
        )
        self.binding_tree = ttk.Treeview(
            bind_frame,
            columns=("symbol", "value"),
            show="headings",
            height=4,
        )
        self.binding_tree.heading("symbol", text="Symbol")
        self.binding_tree.heading("value", text="Value")
        self.binding_tree.column("symbol", width=80)
        self.binding_tree.column("value", width=520)
        self.binding_tree.grid(
            row=2, column=0, columnspan=4, sticky="ew", pady=(6, 0)
        )

        tools = ttk.Frame(editor)
        tools.grid(row=4, column=0, columnspan=2, sticky="ew", pady=4)
        for text, insert in (
            ("ln()", "ln()"),
            ("log10()", "log10()"),
            ("exp()", "exp()"),
            ("sqrt()", "sqrt()"),
            ("power", " ** "),
            ("LMTD", "lmtd(dt1, dt2)"),
            ("U = Q/(A·ΔT)", "u_value(q, area, delta_t)"),
        ):
            ttk.Button(
                tools,
                text=text,
                command=lambda value=insert: self._insert_text(value),
            ).pack(side="left", padx=(0, 4))
        ttk.Button(
            tools,
            text="Cp library…",
            command=self._insert_heat_capacity,
        ).pack(side="left", padx=(4, 0))
        ttk.Button(
            tools,
            text="Edit Cp library…",
            command=self._edit_heat_capacities,
        ).pack(side="left", padx=(4, 0))
        ttk.Button(
            tools,
            text="HX area library…",
            command=self._insert_heat_exchanger_area,
        ).pack(side="left", padx=(4, 0))

        ttk.Label(
            editor,
            text=(
                "Formula examples: (x1 - x2) / 100; exp(x1); "
                "flow * cp * (t_in - t_out); "
                "u_value(q, area, lmtd(dt1, dt2))."
            ),
            wraplength=760,
        ).grid(row=5, column=0, columnspan=2, sticky="w")
        self.expression = tk.Text(editor, height=8, wrap="word", undo=True)
        self.expression.grid(row=6, column=0, columnspan=2, sticky="nsew", pady=(4, 6))
        editor_buttons = ttk.Frame(editor)
        editor_buttons.grid(row=7, column=0, columnspan=2, sticky="ew")
        ttk.Button(editor_buttons, text="Validate", command=self._validate).pack(
            side="left"
        )
        ttk.Button(editor_buttons, text="Save formula", command=self._save_formula).pack(
            side="left", padx=(6, 0)
        )
        ttk.Button(
            editor_buttons,
            text="Save to equation library…",
            command=self._save_to_equation_library,
        ).pack(side="left", padx=(6, 0))

        footer = ttk.Frame(body)
        footer.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        ttk.Button(
            footer,
            text="Apply",
            command=self._apply,
            style="PL.Primary.TButton",
        ).pack(side="right")
        ttk.Button(footer, text="Cancel", command=self.destroy).pack(
            side="right", padx=(0, 6)
        )
        self._refresh_list()
        self._new()

    def _refresh_list(self) -> None:
        self.formula_list.delete(0, "end")
        for item in self.definitions:
            self.formula_list.insert("end", f"{item.name}  [{item.units or 'Value'}]")

    def _refresh_tag_choices(self) -> None:
        choices = [
            *self.external_tags,
            *(definition.identity for definition in self.definitions),
        ]
        seen: set[tuple[str, str, str]] = set()
        self.tags = []
        for tag in choices:
            if tag.key in seen:
                continue
            seen.add(tag.key)
            self.tags.append(tag)
        if hasattr(self, "tag_combo"):
            displays = [tag.display for tag in self.tags]
            self.tag_combo.configure(values=displays)
            if self.tag_var.get() not in displays:
                self.tag_var.set("")

    def _new(self) -> None:
        self.editing_index = None
        self.name_var.set("")
        self.units_var.set("")
        self.style_var.set(PLOT_STYLE_LABELS[PLOT_STYLE_LINE])
        self.bindings = []
        self.expression.delete("1.0", "end")
        self._refresh_bindings()

    def _load_selected(self, _event=None) -> None:
        selection = self.formula_list.curselection()
        if not selection:
            return
        self.editing_index = selection[0]
        item = self.definitions[self.editing_index]
        self.name_var.set(item.name)
        self.units_var.set(item.units)
        self.style_var.set(PLOT_STYLE_LABELS[normalize_plot_style(item.plot_style)])
        self.bindings = list(item.variables)
        self.expression.delete("1.0", "end")
        self.expression.insert("1.0", item.expression)
        self._refresh_bindings()

    def _duplicate(self) -> None:
        selection = self.formula_list.curselection()
        if not selection:
            return
        original = self.definitions[selection[0]]
        self.definitions.append(
            FormulaDefinition(
                uuid4().hex[:12],
                f"{original.name} copy",
                original.expression,
                original.units,
                original.variables,
                original.plot_style,
            )
        )
        self._refresh_list()
        self._refresh_tag_choices()

    def _delete(self) -> None:
        selection = set(self.formula_list.curselection())
        self.definitions = [
            item for index, item in enumerate(self.definitions) if index not in selection
        ]
        self._refresh_list()
        self._refresh_tag_choices()
        self._new()

    def _load_saved_equation(self) -> None:
        dialog = SavedEquationDialog(self)
        _wait_for_modal_child(self, dialog)
        saved = dialog.result
        if saved is None:
            return

        existing_index = next(
            (
                index
                for index, item in enumerate(self.definitions)
                if item.formula_id == saved.formula_id
                or item.name.casefold() == saved.name.casefold()
            ),
            None,
        )
        if existing_index is not None and not messagebox.askyesno(
            "Load saved equation",
            f"Replace the current calculated value {self.definitions[existing_index].name!r}?",
            parent=self,
        ):
            return

        current_by_id = {
            item.formula_id: item for item in self.definitions
        }
        current_by_name = {
            item.name.casefold(): item for item in self.definitions
        }
        identity_resolver = SavedIdentityResolver(self.external_tags)
        variables: list[FormulaVariable] = []
        for variable in saved.variables:
            identity = variable.identity
            if identity.source_kind == "formula":
                match = current_by_id.get(
                    identity.import_id or identity.map_name
                ) or current_by_name.get(identity.tag.casefold())
                if match is not None:
                    identity = match.identity
            else:
                identity = identity_resolver.resolve(identity) or identity
            variables.append(FormulaVariable(variable.symbol, identity))

        formula_id = (
            self.definitions[existing_index].formula_id
            if existing_index is not None
            else uuid4().hex[:12]
        )
        loaded = FormulaDefinition(
            formula_id,
            saved.name,
            saved.expression,
            saved.units,
            tuple(variables),
            saved.plot_style,
        )
        candidates = list(self.definitions)
        if existing_index is None:
            candidates.append(loaded)
        else:
            candidates[existing_index] = loaded
        try:
            ordered = validate_formula_definitions(
                candidates,
                self.external_tags,
            )
        except ValueError as exc:
            messagebox.showerror(
                "Load saved equation",
                "This equation cannot be used in the current study. Add its "
                f"required process values first.\n\n{exc}",
                parent=self,
            )
            return
        self.definitions = list(ordered)
        self._refresh_list()
        self._refresh_tag_choices()
        loaded_index = next(
            index
            for index, item in enumerate(self.definitions)
            if item.formula_id == formula_id
        )
        self.formula_list.selection_clear(0, "end")
        self.formula_list.selection_set(loaded_index)
        self.formula_list.see(loaded_index)
        self._load_selected()

    def _save_to_equation_library(self) -> None:
        try:
            definition = self._definition()
            candidates = list(self.definitions)
            if self.editing_index is None:
                candidates.append(definition)
            else:
                candidates[self.editing_index] = definition
            validate_formula_definitions(candidates, self.external_tags)
            saved = load_saved_equations()
        except Exception as exc:
            messagebox.showerror("Save equation", str(exc), parent=self)
            return

        existing_index = next(
            (
                index
                for index, item in enumerate(saved)
                if item.formula_id == definition.formula_id
                or item.name.casefold() == definition.name.casefold()
            ),
            None,
        )
        if existing_index is not None and not messagebox.askyesno(
            "Replace saved equation",
            f"Replace the saved equation {saved[existing_index].name!r}?",
            parent=self,
        ):
            return
        if existing_index is None:
            saved.append(definition)
        else:
            definition = FormulaDefinition(
                saved[existing_index].formula_id,
                definition.name,
                definition.expression,
                definition.units,
                definition.variables,
                definition.plot_style,
            )
            saved[existing_index] = definition
        try:
            save_saved_equations(saved)
        except Exception as exc:
            messagebox.showerror("Save equation", str(exc), parent=self)
            return
        messagebox.showinfo(
            "Saved equation",
            f"Saved {definition.name!r} in the local equation library.",
            parent=self,
        )

    def _add_binding(self) -> None:
        symbol = self.symbol_var.get().strip()
        try:
            tag = self.tags[[tag.display for tag in self.tags].index(self.tag_var.get())]
        except ValueError:
            messagebox.showwarning("Formula variable", "Choose a value first.", parent=self)
            return
        self.bindings = [item for item in self.bindings if item.symbol != symbol]
        self.bindings.append(FormulaVariable(symbol, tag))
        self._refresh_bindings()
        self._insert_text(symbol)
        self.symbol_var.set(f"x{len(self.bindings) + 1}")

    def _remove_binding(self) -> None:
        selected = {int(item) for item in self.binding_tree.selection()}
        self.bindings = [
            item for index, item in enumerate(self.bindings) if index not in selected
        ]
        self._refresh_bindings()

    def _refresh_bindings(self) -> None:
        self.binding_tree.delete(*self.binding_tree.get_children())
        for index, item in enumerate(self.bindings):
            self.binding_tree.insert(
                "", "end", iid=str(index), values=(item.symbol, item.identity.display)
            )

    def _insert_text(self, value: str) -> None:
        self.expression.insert("insert", value)
        self.expression.focus_set()

    def _edit_heat_capacities(self) -> None:
        dialog = HeatCapacityDialog(self)
        _wait_for_modal_child(self, dialog)

    def _insert_heat_capacity(self) -> None:
        values = load_heat_capacities()
        if not values:
            messagebox.showinfo("Heat capacities", "The saved library is empty.", parent=self)
            return
        dialog = HeatCapacityPickerDialog(self, values)
        _wait_for_modal_child(self, dialog)
        if dialog.result is None:
            return
        self._insert_text(f"{dialog.result.value:g}")

    def _insert_heat_exchanger_area(self) -> None:
        dialog = HeatExchangerAreaDialog(self, select_mode=True)
        _wait_for_modal_child(self, dialog)
        if dialog.selected_area is None:
            return
        self._insert_text(f"{dialog.selected_area.area_ft2:g}")

    def _definition(self) -> FormulaDefinition:
        reverse = {label: key for key, label in PLOT_STYLE_LABELS.items()}
        formula_id = (
            self.definitions[self.editing_index].formula_id
            if self.editing_index is not None
            else uuid4().hex[:12]
        )
        definition = FormulaDefinition(
            formula_id,
            self.name_var.get().strip(),
            self.expression.get("1.0", "end").strip(),
            self.units_var.get().strip(),
            tuple(self.bindings),
            reverse.get(self.style_var.get(), PLOT_STYLE_LINE),
        )
        compile_formula(definition)
        return definition

    def _validate(self) -> None:
        try:
            definition = self._definition()
            candidates = list(self.definitions)
            if self.editing_index is None:
                candidates.append(definition)
            else:
                candidates[self.editing_index] = definition
            validate_formula_definitions(candidates, self.external_tags)
        except Exception as exc:
            messagebox.showerror("Formula", str(exc), parent=self)
            return
        messagebox.showinfo("Formula", "Formula is valid.", parent=self)

    def _save_formula(self) -> None:
        try:
            definition = self._definition()
            candidates = list(self.definitions)
            if self.editing_index is None:
                candidates.append(definition)
            else:
                candidates[self.editing_index] = definition
            ordered = validate_formula_definitions(
                candidates,
                self.external_tags,
            )
        except Exception as exc:
            messagebox.showerror("Formula", str(exc), parent=self)
            return
        saved_formula_id = definition.formula_id
        self.definitions = list(ordered)
        self._refresh_list()
        self._refresh_tag_choices()
        saved_index = next(
            index
            for index, item in enumerate(self.definitions)
            if item.formula_id == saved_formula_id
        )
        self.formula_list.selection_clear(0, "end")
        self.formula_list.selection_set(saved_index)
        self.formula_list.see(saved_index)
        self._load_selected()

    def _apply(self) -> None:
        try:
            ordered = validate_formula_definitions(
                self.definitions,
                self.tags,
            )
        except ValueError as exc:
            messagebox.showerror("Formulas", str(exc), parent=self)
            return
        self.result = list(ordered)
        self.destroy()
