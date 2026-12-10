"""Usability diagnostics must survive broken dependencies and never write owner state."""
import builtins
import json
from pathlib import Path
import subprocess
import sys

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import devkit_doctor
from test_phase2_code_intel import _make_cfg


@pytest.mark.parametrize('mode', ['missing', 'old_python', 'broken_import'])
def test_doctor_bad_environment_has_report_and_remediation(tmp_path, monkeypatch, mode):
    cfg = _make_cfg(tmp_path)
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in cfg.data_dir.iterdir()}
    if mode == 'missing':
        def missing(name):
            raise devkit_doctor.metadata.PackageNotFoundError(name)
        monkeypatch.setattr(devkit_doctor.metadata, 'version', missing)
    elif mode == 'old_python':
        monkeypatch.setattr(devkit_doctor.sys, 'version_info', (3, 10, 0))
    else:
        original = builtins.__import__
        def broken(name, *args, **kwargs):
            if name == 'mcp.server':
                raise ImportError('damaged SDK')
            return original(name, *args, **kwargs)
        monkeypatch.setattr(builtins, '__import__', broken)
    monkeypatch.setattr(devkit_doctor, 'load_config', lambda: cfg)
    report = devkit_doctor.run_doctor()
    assert not report['ok'] and report['remediation']
    assert report['schemas']['remote_standard']['checked'] is False
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in cfg.data_dir.iterdir()} == before


def test_doctor_text_json_explain_acl_and_misplaced_policy(tmp_path, monkeypatch, capsys):
    cfg = _make_cfg(tmp_path)
    launcher = cfg.data_dir.parent / 'runtime.json'
    launcher.write_text(json.dumps({'exec_profile': 'read_only', 'remote_slim_tools': True,
                                     'public_url': 'secret-value-must-not-print'}))
    monkeypatch.setattr(devkit_doctor, 'load_config', lambda: cfg)
    monkeypatch.setattr(devkit_doctor, 'check_data_permissions', lambda p: {
        'permissions_checked': True, 'permissions_ok': False,
        'permission_warnings': ['Broad group Users has write/control permission.']})
    before = launcher.read_bytes(), launcher.stat().st_mtime_ns
    assert devkit_doctor.main([]) == 1
    text = capsys.readouterr().out
    assert 'permissions_checked=True' in text and 'permissions_ok=False' in text
    assert 'Broad group' in text and 'exec_profile' in text and 'remote_slim_tools' in text
    assert 'data_dir/runtime.json' in text and 'ACL' in text and 'secret-value' not in text
    assert devkit_doctor.main(['--json']) == 1
    report = json.loads(capsys.readouterr().out)
    assert report['configuration']['warnings'] and report['remediation']
    assert report['runtime_profile']['exec_profile'] == 'standard'  # launcher policy is ignored
    assert not report['runtime_profile']['remote_slim_tools_enabled']
    assert before == (launcher.read_bytes(), launcher.stat().st_mtime_ns)


def test_doctor_import_and_cli_without_sdk(tmp_path):
    # Fresh interpreter proves module import works without SDK/server, not just a cached import.
    script = r'''
import builtins, json, sys
sys.path.insert(0, sys.argv[1])
original = builtins.__import__
def blocked(name, *a, **kw):
    if name == 'mcp' or name.startswith('mcp.') or name == 'server':
        raise ModuleNotFoundError('SDK unavailable')
    return original(name, *a, **kw)
builtins.__import__ = blocked
import devkit_doctor
from importlib import metadata
def missing(name):
    raise metadata.PackageNotFoundError(name)
devkit_doctor.metadata.version = missing
raise SystemExit(devkit_doctor.main(sys.argv[2:]))
'''
    import os
    env = {**os.environ, 'GEMINI_TASK_DATA_DIR': str(tmp_path / 'absent'),
           'GEMINI_TASK_WORKSPACE_ROOT': str(tmp_path / 'workspace'), 'PYTHONDONTWRITEBYTECODE': '1'}
    for args in ([], ['--json']):
        proc = subprocess.run([sys.executable, '-B', '-c', script, str(SCRIPTS), *args],
                              env=env, capture_output=True, text=True)
        assert proc.returncode == 1, proc.stderr
        assert not proc.stderr
        if args:
            report = json.loads(proc.stdout)
            assert report['mcp_sdk']['installed'] is False and report['remediation']
        else:
            assert 'FAIL' in proc.stdout and 'uv sync' in proc.stdout
    assert not (tmp_path / 'absent').exists()
