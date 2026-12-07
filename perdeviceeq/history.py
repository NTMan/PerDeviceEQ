"""Shared edit history for the main and measurement windows.

A step keeps the editor snapshots on either side of an edit. Consecutive
steps normally share a snapshot. Selecting a profile replaces the baseline
for the next edit without adding a step or disturbing Redo.
"""
from collections import deque
from dataclasses import dataclass


@dataclass(frozen=True)
class _Step:
    label: str
    before: dict
    after: dict
    change: object
    session: object


class History:
    def __init__(self, limit=100):
        self._undo = deque(maxlen=limit)
        self._redo = []
        self._session = None
        self.baseline = None

    def begin_session(self):
        """Restrict both directions to edits made during this opening.

        Mark edits instead of remembering a stack depth. An old Redo
        can be ahead of the cursor, and the oldest Undo can be evicted
        while the window is open. The token holds no window reference.
        """
        self._session = object()

    def end_session(self):
        self._session = None

    def push(self, label, snapshot, change=None):
        # Routing and profile lifetime can change outside the editor.
        if snapshot == self.baseline:
            if change is None:
                return
            snapshot = self.baseline
        self._redo.clear()
        self._undo.append(_Step(label, self.baseline, snapshot,
                                change, self._session))
        self.baseline = snapshot

    def peek(self, redo):
        """The next legal step, shared by tooltips and traversal."""
        stack = self._redo if redo else self._undo
        if not stack:
            return None
        step = stack[-1]
        if self._session is not None and step.session is not self._session:
            return None
        return step

    def move(self, redo):
        step = self.peek(redo)
        if step is None:
            return None
        if redo:
            self._undo.append(self._redo.pop())
            self.baseline = step.after
        else:
            self._redo.append(self._undo.pop())
            self.baseline = step.before
        return step
