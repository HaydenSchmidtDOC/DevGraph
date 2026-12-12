"""The worker's runtime guards, behind the static scan (#1, sandbox).

Each test also disables the scan, so it proves the runtime layer holds on its
own: a script the scan missed still cannot reach the filesystem or import.
"""

import pytest

from devgraph.sandbox import worker


@pytest.fixture
def unscanned(monkeypatch):
    monkeypatch.setattr(worker, "scan_script", lambda source: [])


def _run(body: str, ctx=None):
    return worker.answer({"source": f"def derive(ctx):\n{body}\n", "ctx": ctx or {}, "max_rows": 10})


@pytest.mark.parametrize(
    "body",
    [
        "    return {'x': open('/etc/hostname').read()}",
        "    import os\n    return {'x': os.listdir('.')}",
        "    import subprocess\n    return {}",
        "    import os.path\n    return {'x': os.path.exists('/')}",
        "    return {'x': __import__('os').getcwd()}",
        "    return {'x': eval('1')}",
    ],
)
def test_open_and_os_functions_unavailable(unscanned, body, tmp_path):
    response = _run(body)
    assert response["ok"] is False
    assert response["kind"] == "failed"


@pytest.mark.parametrize(
    "call",
    ["Path(TARGET).read_text()", "Path(TARGET).write_text('x')", "Path(TARGET).open()", "list(Path(ROOT).iterdir())",
     "Path(TARGET).exists()", "Path(TARGET).unlink()", "Path(TARGET).stat()"],
)
def test_pathlib_cannot_read_or_write(unscanned, call, tmp_path):
    target = tmp_path / "secret.txt"
    target.write_text("host secret", encoding="utf-8")
    source = (
        "from pathlib import Path\n\n"
        f"TARGET = {str(target)!r}\nROOT = {str(tmp_path)!r}\n\n"
        f"def derive(ctx):\n    return {{'x': str({call})}}\n"
    )
    response = worker.answer({"source": source, "ctx": {}, "max_rows": 10})
    assert response["ok"] is False and "AttributeError" in response["error"]
    assert target.read_text(encoding="utf-8") == "host secret"


def test_pure_path_operations_work():
    response = worker.answer({
        "source": "from pathlib import Path\nimport os.path\n\ndef derive(ctx):\n"
                  "    p = Path(ctx['file'])\n"
                  "    return {'stem': p.stem, 'parent': str(p.parent), 'joined': os.path.join('a', p.name)}\n",
        "ctx": {"file": "src/app/main.py"}, "max_rows": 10,
    })
    assert response == {"ok": True, "result": {"stem": "main", "parent": "src/app", "joined": "a/main.py"}}


def test_ctx_is_immutable():
    response = _run("    ctx['tree'] = []\n    return {}", {"tree": ["a.py"]})
    assert response["ok"] is False and "TypeError" in response["error"]
    response = _run("    ctx['tree'].append('b')\n    return {}", {"tree": ["a.py"]})
    assert response["ok"] is False and "AttributeError" in response["error"]


def test_allowed_modules_expose_no_module_objects(unscanned):
    for body in ("    import re\n    return {'x': str(re.sys)}", "    import json\n    return {'x': str(json.decoder)}"):
        response = _run(body)
        assert response["ok"] is False and "AttributeError" in response["error"]


def test_row_cap_and_plain_output_are_enforced():
    assert _run("    return [{'i': i} for i in range(11)]")["kind"] == "row_cap"
    assert _run("    return {'x': {1, 2}}")["kind"] == "invalid_output"
    assert _run("    return 5")["kind"] == "invalid_output"


def test_a_rejected_script_never_runs(tmp_path):
    marker = tmp_path / "ran"
    response = _run(f"    open({str(marker)!r}, 'w').write('x')\n    return {{}}")
    assert response["kind"] == "rejected"
    assert not marker.exists()
