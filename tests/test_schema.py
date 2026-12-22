"""Check that traces produced by the example pipelines match schema/trace.schema.json.

Uses a deliberately small stdlib validator (required / const / enum / type /
items / $ref) so the project keeps zero runtime and test dependencies.
"""

import json
import tempfile
import unittest
from pathlib import Path

from helpers import EXAMPLES, ROOT

from runtime_verify.config import load_pipeline
from runtime_verify.runner import run_pipeline

SCHEMA = json.loads((ROOT / "schema" / "trace.schema.json").read_text(encoding="utf-8"))

_TYPES = {
    "object": dict,
    "array": list,
    "string": str,
    "boolean": bool,
    "number": (int, float),
    "integer": int,
    "null": type(None),
}


def _is_type(value, name):
    if name in ("integer", "number") and isinstance(value, bool):
        return False
    return isinstance(value, _TYPES[name])


def validate(value, schema, path="$"):
    errors = []
    if "$ref" in schema:
        name = schema["$ref"].rsplit("/", 1)[-1]
        return validate(value, SCHEMA["$defs"][name], path)
    if "const" in schema and value != schema["const"]:
        errors.append(f"{path}: expected {schema['const']!r}, got {value!r}")
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: {value!r} not in {schema['enum']}")
    if "type" in schema:
        types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_is_type(value, t) for t in types):
            errors.append(f"{path}: expected type {types}, got {type(value).__name__}")
            return errors
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                errors.append(f"{path}: missing required key {key!r}")
        names = schema.get("propertyNames", {}).get("enum")
        for key, sub in value.items():
            if names is not None and key not in names:
                errors.append(f"{path}: unexpected key {key!r}")
            if key in schema.get("properties", {}):
                errors += validate(sub, schema["properties"][key], f"{path}.{key}")
            elif isinstance(schema.get("additionalProperties"), dict):
                errors += validate(sub, schema["additionalProperties"], f"{path}.{key}")
    if isinstance(value, list) and "items" in schema:
        for i, item in enumerate(value):
            errors += validate(item, schema["items"], f"{path}[{i}]")
    return errors


class TraceSchemaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        out = Path(cls._tmp.name)
        cls.records = []
        for name in ("pipeline.json", "pipeline.candidate.json"):
            run = run_pipeline(load_pipeline(EXAMPLES / name), output_dir=out / name)
            cls.records += run["scenarios"]
        cls.trace_files = sorted(out.glob("*/*/trace.json"))

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_schema_file_is_well_formed(self):
        self.assertEqual(SCHEMA["properties"]["schema_version"]["const"], "1.0")
        for key in SCHEMA["required"]:
            self.assertIn(key, SCHEMA["properties"])

    def test_written_traces_match_schema(self):
        self.assertTrue(self.trace_files)
        for path in self.trace_files:
            with self.subTest(trace=str(path.parent.name)):
                errors = validate(json.loads(path.read_text(encoding="utf-8")), SCHEMA)
                self.assertEqual(errors, [])

    def test_validator_rejects_bad_trace(self):
        bad = {"schema_version": "2.0", "scenario": "x", "stages": {"boot": {"result": "maybe"}},
               "failed_stage": None, "diagnostics": [], "invariants": [], "verdict": "unknown"}
        errors = validate(bad, SCHEMA)
        self.assertTrue(any("schema_version" in e for e in errors))
        self.assertTrue(any("result" in e for e in errors))
        self.assertTrue(any("verdict" in e for e in errors))


if __name__ == "__main__":
    unittest.main()
