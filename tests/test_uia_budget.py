"""Unit tests proving UIA hard 400ms timeout budget, depth/node caps, and password redaction."""

from __future__ import annotations

import time
from typing import Iterable

from airpilot_desktop.models import Rect
from airpilot_desktop.uia_engine import walk_tree_bounded


class _MockNode:
    def __init__(
        self,
        ctype: str = "Button",
        name: str = "Item",
        bounds: Rect = Rect(10, 10, 110, 50),
        children: list["_MockNode"] | None = None,
        delay_sec: float = 0.0,
        is_password: bool = False,
        offscreen: bool = False,
    ) -> None:
        self._ctype = ctype
        self._name = name
        self._bounds = bounds
        self._children = children or []
        self._delay_sec = delay_sec
        self._is_password = is_password
        self._offscreen = offscreen

    def control_type(self) -> str:
        if self._delay_sec > 0:
            time.sleep(self._delay_sec)
        return self._ctype

    def name(self) -> str:
        return self._name

    def automation_id(self) -> str:
        return ""

    def class_name(self) -> str:
        return ""

    def bounds(self) -> Rect:
        return self._bounds

    def is_password(self) -> bool:
        return self._is_password

    def is_enabled(self) -> bool:
        return True

    def is_offscreen(self) -> bool:
        return self._offscreen

    def has_focus(self) -> bool:
        return False

    def children(self, max_count: int) -> Iterable["_MockNode"]:
        return self._children[:max_count]


def test_uia_walker_stops_within_400ms_budget_on_slow_browser_tree() -> None:
    # Simulate a sluggish Chrome/VS Code accessibility tree (50 children * 15ms each = 750ms without cap)
    slow_children = [_MockNode(name=f"Tab {i}", delay_sec=0.015) for i in range(50)]
    root = _MockNode(ctype="Window", name="Chrome", children=slow_children)

    elements, elapsed_ms, timed_out = walk_tree_bounded(root, timeout_ms=120.0, max_depth=4, max_nodes=60)
    assert timed_out is True
    assert elapsed_ms < 250.0  # Well bounded, never freezes
    assert 1 <= len(elements) < 50


def test_uia_walker_enforces_max_depth_max_nodes_offscreen_and_password_redaction() -> None:
    # Build depth-10 chain
    deep = _MockNode(name="Too Deep")
    for d in range(9):
        deep = _MockNode(ctype="Pane", name=f"Pane {d}", children=[deep])

    pw_node = _MockNode(ctype="Edit", name="SuperSecret123", is_password=True)
    offscreen_node = _MockNode(ctype="Button", name="Hidden", offscreen=True)
    zero_area = _MockNode(ctype="Button", name="Zero", bounds=Rect(0, 0, 0, 0))
    wide_buttons = [_MockNode(name=f"Btn {i}") for i in range(40)]

    root = _MockNode(
        ctype="Window",
        name="App",
        children=[pw_node, offscreen_node, zero_area, deep, *wide_buttons],
    )

    elements, elapsed_ms, timed_out = walk_tree_bounded(
        root, timeout_ms=400.0, max_depth=3, max_nodes=12, max_children_per_node=20
    )
    assert timed_out is False
    assert elapsed_ms < 400.0
    assert len(elements) <= 12
    # Password node is kept (so SafetyGate can detect is_password=True) but its name/value is stripped!
    pw_found = [e for e in elements if e.is_password]
    assert len(pw_found) == 1
    assert pw_found[0].name == ""
    assert all(e.name != "Hidden" for e in elements)
    assert all(e.name != "Zero" for e in elements)
    assert all(e.name != "Too Deep" for e in elements)
