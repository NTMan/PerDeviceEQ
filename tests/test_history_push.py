"""The history has no GTK or audio dependency."""
from perdeviceeq.history import History

A = {"pid": "p", "bands": [822.37]}
B = {"pid": "p", "bands": [823.37]}
C = {"pid": "p", "bands": [900.0]}


def _after_undo():
    history = History()
    history.baseline = A
    history.push("Edit Filter", B)
    history.move(redo=False)
    return history


def test_an_edit_that_changes_nothing_keeps_the_redo():
    h = _after_undo()
    h.push("Another label", dict(A))
    assert h.move(redo=False) is None
    assert h.move(redo=True).after == B


def test_an_edit_that_changes_something_drops_the_redo():
    h = _after_undo()
    h.push("Change", C)
    assert h.move(redo=True) is None
    assert h.move(redo=False).before == A
    assert h.move(redo=True).after == C


def test_nothing_new_leaves_a_deferred_switch_deferred():
    h = _after_undo()
    switch = {"pid": "q", "bands": []}
    h.baseline = switch
    h.push("No change", dict(switch))
    assert h.move(redo=False) is None and h.baseline == switch
    assert h.move(redo=True).after == B


def test_a_real_edit_starts_at_the_selected_profile():
    h = _after_undo()
    switch = {"pid": "q", "bands": []}
    edit = {"pid": "q", "bands": [100.0]}
    h.baseline = switch
    h.push("Add Filter", edit)
    assert h.move(redo=False).before == switch and h.baseline == switch
    assert h.move(redo=False) is None
    assert h.move(redo=True).after == edit and h.baseline == edit
    assert h.move(redo=True) is None


def test_empty_session_hides_both_directions_and_preserves_them_on_close():
    h = History()
    h.baseline = A
    h.push("First", B)
    h.push("Second", C)
    h.move(redo=False)
    h.begin_session()
    h.push("No change", dict(B))
    for redo in (False, True):
        assert h.peek(redo) is None
        assert h.move(redo) is None
    assert h.baseline == B
    h.end_session()
    assert h.peek(False).label == "First"
    assert h.peek(True).label == "Second"


def test_new_session_cannot_redo_a_previous_sessions_step():
    h = _after_undo()
    h.begin_session()
    change = object()
    h.push("Routing", dict(A), change)
    assert h.peek(True) is None
    assert h.move(False).change is change
    assert h.move(False) is None
    h.end_session()
    h.begin_session()
    assert h.move(True) is None
    h.end_session()
    assert h.move(True).change is change
    assert h.move(True) is None  # old branch was abandoned


def test_session_after_undo_can_fork_without_crossing_into_main():
    h = History()
    h.baseline = A
    h.push("Main", B)
    h.begin_session()
    h.push("First", C)
    h.move(False)
    h.push("Second", A)
    assert h.move(True) is None
    assert h.move(False).label == "Second"
    assert h.move(False) is None and h.baseline == B
    h.end_session()
    assert h.move(False).label == "Main"
    assert h.move(True).label == "Main"
    assert h.move(True).label == "Second"


def test_eviction_keeps_the_boundary_while_older_edits_survive():
    h = History(limit=3)
    h.baseline = A
    h.push("Old", B)
    h.push("Main", C)
    h.begin_session()
    h.push("One", A)
    h.push("Two", B)
    assert h.move(False).label == "Two"
    assert h.move(False).label == "One"
    assert h.move(False) is None and h.baseline == C
    h.end_session()
    assert h.move(False).label == "Main"
    assert h.move(False) is None and h.baseline == B


def test_long_session_keeps_a_hundred_edits_even_with_profile_switches():
    h = History()
    h.baseline = A
    h.push("Main", B)
    h.begin_session()
    for i in range(120):
        h.baseline = {"pid": str(i)}
        h.push("Edit", {"pid": str(i), "value": 1})
    for i in reversed(range(20, 120)):
        assert h.move(False).before == {"pid": str(i)}
    assert h.move(False) is None
    for i in range(20, 120):
        assert h.move(True).after == {"pid": str(i), "value": 1}
    h.end_session()
    assert h.move(True) is None
