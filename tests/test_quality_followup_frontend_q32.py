from pathlib import Path
import shutil
import subprocess


def test_quality_followup_browser_behavior():
    node=shutil.which('node')
    assert node
    result=subprocess.run([node,'--test',str(Path(__file__).with_name('quality_followup_q32.test.cjs'))],
                          capture_output=True,text=True,encoding='utf-8',timeout=30)
    assert result.returncode == 0,result.stdout+result.stderr
