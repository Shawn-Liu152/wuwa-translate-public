"""Inspect B8 receipts or record exactly one external no-charge confirmation."""
import argparse
import json
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pipeline.b8_reconcile import confirm_not_charged, status


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--confirm-not-charged", metavar="BATCH_OR_PREFLIGHT")
    parser.add_argument("--expected", metavar="FINGERPRINT")
    parser.add_argument("--receipt-sha256")
    opts = parser.parse_args()
    args = opts.confirm_not_charged, opts.expected, opts.receipt_sha256
    if any(v is not None for v in args) and not all(args):
        parser.error("confirmation requires target, fingerprint and receipt hash")
    try:
        view = confirm_not_charged(opts.manifest, *args) if all(args) else status(opts.manifest)
    except (ValueError, OSError, RuntimeError, TypeError, KeyError, AttributeError):
        parser.error("cannot verify B8 snapshot, lock or evidence. Check status before retrying")
    print(json.dumps(view))


if __name__ == "__main__":
    main()
