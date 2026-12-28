from pathlib import Path
import os
import re
import subprocess
import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(os.name != 'nt', reason='Windows entry point')
def test_cc_entry_keeps_failure_diagnostic_and_child_exit_code(tmp_path):
    cc = tmp_path / 'cc with spaces'
    project = cc / 'project_files' / 'subtitle_pipeline'
    project.mkdir(parents=True)
    child = project / 'start_web.bat'
    child.write_text('@echo off\r\necho CHILD_LAUNCH_FAILED\r\nexit /b 7\r\n', encoding='ascii')
    (project / 'stop_web.bat').write_text('@echo off\r\nexit /b 0\r\n', encoding='ascii')
    setup = subprocess.run(['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass',
                            '-File', str(ROOT/'tools/setup_cc_layout.ps1'),
                            '-CcRoot', str(cc), '-ProjectRoot', str(project)],
                           capture_output=True, timeout=20)
    assert setup.returncode == 0, setup.stderr.decode('utf-8', errors='replace')
    environment = {**os.environ, 'SUBTITLE_LAUNCH_NO_PAUSE':'1'}
    result = subprocess.run(['cmd.exe', '/d', '/c', 'call', str(cc/'start_workbench.bat')],
                            capture_output=True, env=environment, timeout=10)
    assert result.returncode == 7
    assert b'CHILD_LAUNCH_FAILED' in result.stdout
    assert b'Workbench did not start' in result.stdout
    script = (cc/'start_workbench.bat').read_text(encoding='ascii')
    assert 'SUBTITLE_LAUNCH_NO_PAUSE' in script and 'pause' in script
    assert 'set "SUBTITLE_MAX_JOB_DISK_BYTES=' not in script
    assert 'set "SUBTITLE_TASK_ROOT=' not in script and '.runtime\\tmp' in script
    child.write_text('@echo off\r\nexit /b 0\r\n', encoding='ascii')
    good = subprocess.run(['cmd.exe', '/d', '/c', 'call', str(cc/'start_workbench.bat')],
                          capture_output=True, env=environment, timeout=10)
    assert good.returncode == 0
    assert b'Workbench did not start' not in good.stdout
    child.unlink()
    missing = subprocess.run(['cmd.exe', '/d', '/c', 'call', str(cc/'start_workbench.bat')],
                             capture_output=True, env=environment, timeout=10)
    assert missing.returncode == 1 and b'Workbench did not start' in missing.stdout


def test_windows_ci_runs_static_checks_and_full_isolated_pytest():
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(
        encoding="utf-8"
    )

    assert "windows-latest" in workflow
    assert "node --check web/static/app.js" in workflow
    assert "compileall" in workflow
    assert "git diff --check" in workflow
    assert "pytest -q" in workflow
    assert "PYTHONPATH" in workflow


def test_cc_layout_repair_script_is_safe_and_reproducible():
    script = (ROOT / "tools" / "setup_cc_layout.ps1").read_text(encoding="utf-8")

    assert "[ValidateScript" in script
    assert "project_files" in script
    assert "start_workbench.bat" in script
    assert "stop_workbench.bat" in script
    assert "downloads" in script
    assert "New-Item" in script and "Junction" in script
    assert "Remove-Item -Recurse" not in script
    assert "Resolve-Path" in script


def test_job_storage_helpers_are_split_from_the_job_orchestrator():
    storage = (ROOT / "web" / "job_storage.py").read_text(encoding="utf-8")
    jobs = (ROOT / "web" / "jobs.py").read_text(encoding="utf-8")

    assert "def atomic_json" in storage
    assert "def now" in storage
    assert "def parse_activity_timestamp" in storage
    assert "from web.job_storage import" in jobs
    assert "def atomic_json" not in jobs


def test_current_context_and_handoff_are_compact_and_not_stale():
    context = (ROOT / "docs" / "CODEX_CONTEXT.md").read_text(encoding="utf-8")
    handoff = ROOT / "docs" / "HANDOFF_NEXT_WINDOW.md"
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    ux_contract = (ROOT / "docs" / "tasks" / "UXC-contract.md").read_text(
        encoding="utf-8"
    )

    # Bind the declared release to its receipt without pinning an old release
    # or a calendar day in a test that should survive the next upgrade.
    assert re.search(r'运行代码仍为 \*\*q(\d+)\*\*。\x60q\1/installation-receipt\.json\x60', context)
    assert "q24 翻译重试、记忆和源定位" in context
    assert handoff.read_text(encoding="utf-8") == context
    archive=(ROOT/'docs/archive/Q24_BEFORE_20261021_CODEX_CONTEXT.md').read_text(encoding='utf-8')
    for release in range(14,24):
        assert f'q{release}/installation-receipt.json' in archive or f'q{release}安装收据' in archive
    for policy in ('source-unknown-name-v1','contextual-ordinary-v1','exact-cue-v1',
                   'legacy-batch-substring-v1','付费冻结proof','不清风险/不写TM/Gold'):
        assert policy in context
    assert "713 passed" not in context
    assert "用户钦定不换模型" not in context
    assert handoff.stat().st_size < 50_000
    assert (ROOT / "docs" / "archive" / "HANDOFF_HISTORY_TO_20260911.md").is_file()
    assert "归档" in agents
    assert "按日期/轮次追加，保留历史" not in agents
    assert "新任务不再生成 waiting_capcut" in ux_contract
