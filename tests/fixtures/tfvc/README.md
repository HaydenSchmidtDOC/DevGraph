# TFVC tf.exe output fixtures

No TFS or Azure DevOps server was available while TFVC support (issue #59) was
built, so every `tf` output the tests read is either copied from Microsoft's
documentation or inferred from it. Apart from `captured/` (below), nothing here was captured from a live server.

| File | Provenance |
| --- | --- |
| `history_detailed_docs.txt` | Verbatim: the `/format:detailed` example of [History command](https://learn.microsoft.com/en-us/azure/devops/repos/tfvc/history-command) ("Get detailed history"). |
| `history_brief_docs.txt` | Verbatim: the `/stopafter:5` brief example of the same page. |
| `changeset_docs.txt` | Verbatim: the `tf changeset 8675309 /noprompt` sample output of [Changeset command](https://learn.microsoft.com/en-us/azure/devops/repos/tfvc/changeset-command). |
| `info_inferred.txt` | Inferred: `tf info` field layout (`Local information:` / `Server path:`), not shown by any document. |
| `diff_brief_inferred.txt` | Resource-derived, layout inferred: `tf diff <folder> <folder> /recursive /format:brief` lines from tf.exe 16.171's English resource strings (`FilesDiffer` `{0}: files differ`, `DiffNonCommonFile` `{0} : [file found only in: {1}]`, `DiffNonCommonFolder` `{0} : [folder found only under: {1}]`, `DiffFolder`, `DiffAgainstFolder`); whether `{0}` is relative or a server path is not known, so both are parsed. |
| `dir_recursive_inferred.txt` | Inferred: `tf dir /recursive` (a `$/...:` line per folder, `$name` subfolders, `DirItems` `{0} item(s)`). |
| `changeset_work_items_inferred.txt` | Inferred layout, resource-derived columns: a `tf changeset` whose `Work Items:` section has the column header tf.exe 16.171's resource strings name (`ID`, `Type`, `State`, `Assigned To`, `Title`); the docs sample has id and title only. |

`tests/source_control/fake_tf.py` renders further history in the documented
detailed format for the sync tests (inferred, same layout as
`history_detailed_docs.txt`).

The `_tf16_` and `_tf17_` files reproduce, in bytes, what the issue #62 lab run
(Azure DevOps Server, German and English formats, Dec 2026) found tf.exe 16.171
(Visual Studio 2019) and 17.14 (Visual Studio 2022) write. Their content is
made up and their layout is that of the files above; what they carry from the
run is the character set, the byte order mark and the version suffix. They are
stored byte for byte (`.gitattributes`), CRLF line ends included.

| File | What it carries |
| --- | --- |
| `history_detailed_tf16_de.txt`, `changeset_tf16_de.txt` | Windows' ANSI code page (cp1252): a comment, a file name (`Größe.txt`) and a work item title with umlauts; de-DE dates. |
| `history_detailed_tf17_de.txt`, `changeset_tf17_de.txt` | The same in UTF-8. |
| `diff_brief_tf16_issue62.txt` | cp1252, with the `;C<changeset>` suffix after each compared folder (the layout of the line quoted in the first issue #62 report). |
| `diff_brief_tf17_issue62.txt` | The same in UTF-8 after a byte order mark. The lab rerun confirmed 17.14 prints the suffix too. |
| `diff_brief_tf16_sections.txt`, `diff_brief_tf17_sections.txt` | The layout the lab rerun saw from both versions (byte for byte the same apart from 17.14's byte order mark), with made-up names: a section per subfolder present on both sides, each with its own `Diff folder` header; a one-sided item named relative to its section's folder; a changed file named by its local path in the workspace. cp1252, and UTF-8 after a byte order mark. |

Checked against the installed tf.exe 16.171 (Visual Studio 2019), offline:
`/format:xml` is refused for `history` (`TF10120: The value xml is not supported
for option format.`, exit 100), and a folder outside any workspace fails with
`Unable to determine the workspace.` (exit 100).

`captured/` holds real `tf` output captured and sanitized by `scripts/tfvc_capture.py`
(issue #62, [checklist](../../../docs/tfvc-smoke-checklist.md)): a new capture is written there,
and `captured/de-DE/` and `captured/en-NZ/` are the issue #62 lab rerun's (Azure DevOps Server,
the December 2025 release; Windows formats de-DE and en-NZ; lab content made up for the run,
sanitized all the same). tf.exe 16.171 and 17.14 gave the same capture in each, since a capture
is the decoded text, written as UTF-8: the character sets are covered by the `_tf16_`/`_tf17_`
files above. `tests/source_control/test_tfvc_captured.py` runs the parsers on each capture and
is skipped when there is none.
