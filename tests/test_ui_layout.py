from __future__ import annotations

import unittest
from types import SimpleNamespace
import tkinter as tk
from tkinter import ttk
from unittest.mock import patch

from lenz.formula_ui import HeatCapacityEntryDialog, _wait_for_modal_child
from lenz.ui_layout import (
    LENZ_APP_USER_MODEL_ID,
    LENZ_NAVY,
    ScrollablePage,
    apply_lenz_icon,
    apply_lenz_windows_identity,
    build_workspace_header,
    configure_lenz_theme,
)


class ScrollablePageTests(unittest.TestCase):
    def test_windows_mousewheel_delta_maps_to_page_direction(self) -> None:
        self.assertEqual(
            ScrollablePage._wheel_steps(
                SimpleNamespace(delta=120, num=None)
            ),
            -1,
        )
        self.assertEqual(
            ScrollablePage._wheel_steps(
                SimpleNamespace(delta=-240, num=None)
            ),
            2,
        )

    def test_linux_wheel_buttons_map_to_page_direction(self) -> None:
        self.assertEqual(
            ScrollablePage._wheel_steps(
                SimpleNamespace(delta=0, num=4)
            ),
            -1,
        )
        self.assertEqual(
            ScrollablePage._wheel_steps(
                SimpleNamespace(delta=0, num=5)
            ),
            1,
        )

    def test_first_scroll_reaches_control_below_initial_viewport(self) -> None:
        root = tk.Tk()
        try:
            root.attributes("-alpha", 0.0)
            root.geometry("400x300+0+0")
            page = ScrollablePage(root)
            page.pack(fill="both", expand=True)
            ttk.Frame(page.content, height=700).pack(fill="x")
            target = ttk.Button(page.content, text="Bottom action")
            target.pack()
            root.update()

            page.scroll_to_widget(target)

            self.assertTrue(page.widget_is_fully_visible(target))
        finally:
            root.destroy()

    def test_mousewheel_from_notebook_descendant_scrolls_its_page(self) -> None:
        root = tk.Tk()
        try:
            root.attributes("-alpha", 0.0)
            root.geometry("400x300+0+0")
            notebook = ttk.Notebook(root)
            notebook.pack(fill="both", expand=True)
            tab = ttk.Frame(notebook)
            notebook.add(tab, text="Setup")
            page = ScrollablePage(tab)
            page.pack(fill="both", expand=True)
            target = ttk.Button(page.content, text="Wheel target")
            target.pack()
            ttk.Frame(page.content, height=900).pack(fill="x")
            root.update()
            before = page.canvas.yview()[0]

            target.event_generate("<MouseWheel>", delta=-120)
            root.update()

            self.assertGreater(page.canvas.yview()[0], before)
        finally:
            root.destroy()

    def test_nested_canvas_scrolls_before_outer_page(self) -> None:
        root = tk.Tk()
        try:
            root.attributes("-alpha", 0.0)
            root.geometry("400x300+0+0")
            page = ScrollablePage(root)
            page.pack(fill="both", expand=True)
            nested = tk.Canvas(page.content, height=100)
            nested.pack(fill="x")
            inner = ttk.Frame(nested)
            nested.create_window(0, 0, anchor="nw", window=inner)
            target = ttk.Checkbutton(inner, text="Series 1")
            target.pack()
            ttk.Frame(inner, height=800).pack(fill="x")
            ttk.Frame(page.content, height=800).pack(fill="x")
            root.update()
            nested.configure(scrollregion=nested.bbox("all"))
            outer_before = page.canvas.yview()[0]

            target.event_generate("<MouseWheel>", delta=-120)
            root.update()

            self.assertGreater(nested.yview()[0], 0)
            self.assertEqual(page.canvas.yview()[0], outer_before)

            nested.yview_moveto(0)
            nested.event_generate("<MouseWheel>", delta=-120)
            root.update()
            self.assertGreater(nested.yview()[0], 0)
            self.assertEqual(page.canvas.yview()[0], outer_before)

            nested.yview_moveto(1)
            target.event_generate("<MouseWheel>", delta=-120)
            root.update()
            self.assertGreater(page.canvas.yview()[0], outer_before)
        finally:
            root.destroy()


class LENZThemeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tk.Tk()
        self.root.withdraw()

    def tearDown(self) -> None:
        self.root.destroy()

    def test_theme_exposes_shared_hierarchy_and_actions(self) -> None:
        style = configure_lenz_theme(self.root)
        self.assertEqual(
            style.lookup("PL.Title.TLabel", "foreground"),
            LENZ_NAVY,
        )
        self.assertTrue(style.lookup("PL.Primary.TButton", "padding"))
        self.assertTrue(style.lookup("PL.Danger.TButton", "foreground"))

    def test_missing_optional_brand_icon_leaves_the_default_icon(self) -> None:
        with patch("lenz.ui_layout.LENZ_ICON_PATH") as icon, patch.object(self.root, "iconbitmap") as iconbitmap:
            icon.is_file.return_value = False
            self.assertFalse(apply_lenz_icon(self.root))
        iconbitmap.assert_not_called()

    def test_windows_identity_uses_lenz_instead_of_python(self) -> None:
        with (
            patch("lenz.ui_layout.os.name", "nt"),
            patch("lenz.ui_layout.ctypes.windll", create=True) as windll,
        ):
            setter = (
                windll.shell32.SetCurrentProcessExplicitAppUserModelID
            )
            setter.return_value = 0

            self.assertTrue(apply_lenz_windows_identity())

        setter.assert_called_once_with(LENZ_APP_USER_MODEL_ID)

    def test_workspace_header_uses_shared_styles(self) -> None:
        header, action = build_workspace_header(
            self.root,
            title="Workspace",
            subtitle="A common subtitle",
            action_text="Close",
            action_command=lambda: None,
        )
        labels = [
            child for child in header.winfo_children() if isinstance(child, ttk.Label)
        ]
        self.assertEqual(
            [label.cget("text") for label in labels],
            ["Workspace", "A common subtitle"],
        )
        self.assertEqual(labels[0].cget("style"), "PL.Title.TLabel")
        self.assertEqual(labels[1].cget("style"), "PL.Subtitle.TLabel")
        self.assertIsNotNone(action)
        self.assertEqual(action.cget("style"), "PL.Toolbar.TButton")


class DialogFocusTests(unittest.TestCase):
    def test_specific_heat_entry_focuses_the_material_field(self) -> None:
        root = tk.Tk()
        root.withdraw()
        try:
            with patch.object(ttk.Entry, "focus_set", autospec=True) as focus:
                dialog = HeatCapacityEntryDialog(root)
            try:
                self.assertIsNotNone(dialog.name_entry)
                focus.assert_called_once_with(dialog.name_entry)
            finally:
                dialog.destroy()
        finally:
            root.destroy()

    def test_nested_modal_restores_the_parent_grab(self) -> None:
        root = tk.Tk()
        root.attributes("-alpha", 0.0)
        parent = tk.Toplevel(root)
        child = tk.Toplevel(parent)
        try:
            parent.grab_set()
            child.grab_set()
            child.after_idle(child.destroy)

            _wait_for_modal_child(parent, child)

            self.assertIs(parent.grab_current(), parent)
        finally:
            try:
                parent.grab_release()
            except tk.TclError:
                pass
            parent.destroy()
            root.destroy()


if __name__ == "__main__":
    unittest.main()
