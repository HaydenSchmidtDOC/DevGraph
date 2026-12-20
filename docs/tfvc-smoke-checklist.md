# TFVC smoke test checklist (issue #62)

DevGraph's TFVC support was built and tested against documented, resource-derived and fake `tf.exe`
output only; no TFS or Azure DevOps Server was reachable. This checklist runs it against a real
workspace and turns real `tf` output into sanitized test fixtures. Issue #62 stays open until a
run is reported.

Nothing here writes to the server: the scripts run `tf info`, `history`, `changeset`, `diff`,
`dir`, `merges` and `workspaces` only.

## Before you start

- Windows, with Visual Studio's Team Explorer (`tf.exe`) on `PATH`, or `DEVGRAPH_TF_PATH` set.
- A local or server workspace with at least a few changesets, ideally with:
  - a changeset that has associated work items,
  - Python files changed by several changesets (function/class recency, #63),
  - two branch folders of one team project, such as `$/<Project>/Main` and `$/<Project>/Dev` (#64).
- Neo4j running (`devgraph doctor`), and the repository's venv active.
- `tf` already authenticated: run `tf history <workspace folder> /recursive /stopafter:1` once by hand.

## 1. Smoke test

```
python scripts/tfvc_smoke.py --workspace <workspace folder> --base-ref $/<Project>/Main --head-ref $/<Project>/Dev
```

It uses a throw-away registry, registers the folder (`register --full`), turns the issue source on
and re-syncs (`rescan --full`), then runs `blame_component`, `list_recent_changes` (modules and
functions), `issue_history_for`, `find_callers`, `compare_branches` and `impact_analysis_for_diff`
(versions `C<first>`..`T`, then the two branch folders), and removes the repository's graph again.
Expect only `PASS` (or `SKIP` with a reason) and exit code 0. Save the output: the summary at the
end lists every step.

## 2. Capture fixtures

```
python scripts/tfvc_capture.py --workspace <workspace folder> --changeset <id with work items> --base-ref $/<Project>/Main --head-ref $/<Project>/Dev --dir-folder $/<Project>/Main/<small folder> --forbid "<your name>,<company>,<server host>"
```

It writes `tests/fixtures/tfvc/captured/*_captured.txt` and `meta.json`. Every server URL, name,
path, comment and work item title is replaced. A leak check looks for each real value it saw, plus
this machine's name, your user name and domain, the workspace owners and computers
`tf workspaces` lists, and every `--forbid` value. If any of them is still there, it writes
nothing and prints `LEAK` lines (the value masked).

Then review each file by hand: no real names, hosts, projects, paths or titles. Dates, numbers
and layout are meant to stay.

## 3. Run the parsers on the capture

```
python -m pytest -q tests/source_control/test_tfvc_captured.py tests/source_control/test_tfvc_parse.py
```

`test_tfvc_captured.py` is skipped until a capture exists. A failure means a parser disagrees
with real output: report it on issue #62 with the failing test and the sanitized file.

## 4. Culture and character set

Repeat steps 1 to 3 once with a non-English Windows display language or format (for example
German: `Set-Culture de-DE`, then a new console), with a changeset comment or work item title
holding non-ASCII text, and a file whose name has it too (`Größe.txt`). Pass that text to the
smoke test, which then checks it was read back exactly:

```
python scripts/tfvc_smoke.py --workspace <workspace folder> --expect-text unterstützen
```

Dates are read back in the console's culture. tf.exe's output is UTF-8 from Visual Studio 2022's
tf.exe (17.x) and Windows' ANSI code page from Visual Studio 2019's (16.x); DevGraph tells them
apart by the bytes. Run both versions if both are in use.

## 5. Report

On issue #62, post the smoke summary, `meta.json`, and either "all parser tests pass" or the
failures. Commit the reviewed `captured/` files on a branch. They then replace the inferred
fixtures listed in `tests/fixtures/tfvc/README.md`.
