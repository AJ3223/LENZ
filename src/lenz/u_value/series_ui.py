from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk
from typing import Sequence

from lenz.ui_layout import configure_lenz_theme

from .catalog import CatalogStore, equipment_readiness


class ConfiguredUValueDialog(tk.Toplevel):
    """Select calculated U series without exposing exchanger configuration."""

    def __init__(
        self,
        parent: tk.Misc,
        selected_ids: Sequence[str] = (),
        *,
        maximum_selections: int | None = None,
    ) -> None:
        super().__init__(parent)
        configure_lenz_theme(self)
        self.title("Configured exchanger U-values")
        self.geometry("780x520")
        self.minsize(620, 400)
        self.transient(parent)
        self.grab_set()
        self.result: list[str] | None = None
        self.equipment = list(CatalogStore().equipment)
        self.maximum_selections = maximum_selections
        available_ids = {str(item.get("id", "")) for item in self.equipment}
        self._checked_ids = {
            str(value).strip()
            for value in selected_ids
            if str(value).strip() in available_ids
        }

        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(1, weight=1)
        ttk.Label(
            body,
            text=(
                "Choose configured exchangers to visualize as calculated U trends. "
                "Click the checkbox beside every exchanger you want; Ctrl is not "
                "required. "
                "Areas, mappings, Cp values, duty method, and normalization remain "
                "managed only in the U-value Equipment Setup section."
            ),
            wraplength=740,
        ).grid(row=0, column=0, sticky="ew", pady=(0, 8))

        self.tree = ttk.Treeview(
            body,
            columns=("selected", "equipment", "service", "status"),
            show="headings",
            selectmode="browse",
        )
        for column, label, width in (
            ("selected", "Use", 55),
            ("equipment", "Exchanger", 150),
            ("service", "Service", 330),
            ("status", "U-value readiness", 150),
        ):
            self.tree.heading(column, text=label)
            self.tree.column(
                column,
                width=width,
                anchor="center" if column == "selected" else "w",
                stretch=column == "service",
            )
        self.tree.grid(row=1, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(body, command=self.tree.yview)
        scroll.grid(row=1, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scroll.set)

        for index, item in enumerate(self.equipment):
            equipment_id = str(item.get("id", ""))
            status, _issues = equipment_readiness(item)
            iid = str(index)
            self.tree.insert(
                "",
                "end",
                iid=iid,
                values=(
                    "☑" if equipment_id in self._checked_ids else "☐",
                    equipment_id,
                    item.get("service", ""),
                    status,
                ),
            )
        self.tree.bind("<Button-1>", self._toggle_checkbox)
        self.tree.bind("<space>", self._toggle_focused)

        buttons = ttk.Frame(body)
        buttons.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        select_all_label = (
            f"Select ready (up to {maximum_selections})"
            if maximum_selections is not None
            else "Select all ready"
        )
        ttk.Button(
            buttons,
            text=select_all_label,
            command=self._select_all,
        ).pack(side="left")
        ttk.Button(buttons, text="Clear", command=self._clear).pack(
            side="left", padx=(6, 0)
        )
        self.selected_count_var = tk.StringVar()
        ttk.Label(
            buttons,
            textvariable=self.selected_count_var,
        ).pack(side="left", padx=(10, 0))
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(
            buttons,
            text="Use selected U-values",
            command=self._accept,
            style="PL.Primary.TButton",
        ).pack(side="right", padx=(0, 6))
        self.bind("<Escape>", lambda _event: self.destroy())
        self.bind("<Return>", lambda _event: self._accept())
        self._refresh_selected_count()

    def _toggle_checkbox(self, event: tk.Event) -> str | None:
        if self.tree.identify_column(event.x) != "#1":
            return None
        iid = self.tree.identify_row(event.y)
        if not iid:
            return None
        self.tree.focus(iid)
        self.tree.selection_set(iid)
        self._toggle_iid(iid)
        return "break"

    def _toggle_focused(self, _event: tk.Event) -> str | None:
        iid = self.tree.focus()
        if not iid:
            return None
        self._toggle_iid(iid)
        return "break"

    def _toggle_iid(self, iid: str) -> None:
        equipment_id = str(self.equipment[int(iid)].get("id", ""))
        if equipment_id in self._checked_ids:
            self._checked_ids.remove(equipment_id)
        else:
            if (
                self.maximum_selections is not None
                and len(self._checked_ids) >= self.maximum_selections
            ):
                self.bell()
                self.selected_count_var.set(
                    f"Maximum {self.maximum_selections} selected"
                )
                return
            self._checked_ids.add(equipment_id)
        self._refresh_row(iid)
        self._refresh_selected_count()

    def _refresh_row(self, iid: str) -> None:
        values = list(self.tree.item(iid, "values"))
        equipment_id = str(self.equipment[int(iid)].get("id", ""))
        values[0] = "☑" if equipment_id in self._checked_ids else "☐"
        self.tree.item(iid, values=values)

    def _refresh_selected_count(self) -> None:
        count = len(self._checked_ids)
        count_text = f"{count} selected" if count != 1 else "1 selected"
        if self.maximum_selections is not None:
            count_text += f" (max {self.maximum_selections})"
        self.selected_count_var.set(count_text)

    def _select_all(self) -> None:
        ready_ids = [
            str(item.get("id", ""))
            for item in self.equipment
            if str(item.get("id", "")) and not equipment_readiness(item)[1]
        ]
        if self.maximum_selections is not None:
            ready_ids = ready_ids[: self.maximum_selections]
        self._checked_ids = set(ready_ids)
        for iid in self.tree.get_children():
            self._refresh_row(iid)
        self._refresh_selected_count()

    def _clear(self) -> None:
        self._checked_ids.clear()
        for iid in self.tree.get_children():
            self._refresh_row(iid)
        self._refresh_selected_count()

    def _accept(self) -> None:
        selected_items = [
            item
            for item in self.equipment
            if str(item.get("id", "")) in self._checked_ids
        ]
        unavailable = []
        for item in selected_items:
            status, issues = equipment_readiness(item)
            if issues:
                unavailable.append(f"{item.get('id', '')}: {status}")
        if unavailable:
            messagebox.showwarning(
                "Configured U-values",
                "These exchangers are not ready for U-value calculation:\n\n"
                + "\n".join(unavailable)
                + "\n\nUpdate them in the U-value Equipment setup section.",
                parent=self,
            )
            return
        self.result = [str(item.get("id", "")) for item in selected_items]
        self.destroy()
