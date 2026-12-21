"""Keep known defects visible until a reviewed fix updates this registry."""

import ast
from pathlib import Path

# Remove an entry only alongside its reviewed fix and a passing regression test.
KNOWN_LIMITATIONS = {
    "test_model_execution_rejects_ddl": "AssertionError",
    "test_singleton_consumers_are_isolated": "AssertionError",
    "test_5001_rows_are_complete": "AssertionError",
    "test_revenue_without_discount_column": "AttributeError",
}


def validate_registry(source):
    tree = ast.parse(source)
    functions = {node.name: node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    errors = []
    for name, exception in KNOWN_LIMITATIONS.items():
        node = functions.get(name)
        if node is None:
            errors.append(f"missing {name}")
            continue
        markers = [d for d in node.decorator_list if isinstance(d, ast.Call)
                   and isinstance(d.func, ast.Attribute) and d.func.attr == "xfail"
                   and isinstance(d.func.value, ast.Attribute) and d.func.value.attr == "mark"
                   and isinstance(d.func.value.value, ast.Name) and d.func.value.value.id == "pytest"]
        if len(markers) != 1:
            errors.append(f"{name}: expected one pytest.mark.xfail")
            continue
        kwargs = {kw.arg: kw.value for kw in markers[0].keywords}
        if not (isinstance(kwargs.get("strict"), ast.Constant) and kwargs["strict"].value is True):
            errors.append(f"{name}: strict=True required")
        if not (isinstance(kwargs.get("raises"), ast.Name) and kwargs["raises"].id == exception):
            errors.append(f"{name}: raises={exception} required")
    return errors


def test_known_limitation_registry():
    path = Path(__file__).with_name("test_known_limitations.py")
    assert not (errors := validate_registry(path.read_text(encoding="utf-8"))), errors


def test_registry_detects_removed_marker():
    path = Path(__file__).with_name("test_known_limitations.py")
    source = path.read_text(encoding="utf-8").replace("strict=True", "strict=False", 1)
    assert any("strict=True required" in error for error in validate_registry(source))
