"""共享表格列宽控制器（锁定视口总宽 + 相邻列等量拖动，消除 ResizeToContents 卡顿）。"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtWidgets import QHeaderView
import shiboken6
from qfluentwidgets import TableWidget


def _distribute_widths(targets: list[int], avail: int, min_w: int, anchor_col: int) -> list[int]:
    """按权重将可用总宽精确分配至各列，保证总和等于 avail 且每列不低于 min_w。"""
    n = len(targets)
    if n == 0:
        return []
    if avail <= n * min_w:
        return [min_w] * n
    free = avail - n * min_w
    weights = [max(0, int(w) - min_w) for w in targets]
    w_sum = sum(weights)
    if w_sum <= 0:
        q, r = divmod(free, n)
        res = [min_w + q] * n
        order = (
            [anchor_col] + [c for c in range(n) if c != anchor_col]
            if 0 <= anchor_col < n
            else list(range(n))
        )
        for idx in order[:r]:
            res[idx] += 1
        return res
    res = [min_w + (free * wt) // w_sum for wt in weights]
    rem = avail - sum(res)
    if rem > 0:
        order = sorted(
            range(n),
            key=lambda c: (-((free * weights[c]) % w_sum), 0 if c == anchor_col else 1, c),
        )
        for idx in order[:rem]:
            res[idx] += 1
    return res


class _InteractiveTableColumnController(QObject):
    """固定总宽相邻列拖动控制器：总宽度锁定视口，拖动分隔线仅等量调整左右相邻两列。"""

    MIN_COL_WIDTH = 36

    def __init__(
        self,
        table: TableWidget,
        primary_col: int,
        col_widths: dict[int, int],
        primary_min_width: int = 160,
    ):
        super().__init__(table)
        self._table = table
        self._primary_col = int(primary_col)
        self._col_widths = {int(k): max(self.MIN_COL_WIDTH, int(v)) for k, v in col_widths.items()}
        self._primary_min_width = max(self.MIN_COL_WIDTH, int(primary_min_width))
        self._user_resized = False
        self._saved_widths: list[int] | None = None
        self._syncing = False

    def _default_targets(self, col_cnt: int) -> list[int]:
        return [
            self._primary_min_width if c == self._primary_col else self._col_widths.get(c, 80)
            for c in range(col_cnt)
        ]

    def _apply_widths(self, widths: list[int]):
        self._syncing = True
        try:
            for col, width in enumerate(widths):
                if self._table.columnWidth(col) != width:
                    self._table.setColumnWidth(col, width)
        finally:
            self._syncing = False

    def apply_initial(self):
        hh = self._table.horizontalHeader()
        self._table.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        hh.setStretchLastSection(False)
        hh.setCascadingSectionResizes(False)
        hh.setMinimumSectionSize(self.MIN_COL_WIDTH)
        col_cnt = self._table.columnCount()
        for col in range(col_cnt):
            mode = QHeaderView.Interactive if col < col_cnt - 1 else QHeaderView.Fixed
            hh.setSectionResizeMode(col, mode)
        self._apply_widths(self._default_targets(col_cnt))
        hh.sectionResized.connect(self._on_section_resized)
        self._table.viewport().installEventFilter(self)
        self.fit_to_viewport()

    def fit_to_viewport(self):
        if self._table is None or not shiboken6.isValid(self._table):
            return
        vp = self._table.viewport()
        if vp is None or not shiboken6.isValid(vp):
            return
        avail = vp.width()
        col_cnt = self._table.columnCount()
        if avail <= 0 or col_cnt <= 0:
            return
        if self._user_resized and self._saved_widths and len(self._saved_widths) == col_cnt:
            target_widths = _distribute_widths(
                self._saved_widths, avail, self.MIN_COL_WIDTH, self._primary_col
            )
            self._apply_widths(target_widths)
            return
        defaults = self._default_targets(col_cnt)
        other_sum = sum(defaults[c] for c in range(col_cnt) if c != self._primary_col)
        if 0 <= self._primary_col < col_cnt and avail >= other_sum + self._primary_min_width:
            target_widths = list(defaults)
            target_widths[self._primary_col] = avail - other_sum
        else:
            target_widths = _distribute_widths(
                defaults, avail, self.MIN_COL_WIDTH, self._primary_col
            )
        self._apply_widths(target_widths)

    def _on_section_resized(self, logical_index: int, old_size: int, new_size: int):
        if self._syncing or new_size == old_size:
            return
        if self._table is None or not shiboken6.isValid(self._table):
            return
        hh = self._table.horizontalHeader()
        col_cnt = self._table.columnCount()
        if logical_index < 0 or logical_index >= col_cnt - 1:
            self._syncing = True
            try:
                hh.resizeSection(logical_index, old_size)
            finally:
                self._syncing = False
            return
        next_idx = logical_index + 1
        next_w = hh.sectionSize(next_idx)
        pair_total = old_size + next_w
        min_w = self.MIN_COL_WIDTH
        if pair_total <= 2 * min_w:
            clamped_i = old_size
            clamped_next = next_w
        else:
            clamped_i = max(min_w, min(pair_total - min_w, new_size))
            clamped_next = pair_total - clamped_i
        self._syncing = True
        try:
            if clamped_i != new_size:
                hh.resizeSection(logical_index, clamped_i)
            if clamped_next != next_w:
                hh.resizeSection(next_idx, clamped_next)
        finally:
            self._syncing = False
        self._user_resized = True
        self._saved_widths = [self._table.columnWidth(c) for c in range(col_cnt)]

    def eventFilter(self, obj, event):
        try:
            table = self._table
            if table is None or not shiboken6.isValid(table) or not shiboken6.isValid(self):
                return False
            vp = table.viewport()
            if vp is not None and shiboken6.isValid(vp) and obj is vp and event.type() in (QEvent.Resize, QEvent.Show):
                self.fit_to_viewport()
            return super().eventFilter(obj, event)
        except RuntimeError:
            return False


def configure_table_columns(
    table: TableWidget,
    stretch_col: int,
    col_widths: dict[int, int],
    *,
    primary_min_width: int = 160,
):
    """配置总宽锁定视口且相邻列成对拖动调整的列宽模式，兼顾常规体验与避免 ResizeToContents 卡死。"""
    ctrl = _InteractiveTableColumnController(
        table, stretch_col, col_widths, primary_min_width=primary_min_width
    )
    table._col_controller = ctrl
    ctrl.apply_initial()


_configure_table_columns = configure_table_columns
