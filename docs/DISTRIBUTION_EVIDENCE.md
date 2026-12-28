# Distribution evidence and dependency boundary — 2026-09-30

This document records local engineering controls. It does not grant rights to
artwork, establish that a new public release exists, or claim a GPU runtime was
installed or tested.

## Asset rights (F08)

`ASSET-RIGHTS.json` inventories 13 tracked images: the public demo screenshot,
the favicon, two Phoebe images, the legacy sprite sheet, four pet sheets and
four thumbnails. Every entry binds the exact image bytes to SHA-256. The local
Git trace and existing notices establish inclusion in the application, but no
asset-specific author, source, or redistribution license was found. All 13
entries therefore remain `unverified`; absent fields are null, not inferred
from a filename, a game character name, or lack of private metadata.

The source package builder invokes the gate **from the archived committed
HEAD**, before producing a ZIP or package manifest. The portable builder uses
that same staged source and carries `ASSET-RIGHTS.json` and `licenses/` into its
runtime package. Both future public package paths fail while an included image
has unresolved rights. Local application images are neither deleted nor changed.

The gate also rejects unregistered images, changed image/evidence hashes,
missing license evidence, duplicate paths, traversal and reparse points. A
`documented` entry must include the author/rightsholder, original source,
license, human review record and a packaged SHA-bound redistribution license
record under `licenses/assets/`. This verifies the presence and binding of the
record; the maintainer must still verify its authenticity, scope and attribution.
A passing gate is not proof that the declared author owns the rights.

Before a future public release, the user/rightsholder must provide suitable
public redistribution evidence for each retained asset, or the publisher must
replace/exclude the unsupported images and update their UI references. No
private correspondence or personal data should be committed as evidence.
Historical released packages and repository history are unchanged by this gate.

## Separate dependency environments (F11)

- `requirements.txt` is the source base, backed by `tools/base_requirements.lock`.
- `web_requirements.txt` retains the existing portable/web hash lock unchanged.
- `dev_requirements.txt` is backed by `tools/dev_requirements.lock`; only tests
  require pytest/httpx2. Normal CI does not install Whisper or CUDA.
- `whisper_requirements.txt` is backed by `tools/whisper_requirements.lock`,
  targeting Windows x64 Python 3.11, with binary artifacts only.
- `tools/build_requirements.lock` pins setuptools and wheel for the legacy
  pysrt source package. Its build uses the installed reviewed builders, rather
  than downloading unpinned packages into a separate build environment.

The existing `.venv` distribution versions were constrained during resolution;
the source constraints are retained in `tools/source_environment_constraints.txt`.
The GPU chain remains `faster-whisper==1.2.1`, `ctranslate2==4.5.0`, and
`setuptools==80.10.2`. Transitive versions remain the observed source environment
versions. `wheel==0.45.1` is an explicitly pinned build-only helper, not a GPU
runtime change. No dependency was installed into the real environment.

Source/development installation, in a suitable fresh Python 3.11 environment:

```powershell
python -m pip install --require-hashes --only-binary=:all: -r tools/build_requirements.lock
python -m pip install --require-hashes --no-build-isolation --no-deps -r requirements.txt
python -m pip install --require-hashes --only-binary=:all: -r web_requirements.txt -r dev_requirements.txt
```

The pysrt sdist is the explicit legacy exception; its source archive is hash
locked. Whisper installation adds `--require-hashes --only-binary=:all:` in
both pip and uv branches. It fails when a compatible wheel is unavailable,
instead of substituting a newer ctranslate2 or compiling another GPU chain.
The portable Python 3.13 Core package remains separate and does not bundle
Whisper, CUDA or model weights. Actual CUDA compatibility and installation on
other Python/platform versions have not been revalidated.

Locks were resolved against the official [PyPI index](https://pypi.org/simple/)
with generated SHA-256 artifact hashes. Inputs and constraints are committed
files; a typical refresh command is:

```powershell
uv pip compile tools/whisper_requirements.in --python-version 3.11 --python-platform x86_64-pc-windows-msvc --default-index https://pypi.org/simple --constraint tools/source_environment_constraints.txt --only-binary=:all: --generate-hashes -o tools/whisper_requirements.lock
```

Relevant primary metadata: [faster-whisper 1.2.1](https://pypi.org/pypi/faster-whisper/1.2.1/json),
[ctranslate2 4.5.0](https://pypi.org/pypi/ctranslate2/4.5.0/json),
[setuptools 80.10.2](https://pypi.org/pypi/setuptools/80.10.2/json).
Hash locking improves reproducibility and detects artifact substitution; it is
not a vulnerability audit or a guarantee that all pinned versions are safe.

## GitHub CI

The existing Action major versions are pinned to official release commits:

| Action | Release | Official commit |
|---|---|---|
| checkout | v4.2.2 | [11bd71901bbe5b1630ceea73d27597364c9af683](https://github.com/actions/checkout/commit/11bd71901bbe5b1630ceea73d27597364c9af683) |
| setup-python | v5.6.0 | [a26af69be951a213d495a4c3e4e4022e16d87065](https://github.com/actions/setup-python/commit/a26af69be951a213d495a4c3e4e4022e16d87065) |
| setup-node | v4.4.0 | [49933ea5288caeca8642d1e84afbd3f7d6820020](https://github.com/actions/setup-node/commit/49933ea5288caeca8642d1e84afbd3f7d6820020) |

The official release pages were followed to their full commit URLs; these are
version pins rather than a claim that the latest Action release was adopted.
GitHub recommends full commit SHAs and minimal token privileges in its
[secure use reference](https://docs.github.com/en/actions/reference/security/secure-use).
CI now declares `contents: read`, disables persisted checkout credentials,
installs reviewed hash locks, removes automatic pip upgrades and keeps pytest's
temporary directory inside the CI checkout. No workflow was dispatched and no
public release was created during this work.

## Verification evidence

The isolated copy has its own `.git`; pytest clears `PYTHONPATH`, disables pyc
writes and uses an internal basetemp. Synthetic tests exercise the actual
PowerShell evidence gate for a documented fixture and multiple rejection cases,
as well as the package integrations, GPU pins and CI settings.

Local evidence lives under `.distribution-evidence/`: resolution logs, the
official-index Whisper lock comparison, dependency dry-run plan and pytest logs.
The dry-run resolved all 25 Whisper packages without installation; its output
says `Would download`/`Would install`, so it does not claim wheel payloads were
downloaded or GPU inference was performed. The first pytest attempt could not
load the read-only dependency directory in the filesystem sandbox. An approved
run then exposed output-decoding and missing fixture-metadata issues in the
review harness; these were corrected before the final run.

Final local verification: `tests-final.log` records **32 passed in 13.34s**
across distribution boundaries, portable release and release metadata tests.
All three edited PowerShell scripts have zero parser errors. The official-index
Whisper re-resolution has exactly matching package versions and artifact hash
sets. GitHub-hosted CI, a new release ZIP, CUDA inference and proof of the
unverified artwork permissions remain outside these verification results.
