"""An empty trace is not a clean unit-vs-real comparison (#107)."""
import contextlib
import io
import json
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from harness import unit_vs_journey as uvj  # noqa: E402


class UnitVsJourney(unittest.TestCase):
    def _run(self, real, *flags, error=None):
        args = ["--repo", ROOT, "--registry", "registry", "--trace", "trace", *flags]
        unit = {("app.py", "run")}
        out = io.StringIO()
        with mock.patch("builtins.open", mock.mock_open(read_data="{}")), \
             mock.patch.object(uvj.dbmod, "connect"), \
             mock.patch.object(uvj, "unit_symbols", return_value=(unit, ["test_run"])), \
             mock.patch.object(uvj, "_tracer"), \
             mock.patch.object(uvj, "real_symbols", return_value=real, side_effect=error), \
             contextlib.redirect_stdout(out):
            rc = uvj.main(args)
        return rc, out.getvalue()

    def test_empty_or_anonymous_only_trace_is_not_a_measurement(self):
        for real in (set(), {("app.py", "run.<lambda>")}):
            with self.subTest(real=real):
                rc, text = self._run(real, "--json")
                self.assertEqual(rc, 1)
                result = json.loads(text)
                self.assertIs(result["no_measurement"], True)
                self.assertIsNone(result["error"])
                self.assertEqual(result["real"], [])

    def test_empty_trace_also_fails_in_text_mode(self):
        rc, text = self._run(set())
        self.assertEqual(rc, 1)
        self.assertIn("NO MEASUREMENT", text)

    def test_matching_nonempty_traces_are_a_measurement(self):
        rc, text = self._run({("app.py", "run")}, "--json")
        self.assertEqual(rc, 0)
        result = json.loads(text)
        self.assertIs(result["no_measurement"], False)
        self.assertEqual(result["real_only"], [])
        self.assertEqual(result["unit_only"], [])

    def test_failed_invocation_preserves_the_error(self):
        rc, text = self._run(None, "--json", error=ValueError("bad index"))
        self.assertEqual(rc, 1)
        result = json.loads(text)
        self.assertEqual(result["error"], "ValueError: bad index")
        self.assertIs(result["no_measurement"], True)


if __name__ == "__main__":
    unittest.main()
