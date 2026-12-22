"""The rule-by-rule table (docs/trace/<doc>.json) is of the synced spec: tools/check_trace.py ran without a problem on each
document as tests/spec/DOCS_SHA256 has it. What that tool checks against the spec's text is not repeated here; the tests
the table names are looked up in the test files, so one renamed or removed shows in an ordinary run."""
import ast
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
from spec_units import DOCS  # noqa: E402

SYNCED = dict(reversed(line.split("  ", 1)) for line in (ROOT / "tests/spec/DOCS_SHA256").read_text().splitlines() if line)


@pytest.mark.parametrize("doc", list(DOCS))
def test_the_table_is_of_the_synced_document(doc):
    table = json.loads((ROOT / "docs/trace" / f"{doc}.json").read_text())
    assert table["sha256"] == SYNCED[DOCS[doc]], f"run tools/check_trace.py <oep-spec> {doc}"


@pytest.mark.parametrize("doc", list(DOCS))
def test_every_rule_names_tests_there_are_or_a_reason(doc):
    functions = {}
    for unit, row in json.loads((ROOT / "docs/trace" / f"{doc}.json").read_text())["units"].items():
        assert row.get("verify") or row.get("excluded", "").strip(), unit
        for node in row.get("verify", []) + row.get("mutants", []):
            file, name = node.split("::", 1)
            if file not in functions:
                functions[file] = {f.name for f in ast.walk(ast.parse((ROOT / file).read_text()))
                                   if isinstance(f, ast.FunctionDef)}
            assert name.split("[", 1)[0].rsplit("::", 1)[-1] in functions[file], (unit, node)
