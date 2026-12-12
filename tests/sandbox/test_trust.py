"""Script trust is pinned to each script's bytes, per repository and path (#1, sandbox)."""

import git
import pytest

from devgraph.config.script_trust import script_sha256, script_trust_state
from devgraph.config.settings import get_settings
from devgraph.indexer.providers.custom import ScriptCache
from devgraph.registry.store import RepoRegistry

SCRIPT = b"def derive(ctx):\n    return []\n"


@pytest.fixture
def registered(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    git.Repo.init(root).close()
    (root / "tools").mkdir()
    (root / "tools" / "s.py").write_bytes(SCRIPT)
    registry = RepoRegistry(get_settings().registry_db_path)
    record = registry.add_repo(root)
    yield root, registry, record.repo_id
    registry.remove_repo(record.repo_id)
    registry.close()


def test_untrusted_script_never_runs_on_add(registered):
    root, _registry, _repo_id = registered
    assert script_trust_state(root, "tools/s.py", SCRIPT) == "untrusted"
    source, why_not = ScriptCache(root).load("tools/s.py")
    assert source is None and "not trusted" in why_not


def test_hash_change_requires_retrust(registered):
    root, registry, repo_id = registered
    registry.set_script_sha256(repo_id, "tools/s.py", script_sha256(SCRIPT))
    assert script_trust_state(root, "tools/s.py", SCRIPT) == "trusted"
    assert ScriptCache(root).load("tools/s.py") == (SCRIPT.decode(), None)
    edited = SCRIPT + b"# edited\n"
    (root / "tools" / "s.py").write_bytes(edited)
    assert script_trust_state(root, "tools/s.py", edited) == "changed"
    source, why_not = ScriptCache(root).load("tools/s.py")
    assert source is None and "changed since it was trusted" in why_not
    registry.set_script_sha256(repo_id, "tools/s.py", None)
    assert script_trust_state(root, "tools/s.py", edited) == "untrusted"


def test_trust_is_per_path_and_dropped_with_the_repository(registered):
    root, registry, repo_id = registered
    registry.set_script_sha256(repo_id, "tools/s.py", script_sha256(SCRIPT))
    assert script_trust_state(root, "tools/other.py", SCRIPT) == "untrusted"
    assert registry.script_trust(repo_id) == {"tools/s.py": script_sha256(SCRIPT)}


def test_a_rejected_script_is_never_trusted_into_running(registered):
    root, registry, repo_id = registered
    bad = b"import os\n\ndef derive(ctx):\n    return []\n"
    (root / "tools" / "s.py").write_bytes(bad)
    registry.set_script_sha256(repo_id, "tools/s.py", script_sha256(bad))
    source, why_not = ScriptCache(root).load("tools/s.py")
    assert source is None and "rejected" in why_not


def test_an_unregistered_folder_trusts_nothing(tmp_path):
    (tmp_path / "s.py").write_bytes(SCRIPT)
    assert script_trust_state(tmp_path, "s.py", SCRIPT) == "untrusted"
