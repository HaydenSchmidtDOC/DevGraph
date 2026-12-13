# TFVC tf.exe output fixtures

No TFS or Azure DevOps server was available while TFVC support (issue #59) was
built, so every `tf` output the tests read is either copied from Microsoft's
documentation or inferred from it. Nothing here was captured from a live server.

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
`history_detailed_docs.txt`), and the tests build an OEM-code-page (cp850)
variant of it with a non-ASCII comment.

Checked against the installed tf.exe 16.171 (Visual Studio 2019), offline:
`/format:xml` is refused for `history` (`TF10120: The value xml is not supported
for option format.`, exit 100), and a folder outside any workspace fails with
`Unable to determine the workspace.` (exit 100).

`captured/` (absent until someone runs it) holds real `tf` output captured and sanitized by
`scripts/tfvc_capture.py` (issue #62, [checklist](../../../docs/tfvc-smoke-checklist.md)).
`tests/source_control/test_tfvc_captured.py` runs the parsers on it and is skipped while it is empty.
