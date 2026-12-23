"""Back up and migrate existing local CUR databases while the app is stopped."""

import argparse
import sqlite3
from pathlib import Path

from artorias_device.cur.migration import migrate


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", required=True, type=Path)
    parser.add_argument("--main", type=Path)
    parser.add_argument("--backup", required=True, type=Path, help="New private backup directory")
    args = parser.parse_args()
    args.backup.mkdir(mode=0o700, parents=True, exist_ok=False)
    for name, path in (("cur.sqlite", args.device), ("app.sqlite", args.main)):
        if path:
            source = sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True)
            copy = sqlite3.connect(args.backup / name)
            try:
                source.backup(copy)
            finally:
                source.close()
                copy.close()
    migrate(args.device, args.main)
    print("CUR migration complete. SQLite backups:", args.backup)


if __name__ == "__main__":
    main()
