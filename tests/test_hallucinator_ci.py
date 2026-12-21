"""Offline tests for the report logic. Run: python3 -m unittest discover tests"""

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import hallucinator_ci as hc  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures"


def load(name):
    return json.loads((FIXTURES / name).read_text())


def run_report(*args, environ=None):
    """Run `report`, return (exit code, stdout, output dir contents)."""
    with tempfile.TemporaryDirectory() as tmp:
        environ = dict(environ or {})
        for k, v in environ.items():
            environ[k] = v.replace("{tmp}", tmp)
        clean = {k: "" for k in ("GITHUB_ACTIONS", "GITLAB_CI", "GITHUB_STEP_SUMMARY")}
        out = io.StringIO()
        with mock.patch.dict(os.environ, {**clean, **environ}), redirect_stdout(out):
            code = hc.main(["report", *[str(FIXTURES / a) for a in args], "--output-dir", tmp])
        files = {p.name: p.read_text() for p in Path(tmp).iterdir() if p.is_file()}
        return code, out.getvalue(), files


class StatusTest(unittest.TestCase):
    def setUp(self):
        self.refs = {hc.cite_key(r) or "notitle": r for r in load("mixed.json")[0]["references"]}

    def test_status(self):
        got = {k: hc.status(r) for k, r in self.refs.items()}
        self.assertEqual(got, {
            "vaswani": "verified", "fake": "not_found", "mismatch": "author_mismatch",
            "wakefield": "retracted", "bpf": "inconclusive", "notitle": "skipped",
        })

    def test_cause(self):
        self.assertIn("found authors: Kaiming He", hc.cause(self.refs["mismatch"]))
        self.assertIn("https://doi.org/10.1016/S0140-6736(10)60175-4", hc.cause(self.refs["wakefield"]))
        self.assertIn("lookup failed in Semantic Scholar, Europe PMC", hc.cause(self.refs["bpf"]))
        self.assertTrue(hc.cause(self.refs["fake"]).startswith("no match in "))

    def test_label_has_cite_key(self):
        self.assertEqual(hc.label(self.refs["vaswani"]), "[vaswani] Attention is All you Need")
        self.assertEqual(hc.label(self.refs["notitle"]), "(no title)")


class ReportTest(unittest.TestCase):
    def test_clean_passes(self):
        code, out, files = run_report("clean.json")
        self.assertEqual(code, 0)
        self.assertIn("All references passed.", files["summary.md"])

    def test_mixed_fails(self):
        code, out, files = run_report("mixed.json")
        self.assertEqual(code, 1)
        self.assertIn("3 reference(s) need attention", out)
        md = files["summary.md"]
        self.assertIn("### Needs attention", md)
        self.assertIn("### Inconclusive", md)
        self.assertEqual(json.loads(files["report.json"])[0]["filename"], "mixed.bbl")

    def test_fail_on_inconclusive(self):
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            code = hc.main(["report", str(FIXTURES / "clean.json"), str(FIXTURES / "mixed.json"),
                            "--fail-on", "inconclusive", "--output-dir", tmp])
            junit = ET.parse(Path(tmp) / "junit.xml").getroot()
        self.assertEqual(code, 1)
        failures = [f.get("type") for f in junit.iter("failure")]
        self.assertEqual(failures, ["inconclusive"])

    def test_ignore(self):
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()) as out:
            code = hc.main(["report", str(FIXTURES / "mixed.json"), "--output-dir", tmp,
                            "--ignore", "fake, wake*\nmis?atch typo_*"])
            md = (Path(tmp) / "summary.md").read_text()
            junit = ET.parse(Path(tmp) / "junit.xml").getroot()
        self.assertEqual(code, 0)
        self.assertIn("### Ignored", md)
        self.assertIn("[wakefield]", md.split("### Ignored")[1])
        self.assertIn("`typo_*`", md)
        self.assertIn("ignore pattern 'typo_*' matched no reference", out.getvalue())
        self.assertEqual(len(list(junit.iter("failure"))), 0)
        self.assertEqual(len([s for s in junit.iter("skipped") if s.get("message").startswith("ignored")]), 3)

    def test_ignore_from_env(self):
        with mock.patch.dict(os.environ, {"HALLUCINATOR_IGNORE": "fake mismatch wakefield"}):
            code, _, _ = run_report("mixed.json")
        self.assertEqual(code, 0)

    def test_ignore_matches_key_not_title(self):
        result = hc.Result(load("mixed.json"), ["not_found"], ["Quantum*"])
        self.assertEqual(len(result.failures), 1)
        self.assertEqual(result.unused_patterns, ["Quantum*"])

    def test_bib_cite_key(self):
        self.assertEqual(hc.cite_key({"raw_citation": "@misc{online_bcc,\n title={BCC}}"}), "online_bcc")

    def test_junit(self):
        _, _, files = run_report("mixed.json")
        suite = ET.fromstring(files["junit.xml"].split("\n", 1)[1]).find("testsuite")
        self.assertEqual((suite.get("tests"), suite.get("failures"), suite.get("skipped")), ("6", "3", "2"))

    def test_github(self):
        code, out, files = run_report("clean.json", "mixed.json",
                                      environ={"GITHUB_ACTIONS": "true", "GITHUB_STEP_SUMMARY": "{tmp}/step-summary.md"})
        self.assertEqual(code, 1)
        errors = [l for l in out.splitlines() if l.startswith("::error ")]
        warnings = [l for l in out.splitlines() if l.startswith("::warning ")]
        self.assertEqual(len(errors), 3)
        self.assertEqual(len(warnings), 1)
        self.assertIn("### `clean.bbl`", files["step-summary.md"])

    def test_github_escapes_newlines(self):
        ref = load("mixed.json")[0]["references"][1]
        ref["title"] = "100% fake\nreference"
        result = hc.Result([{"filename": "x", "stats": {}, "references": [ref]}], ["not_found"])
        self.assertIn("100%25 fake%0Areference", result.github_annotations()[0])

    def test_gitlab_colors(self):
        _, out, _ = run_report("mixed.json", environ={"GITLAB_CI": "true"})
        self.assertIn("\033[31mERROR not_found", out)


class InstallTest(unittest.TestCase):
    def test_lock_covers_linux(self):
        lock = hc.load_lock()
        self.assertRegex(lock["version"], r"^v\d+\.\d+\.\d+")
        self.assertIn("hallucinator-cli-x86_64-unknown-linux-gnu.tar.xz", lock["sha256"])
        for digest in lock["sha256"].values():
            self.assertRegex(digest, r"^[0-9a-f]{64}$")

    def test_cli_override(self):
        with mock.patch.dict(os.environ, {"HALLUCINATOR_CLI": "/opt/hallucinator-cli"}):
            self.assertEqual(hc.install(), Path("/opt/hallucinator-cli"))


if __name__ == "__main__":
    unittest.main()
