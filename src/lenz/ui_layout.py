from __future__ import annotations

import ctypes
import os
from pathlib import Path
import tkinter as tk
from tkinter import ttk
from typing import Iterable


NO_SAVED_CONFIG_LABEL = "<none>"
LENZ_NAVY = "#12324A"
LENZ_BLUE = "#1F4F78"
LENZ_TEAL = "#0B6275"
LENZ_MUTED = "#52616D"
LENZ_BORDER = "#C9D4DE"
LENZ_HEADING = "#E8EFF5"
LENZ_DANGER = "#8A2635"
LENZ_ICON_PATH = (
    Path(__file__).resolve().parents[2] / "assets" / "lenz.ico"
)
LENZ_APP_USER_MODEL_ID = "LENZ.Desktop"

SPACE_XS = 4
SPACE_SM = 8
SPACE_MD = 12
SPACE_LG = 16
SPACE_XL = 24


def apply_lenz_windows_identity() -> bool:
    """Identify Python-hosted windows as LENZ on the Windows taskbar."""

    if os.name != "nt":
        return False
    try:
        setter = (
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID
        )
        setter.argtypes = [ctypes.c_wchar_p]
        setter.restype = ctypes.c_long
        return setter(LENZ_APP_USER_MODEL_ID) == 0
    except (AttributeError, OSError, TypeError):
        return False


def apply_lenz_icon(window: tk.Misc) -> bool:
    """Apply the shared Windows icon when the project asset is available."""

    if not LENZ_ICON_PATH.is_file():
        return False
    bitmap_applied = False
    try:
        window.iconbitmap(default=str(LENZ_ICON_PATH))
    except (AttributeError, tk.TclError):
        pass
    else:
        bitmap_applied = True
    native_scheduled = False
    if os.name == "nt":
        try:
            window.bind(
                "<Map>",
                lambda event: _apply_lenz_icons_after_map(
                    window,
                    event,
                ),
                add="+",
            )
        except (AttributeError, tk.TclError):
            pass
        else:
            native_scheduled = True
    return bitmap_applied or native_scheduled


def _apply_lenz_icons_after_map(
    window: tk.Misc,
    event: tk.Event,
) -> None:
    if event.widget is not window:
        return
    if getattr(window, "_lenz_native_icons_applied", False):
        return
    try:
        window.after_idle(
            lambda: _apply_lenz_native_icons(window)
        )
    except (AttributeError, tk.TclError):
        pass


def _apply_lenz_native_icons(window: tk.Misc) -> bool:
    """Attach native-size icons instead of letting Windows rescale 32 px."""

    if os.name != "nt":
        return False
    try:
        user32 = ctypes.windll.user32
        user32.GetParent.argtypes = [ctypes.c_void_p]
        user32.GetParent.restype = ctypes.c_void_p
        user32.LoadImageW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.c_uint,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
        ]
        user32.LoadImageW.restype = ctypes.c_void_p
        user32.SendMessageW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_size_t,
            ctypes.c_void_p,
        ]
        user32.SendMessageW.restype = ctypes.c_void_p
        user32.DestroyIcon.argtypes = [ctypes.c_void_p]
        child_handle = window.winfo_id()
        window_handle = user32.GetParent(child_handle) or child_handle
        load_from_file = 0x0010
        image_icon = 1
        small_icon = user32.LoadImageW(
            None,
            str(LENZ_ICON_PATH),
            image_icon,
            16,
            16,
            load_from_file,
        )
        taskbar_icon = user32.LoadImageW(
            None,
            str(LENZ_ICON_PATH),
            image_icon,
            24,
            24,
            load_from_file,
        )
        if not small_icon or not taskbar_icon:
            if small_icon:
                user32.DestroyIcon(small_icon)
            if taskbar_icon:
                user32.DestroyIcon(taskbar_icon)
            return False
        # WM_SETICON supports ICON_SMALL=0 and ICON_BIG=1. Windows 11 draws
        # the taskbar button at 24 px on a 96-DPI display. ICON_SMALL2 is a
        # WM_GETICON-only fallback; setting it collapses both handles to 16 px.
        user32.SendMessageW(window_handle, 0x0080, 0, small_icon)
        user32.SendMessageW(window_handle, 0x0080, 1, taskbar_icon)
        old_handles = getattr(
            window,
            "_lenz_native_icon_handles",
            (),
        )
        for handle in old_handles:
            user32.DestroyIcon(handle)
        window._lenz_native_icon_handles = (small_icon, taskbar_icon)
        if not getattr(window, "_lenz_icon_cleanup_bound", False):
            window.bind(
                "<Destroy>",
                lambda event: _release_lenz_native_icons(
                    window,
                    event,
                ),
                add="+",
            )
            window._lenz_icon_cleanup_bound = True
        window._lenz_native_icons_applied = True
    except (AttributeError, OSError, TypeError, tk.TclError):
        return False
    return True


def _release_lenz_native_icons(
    window: tk.Misc,
    event: tk.Event,
) -> None:
    if event.widget is not window or os.name != "nt":
        return
    handles = getattr(window, "_lenz_native_icon_handles", ())
    for handle in handles:
        try:
            ctypes.windll.user32.DestroyIcon(handle)
        except (AttributeError, OSError, TypeError):
            pass
    window._lenz_native_icon_handles = ()


def configure_lenz_theme(window: tk.Misc) -> ttk.Style:
    """Apply the shared visual hierarchy used by every LENZ workspace."""
    apply_lenz_icon(window)
    style = ttk.Style(window)
    if "vista" in style.theme_names():
        style.theme_use("vista")

    style.configure(
        "PL.Hero.TLabel",
        font=("Segoe UI", 24, "bold"),
        foreground=LENZ_NAVY,
    )
    style.configure(
        "PL.Title.TLabel",
        font=("Segoe UI", 22, "bold"),
        foreground=LENZ_NAVY,
    )
    style.configure(
        "PL.DialogTitle.TLabel",
        font=("Segoe UI", 16, "bold"),
        foreground=LENZ_NAVY,
    )
    style.configure(
        "PL.Section.TLabel",
        font=("Segoe UI", 14, "bold"),
        foreground=LENZ_NAVY,
    )
    style.configure(
        "PL.Subtitle.TLabel",
        font=("Segoe UI", 10),
        foreground=LENZ_MUTED,
    )
    style.configure(
        "PL.Status.TLabel",
        font=("Segoe UI", 9),
        foreground=LENZ_BLUE,
    )
    style.configure(
        "PL.Metric.TLabel",
        font=("Segoe UI", 10, "bold"),
        foreground=LENZ_TEAL,
    )
    style.configure(
        "PL.Primary.TButton",
        font=("Segoe UI", 10, "bold"),
        padding=(14, 7),
    )
    style.configure(
        "PL.Toolbar.TButton",
        padding=(10, 5),
    )
    style.configure(
        "PL.Danger.TButton",
        foreground=LENZ_DANGER,
        padding=(10, 5),
    )
    style.configure(
        "PL.Card.TButton",
        font=("Segoe UI", 11, "bold"),
        padding=(16, 11),
    )
    style.configure(
        "PL.WorkspaceTab.Toolbutton",
        font=("Segoe UI", 10, "bold"),
        padding=(16, 7),
    )
    style.configure("TButton", padding=(9, 5))
    style.configure(
        "TLabelframe.Label",
        font=("Segoe UI", 10, "bold"),
        foreground=LENZ_NAVY,
    )
    style.configure(
        "TNotebook.Tab",
        font=("Segoe UI", 9, "bold"),
        padding=(12, 6),
    )
    style.map(
        "TNotebook.Tab",
        foreground=[
            ("selected", LENZ_NAVY),
            ("!selected", LENZ_MUTED),
        ],
    )
    style.configure(
        "Treeview",
        rowheight=24,
        bordercolor=LENZ_BORDER,
        lightcolor=LENZ_BORDER,
        darkcolor=LENZ_BORDER,
    )
    style.configure(
        "Treeview.Heading",
        font=("Segoe UI", 9, "bold"),
        foreground=LENZ_NAVY,
        background=LENZ_HEADING,
        padding=(6, 5),
    )

    # Compatibility aliases keep older dialogs visually aligned while callers
    # migrate to the explicit PL.* names.
    style.configure(
        "Title.TLabel",
        font=("Segoe UI", 22, "bold"),
        foreground=LENZ_NAVY,
    )
    style.configure(
        "Sub.TLabel",
        font=("Segoe UI", 10),
        foreground=LENZ_MUTED,
    )
    style.configure(
        "Status.TLabel",
        font=("Segoe UI", 9),
        foreground=LENZ_BLUE,
    )
    style.configure(
        "Metric.TLabel",
        font=("Segoe UI", 10, "bold"),
        foreground=LENZ_TEAL,
    )
    style.configure(
        "U.Title.TLabel",
        font=("Segoe UI", 22, "bold"),
        foreground=LENZ_NAVY,
    )
    style.configure(
        "U.Metric.TLabel",
        font=("Segoe UI", 10, "bold"),
        foreground=LENZ_TEAL,
    )
    style.configure(
        "U.Muted.TLabel",
        font=("Segoe UI", 10),
        foreground=LENZ_MUTED,
    )
    return style


def build_workspace_header(
    parent: tk.Misc,
    *,
    title: str,
    subtitle: str = "",
    action_text: str | None = None,
    action_command=None,
    title_style: str = "PL.Title.TLabel",
    padding: tuple[int, int, int, int] = (0, 0, 0, SPACE_MD),
    wraplength: int = 980,
) -> tuple[ttk.Frame, ttk.Button | None]:
    """Build the common LENZ title, subtitle, and optional action row."""
    header = ttk.Frame(parent, padding=padding)
    header.columnconfigure(0, weight=1)
    ttk.Label(
        header,
        text=title,
        style=title_style,
    ).grid(row=0, column=0, sticky="w")
    if subtitle:
        ttk.Label(
            header,
            text=subtitle,
            style="PL.Subtitle.TLabel",
            wraplength=wraplength,
            justify="left",
        ).grid(row=1, column=0, sticky="w", pady=(2, 0))
    action = None
    if action_text and action_command is not None:
        action = ttk.Button(
            header,
            text=action_text,
            command=action_command,
            style="PL.Toolbar.TButton",
        )
        action.grid(
            row=0,
            column=1,
            rowspan=2 if subtitle else 1,
            sticky="ne",
            padx=(SPACE_LG, 0),
        )
    return header, action


def build_workspace_view_tabs(
    parent: tk.Misc,
    *,
    active: str,
    on_explore,
    on_event_analysis,
) -> tuple[ttk.Frame, tk.StringVar, ttk.Radiobutton, ttk.Radiobutton]:
    """Build the shared Explore/Event Analysis navigation control."""
    selected = tk.StringVar(parent, value=active)
    tabs = ttk.Frame(parent)

    def choose(value: str, callback) -> None:
        if value == active:
            selected.set(active)
            return
        callback()
        # A failed or cancelled navigation should leave the current view active.
        try:
            if parent.winfo_exists():
                selected.set(active)
        except tk.TclError:
            # Successful cross-workspace navigation can close this window.
            pass

    explore = ttk.Radiobutton(
        tabs,
        text="Explore",
        value="explore",
        variable=selected,
        command=lambda: choose("explore", on_explore),
        style="PL.WorkspaceTab.Toolbutton",
    )
    explore.pack(side="left")
    event_analysis = ttk.Radiobutton(
        tabs,
        text="Event Analysis",
        value="event-analysis",
        variable=selected,
        command=lambda: choose("event-analysis", on_event_analysis),
        style="PL.WorkspaceTab.Toolbutton",
    )
    event_analysis.pack(side="left", padx=(4, 0))
    ttk.Separator(tabs, orient="horizontal").pack(
        side="bottom",
        fill="x",
        expand=True,
        padx=(8, 0),
    )
    return tabs, selected, explore, event_analysis


def style_lenz_listbox(widget: tk.Listbox) -> None:
    """Give Tk listboxes the same restrained border and selection treatment."""
    widget.configure(
        activestyle="none",
        borderwidth=1,
        relief="solid",
        highlightthickness=0,
        selectbackground=LENZ_BLUE,
        selectforeground="white",
    )


def is_no_saved_config(value: str) -> bool:
    return value.strip().casefold() == NO_SAVED_CONFIG_LABEL.casefold()


def saved_config_selector_values(labels: Iterable[str]) -> tuple[str, ...]:
    return (
        NO_SAVED_CONFIG_LABEL,
        *(
            label
            for label in labels
            if not is_no_saved_config(label)
        ),
    )


class ScrollablePage(ttk.Frame):
    """A resizable page whose complete contents remain reachable on small screens."""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        padding: int = 0,
        minimum_content_width: int = 0,
    ) -> None:
        super().__init__(parent)
        self.minimum_content_width = max(0, minimum_content_width)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)

        background = ttk.Style(parent).lookup("TFrame", "background")
        self.canvas = tk.Canvas(
            self,
            borderwidth=0,
            highlightthickness=0,
            background=background,
        )
        self.vertical = ttk.Scrollbar(
            self,
            orient="vertical",
            command=self.canvas.yview,
        )
        self.horizontal = ttk.Scrollbar(
            self,
            orient="horizontal",
            command=self.canvas.xview,
        )
        self.canvas.configure(
            yscrollcommand=self.vertical.set,
            xscrollcommand=self.horizontal.set,
        )
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.vertical.grid(row=0, column=1, sticky="ns")
        self.horizontal.grid(row=1, column=0, sticky="ew")

        self.content = ttk.Frame(self.canvas, padding=padding)
        self._content_window = self.canvas.create_window(
            0,
            0,
            anchor="nw",
            window=self.content,
        )
        self.canvas.bind("<Configure>", self._schedule_sync, add="+")
        self.content.bind("<Configure>", self._schedule_sync, add="+")
        self._sync_after_id: str | None = None
        self._destroying = False
        # Tk mouse-wheel events do not bubble through parent widgets. Bind at
        # the toplevel (which is in every descendant's bindtags) and filter to
        # this page so notebook tabs and nested selector frames scroll too.
        self._wheel_host = self.winfo_toplevel()
        self._wheel_bindings: list[tuple[str, str]] = []
        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            try:
                binding_id = self._wheel_host.bind(
                    sequence,
                    self._on_mousewheel,
                    add="+",
                )
            except tk.TclError:
                continue
            if binding_id:
                self._wheel_bindings.append((sequence, binding_id))
        self._sync_after_id = self.after_idle(self._sync)

    def _schedule_sync(self, _event: tk.Event | None = None) -> None:
        if self._destroying:
            return
        if self._sync_after_id is None:
            self._sync_after_id = self.after_idle(self._sync)

    def destroy(self) -> None:
        self._destroying = True
        for sequence, binding_id in self._wheel_bindings:
            try:
                self._wheel_host.unbind(sequence, binding_id)
            except tk.TclError:
                pass
        self._wheel_bindings.clear()
        if self._sync_after_id is not None:
            try:
                self.after_cancel(self._sync_after_id)
            except tk.TclError:
                pass
            self._sync_after_id = None
        super().destroy()

    @staticmethod
    def _wheel_steps(event: tk.Event) -> int:
        button = getattr(event, "num", None)
        if button == 4:
            return -1
        if button == 5:
            return 1
        delta = int(getattr(event, "delta", 0) or 0)
        if not delta:
            return 0
        magnitude = max(1, round(abs(delta) / 120))
        return -magnitude if delta > 0 else magnitude

    @staticmethod
    def _inner_widget_can_scroll(widget: tk.Misc, steps: int) -> bool:
        if not isinstance(widget, (tk.Canvas, tk.Listbox, tk.Text, ttk.Treeview)):
            return False
        try:
            first, last = widget.yview()
        except (AttributeError, tk.TclError, ValueError):
            return False
        if steps < 0:
            return first > 0.001
        return last < 0.999

    def _inner_scroll_target(
        self,
        widget: tk.Misc,
        steps: int,
    ) -> tk.Misc | None:
        """Find a scrollable nested control under an event descendant."""
        current: tk.Misc | None = widget
        while current is not None and current is not self.canvas:
            if self._inner_widget_can_scroll(current, steps):
                return current
            current = getattr(current, "master", None)
        return None

    def _on_mousewheel(self, event: tk.Event) -> str | None:
        """Scroll the page under the pointer, chaining from inner data lists."""
        steps = self._wheel_steps(event)
        if not steps:
            return None
        widget = getattr(event, "widget", self.canvas)
        page_path = str(self)
        widget_path = str(widget)
        if widget_path != page_path and not widget_path.startswith(f"{page_path}."):
            return None
        inner_target = self._inner_scroll_target(widget, steps)
        if inner_target is not None:
            # Native list/text/tree class bindings already scroll when the
            # event targets them directly. A canvas containing descendant
            # checkboxes has no such class binding, so route it explicitly.
            if isinstance(inner_target, tk.Canvas) or inner_target is not widget:
                inner_target.yview_scroll(steps * 3, "units")
            return "break"
        self.canvas.yview_scroll(steps * 3, "units")
        return "break"

    def _sync(self) -> None:
        self._sync_after_id = None
        canvas_width = max(1, self.canvas.winfo_width())
        canvas_height = max(1, self.canvas.winfo_height())
        content_width = max(canvas_width, self.minimum_content_width)
        content_height = max(canvas_height, self.content.winfo_reqheight())
        self.canvas.itemconfigure(
            self._content_window,
            width=content_width,
            height=content_height,
        )
        self.canvas.configure(
            scrollregion=(0, 0, content_width, content_height),
        )
        if content_height > canvas_height + 1:
            self.vertical.grid()
        else:
            self.vertical.grid_remove()
            self.canvas.yview_moveto(0)
        if content_width > canvas_width + 1:
            self.horizontal.grid()
        else:
            self.horizontal.grid_remove()
            self.canvas.xview_moveto(0)

    def scroll_to_widget(self, widget: tk.Misc, *, margin: int = 8) -> None:
        """Bring a mapped descendant fully into view in both directions."""
        self.update_idletasks()
        self._sync()
        # Applying a larger canvas-window size is deferred by Tk. Flush that
        # geometry before calculating the scroll fraction so the first scroll
        # can reach controls that were initially outside the viewport.
        self.update_idletasks()
        left = widget.winfo_rootx() - self.content.winfo_rootx()
        top = widget.winfo_rooty() - self.content.winfo_rooty()
        right = left + widget.winfo_width()
        bottom = top + widget.winfo_height()

        view_left = self.canvas.canvasx(0)
        view_top = self.canvas.canvasy(0)
        view_width = max(1, self.canvas.winfo_width())
        view_height = max(1, self.canvas.winfo_height())
        content_width = max(1, self.content.winfo_width())
        content_height = max(1, self.content.winfo_height())

        target_left = view_left
        if left - margin < view_left:
            target_left = max(0, left - margin)
        elif right + margin > view_left + view_width:
            target_left = min(
                max(0, content_width - view_width),
                right + margin - view_width,
            )

        target_top = view_top
        if top - margin < view_top:
            target_top = max(0, top - margin)
        elif bottom + margin > view_top + view_height:
            target_top = min(
                max(0, content_height - view_height),
                bottom + margin - view_height,
            )

        self.canvas.xview_moveto(target_left / content_width)
        self.canvas.yview_moveto(target_top / content_height)
        self.update_idletasks()

    def widget_is_fully_visible(self, widget: tk.Misc, *, tolerance: int = 3) -> bool:
        if not widget.winfo_ismapped():
            return False
        left = widget.winfo_rootx() - self.canvas.winfo_rootx()
        top = widget.winfo_rooty() - self.canvas.winfo_rooty()
        right = left + widget.winfo_width()
        bottom = top + widget.winfo_height()
        return (
            left >= -tolerance
            and top >= -tolerance
            and right <= self.canvas.winfo_width() + tolerance
            and bottom <= self.canvas.winfo_height() + tolerance
        )


def set_preferred_window_size(
    window: tk.Tk | tk.Toplevel,
    width: int,
    height: int,
    *,
    horizontal_margin: int = 60,
    vertical_margin: int = 80,
) -> None:
    """Fit a preferred size within the current display."""
    available_width = max(1, window.winfo_screenwidth() - horizontal_margin)
    available_height = max(1, window.winfo_screenheight() - vertical_margin)
    window.geometry(f"{min(width, available_width)}x{min(height, available_height)}")
