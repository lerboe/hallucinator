#!/usr/bin/env python3
"""Check a paper's references for hallucinations in CI.

Wraps hallucinator-cli (https://github.com/gianlucasb/hallucinator): installs
the pinned release, runs it on one or more files, and reports the result in
whatever CI it runs in (GitHub Actions, GitLab CI, or a plain terminal).

Standard library only, so it runs on any image that has Python 3.10+.

    hallucinator_ci.py check paper.bbl [more files...]   install, check, report
    hallucinator_ci.py report report.json [...]          report an existing run
    hallucinator_ci.py install                           print path to the CLI
    hallucinator_ci.py bump [--version vX.Y.Z]           update the pinned release

Every option of `check` and `report` can also be set through an environment
variable (shown in --help), which is how the GitHub action and the GitLab
template configure it.
"""

import argparse
import fnmatch
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

LOCK_FILE = Path(__file__).resolve().parent / "hallucinator.lock.json"

# Statuses that fail the check unless overridden with --fail-on.
DEFAULT_FAIL_ON = "not_found,author_mismatch,retracted"
# Online DBLP is behind a bot wall and always fails.
DEFAULT_DISABLE_DBS = "DBLP"

STAT_COLUMNS = ("verified", "not_found", "author_mismatch", "retracted", "inconclusive", "skipped")


def env(name, default=None):
    value = os.environ.get(name, "").strip()
    return value if value else default


def die(msg, code=2):
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


# --------------------------------------------------------------------------
# Installing the pinned release
# --------------------------------------------------------------------------

def load_lock():
    with open(LOCK_FILE) as f:
        return json.load(f)


def host_triple():
    machine = platform.machine().lower()
    arch = {"amd64": "x86_64", "x86_64": "x86_64", "arm64": "aarch64", "aarch64": "aarch64"}.get(machine, machine)
    system = platform.system()
    if system == "Linux":
        return f"{arch}-unknown-linux-gnu"
    if system == "Darwin":
        return f"{arch}-apple-darwin"
    if system == "Windows":
        return f"{arch}-pc-windows-msvc"
    die(f"unsupported platform: {system} {machine}")


def download(url, dest):
    req = urllib.request.Request(url, headers={"User-Agent": "hallucinator-ci"})
    with urllib.request.urlopen(req, timeout=120) as resp, open(dest, "wb") as out:
        shutil.copyfileobj(resp, out)


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def extract(archive, dest):
    if archive.name.endswith(".zip"):
        with zipfile.ZipFile(archive) as z:
            z.extractall(dest)
    else:
        with tarfile.open(archive) as t:
            if hasattr(tarfile, "data_filter"):
                t.extractall(dest, filter="data")
            else:
                t.extractall(dest)


def install(home=None):
    """Return the path to hallucinator-cli, downloading the pinned release if needed."""
    override = env("HALLUCINATOR_CLI")
    if override:
        return Path(override)

    lock = load_lock()
    triple = host_triple()
    candidates = [a for a in lock["sha256"] if f"-{triple}." in a]
    if not candidates:
        die(f"hallucinator {lock['version']} has no build for {triple}")
    asset = candidates[0]
    exe_name = "hallucinator-cli.exe" if "windows" in triple else "hallucinator-cli"

    home = Path(home or env("HALLUCINATOR_HOME") or Path.home() / ".cache" / "hallucinator-ci")
    dest = home / lock["version"] / triple
    found = list(dest.rglob(exe_name)) if dest.exists() else []
    if found:
        return found[0]

    url = f"https://github.com/{lock['repository']}/releases/download/{lock['version']}/{asset}"
    print(f"Installing hallucinator-cli {lock['version']} ({triple})", file=sys.stderr)
    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(tmp) / asset
        download(url, archive)
        actual = sha256_of(archive)
        if actual != lock["sha256"][asset]:
            die(f"checksum mismatch for {asset}: expected {lock['sha256'][asset]}, got {actual}")
        staging = Path(tmp) / "x"
        extract(archive, staging)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.rmtree(dest, ignore_errors=True)
        shutil.move(str(staging), str(dest))

    found = list(dest.rglob(exe_name))
    if not found:
        die(f"{asset} does not contain {exe_name}")
    found[0].chmod(0o755)
    return found[0]


# --------------------------------------------------------------------------
# Interpreting hallucinator's JSON report
# --------------------------------------------------------------------------

def is_retracted(ref):
    info = ref.get("retraction_info") or {}
    return bool(info.get("is_retracted") or info.get("retracted"))


def status(ref):
    if is_retracted(ref):
        return "retracted"
    if ref.get("inconclusive"):
        return "inconclusive"
    return ref.get("effective_status") or ref.get("status") or "unknown"


def cite_key(ref):
    raw = ref.get("raw_citation") or ""
    m = (re.search(r"\\bibitem\s*(?:\[[^\]]*\])?%?\s*\{([^}]+)\}", raw)  # .bbl
         or re.search(r"@\w+\s*\{\s*([^,\s]+)\s*,", raw))  # .bib
    return m.group(1).strip() if m else None


def label(ref):
    title = ref.get("title") or "(no title)"
    key = cite_key(ref)
    return f"[{key}] {title}" if key else title


def cause(ref):
    where = f" ({ref.get('source')}: {ref['paper_url']})" if ref.get("paper_url") else ""
    st = status(ref)
    if st == "retracted":
        info = ref["retraction_info"]
        doi = f": https://doi.org/{info['retraction_doi']}" if info.get("retraction_doi") else ""
        return f"Retraction notice{doi}{where}"
    if st == "author_mismatch":
        cited = ", ".join(ref.get("ref_authors") or []) or "none"
        found = ", ".join(ref.get("found_authors") or []) or "none"
        return f"Cited authors: {cited}; found authors: {found}{where}"
    if st in ("not_found", "inconclusive"):
        checked = [d["db"] for d in ref.get("db_results") or [] if d.get("status") == "no_match"]
        failed = ref.get("failed_dbs") or []
        parts = []
        if checked:
            parts.append(f"no match in {', '.join(checked)}")
        if failed:
            parts.append(f"lookup failed in {', '.join(failed)}")
        return "; ".join(parts) or "no database returned a result"
    if st == "skipped" and ref.get("skip_reason"):
        return ref["skip_reason"]
    return ""


class Result:
    """All papers of one run, sorted into failures, warnings and ignored references.

    `ignore` holds glob patterns matched against citation keys (e.g. `online_*`);
    matching references are reported but never fail the check.
    """

    def __init__(self, papers, fail_on, ignore=()):
        self.papers = papers
        self.fail_on = set(fail_on)
        self.ignore = list(ignore)
        self.failures = []  # (paper, ref)
        self.warnings = []
        self.ignored = []  # only those that are not verified
        used = set()
        for paper in papers:
            for ref in paper.get("references", []):
                st = status(ref)
                key = cite_key(ref)
                pattern = next((p for p in self.ignore if key and fnmatch.fnmatchcase(key, p)), None)
                if pattern:
                    used.add(pattern)
                    if st != "verified":
                        self.ignored.append((paper, ref))
                elif st in self.fail_on:
                    self.failures.append((paper, ref))
                elif st == "inconclusive":
                    self.warnings.append((paper, ref))
        self.unused_patterns = [p for p in self.ignore if p not in used]

    def is_ignored(self, ref):
        return any(r is ref for _, r in self.ignored)

    def label(self, paper, ref):
        if len(self.papers) > 1:
            return f"{paper.get('filename', '?')}: {label(ref)}"
        return label(ref)

    @property
    def ok(self):
        return not self.failures

    def stats(self, paper):
        s = paper.get("stats") or {}
        return {k: s.get(k, 0) for k in STAT_COLUMNS}

    def markdown(self):
        out = ["## Reference check", ""]
        for paper in self.papers:
            if len(self.papers) > 1:
                out += [f"### `{paper.get('filename', '?')}`", ""]
            s = self.stats(paper)
            out += ["| " + " | ".join(k.replace("_", " ") for k in STAT_COLUMNS) + " |",
                    "|" + "---|" * len(STAT_COLUMNS),
                    "| " + " | ".join(str(s[k]) for k in STAT_COLUMNS) + " |", ""]
        for title, items in (("Needs attention", self.failures),
                             ("Inconclusive (database lookups failed)", self.warnings),
                             ("Ignored", self.ignored)):
            if items:
                out += [f"### {title}", ""]
                for paper, ref in items:
                    out.append(f"- **{status(ref)}**: {self.label(paper, ref)}  \n  {cause(ref)}")
                out.append("")
        if self.unused_patterns:
            out += ["Ignore patterns that matched no reference: "
                    + ", ".join(f"`{p}`" for p in self.unused_patterns), ""]
        out += [self.verdict(), ""]
        return "\n".join(out)

    def verdict(self):
        if self.failures:
            return f"{len(self.failures)} reference(s) need attention."
        if self.warnings:
            return f"No failing references, {len(self.warnings)} inconclusive (re-run to retry those lookups)."
        return "All references passed."


    def text(self, color=False, details=True):
        def c(code, s):
            return f"\033[{code}m{s}\033[0m" if color else s
        out = []
        for paper in self.papers:
            s = self.stats(paper)
            out.append(f"{paper.get('filename', '?')}: " + ", ".join(f"{s[k]} {k.replace('_', ' ')}" for k in STAT_COLUMNS))
        for paper, ref in self.warnings if details else ():
            out.append(c("33", f"WARNING {status(ref)}: {self.label(paper, ref)}") + f"\n    {cause(ref)}")
        for paper, ref in self.failures if details else ():
            out.append(c("31", f"ERROR {status(ref)}: {self.label(paper, ref)}") + f"\n    {cause(ref)}")
        for paper, ref in self.ignored if details else ():
            out.append(f"IGNORED {status(ref)}: {self.label(paper, ref)}")
        if self.ignored and not details:
            out.append(f"{len(self.ignored)} unverified reference(s) ignored.")
        for p in self.unused_patterns:
            out.append(c("33", f"WARNING ignore pattern {p!r} matched no reference"))
        out.append(c("32" if self.ok else "31", self.verdict()))
        return "\n".join(out)

    def junit(self):
        suites = ET.Element("testsuites", name="hallucinator")
        for paper in self.papers:
            refs = paper.get("references", [])
            suite = ET.SubElement(suites, "testsuite", name=paper.get("filename", "?"), tests=str(len(refs)))
            failures = skipped = 0
            for ref in refs:
                st = status(ref)
                case = ET.SubElement(suite, "testcase", classname=paper.get("filename", "?"), name=label(ref))
                if self.is_ignored(ref):
                    skipped += 1
                    ET.SubElement(case, "skipped", message=f"ignored ({st}): {cause(ref)}")
                elif st in self.fail_on:
                    failures += 1
                    ET.SubElement(case, "failure", type=st, message=f"{st}: {cause(ref)}").text = cause(ref)
                elif st in ("inconclusive", "skipped"):
                    skipped += 1
                    ET.SubElement(case, "skipped", message=f"{st}: {cause(ref)}")
            suite.set("failures", str(failures))
            suite.set("skipped", str(skipped))
        ET.indent(suites)
        return ET.tostring(suites, encoding="unicode", xml_declaration=True)

    def github_annotations(self):
        # Workflow-command messages must be single-line with % / CR / LF escaped.
        def esc(m):
            return m.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        lines = []
        for kind, items in (("warning", self.warnings), ("error", self.failures)):
            for paper, ref in items:
                msg = f"{self.label(paper, ref)} | {cause(ref)}"
                lines.append(f"::{kind} title=Reference {status(ref)}::{esc(msg)}")
        for p in self.unused_patterns:
            lines.append(f"::warning title=Unused ignore pattern::{esc(p)} matched no reference")
        return lines


def write_reports(result, out_dir):
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.json").write_text(json.dumps(result.papers, indent=2))
    (out_dir / "summary.md").write_text(result.markdown())
    (out_dir / "junit.xml").write_text(result.junit())

    if env("GITHUB_ACTIONS") == "true":
        summary = env("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a") as f:
                f.write(result.markdown() + "\n")
        print("\n".join(result.github_annotations()))
        print(result.text(details=False))
    else:
        print(result.text(color=env("GITLAB_CI") == "true" or sys.stdout.isatty()))
    return 0 if result.ok else 1


# --------------------------------------------------------------------------
# Running hallucinator-cli
# --------------------------------------------------------------------------

class LogSection:
    """Collapsible section in the CI log."""

    def __init__(self, title):
        self.title = title
        self.id = re.sub(r"[^a-z0-9_]", "_", title.lower())[:40]

    def __enter__(self):
        if env("GITHUB_ACTIONS") == "true":
            print(f"::group::{self.title}", flush=True)
        elif env("GITLAB_CI") == "true":
            print(f"\033[0Ksection_start:{int(time.time())}:{self.id}[collapsed=true]\r\033[0K{self.title}", flush=True)

    def __exit__(self, *exc):
        if env("GITHUB_ACTIONS") == "true":
            print("::endgroup::", flush=True)
        elif env("GITLAB_CI") == "true":
            print(f"\033[0Ksection_end:{int(time.time())}:{self.id}\r\033[0K", flush=True)


def run_cli(cli, path, json_out, log, disable_dbs, cache_dir, extra_args):
    cmd = [str(cli), "check", "--no-color", "--json", str(json_out)]
    if disable_dbs:
        cmd.append(f"--disable-dbs={disable_dbs}")
    if cache_dir:
        cache_dir.mkdir(parents=True, exist_ok=True)
        cmd += ["--cache-path", str(cache_dir / "cache.db")]
    cmd += extra_args + [str(path)]
    with LogSection(f"hallucinator-cli check {path}"):
        print("$ " + " ".join(shlex.quote(c) for c in cmd), flush=True)
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
        for line in proc.stdout:
            sys.stdout.write(line)
            log.write(line)
        sys.stdout.flush()
        return proc.wait()


def split_list(value):
    return [v for v in re.split(r"[\s,]+", value or "") if v]


def cmd_check(args):
    files = [Path(f) for f in args.files]
    if not files:
        die("no files to check (pass them as arguments or set HALLUCINATOR_FILES)")
    for f in files:
        if not f.is_file():
            die(f"{f}: no such file")

    cli = install()
    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    cache_dir = Path(args.cache_dir) if args.cache_dir else None
    papers = []
    with open(out_dir / "report.txt", "w") as log:
        for i, f in enumerate(files):
            json_out = out_dir / f"raw-{i}-{f.stem}.json"
            code = run_cli(cli, f, json_out, log, args.disable_dbs, cache_dir, args.extra_args)
            if not json_out.exists():
                die(f"hallucinator-cli exited with {code} and wrote no report for {f}")
            papers += json.loads(json_out.read_text())
            json_out.unlink()
    return write_reports(Result(papers, split_list(args.fail_on), split_list(args.ignore)), out_dir)


def cmd_report(args):
    papers = []
    for f in args.reports:
        papers += json.loads(Path(f).read_text())
    return write_reports(Result(papers, split_list(args.fail_on), split_list(args.ignore)), Path(args.output_dir))


def cmd_install(args):
    print(install())
    return 0


# --------------------------------------------------------------------------
# Maintenance: bump the pinned release
# --------------------------------------------------------------------------

def cmd_bump(args):
    lock = load_lock()
    repo = lock["repository"]
    version = args.version
    if not version:
        req = urllib.request.Request(f"https://api.github.com/repos/{repo}/releases/latest",
                                     headers={"User-Agent": "hallucinator-ci", "Accept": "application/vnd.github+json"})
        token = env("GITHUB_TOKEN") or env("GH_TOKEN")
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        with urllib.request.urlopen(req, timeout=60) as resp:
            version = json.load(resp)["tag_name"]
    if version == lock["version"] and not args.force:
        print(f"Already at {version}.")
        return 0

    base = f"https://github.com/{repo}/releases/download/{version}"
    sha256 = {}
    with tempfile.TemporaryDirectory() as tmp:
        sums = Path(tmp) / "sha256.sum"
        download(f"{base}/sha256.sum", sums)
        published = {}
        for line in sums.read_text().splitlines():
            if line.strip():
                digest, name = line.split(maxsplit=1)
                published[name.lstrip("*")] = digest
        for name in sorted(published):
            if not name.startswith("hallucinator-cli-") or not name.endswith((".tar.xz", ".zip")):
                continue
            # Don't just trust sha256.sum: make sure it matches what is actually served.
            path = Path(tmp) / name
            download(f"{base}/{name}", path)
            actual = sha256_of(path)
            if actual != published[name]:
                die(f"{name}: sha256.sum says {published[name]}, download is {actual}")
            sha256[name] = actual
    if not any("x86_64-unknown-linux-gnu" in n for n in sha256):
        die(f"{version} has no x86_64 Linux build of hallucinator-cli")

    old = lock["version"]
    lock["version"] = version
    lock["sha256"] = sha256
    LOCK_FILE.write_text(json.dumps(lock, indent=2) + "\n")
    print(f"Bumped hallucinator-cli {old} -> {version}.")
    out = env("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as f:
            f.write(f"old={old}\nnew={version}\n")
    return 0


# --------------------------------------------------------------------------

def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)

    def common(sp):
        sp.add_argument("--fail-on", default=env("HALLUCINATOR_FAIL_ON", DEFAULT_FAIL_ON),
                        help="comma-separated statuses that fail the check; add 'inconclusive' to be strict, "
                             f"'none' to never fail [HALLUCINATOR_FAIL_ON, default: {DEFAULT_FAIL_ON}]")
        sp.add_argument("--ignore", default=env("HALLUCINATOR_IGNORE", ""),
                        help="citation keys to never fail on, as glob patterns separated by spaces, "
                             "commas or newlines, e.g. 'online_* smith2020' [HALLUCINATOR_IGNORE]")
        sp.add_argument("--output-dir", default=env("HALLUCINATOR_OUTPUT_DIR", "hallucinator-report"),
                        help="where to write report.json, report.txt, summary.md and junit.xml "
                             "[HALLUCINATOR_OUTPUT_DIR, default: hallucinator-report]")

    c = sub.add_parser("check", help="install hallucinator-cli, check files, report")
    c.add_argument("files", nargs="*", default=split_list(env("HALLUCINATOR_FILES")),
                   help=".bbl, .bib, .pdf or GROBID .xml files [HALLUCINATOR_FILES]")
    c.add_argument("--disable-dbs", default=env("HALLUCINATOR_DISABLE_DBS", DEFAULT_DISABLE_DBS),
                   help=f"[HALLUCINATOR_DISABLE_DBS, default: {DEFAULT_DISABLE_DBS}; set to 'none' to enable all]")
    c.add_argument("--cache-dir", default=env("HALLUCINATOR_CACHE_DIR", ".hallucinator-cache"),
                   help="query cache directory, keep it between runs [HALLUCINATOR_CACHE_DIR, default: .hallucinator-cache]")
    c.add_argument("--extra-args", type=shlex.split, default=shlex.split(env("HALLUCINATOR_ARGS", "")),
                   help="more arguments for hallucinator-cli check [HALLUCINATOR_ARGS]")
    common(c)
    c.set_defaults(func=cmd_check)

    r = sub.add_parser("report", help="report on JSON written by hallucinator-cli --json")
    r.add_argument("reports", nargs="+")
    common(r)
    r.set_defaults(func=cmd_report)

    i = sub.add_parser("install", help="install the pinned hallucinator-cli and print its path")
    i.set_defaults(func=cmd_install)

    b = sub.add_parser("bump", help="pin the latest (or given) upstream release in hallucinator.lock.json")
    b.add_argument("--version", help="release tag, default: latest")
    b.add_argument("--force", action="store_true", help="re-fetch checksums even if already at that version")
    b.set_defaults(func=cmd_bump)

    args = p.parse_args(argv)
    # 'none' turns a list option off.
    if getattr(args, "disable_dbs", None) == "none":
        args.disable_dbs = ""
    if getattr(args, "fail_on", None) == "none":
        args.fail_on = ""
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
