"""Exercise stop_web on a disposable launcher with an unrelated sibling."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time


def test_stop_only_local_workers(tmp_path):
    script = Path(__file__).resolve().parents[1] / "stop_web.bat"
    text = script.read_text(encoding="ascii")
    assert "ParentProcessId" in text and "CreationDate" in text
    assert "SUBTITLE_LAUNCH_NO_PAUSE" in text and "exit /b %STOP_CODE%" in text
    if os.name != "nt":
        return
    root = tmp_path / "app space"
    web = root / "web"
    web.mkdir(parents=True)
    shutil.copyfile(script, root / script.name)
    (web / "__init__.py").touch()
    (web / "launcher.py").write_text(
        "import subprocess, sys, time\n"
        "from pathlib import Path\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(70)'])\n"
        "Path('worker').write_text(str(p.pid))\n"
        "time.sleep(70)\n", encoding="ascii"
    )
    env = dict(os.environ, SUBTITLE_LAUNCH_NO_PAUSE="1", PYTHONPATH="")
    launcher = subprocess.Popen(
        [sys.executable, "-m", "web.launcher", "--project-root", str(root) + "\\."],
        cwd=root, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(70)"]) as other:
        try:
            for _ in range(200):
                if (root / "worker").is_file() and (root / "worker").stat().st_size:
                    break
                time.sleep(.05)
            pid = int((root / "worker").read_text())
            command = ["cmd.exe", "/d", "/c", "call", str(root / script.name)]
            result = subprocess.run(command, env=env, capture_output=True, timeout=30)
            assert result.returncode == 0
            launcher.wait(timeout=5)
            assert b"Stopped PID " + str(pid).encode() in result.stdout
            assert other.poll() is None
        finally:
            other.kill()
            if launcher.poll() is None:
                launcher.kill()
            launcher.wait(timeout=5)
