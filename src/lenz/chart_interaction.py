from __future__ import annotations

from datetime import date, datetime
import math
from typing import Any
from weakref import WeakKeyDictionary

from matplotlib.lines import Line2D
import numpy as np


HOVER_HELP = (
    "Hover near a line or point for exact values. "
    "The tip stays inside the chart."
)
_INDEX_FALLBACK = object()


class MatplotlibValueInspector:
    """Show an exact-value data tip for the nearest Matplotlib series point."""

    def __init__(self, canvas: Any, figure: Any) -> None:
        self.canvas = canvas
        self.figure = figure
        self.annotation = None
        self.marker = None
        self._line_cache: WeakKeyDictionary[Any, dict[str, Any]] = (
            WeakKeyDictionary()
        )
        self._backgrounds: WeakKeyDictionary[Any, Any] = WeakKeyDictionary()
        self._blit_supported = bool(getattr(canvas, "supports_blit", False)) and all(
            hasattr(canvas, method)
            for method in ("copy_from_bbox", "restore_region", "blit")
        )
        self._active_candidate: tuple[int, int, int] | None = None
        self._motion_connection = canvas.mpl_connect(
            "motion_notify_event",
            self._on_motion,
        )
        self._leave_connection = canvas.mpl_connect(
            "figure_leave_event",
            self._on_leave,
        )
        self._draw_connection = canvas.mpl_connect(
            "draw_event",
            self._on_draw,
        )
        self._capture_backgrounds()

    def _capture_backgrounds(self) -> None:
        if not self._blit_supported:
            return
        backgrounds: WeakKeyDictionary[Any, Any] = WeakKeyDictionary()
        try:
            for axis in self.figure.axes:
                if axis.get_visible():
                    backgrounds[axis] = self.canvas.copy_from_bbox(axis.bbox)
        except (AttributeError, RuntimeError):
            return
        self._backgrounds = backgrounds

    def _render_hover(self, axis: Any) -> bool:
        if not self._blit_supported:
            return False
        background = self._backgrounds.get(axis)
        if background is None:
            return False
        try:
            self.canvas.restore_region(background)
            if self.marker is not None and self.marker.get_visible():
                axis.draw_artist(self.marker)
            if self.annotation is not None and self.annotation.get_visible():
                axis.draw_artist(self.annotation)
            self.canvas.blit(axis.bbox)
        except (AttributeError, RuntimeError):
            self._backgrounds.pop(axis, None)
            return False
        return True

    def _restore_background(self, axis: Any) -> bool:
        if not self._blit_supported:
            return False
        background = self._backgrounds.get(axis)
        if background is None:
            return False
        try:
            self.canvas.restore_region(background)
            self.canvas.blit(axis.bbox)
        except (AttributeError, RuntimeError):
            self._backgrounds.pop(axis, None)
            return False
        return True

    def _on_draw(self, _event: Any) -> None:
        self._capture_backgrounds()
        axis = None if self.annotation is None else self.annotation.axes
        if (
            axis is not None
            and self.annotation in axis.texts
            and self.annotation.get_visible()
        ):
            self._render_hover(axis)

    @staticmethod
    def _label(line: Any) -> str | None:
        label = str(line.get_gid() or line.get_label() or "").strip()
        if not label or label.startswith("_"):
            return None
        return label

    @staticmethod
    def _format_time(value: object, numeric_value: float) -> str:
        if isinstance(value, datetime):
            return value.strftime("%Y-%m-%d %H:%M:%S")
        if isinstance(value, date):
            return value.strftime("%Y-%m-%d")
        try:
            from matplotlib.dates import num2date

            converted = num2date(numeric_value)
        except (TypeError, ValueError, OverflowError):
            return f"{numeric_value:,.6g}"
        return converted.strftime("%Y-%m-%d %H:%M:%S")

    @staticmethod
    def _format_number(value: object) -> str:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return str(value)
        return f"{number:,.6g}" if math.isfinite(number) else str(value)

    def _indexed_line_data(self, line: Any, xy_data: Any) -> dict[str, Any]:
        transform = line.get_transform()
        signature = (
            id(xy_data),
            len(xy_data),
            tuple(float(value) for value in transform.get_matrix().ravel()),
        )
        cached = self._line_cache.get(line)
        if cached is not None and cached.get("signature") == signature:
            return cached
        display = np.asarray(transform.transform(xy_data), dtype=float)
        finite_indexes = np.flatnonzero(np.isfinite(display).all(axis=1))
        finite_x = display[finite_indexes, 0]
        differences = np.diff(finite_x)
        ascending = bool(not len(differences) or np.all(differences >= 0))
        descending = bool(not len(differences) or np.all(differences <= 0))
        cached = {
            "signature": signature,
            "display": display,
            "finite_indexes": finite_indexes,
            "finite_x": finite_x,
            "ascending": ascending,
            "descending": descending,
        }
        self._line_cache[line] = cached
        return cached

    @staticmethod
    def _segment_distance_squared(
        point_x: float,
        point_y: float,
        left: Any,
        right: Any,
    ) -> float:
        delta_x = float(right[0]) - float(left[0])
        delta_y = float(right[1]) - float(left[1])
        length_squared = delta_x * delta_x + delta_y * delta_y
        if length_squared <= 0:
            return (
                (float(left[0]) - point_x) ** 2
                + (float(left[1]) - point_y) ** 2
            )
        projection = (
            (point_x - float(left[0])) * delta_x
            + (point_y - float(left[1])) * delta_y
        ) / length_squared
        projection = min(1.0, max(0.0, projection))
        nearest_x = float(left[0]) + projection * delta_x
        nearest_y = float(left[1]) + projection * delta_y
        return (nearest_x - point_x) ** 2 + (nearest_y - point_y) ** 2

    def _indexed_candidate(
        self,
        line: Any,
        xy_data: Any,
        event: Any,
    ) -> object:
        cached = self._indexed_line_data(line, xy_data)
        finite_indexes = cached["finite_indexes"]
        if not len(finite_indexes):
            return None
        ascending = bool(cached["ascending"])
        descending = bool(cached["descending"])
        if not ascending and not descending:
            return _INDEX_FALLBACK
        finite_x = cached["finite_x"]
        if descending and not ascending:
            insertion = int(np.searchsorted(-finite_x, -float(event.x)))
        else:
            insertion = int(np.searchsorted(finite_x, float(event.x)))
        start = max(0, insertion - 3)
        stop = min(len(finite_indexes), insertion + 3)
        positions = range(start, stop)
        candidate_indexes = {
            int(finite_indexes[position]) for position in positions
        }
        display = cached["display"]
        point_x = float(event.x)
        point_y = float(event.y)
        pick_radius = max(1.0, float(line.get_pickradius()))
        radius_squared = pick_radius * pick_radius
        hit_indexes: set[int] = set()
        hit_distance = math.inf
        for index in candidate_indexes:
            distance = (
                (float(display[index, 0]) - point_x) ** 2
                + (float(display[index, 1]) - point_y) ** 2
            )
            if distance <= radius_squared:
                hit_indexes.add(index)
                hit_distance = min(hit_distance, distance)
        line_style = str(line.get_linestyle() or "").strip().casefold()
        draws_line = line_style not in {"", "none", " ", "null"}
        if draws_line:
            segment_start = max(0, start - 1)
            segment_stop = min(len(finite_indexes) - 1, stop)
            for position in range(segment_start, segment_stop):
                left_index = int(finite_indexes[position])
                right_index = int(finite_indexes[position + 1])
                if right_index != left_index + 1:
                    continue
                distance = self._segment_distance_squared(
                    point_x,
                    point_y,
                    display[left_index],
                    display[right_index],
                )
                if distance <= radius_squared:
                    hit_indexes.update((left_index, right_index))
                    hit_distance = min(hit_distance, distance)
        if not hit_indexes:
            return None
        index = min(
            hit_indexes,
            key=lambda candidate_index: (
                (float(display[candidate_index, 0]) - point_x) ** 2
                + (float(display[candidate_index, 1]) - point_y) ** 2
            ),
        )
        return hit_distance, index, xy_data[index], display[index]

    def _nearest(self, event: Any):
        if event.x is None or event.y is None:
            return None
        candidates = []
        for axis in reversed(self.figure.axes):
            if not axis.get_visible() or not axis.bbox.contains(event.x, event.y):
                continue
            for line in reversed(axis.get_lines()):
                label = self._label(line)
                if label is None or not line.get_visible():
                    continue
                line.set_pickradius(8)
                xy_data = line.get_xydata()
                if len(xy_data) == 0:
                    continue
                indexed = self._indexed_candidate(line, xy_data, event)
                if indexed is not _INDEX_FALLBACK:
                    if indexed is None:
                        continue
                    distance, index, processed_xy, display = indexed
                    candidates.append(
                        (
                            distance,
                            axis,
                            line,
                            index,
                            processed_xy,
                            display,
                            label,
                        )
                    )
                    continue
                contains, details = line.contains(event)
                if not contains:
                    continue
                indexes = tuple(int(value) for value in details.get("ind", ()))
                if not indexes:
                    indexes = tuple(range(len(xy_data)))
                for index in indexes:
                    if index < 0 or index >= len(xy_data):
                        continue
                    display = line.get_transform().transform(xy_data[index])
                    distance = (
                        (float(display[0]) - float(event.x)) ** 2
                        + (float(display[1]) - float(event.y)) ** 2
                    )
                    candidates.append(
                        (distance, axis, line, index, xy_data[index], display, label)
                    )
        return min(candidates, key=lambda value: value[0]) if candidates else None

    def _tooltip_text(
        self,
        axis: Any,
        line: Any,
        index: int,
        processed_xy: Any,
        label: str,
    ) -> str:
        original_x = line.get_xdata(orig=True)
        original_y = line.get_ydata(orig=True)
        raw_x = original_x[index] if index < len(original_x) else processed_xy[0]
        raw_y = original_y[index] if index < len(original_y) else processed_xy[1]
        transformed_reference = line.get_transform() is not axis.transData
        vertical_reference = (
            transformed_reference
            and len(original_x) >= 2
            and all(value == original_x[0] for value in original_x[1:])
        )
        horizontal_reference = (
            transformed_reference
            and len(original_y) >= 2
            and all(value == original_y[0] for value in original_y[1:])
        )
        if vertical_reference:
            return (
                f"{label}\nTime: "
                f"{self._format_time(raw_x, float(processed_xy[0]))}"
            )
        value_text = self._format_number(raw_y)
        axis_label = axis.get_ylabel().strip()
        value_line = (
            f"Value: {value_text} [{axis_label}]"
            if axis_label
            else f"Value: {value_text}"
        )
        if horizontal_reference:
            return f"{label}\n{value_line}"
        return (
            f"{label}\n"
            f"Time: {self._format_time(raw_x, float(processed_xy[0]))}\n"
            f"{value_line}"
        )

    @staticmethod
    def _card_position(axis: Any, display: Any) -> tuple[float, float, str, str]:
        """Choose the inside corner farthest from the selected point."""
        width = max(1.0, float(axis.bbox.width))
        height = max(1.0, float(axis.bbox.height))
        x_fraction = (float(display[0]) - float(axis.bbox.x0)) / width
        y_fraction = (float(display[1]) - float(axis.bbox.y0)) / height
        if x_fraction >= 0.5:
            card_x, horizontal_alignment = 0.025, "left"
        else:
            card_x, horizontal_alignment = 0.975, "right"
        if y_fraction >= 0.5:
            card_y, vertical_alignment = 0.04, "bottom"
        else:
            card_y, vertical_alignment = 0.96, "top"
        return (
            card_x,
            card_y,
            horizontal_alignment,
            vertical_alignment,
        )

    def _show(self, candidate: Any) -> None:
        _distance, axis, line, index, processed_xy, display, label = candidate
        previous_axis = None if self.annotation is None else self.annotation.axes
        if (
            previous_axis is not None
            and previous_axis is not axis
            and self.annotation.get_visible()
        ):
            self._restore_background(previous_axis)
        annotation_is_attached = (
            self.annotation is not None
            and self.annotation.axes is axis
            and self.annotation in axis.texts
        )
        marker_is_attached = (
            self.marker is not None
            and self.marker.axes is axis
            and self.marker in axis.lines
        )
        if not annotation_is_attached:
            if self.annotation is not None:
                self.annotation.set_visible(False)
            self.annotation = axis.text(
                0.025,
                0.96,
                "",
                transform=axis.transAxes,
                bbox={
                    "boxstyle": "round,pad=0.42,rounding_size=0.18",
                    "facecolor": "#F8FAFC",
                    "edgecolor": "#1F4F78",
                    "linewidth": 1.0,
                    "alpha": 0.98,
                },
                fontsize=9,
                color="#12324A",
                zorder=10_000,
                animated=self._blit_supported,
            )
            self.annotation.set_in_layout(False)
        if not marker_is_attached:
            if self.marker is not None:
                self.marker.set_visible(False)
            self.marker = Line2D(
                [],
                [],
                linestyle="none",
                marker="o",
                markersize=6,
                markerfacecolor="#F8FAFC",
                markeredgecolor="#1F4F78",
                markeredgewidth=1.4,
                transform=axis.transData,
                zorder=9_999,
                clip_on=True,
                animated=self._blit_supported,
            )
            self.marker.set_in_layout(False)
            axis.add_line(self.marker)
        anchor = axis.transData.inverted().transform(display)
        text = self._tooltip_text(axis, line, index, processed_xy, label)
        card_x, card_y, horizontal_alignment, vertical_alignment = (
            self._card_position(axis, display)
        )
        active_candidate = (id(axis), id(line), index)
        unchanged = (
            self._active_candidate == active_candidate
            and self.annotation.get_visible()
            and self.annotation.get_text() == text
            and self.annotation.get_position() == (card_x, card_y)
        )
        self.annotation.set_position((card_x, card_y))
        self.annotation.set_horizontalalignment(horizontal_alignment)
        self.annotation.set_verticalalignment(vertical_alignment)
        self.annotation.set_text(text)
        self.annotation.set_visible(True)
        self.marker.set_data([float(anchor[0])], [float(anchor[1])])
        self.marker.set_visible(True)
        self._active_candidate = active_candidate
        if not unchanged and not self._render_hover(axis):
            self.canvas.draw_idle()

    def _hide(self) -> None:
        axis = None if self.annotation is None else self.annotation.axes
        changed = False
        if self.annotation is not None and self.annotation.get_visible():
            self.annotation.set_visible(False)
            changed = True
        if self.marker is not None and self.marker.get_visible():
            self.marker.set_visible(False)
            changed = True
        self._active_candidate = None
        if changed and (axis is None or not self._restore_background(axis)):
            self.canvas.draw_idle()

    def _on_motion(self, event: Any) -> None:
        toolbar = getattr(self.canvas, "toolbar", None)
        if toolbar is not None and str(getattr(toolbar, "mode", "")):
            self._hide()
            return
        candidate = self._nearest(event)
        if candidate is None:
            self._hide()
            return
        self._show(candidate)

    def _on_leave(self, _event: Any) -> None:
        self._hide()
