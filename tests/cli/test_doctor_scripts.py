"""`devgraph doctor` reports rejected, untrusted and changed scripts, recorded
script failures and whether the sandbox can run (#1, sandbox)."""

import textwrap
from unittest.mock import patch

import pytest

from devgraph.config import settings as settings_module
from devgraph.registry.store import RepoRegistry
from devgraph.sandbox import runner as sandbox_runner
from tests.cli.test_doctor_scope import _ReachableEngine, _doctor_args, _settings

SCHEMA = textwrap.dedent("""\
    version: 1
    node_types:
      - {label: Setting, key: [key], metadata: [{name: key}], source: {provider: custom, script: tools/bad.py, paths: ["*.ini"]}}
      - {label: Owner, key: [key], metadata: [{name: key}], source: {provider: custom, script: tools/new.py, paths: ["*.cfg"]}}
""")


class _Engine(_ReachableEngine):
    def run_cypher(self, query, params=None):
        if "script_failures" in query:
            return [{"f": ["a.ini\ttimeout: script tools/bad.py ran past 5 s"]}]
        return []


def test_doctor_reports_rejected_and_untrusted_scripts(tmp_path):
    settings = _settings(tmp_path)
    root = tmp_path / "repo"
    (root / "tools").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / "tools" / "bad.py").write_text("import subprocess\n\ndef derive(ctx):\n    return []\n")
    (root / "tools" / "new.py").write_text("def derive(ctx):\n    return []\n")
    (root / "devgraph.schema.yaml").write_text(SCHEMA)
    registry = RepoRegistry(settings.registry_db_path)
    registry.add_repo(root, repo_id="demo")
    registry.close()
    with patch.object(settings_module, "get_settings", return_value=settings), \
         patch.object(sandbox_runner, "unavailable_reason", return_value="the script sandbox needs Podman, which was not found"):
        out, result = _doctor_args(tmp_path, _Engine, None, [])
    scripts = out.split("Scripts", 1)[1].split("Schema drift", 1)[0]
    rejected = scripts.split("[X] demo: script tools/bad.py (node type Setting):", 1)
    assert len(rejected) == 2 and "subprocess" in rejected[1].split("[!]", 1)[0]
    assert "[!] demo: script tools/new.py (node type Owner): not trusted" in scripts
    assert "devgraph config scripts trust demo" in scripts
    assert "[!] demo: a.ini: last index kept its previous graph: timeout" in scripts
    assert "[!] sandbox: the script sandbox needs Podman" in scripts
    assert result.exit_code == 1    # a rejected script can never run: a failure


def _doctor_with_image(tmp_path, state):
    settings = _settings(tmp_path)
    root = tmp_path / "repo"
    (root / "tools").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / "tools" / "new.py").write_text("def derive(ctx):\n    return []\n")
    (root / "devgraph.schema.yaml").write_text(SCHEMA.replace("tools/bad.py", "tools/new.py"))
    registry = RepoRegistry(settings.registry_db_path)
    registry.add_repo(root, repo_id="demo")
    registry.close()

    def image_state(podman):
        if isinstance(state, Exception):
            raise state
        return state

    with patch.object(settings_module, "get_settings", return_value=settings), \
         patch.object(sandbox_runner, "unavailable_reason", return_value=None), \
         patch("devgraph.cli.main.resolve_podman", return_value="podman"), \
         patch.object(sandbox_runner, "image_state", image_state):
        out, _result = _doctor_args(tmp_path, _Engine, None, [])
    return out.split("Scripts", 1)[1].split("Schema drift", 1)[0]


@pytest.mark.parametrize("state, line", [
    ("missing", "[!] sandbox: sandbox image localhost/devgraph-sandbox:2 is missing; it is rebuilt when a script next "
                "runs, or run `devgraph config scripts build-image`"),
    ("stale", "[!] sandbox: sandbox image localhost/devgraph-sandbox:2 is stale (built from another DevGraph "
              "version's sandbox); it is rebuilt"),
    ("current", "sandbox: Podman available; sandbox image current"),
    (sandbox_runner.SandboxUnavailable("could not inspect the sandbox image x: machine down"),
     "[!] sandbox: Podman available, but could not inspect the sandbox image x: machine down"),
])
def test_doctor_reports_missing_and_stale_sandbox_image(tmp_path, state, line):
    scripts = " ".join(_doctor_with_image(tmp_path, state).split())
    assert line in scripts
