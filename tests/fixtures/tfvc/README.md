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
| `changeset_work_items_inferred.txt` | Inferred: a `tf changeset` whose `Work Items:` section has a column header, as current clients print; the docs sample has id and title only. |

`tests/source_control/fake_tf.py` renders further history in the documented
detailed format for the sync tests (inferred, same layout as
`history_detailed_docs.txt`), and the tests build an OEM-code-page (cp850)
variant of it with a non-ASCII comment.

Checked against the installed tf.exe 16.171 (Visual Studio 2019), offline:
`/format:xml` is refused for `history` (`TF10120: The value xml is not supported
for option format.`, exit 100), and a folder outside any workspace fails with
`Unable to determine the workspace.` (exit 100).
