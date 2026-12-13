"""TFVC line attribution rebuilt from file versions matches git blame (issue #63). No Neo4j."""

from git import Repo

from devgraph.indexer.git_history.blame import compute_function_recency
from devgraph.source_control.tfvc_blame import attribute, to_hunks
from tests.source_control.blame_helpers import blame_changesets, build_blame_git


def _per_line(hunks):
    return [(h.last_modified_at, h.last_modified_by) for h in hunks for _ in range(h.start_line, h.end_line + 1)]


def test_line_attribution_matches_git_blame(tmp_path):
    build_blame_git(tmp_path / "git")
    repo = Repo(tmp_path / "git")
    changesets, contents = blame_changesets()
    commits = {c.id: (c.date + "+00:00", c.user) for c in changesets}
    for path in ("app/calc.py", "app/util.py"):
        versions = sorted((cs, data) for (item, cs), data in contents.items() if item.endswith("/" + path))
        ours = to_hunks(attribute(versions), commits)
        assert _per_line(ours) == _per_line(compute_function_recency(repo, path)), path
    repo.close()


def test_attribution_keeps_lines_through_insertions_and_deletions():
    owners = attribute([(1, b"a\nb\nc\n"), (2, b"x\na\nb\nc\n"), (3, b"x\na\nc2\n")])
    assert owners == [2, 1, 3]


def test_lines_before_the_window_get_its_oldest_changeset():
    """Capped: the oldest version read stands for every line already in it (an upper bound)."""
    assert attribute([(7, b"a\nb\n"), (9, b"a\nB\n")]) == [7, 9]


def test_hunks_are_runs_of_one_changeset():
    hunks = to_hunks([1, 1, 2, 1], {1: ("2024-01-02T10:00:00+00:00", "Ana"), 2: ("2024-02-03T11:30:00+00:00", "Ben")})
    assert [(h.start_line, h.end_line, h.last_modified_by) for h in hunks] == [(1, 2, "Ana"), (3, 3, "Ben"),
                                                                                (4, 4, "Ana")]
