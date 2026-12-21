"""Reviewed expected failures, keyed by full pytest node ID."""

KNOWN_LIMITATIONS = {
    "tests/offline/test_known_limitations.py::test_5001_rows_are_complete": AssertionError,
}


def registry_errors(items, default_strict):
    collected = {}
    for item in items:
        marks = [mark for mark in item.iter_markers("xfail")
                 if mark.kwargs.get("strict", default_strict)]
        if marks:
            collected[item.nodeid] = marks

    errors = []
    for nodeid in sorted(collected.keys() - KNOWN_LIMITATIONS.keys()):
        errors.append(f"unregistered strict xfail: {nodeid}")
    for nodeid, exception in KNOWN_LIMITATIONS.items():
        marks = collected.get(nodeid, [])
        if not marks:
            errors.append(f"missing strict xfail: {nodeid}")
        elif (len(marks) != 1 or marks[0].args or
              marks[0].kwargs.get("strict") is not True or
              marks[0].kwargs.get("run", True) is not True or
              "condition" in marks[0].kwargs or
              marks[0].kwargs.get("raises") is not exception):
            errors.append(f"invalid strict xfail contract: {nodeid}")
    return errors
