"""Import a copied legacy memory JSON into an isolated reliable SQLite store.

Run from the Taki_Shiina_Bot directory. DATA_ENC_KEY is read from the existing
environment and never printed; the source file is opened read-only.
"""
import argparse
import json
from pathlib import Path
import sys

_PACKAGE_DIR = str(Path(__file__).resolve().parents[1])
if _PACKAGE_DIR not in sys.path:
    sys.path.insert(0, _PACKAGE_DIR)

from core.secure_storage import load_encryption_config
from services.memory.legacy_migration import migrate_file


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True)
    parser.add_argument("--destination", required=True)
    parser.add_argument("--allow-unverified", action="store_true", help="经用户授权，将未核验的旧记忆以 0.6 权重提供给模型")
    args = parser.parse_args()
    report = migrate_file(args.source, args.destination, load_encryption_config().key, allow_unverified=args.allow_unverified)
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
