# hallucinator CI

Checks a paper's references in CI with [hallucinator-cli](https://github.com/gianlucasb/hallucinator):
citations that cannot be found, list the wrong authors, or were retracted fail the build.
Works on GitHub Actions and GitLab CI.

Everything lives in one stdlib-only script, [`hallucinator_ci.py`](hallucinator_ci.py).
The GitHub action and the GitLab template are thin wrappers around it.

## GitHub Actions

```yaml
  check_references:
    needs: build_latex            # the job that uploads the .bbl
    runs-on: ubuntu-latest
    timeout-minutes: 30
    steps:
      - uses: actions/download-artifact@v4
        with:
          name: build
      - uses: lerboe/hallucinator@main
        with:
          files: paper.bbl
          ignore: online_*        # optional
          openalex-key: ${{ secrets.OPENALEX_KEY }}
          s2-api-key: ${{ secrets.S2_API_KEY }}
```

Failures appear as annotations and in the job summary; the full report is uploaded
as the `reference-check` artifact. All inputs are listed in [`action.yml`](action.yml).

## GitLab CI

```yaml
include:
  - remote: https://raw.githubusercontent.com/lerboe/hallucinator/main/gitlab/hallucinator.yml

check_references:
  extends: .hallucinator
  needs: [build]                  # the job that produces the .bbl as an artifact
  variables:
    HALLUCINATOR_FILES: paper.bbl
    HALLUCINATOR_IGNORE: online_*
```

Add `OPENALEX_KEY` and `S2_API_KEY` as masked CI/CD variables. Results appear in the
merge request's test report (JUnit) and as the `Reference check` artifact.
If you pin the `include` to another ref than `main`, set `HALLUCINATOR_REF` to the same ref.

## Options

| GitHub input   | GitLab variable / env      | Default                                 | Meaning |
|----------------|----------------------------|-----------------------------------------|---------|
| `files`        | `HALLUCINATOR_FILES`       | —                                       | `.bbl`, `.bib`, `.pdf` or GROBID `.xml` files, space/newline separated |
| `ignore`       | `HALLUCINATOR_IGNORE`      | —                                       | Citation-key glob patterns that never fail (`online_*`, `smith2020`). Still listed in the report; unmatched patterns are warned about |
| `fail-on`      | `HALLUCINATOR_FAIL_ON`     | `not_found,author_mismatch,retracted`   | Statuses that fail. Add `inconclusive` to be strict; `none` never fails |
| `disable-dbs`  | `HALLUCINATOR_DISABLE_DBS` | `DBLP`                                  | Databases to skip (online DBLP is behind a bot wall). `none` enables all |
| `args`         | `HALLUCINATOR_ARGS`        | —                                       | Extra `hallucinator-cli check` arguments |
| `openalex-key` | `OPENALEX_KEY`             | —                                       | Optional; avoids rate limits ("inconclusive" results) |
| `s2-api-key`   | `S2_API_KEY`               | —                                       | Optional; avoids rate limits |
| `cache`        | (always on)                | `true`                                  | Keep the query cache (`.hallucinator-cache/`) between runs |
| `artifact-name`| —                          | `reference-check`                       | Report artifact name; empty skips the upload |

hallucinator-cli also picks up a `.hallucinator.toml` in the working directory.

Each run writes `report.json`, `report.txt` (CLI log), `summary.md` and `junit.xml`
to `hallucinator-report/`.

## Locally

```sh
python3 hallucinator_ci.py check paper.bbl --ignore 'online_*'
python3 hallucinator_ci.py report hallucinator-report/report.json   # re-evaluate a past run
```

## Maintenance

- **hallucinator-cli version**: pinned with checksums in [`hallucinator.lock.json`](hallucinator.lock.json).
  The [Update hallucinator](.github/workflows/update.yml) workflow checks for a new
  release every Monday, verifies its checksums, tests it and opens a pull request.
  Run it by hand from the Actions tab, or locally: `python3 hallucinator_ci.py bump [--version vX.Y.Z]`.
  For the pull request, allow *Settings → Actions → General → Allow GitHub Actions to create and approve pull requests*.
- **Actions used by `action.yml`**: kept current by Dependabot.
- **Tests**: `python3 -m unittest discover -s tests`. CI also runs the action and the
  GitLab template's script end to end against live databases.

Papers using `@main` pick up merged changes on their next run, with no change on their side.
