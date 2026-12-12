"""The git provider builds relationships from a neutral change stream (#1, providers)."""

import textwrap
from pathlib import Path

from devgraph.config.project_schema import parse_project_schema, resolve_declaration
from devgraph.indexer.providers import git as git_provider
from devgraph.indexer.providers.git import Change, build_edges, co_change_counts, git_spec

SCHEMA = """
version: 1
node_types:
  - {label: File, key: [path], metadata: [{name: path}], source: {provider: filesystem, kind: file}}
relationships:
  - {type: CO_CHANGED, provider: git, from: File, to: File, git: {kind: co_change, min_count: 2}}
  - {type: CHANGED_BY, provider: git, from: File, to: Commit, git: {kind: modified_by}}
"""


def _effective():
    return resolve_declaration(parse_project_schema(textwrap.dedent(SCHEMA), Path("devgraph.schema.yaml")))


CHANGES = [
    Change("c3", 3, "Ann", ("a.py", "b.py", "c.py")),
    Change("c2", 2, None, ("a.py", "b.py")),
    Change("c1", 1, "Bo", ("a.py", "gone.py")),
]


def test_co_change_min_count():
    files = {"a.py", "b.py", "c.py"}
    assert co_change_counts(CHANGES, files)[("a.py", "b.py")] == 2
    edges = build_edges(git_spec(_effective()), "r", CHANGES, files)
    co = [(e["from_name"], e["to_name"], e["properties"]["count"]) for e in edges if e["rel_type"] == "CO_CHANGED"]
    assert co == [("a.py", "b.py", 2)]  # a-c and b-c changed together once: under min_count


def test_modified_by_links_files_to_their_changes():
    edges = build_edges(git_spec(_effective()), "r", CHANGES, {"a.py", "b.py", "c.py"})
    by = sorted((e["from_name"], e["to_name"]) for e in edges if e["rel_type"] == "CHANGED_BY")
    assert ("a.py", "c1") in by and ("gone.py", "c1") not in by
    assert all(e["to_label"] == "Commit" for e in edges if e["rel_type"] == "CHANGED_BY")


class _Engine:
    def __init__(self):
        self.deleted, self.written = [], []

    def delete_relationship_type(self, repo_id, rel_type):
        self.deleted.append(rel_type)

    def upsert_relationships(self, rels):
        self.written.extend(rels)


def test_modified_by_uses_change_stream_not_gitpython(monkeypatch, tmp_path):
    def no_git(*args, **kwargs):
        raise AssertionError("git read although a change stream was given")

    monkeypatch.setattr(git_provider, "iter_git_changes", no_git)
    engine = _Engine()
    written = git_provider.sync(engine, "r", tmp_path, _effective(), {"a.py", "b.py"}, changes=iter(CHANGES))
    assert written == len(engine.written) > 0
    assert sorted(engine.deleted) == ["CHANGED_BY", "CO_CHANGED"]
    assert Change._fields == ("change_id", "timestamp", "author", "paths")


def test_a_folder_without_git_history_has_no_changes(tmp_path):
    assert list(git_provider.iter_git_changes(tmp_path)) == []


def test_git_changes_are_read_from_a_real_repository(tmp_path):
    import git

    repo = git.Repo.init(tmp_path)
    with repo.config_writer() as config:
        config.set_value("user", "name", "Test")
        config.set_value("user", "email", "test@example.invalid")
    (tmp_path / "a.py").write_text("a = 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("b = 1\n", encoding="utf-8")
    repo.index.add(["a.py", "b.py"])
    first = repo.index.commit("first").hexsha
    (tmp_path / "a.py").write_text("a = 2\n", encoding="utf-8")
    repo.index.add(["a.py"])
    second = repo.index.commit("second").hexsha
    repo.close()
    changes = list(git_provider.iter_git_changes(tmp_path))
    assert [(c.change_id, c.paths) for c in changes] == [(second, ("a.py",)), (first, ("a.py", "b.py"))]
    assert changes[0].author == "Test"
