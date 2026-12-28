"""Synthetic release evidence and immutable dependency boundary regressions."""
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / "tools/assert_public_asset_rights.ps1"


def _fixture(tmp_path):
    image = tmp_path / "web/static/shape.svg"
    image.parent.mkdir(parents=True)
    image.write_text('<svg xmlns="http://www.w3.org/2000/svg"><circle r="1"/></svg>')
    evidence = tmp_path / "licenses/assets/shape.txt"
    evidence.parent.mkdir(parents=True)
    evidence.write_text("Synthetic test-only evidence, authored solely for this fixture.")
    entry = {
        "path": "web/static/shape.svg", "sha256": hashlib.sha256(image.read_bytes()).hexdigest(),
        "redistribution": "documented", "author": "Synthetic test author", "source": "Test fixture",
        "license": "Synthetic test permission", "reviewed_by": "Synthetic test reviewer",
        "reviewed_on": "2026-09-30", "evidence": [{
            "purpose": "redistribution_license", "path": "licenses/assets/shape.txt",
            "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest(),
        }],
    }
    return image, evidence, entry


def _run(tmp_path, entries):
    (tmp_path / "ASSET-RIGHTS.json").write_text(json.dumps({"schema_version": 1, "assets": entries}))
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if not shell:
        pytest.skip("PowerShell is required to exercise the actual release asset gate")
    return subprocess.run([shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(GATE),
                           "-PackageRoot", str(tmp_path)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=20)


def test_synthetic_documented_asset_passes_actual_powershell_gate(tmp_path):
    _, _, entry = _fixture(tmp_path)
    result = _run(tmp_path, [entry])
    assert result.returncode == 0, result.stderr
    assert "passed for 1 image(s)" in result.stdout


@pytest.mark.parametrize("field", ["author", "source", "license", "reviewed_by", "reviewed_on"])
def test_asserting_documented_without_required_rights_record_is_rejected(tmp_path, field):
    _, _, entry = _fixture(tmp_path)
    entry[field] = None
    result = _run(tmp_path, [entry])
    assert result.returncode != 0
    assert "Redistribution evidence is incomplete" in result.stderr


def test_unverified_asset_cannot_be_silently_published(tmp_path):
    _, _, entry = _fixture(tmp_path)
    entry["redistribution"] = "unverified"
    result = _run(tmp_path, [entry])
    assert result.returncode != 0
    assert "Redistribution evidence is incomplete" in result.stderr


def test_new_image_requires_its_own_ledger_entry(tmp_path):
    image, _, entry = _fixture(tmp_path)
    image.with_name("another.svg").write_text("<svg/>")
    result = _run(tmp_path, [entry])
    assert result.returncode != 0
    assert "Unregistered image" in result.stderr


@pytest.mark.parametrize("change", ["image", "license", "missing_license", "traversal"])
def test_gate_binds_image_and_license_to_exact_local_evidence(tmp_path, change):
    image, evidence, entry = _fixture(tmp_path)
    if change == "image":
        image.write_text("<svg/>")
    elif change == "license":
        evidence.write_text("Changed evidence")
    elif change == "missing_license":
        entry["evidence"] = []
    else:
        entry["evidence"][0]["path"] = "licenses/assets/../../../outside.txt"
    result = _run(tmp_path, [entry])
    assert result.returncode != 0
    expected = {"image": "Image differs", "license": "evidence hash does not match",
                "missing_license": "license evidence is missing", "traversal": "Invalid license evidence path"}
    assert expected[change] in result.stderr


def test_current_image_inventory_has_no_invented_author_or_permission():
    manifest = json.loads((ROOT / "ASSET-RIGHTS.json").read_text())
    indexed = {entry["path"]: entry for entry in manifest["assets"]}
    assert len(indexed) == 13
    for asset in (ROOT / "web/static").rglob("*"):
        if asset.is_file() and asset.suffix in {".png", ".webp", ".jpg", ".svg"}:
            entry = indexed[asset.relative_to(ROOT).as_posix()]
            assert entry["sha256"] == hashlib.sha256(asset.read_bytes()).hexdigest()
    assert all(e["redistribution"] == "unverified" and e["author"] is None and e["license"] is None
               for e in indexed.values())


def test_source_and_portable_release_share_archived_asset_gate():
    source = (ROOT / "tools/build_github_package.ps1").read_text()
    portable = (ROOT / "tools/build_windows_portable.ps1").read_text()
    assert source.index("Expand-Archive") < source.index("& $assetGate -PackageRoot $target") < source.index("Compress-Archive")
    assert '$assetGate = Join-Path $target "tools\\assert_public_asset_rights.ps1"' in source
    assert '"ASSET-RIGHTS.json"' in source and '"licenses"' in source
    assert '"ASSET-RIGHTS.json"' in portable and '"licenses"' in portable


def _pins(filename):
    text = (ROOT / "tools" / filename).read_text()
    assert "--require-hashes" in text
    entries = re.split(r"(?m)(?=^[A-Za-z0-9_.-]+==)", text)[1:]
    assert entries
    for entry in entries:
        assert re.search(r"--hash=sha256:[a-f0-9]{64}", entry)
    return dict(re.findall(r"^([A-Za-z0-9_.-]+)==([^\s\\]+)", text, re.M))


def test_complete_locks_keep_gpu_chain_out_of_base_and_dev():
    base = _pins("base_requirements.lock")
    dev = _pins("dev_requirements.lock")
    whisper = _pins("whisper_requirements.lock")
    _pins("build_requirements.lock")
    assert "pysrt" in base and "pytest" in dev and "httpx2" in dev
    assert "faster-whisper" not in base | dev
    assert "ctranslate2" not in base | dev
    assert whisper["faster-whisper"] == "1.2.1"
    assert whisper["ctranslate2"] == "4.5.0"
    assert whisper["setuptools"] == "80.10.2"
    for name in base.keys() & whisper.keys():
        assert base[name] == whisper[name]
    for name in dev.keys() & whisper.keys():
        assert dev[name] == whisper[name]
    installer = (ROOT / "install_whisper.bat").read_text(encoding="utf-8")
    assert installer.count("--require-hashes --only-binary=:all:") == 2


def test_ci_has_immutable_official_actions_and_read_only_token():
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()
    assert "permissions:\n  contents: read" in workflow
    assert "persist-credentials: false" in workflow
    refs = re.findall(r"uses: actions/[^@]+@([^\s]+)", workflow)
    assert len(refs) == 3 and all(re.fullmatch("[a-f0-9]{40}", ref) for ref in refs)
    assert "--upgrade pip" not in workflow
    assert "whisper_requirements" not in workflow
    assert "-r dev_requirements.txt -r web_requirements.txt" in workflow
    assert "$env:GITHUB_WORKSPACE\\.pytest-isolated" in workflow
