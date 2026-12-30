"""Back up and migrate existing local CUR databases while the app is stopped."""

import argparse
import sqlite3
from contextlib import closing, nullcontext
from pathlib import Path
from types import SimpleNamespace

from artorias_device.cur.migration import migrate
from artorias_device.cur.queue import DeviceQueue
from artorias_device.workspace.migration import migrate_workspace_journal
from artorias_runtime.scheduler.ownership import sqlite_scheduler_owner


def backup_database(source, target):
    with closing(sqlite3.connect(source.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as original:
        with closing(sqlite3.connect(target)) as backup:
            original.backup(backup)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", required=True, type=Path)
    parser.add_argument("--main", type=Path)
    parser.add_argument("--workspace", type=Path, help="Optional destination for the local device workspace journal")
    parser.add_argument("--backup", required=True, type=Path, help="New private backup directory")
    args = parser.parse_args()
    if args.workspace and not args.main:
        parser.error("--workspace requires --main")
    if args.main:
        args.main = args.main.resolve(strict=True)
    if args.workspace and args.workspace.resolve() in (args.main, args.device.resolve()):
        parser.error("--workspace must be distinct from --device and --main")
    owner = sqlite_scheduler_owner(SimpleNamespace(path=args.main)) if args.main else nullcontext()
    with owner:
        args.backup.mkdir(mode=0o700, parents=True, exist_ok=False)
        for name, path in (("cur.sqlite", args.device), ("app.sqlite", args.main), ("workspace.sqlite", args.workspace)):
            if path and (name == "app.sqlite" or path.exists()):
                backup_database(path, args.backup / name)
        if not args.device.exists():
            DeviceQueue(args.device)
        migrate(args.device, args.main)
        if args.workspace:
            migrate_workspace_journal(args.main, args.workspace)
    print("CUR migration complete. SQLite backups:", args.backup)


if __name__ == "__main__":
    main()
