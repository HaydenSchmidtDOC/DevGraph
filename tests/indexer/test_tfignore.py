"""`.tfignore` files count like `.gitignore` files (issue #59)."""

from devgraph.indexer import gitignore
from devgraph.indexer.walk import indexable_paths


def test_tfignore_translation_cases():
    text = "# comment\n\n*.dll\n\\bin\nobj\\Debug\n!keep.dll\n\\docs\\*.md\n"
    assert gitignore.tfignore_as_gitignore(text).splitlines() == [
        "*.dll", "/bin", "**/obj/Debug", "!keep.dll", "/docs/*.md",
    ]


def test_tfignore_rules_match_like_tfvc(tmp_path):
    (tmp_path / ".tfignore").write_text("*.gen.cs\n\\build\nlib\\vendor\n!keep.gen.cs\n")
    assert gitignore.is_gitignored(tmp_path, "a/b/x.gen.cs")  # recursive by default
    assert not gitignore.is_gitignored(tmp_path, "a/keep.gen.cs")  # negated
    assert gitignore.is_gitignored(tmp_path, "build/out.cs")  # anchored
    assert not gitignore.is_gitignored(tmp_path, "src/build/out.cs")
    assert gitignore.is_gitignored(tmp_path, "src/lib/vendor/v.cs")


def test_folder_tfignore_applies_below_it_after_gitignore(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / ".gitignore").write_text("*.py\n")
    (tmp_path / "pkg" / ".tfignore").write_text("!main.py\n")
    assert gitignore.is_gitignored(tmp_path, "pkg/other.py")
    assert not gitignore.is_gitignored(tmp_path, "pkg/main.py")
    assert not gitignore.is_gitignored(tmp_path, "other.py")


def test_full_scan_skips_tfignored_files(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n")
    (tmp_path / "src" / "a_generated.py").write_text("y = 1\n")
    (tmp_path / ".tfignore").write_text("*_generated.py\n")
    assert {p.name for p in indexable_paths(tmp_path) if p.suffix == ".py"} == {"a.py"}
