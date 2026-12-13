"""`devgraph config scripts list|trust|untrust` and `config validate` on scripts (#1, sandbox)."""

import textwrap

import pytest

from devgraph.cli import main as cli_main
from devgraph.cli.main import app
from devgraph.config import settings as settings_module
from devgraph.config.script_trust import script_sha256
from devgraph.registry.store import RepoRegistry
from tests.cli import test_config_tools_cli as base
from tests.cli.test_config_tools_cli import flat, register

runner, settings = base.runner, base.settings

GOOD = b"def derive(ctx):\n    return []\n"
BAD = b"import os\n\ndef derive(ctx):\n    return []\n"
SCHEMA = textwrap.dedent("""\
    version: 1
    node_types:
      - label: Setting
        key: [key]
        metadata: [{name: key}]
        source: {provider: custom, script: tools/good.py, paths: ["*.ini"]}
""")


@pytest.fixture
def repo(tmp_path, settings, monkeypatch):
    monkeypatch.setattr(settings_module, "get_settings", lambda: settings)  # script_trust reads the same registry
    root = tmp_path / "repo"
    (root / "tools").mkdir(parents=True)
    (root / "tools" / "good.py").write_bytes(GOOD)
    (root / "devgraph.schema.yaml").write_text(SCHEMA)
    register(settings, root)
    return root


def approved(settings):
    registry = RepoRegistry(settings.registry_db_path)
    try:
        return registry.script_trust("demo")
    finally:
        registry.close()


def test_list_shows_each_script_and_its_trust_state(runner, repo):
    result = runner.invoke(app, ["config", "scripts", "list", "demo"])
    assert result.exit_code == 0, result.output
    assert "untrusted tools/good.py (node type Setting)" in flat(result.output)


def test_trust_shows_the_source_and_hash_then_asks_on_a_tty(runner, repo, settings, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdin_is_tty", lambda: True)
    result = runner.invoke(app, ["config", "scripts", "trust", "demo"], input="y\n")
    assert result.exit_code == 0, result.output
    out = flat(result.output)
    assert script_sha256(GOOD) in out and "def derive(ctx):" in out
    assert approved(settings) == {"tools/good.py": script_sha256(GOOD)}
    assert "trusted tools/good.py" in flat(runner.invoke(app, ["config", "scripts", "list", "demo"]).output)


def test_trust_without_a_terminal_needs_sha256(runner, repo, settings, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdin_is_tty", lambda: False)
    result = runner.invoke(app, ["config", "scripts", "trust", "demo"])
    assert result.exit_code == 1 and "no terminal to confirm on" in flat(result.output)
    assert approved(settings) == {}


def test_trust_with_a_matching_sha256_approves_without_asking(runner, repo, settings, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdin_is_tty", lambda: False)
    pin = f"tools/good.py={script_sha256(GOOD)}"
    result = runner.invoke(app, ["config", "scripts", "trust", "demo", "--sha256", pin])
    assert result.exit_code == 0, result.output
    assert approved(settings) == {"tools/good.py": script_sha256(GOOD)}


def test_a_wrong_sha256_trusts_nothing(runner, repo, settings):
    result = runner.invoke(app, ["config", "scripts", "trust", "demo", "--sha256", "tools/good.py=" + "0" * 64])
    assert result.exit_code == 1 and "does not match tools/good.py" in flat(result.output)
    assert approved(settings) == {}


def test_a_changed_script_is_untrusted_again(runner, repo, settings):
    runner.invoke(app, ["config", "scripts", "trust", "demo", "--sha256", f"tools/good.py={script_sha256(GOOD)}"])
    (repo / "tools" / "good.py").write_bytes(GOOD + b"# edited\n")
    assert "changed tools/good.py" in flat(runner.invoke(app, ["config", "scripts", "list", "demo"]).output)


def test_a_rejected_script_cannot_be_trusted_and_fails_validate(runner, repo, settings):
    (repo / "tools" / "good.py").write_bytes(BAD)
    result = runner.invoke(app, ["config", "scripts", "trust", "demo", "--sha256", f"tools/good.py={script_sha256(BAD)}"])
    assert result.exit_code == 1 and approved(settings) == {}
    assert "can't be trusted until fixed" in flat(result.output)
    result = runner.invoke(app, ["config", "validate", "--repo", str(repo)])
    assert result.exit_code == 1
    assert "rejected" in flat(result.output) and "tools/good.py" in flat(result.output)


def test_validate_warns_on_an_untrusted_script_without_failing(runner, repo):
    result = runner.invoke(app, ["config", "validate", "--repo", str(repo)])
    assert result.exit_code == 0, result.output
    assert "warning" in flat(result.output) and "tools/good.py (node type Setting): not trusted" in flat(result.output)


def test_untrust_revokes(runner, repo, settings):
    runner.invoke(app, ["config", "scripts", "trust", "demo", "--sha256", f"tools/good.py={script_sha256(GOOD)}"])
    result = runner.invoke(app, ["config", "scripts", "untrust", "demo"])
    assert result.exit_code == 0 and "Revoked trust in tools/good.py" in flat(result.output)
    assert approved(settings) == {}


def test_build_image_builds_and_names_the_sources(runner, monkeypatch):
    from devgraph.sandbox import runner as sandbox_runner

    built = []
    monkeypatch.setattr(cli_main, "resolve_podman", lambda: "podman")
    monkeypatch.setattr(sandbox_runner, "build_image", lambda podman: built.append(podman) or "0123456789abcdef")
    result = runner.invoke(app, ["config", "scripts", "build-image"])
    assert result.exit_code == 0, result.output
    assert built == ["podman"]
    assert f"Built {sandbox_runner.IMAGE} (sources 0123456789abcdef)" in flat(result.output)


def test_build_image_without_podman_or_failing_exits_1(runner, monkeypatch):
    from devgraph.sandbox import runner as sandbox_runner

    monkeypatch.setattr(cli_main, "resolve_podman", lambda: None)
    result = runner.invoke(app, ["config", "scripts", "build-image"])
    assert result.exit_code == 1 and "needs Podman" in flat(result.output)

    def fail(podman):
        raise sandbox_runner.SandboxUnavailable("could not build the sandbox image x: pull failed")

    monkeypatch.setattr(cli_main, "resolve_podman", lambda: "podman")
    monkeypatch.setattr(sandbox_runner, "build_image", fail)
    result = runner.invoke(app, ["config", "scripts", "build-image"])
    assert result.exit_code == 1 and "pull failed" in flat(result.output)
