"""Offline child-process proofs: all executable fixtures are synthetic."""
import json
import subprocess
import sys
import venv

import pytest

from web import downloads


def test_download_environment_drops_python_injection_and_model_secrets(monkeypatch):
    for name in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONUSERBASE",
                 "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY"):
        monkeypatch.setenv(name, "synthetic-untrusted")
    monkeypatch.setenv("HTTPS_PROXY", "http://synthetic.invalid:1234")
    env = downloads._download_child_env()
    assert not any(name.upper().startswith("PYTHON") for name in env)
    assert not any(name.endswith("_API_KEY") for name in env)
    assert env["HTTPS_PROXY"] == "http://synthetic.invalid:1234"


@pytest.mark.parametrize("use_base_runtime", [False, True])
def test_child_uses_explicit_runtime_deps_not_cwd_or_python_environment(tmp_path, monkeypatch, use_base_runtime):
    deps = tmp_path / "trusted deps"
    deps.mkdir()
    package = deps / "yt_dlp"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "__main__.py").write_text(
        "import json, sys, os\n"
        "print(json.dumps({'origin': __file__, 'isolated': sys.flags.isolated, "
        "'argv': sys.argv[1:], 'python_env': [k for k in os.environ if k.startswith('PYTHON')]}))\n",
        encoding="utf-8",
    )
    job = tmp_path / "job"
    job.mkdir()
    injection = tmp_path / "injection"
    injection.mkdir()
    for directory in (job, injection):
        (directory / "yt_dlp.py").write_text("print('UNTRUSTED MODULE')", encoding="utf-8")
        (directory / "sitecustomize.py").write_text("print('UNTRUSTED SITE')", encoding="utf-8")
    monkeypatch.setattr(downloads, "_project_runtime_deps_dir", lambda: deps)
    monkeypatch.setenv("PYTHONPATH", str(injection))
    monkeypatch.setenv("PYTHONHOME", str(injection))
    if use_base_runtime:
        monkeypatch.setattr(downloads.sys, "executable", sys._base_executable)
    result = subprocess.run(
        downloads._download_module_command() + ["--synthetic-marker"],
        cwd=job, env=downloads._download_child_env(), capture_output=True,
        text=True, check=True, timeout=20,
    )
    output = json.loads(result.stdout)
    assert output["origin"] == str(package / "__main__.py")
    assert output["isolated"] == 1
    assert output["argv"] == ["--synthetic-marker"]
    assert output["python_env"] == []
    assert "UNTRUSTED" not in result.stdout + result.stderr


def test_no_runtime_deps_keeps_interpreter_site_layout(tmp_path, monkeypatch):
    monkeypatch.setattr(downloads, "_project_runtime_deps_dir", lambda: tmp_path / "absent")
    command = downloads._download_module_command()
    from pathlib import Path
    assert command == [sys.executable, '-I', str(Path(downloads.__file__).with_name('download_worker.py')), '']


def test_actual_venv_site_package_works_without_runtime_deps(tmp_path, monkeypatch):
    root = tmp_path / "synthetic-venv"
    venv.EnvBuilder(with_pip=False).create(root)
    python = root / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    layout = subprocess.run(
        [str(python), "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
        capture_output=True, text=True, check=True, timeout=20,
    )
    from pathlib import Path
    package = Path(layout.stdout.strip()) / "yt_dlp"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "__main__.py").write_text("print('SYNTHETIC VENV OK')", encoding="utf-8")
    (tmp_path / "yt_dlp.py").write_text("print('UNTRUSTED CWD')", encoding="utf-8")
    monkeypatch.setattr(downloads.sys, "executable", str(python))
    monkeypatch.setattr(downloads, "_project_runtime_deps_dir", lambda: tmp_path / "absent")
    result = subprocess.run(downloads._download_module_command(), cwd=tmp_path,
                            env=downloads._download_child_env(), capture_output=True,
                            text=True, check=True, timeout=20)
    assert result.stdout.strip() == "SYNTHETIC VENV OK"


def test_tool_selection_excludes_task_cwd_and_relative_path(tmp_path, monkeypatch):
    import os
    job = tmp_path / 'job'
    installed = tmp_path / 'installed'
    job.mkdir()
    installed.mkdir()
    suffix = '.exe' if os.name == 'nt' else ''
    for folder in (job, installed):
        for name in ('deno', 'ffmpeg'):
            path = folder / (name + suffix)
            path.write_bytes(b'SYNTHETIC DO NOT EXECUTE')
            path.chmod(0o755)
    monkeypatch.chdir(job)
    monkeypatch.setenv('PATH', os.pathsep.join(['.', str(job), str(installed)]))
    monkeypatch.setenv('PATHEXT', '.EXE')
    args = downloads._build_js_runtime_args(job)
    assert args == ['--no-js-runtimes', '--js-runtimes', f'deno:{installed / ("deno" + suffix)}']
    assert downloads._build_ffmpeg_args(job) == ['--ffmpeg-location', str(installed / ('ffmpeg' + suffix))]


def test_absent_tools_disable_yt_dlp_implicit_search(tmp_path, monkeypatch):
    monkeypatch.setenv('PATH', '')
    assert downloads._build_js_runtime_args(tmp_path) == ['--no-js-runtimes']
    args = downloads._build_ffmpeg_args(tmp_path)
    from pathlib import Path
    assert args[0] == '--ffmpeg-location'
    assert Path(args[1]).is_absolute()
    assert not Path(args[1]).is_relative_to(tmp_path)
