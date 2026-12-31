"""Bounded Windows UI Automation engine (hard 400ms budget, depth & node caps, UIPI-aware)."""

from __future__ import annotations

from collections import deque
import ctypes
from ctypes import wintypes
import sys
import threading
import time
from typing import Any, Iterable, Protocol

import psutil

from airpilot_desktop.models import Rect, UiElement, UiSnapshot, WindowInfo
from airpilot_desktop.uipi import check_pid_elevation

DEFAULT_UIA_TIMEOUT_MS = 400.0
DEFAULT_MAX_DEPTH = 12
DEFAULT_MAX_NODES = 60
DEFAULT_MAX_CHILDREN_PER_NODE = 24

_CONTROL_TYPE_NAMES: dict[int, str] = {
    50000: "Button",
    50001: "Calendar",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Hyperlink",
    50006: "Image",
    50007: "ListItem",
    50008: "List",
    50009: "Menu",
    50010: "MenuBar",
    50011: "MenuItem",
    50012: "ProgressBar",
    50013: "RadioButton",
    50014: "ScrollBar",
    50015: "Slider",
    50016: "Spinner",
    50017: "StatusBar",
    50018: "Tab",
    50019: "TabItem",
    50020: "Text",
    50021: "ToolBar",
    50022: "ToolTip",
    50023: "Tree",
    50024: "TreeItem",
    50025: "Custom",
    50026: "Group",
    50027: "Thumb",
    50028: "DataGrid",
    50029: "DataItem",
    50030: "Document",
    50031: "SplitButton",
    50032: "Window",
    50033: "Pane",
    50034: "Header",
    50035: "HeaderItem",
    50036: "Table",
    50037: "TitleBar",
    50038: "Separator",
}

_CLICKABLE_TYPES = frozenset({
    "Button", "CheckBox", "ComboBox", "Edit", "Hyperlink", "ListItem",
    "MenuItem", "RadioButton", "SplitButton", "TabItem", "TreeItem", "DataItem",
})
_EDITABLE_TYPES = frozenset({"Edit", "Document", "ComboBox"})


class TreeNodeAdapter(Protocol):
    """Minimal node interface so the bounded BFS walker is identically tested with mocks and live COM UIA."""

    def control_type(self) -> str: ...
    def name(self) -> str: ...
    def automation_id(self) -> str: ...
    def class_name(self) -> str: ...
    def bounds(self) -> Rect: ...
    def is_password(self) -> bool: ...
    def is_enabled(self) -> bool: ...
    def is_offscreen(self) -> bool: ...
    def has_focus(self) -> bool: ...
    def children(self, max_count: int) -> Iterable["TreeNodeAdapter"]: ...


def walk_tree_bounded(
    root: TreeNodeAdapter,
    timeout_ms: float = DEFAULT_UIA_TIMEOUT_MS,
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_nodes: int = DEFAULT_MAX_NODES,
    max_children_per_node: int = DEFAULT_MAX_CHILDREN_PER_NODE,
) -> tuple[list[UiElement], float, bool]:
    """
    Breadth-first bounded UIA tree walk with hard wall-clock deadline (`timeout_ms`),
    `max_depth`, and `max_nodes` caps so heavy apps (Chrome, Edge, VS Code) never freeze.
    """
    started = time.perf_counter()
    deadline = started + (timeout_ms / 1000.0)
    collected: list[UiElement] = []
    timed_out = False
    visited = 0
    visit_cap = max(max_nodes * 6, 200)

    queue: deque[tuple[TreeNodeAdapter, int]] = deque([(root, 0)])
    while queue:
        if time.perf_counter() >= deadline:
            timed_out = True
            break
        if len(collected) >= max_nodes or visited >= visit_cap:
            break

        node, depth = queue.popleft()
        visited += 1

        try:
            if node.is_offscreen():
                continue
            rect = node.bounds()
            if depth > 0 and (rect.width <= 0 or rect.height <= 0):
                continue

            ctype = node.control_type()
            name = (node.name() or "").strip()
            aid = (node.automation_id() or "").strip()
            cls = (node.class_name() or "").strip()
            is_pw = bool(node.is_password())
            enabled = bool(node.is_enabled())
            focused = bool(node.has_focus())
            clickable = ctype in _CLICKABLE_TYPES
            editable = ctype in _EDITABLE_TYPES

            keep = depth > 0 and (clickable or editable or is_pw or (ctype == "Text" and len(name) >= 2))
            if keep and (name or aid or editable or is_pw):
                collected.append(
                    UiElement(
                        id=len(collected) + 1,
                        control_type=ctype,
                        name="" if is_pw else name[:120],
                        bounds=rect,
                        automation_id=aid[:64],
                        class_name=cls[:64],
                        clickable=clickable,
                        editable=editable,
                        focused=focused,
                        is_password=is_pw,
                        enabled=enabled,
                    )
                )
                if len(collected) >= max_nodes:
                    break

            if depth < max_depth:
                if time.perf_counter() >= deadline:
                    timed_out = True
                    break
                for child in node.children(max_children_per_node):
                    if time.perf_counter() >= deadline:
                        timed_out = True
                        break
                    queue.append((child, depth + 1))
                if timed_out:
                    break
        except Exception:
            continue

    elapsed_ms = (time.perf_counter() - started) * 1000.0
    return collected, elapsed_ms, timed_out


class _ComUiaNode:
    def __init__(self, element: Any, walker: Any, deadline: float) -> None:
        self._el = element
        self._walker = walker
        self._deadline = deadline

    def control_type(self) -> str:
        cid = int(self._el.CurrentControlType)
        return _CONTROL_TYPE_NAMES.get(cid, f"Control({cid})")

    def name(self) -> str:
        return str(self._el.CurrentName or "")

    def automation_id(self) -> str:
        return str(self._el.CurrentAutomationId or "")

    def class_name(self) -> str:
        return str(self._el.CurrentClassName or "")

    def bounds(self) -> Rect:
        r = self._el.CurrentBoundingRectangle
        return Rect(int(r.left), int(r.top), int(r.right), int(r.bottom))

    def is_password(self) -> bool:
        return bool(self._el.CurrentIsPassword)

    def is_enabled(self) -> bool:
        return bool(self._el.CurrentIsEnabled)

    def is_offscreen(self) -> bool:
        return bool(self._el.CurrentIsOffscreen)

    def has_focus(self) -> bool:
        return bool(self._el.CurrentHasKeyboardFocus)

    def children(self, max_count: int) -> Iterable["_ComUiaNode"]:
        out: list[_ComUiaNode] = []
        try:
            child = self._walker.GetFirstChildElement(self._el)
            count = 0
            while child and count < max_count:
                if time.perf_counter() >= self._deadline:
                    break
                out.append(_ComUiaNode(child, self._walker, self._deadline))
                count += 1
                child = self._walker.GetNextSiblingElement(child)
        except Exception:
            pass
        return out


def get_foreground_window_info() -> WindowInfo:
    """Read active Win32 foreground window metadata including UIPI elevation check."""
    if sys.platform != "win32":
        return WindowInfo(hwnd=0, title="", process_name="unknown", pid=0, bounds=Rect(0, 0, 0, 0))

    user32 = ctypes.windll.user32
    hwnd = int(user32.GetForegroundWindow() or 0)
    if not hwnd:
        return WindowInfo(hwnd=0, title="", process_name="unknown", pid=0, bounds=Rect(0, 0, 0, 0))

    length = int(user32.GetWindowTextLengthW(wintypes.HWND(hwnd)))
    buf = ctypes.create_unicode_buffer(max(1, length + 1))
    user32.GetWindowTextW(wintypes.HWND(hwnd), buf, len(buf))
    title = buf.value.strip()

    pid_val = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid_val))
    pid = int(pid_val.value)

    proc_name = "unknown"
    if pid > 0:
        try:
            proc_name = psutil.Process(pid).name()
        except Exception:
            proc_name = f"pid:{pid}"

    rect = wintypes.RECT()
    if user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
        bounds = Rect(int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    else:
        bounds = Rect(0, 0, 0, 0)

    elev = check_pid_elevation(pid)
    return WindowInfo(
        hwnd=hwnd,
        title=title,
        process_name=proc_name,
        pid=pid,
        bounds=bounds,
        elevated=elev.target_elevated,
        uipi_blocked=elev.blocked,
    )


class UiaEngine:
    """Windows UI Automation reader with strict 400ms wall-clock budget and bounded depth/nodes."""

    def __init__(
        self,
        timeout_ms: float = DEFAULT_UIA_TIMEOUT_MS,
        max_depth: int = DEFAULT_MAX_DEPTH,
        max_nodes: int = DEFAULT_MAX_NODES,
        max_children_per_node: int = DEFAULT_MAX_CHILDREN_PER_NODE,
    ) -> None:
        self.timeout_ms = timeout_ms
        self.max_depth = max_depth
        self.max_nodes = max_nodes
        self.max_children_per_node = max_children_per_node
        self._tls = threading.local()
        self._ensure_com()

    def _ensure_com(self) -> tuple[Any, Any] | None:
        if sys.platform != "win32":
            return None
        try:
            import comtypes
            import comtypes.client

            if not getattr(self._tls, "co_init", False):
                try:
                    comtypes.CoInitialize()
                except OSError:
                    pass
                self._tls.co_init = True
            if getattr(self._tls, "uia", None) is None:
                uia_mod = comtypes.client.GetModule("UIAutomationCore.dll")
                self._tls.uia = comtypes.client.CreateObject(
                    uia_mod.CUIAutomation,
                    interface=uia_mod.IUIAutomation,
                )
                self._tls.walker = self._tls.uia.ControlViewWalker
            return self._tls.uia, self._tls.walker
        except Exception:
            return None

    def extract_active_window(self) -> UiSnapshot:
        ts_ms = int(time.time() * 1000)
        started = time.perf_counter()
        win = get_foreground_window_info()
        if not win.hwnd or win.uipi_blocked:
            elapsed = (time.perf_counter() - started) * 1000.0
            return UiSnapshot(window=win, elements=(), captured_at_ms=ts_ms, elapsed_ms=elapsed, timed_out=False)

        com = self._ensure_com()
        if com is None:
            elapsed = (time.perf_counter() - started) * 1000.0
            return UiSnapshot(window=win, elements=(), captured_at_ms=ts_ms, elapsed_ms=elapsed, timed_out=False)

        uia, walker = com
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        # Reserve 35ms COM call safety margin so heavy Chrome/Electron trees never exceed 400ms total
        com_margin_ms = 35.0 if self.timeout_ms >= 100.0 else 0.0
        remaining_ms = max(10.0, self.timeout_ms - elapsed_ms - com_margin_ms)
        deadline = time.perf_counter() + (remaining_ms / 1000.0)
        try:
            root_el = uia.ElementFromHandle(win.hwnd)
        except Exception:
            root_el = None

        if root_el is None:
            elapsed = (time.perf_counter() - started) * 1000.0
            return UiSnapshot(window=win, elements=(), captured_at_ms=ts_ms, elapsed_ms=elapsed, timed_out=False)

        elements, _, timed_out = walk_tree_bounded(
            _ComUiaNode(root_el, walker, deadline),
            timeout_ms=remaining_ms,
            max_depth=self.max_depth,
            max_nodes=self.max_nodes,
            max_children_per_node=self.max_children_per_node,
        )
        total_elapsed = (time.perf_counter() - started) * 1000.0
        return UiSnapshot(
            window=win,
            elements=tuple(elements),
            captured_at_ms=ts_ms,
            elapsed_ms=total_elapsed,
            timed_out=timed_out,
        )
