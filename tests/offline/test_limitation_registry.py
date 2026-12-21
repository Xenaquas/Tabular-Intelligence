"""Exercise the collection gate with a real pytest subprocess."""

import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
KNOWN = "tests/offline/test_known_limitations.py"


@pytest.mark.parametrize("mutation", ["none", "missing", "direct", "alias", "class", "parameter", "plugin"])
def test_collected_xfail_registry(tmp_path, mutation):
    shutil.copy(ROOT / "conftest.py", tmp_path)
    shutil.copy(ROOT / "xfail_registry.py", tmp_path)
    known = tmp_path / KNOWN
    known.parent.mkdir(parents=True)
    shutil.copy(ROOT / KNOWN, known)
    extra = {
        "direct": "@pytest.mark.xfail(strict=True)\ndef test_extra(): pass\n",
        "alias": "mark = pytest.mark.xfail(strict=True)\n@mark\ndef test_extra(): pass\n",
        "class": "@pytest.mark.xfail(strict=True)\nclass TestExtra:\n    def test_extra(self): pass\n",
        "parameter": "@pytest.mark.parametrize('x', [pytest.param(1, marks=pytest.mark.xfail(strict=True))])\ndef test_extra(x): pass\n",
        "plugin": "def test_extra(): pass\n",
    }.get(mutation)
    if extra:
        (tmp_path / "test_extra.py").write_text("import pytest\n" + extra)
    if mutation == "missing":
        known.write_text(known.read_text().replace("def test_5001_rows_are_complete", "def renamed"))
    options = []
    if mutation == "plugin":
        (tmp_path / "synthetic_plugin.py").write_text(
            "import pytest\n"
            "def pytest_collection_modifyitems(items):\n"
            "    for item in items:\n"
            "        if item.name == 'test_extra': item.add_marker(pytest.mark.xfail())\n"
        )
        options = ["-p", "synthetic_plugin", "-o", "strict_xfail=true"]
    env = dict(os.environ, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTEST_ADDOPTS="")
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--collect-only", "--check-xfail-registry", *options],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30,
    )
    output = run.stdout + run.stderr
    if mutation == "none":
        assert run.returncode == 0, output
    else:
        assert run.returncode == 4, output
        assert ("missing strict xfail" if mutation == "missing" else "unregistered strict xfail") in output
