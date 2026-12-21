"""Keep known defects visible until a reviewed fix updates this registry."""

import ast
from pathlib import Path

# Remove an entry only alongside its reviewed fix and a passing regression test.
KNOWN_LIMITATIONS = {
    "test_model_execution_rejects_ddl": "AssertionError",
    "test_singleton_consumers_are_isolated": "AssertionError",
    "test_5001_rows_are_complete": "AssertionError",
}


def validate_registry(source, registry=KNOWN_LIMITATIONS):
    tree = ast.parse(source)
    functions = {node.name: node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    errors = []
    for name, node in functions.items():
        if name not in registry:
            for decorator in node.decorator_list:
                if (isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Attribute)
                    and decorator.func.attr == "xfail" and isinstance(decorator.func.value, ast.Attribute)
                    and decorator.func.value.attr == "mark" and isinstance(decorator.func.value.value, ast.Name)
                    and decorator.func.value.value.id == "pytest"):
                    keywords = {kw.arg: kw.value for kw in decorator.keywords}
                    if isinstance(keywords.get("strict"), ast.Constant) and keywords["strict"].value is True:
                        errors.append(f"unregistered strict xfail: {name}")
    for name, exception in registry.items():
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
    errors = validate_registry(path.read_text(encoding="utf-8"))
    errors.extend(find_unregistered_xfails(path.parents[1]))
    assert not errors, errors


def test_registry_detects_removed_marker():
    path = Path(__file__).with_name("test_known_limitations.py")
    source = path.read_text(encoding="utf-8").replace("strict=True", "strict=False", 1)
    assert any("strict=True required" in error for error in validate_registry(source))


def test_registry_detects_unregistered_strict_xfail():
    path = Path(__file__).with_name("test_known_limitations.py")
    source = path.read_text(encoding="utf-8") + '''\n@pytest.mark.xfail(strict=True, raises=AssertionError)\ndef test_unreviewed_defect():\n    assert False\n'''
    assert any("unregistered" in error and "test_unreviewed_defect" in error
               for error in validate_registry(source))


def find_unregistered_xfails(root):
    errors = []
    for path in root.rglob("test_*.py"):
        if path.name == "test_known_limitations.py" and path.parent.name == "offline":
            continue
        errors.extend(f"{path}: {error}" for error in
                      validate_registry(path.read_text(encoding="utf-8"), registry={})
                      if "unregistered strict xfail" in error)
    return errors


def test_registry_detects_unregistered_strict_xfail_in_another_file(tmp_path):
    (tmp_path / "test_extra.py").write_text(
        "import pytest\n@pytest.mark.xfail(strict=True, raises=AssertionError)\ndef test_extra(): pass\n",
        encoding="utf-8",
    )
    assert any("test_extra" in error for error in find_unregistered_xfails(tmp_path))
