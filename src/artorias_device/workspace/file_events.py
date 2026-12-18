"""Read-only bounded file version snapshots on the owning device."""
import os
import stat
import re
from pathlib import Path

MAX_FILES = 5000


def snapshot(root, directory, suffix):
    if not isinstance(directory,str) or not isinstance(suffix,str) or not re.fullmatch(r"\.[A-Za-z0-9]{1,16}",suffix):
        raise ValueError("Invalid file trigger parameters")
    path = Path(directory)
    if not directory or path == Path(".") or path.is_absolute() or ".." in path.parts or "\\" in directory or "\x00" in directory:
        raise ValueError("Invalid relative input directory")
    root = Path(root)
    folder = root / directory
    if root.resolve() != root or folder.resolve() != folder or not folder.is_relative_to(root):
        raise PermissionError('监听目录不能包含符号链接或越界')
    found = {}
    # Open each directory relative to a pinned descriptor, never follow symlinks.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root.anchor, flags)
    try:
        for part in (*root.parts[1:], *Path(directory).parts):
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        with os.scandir(fd) as entries:
            for i, entry in enumerate(entries):
                if i >= MAX_FILES:
                    raise ValueError('监听目录超过 5000 项')
                if entry.name.startswith('.') or Path(entry.name).suffix.lower() != suffix.lower():
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(info.st_mode):
                    continue
                path = str(Path(directory) / entry.name)
                found[path] = ':'.join(map(str, (info.st_dev, info.st_ino, info.st_size,
                                                 info.st_mtime_ns, info.st_ctime_ns)))
    finally:
        os.close(fd)
    return found
