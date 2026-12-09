"""Native macOS folder dialog, exposed to the web UI as a device capability.

The web UI only needs an absolute path so the server can register/authorize the
workspace root. Browsers cannot return a real filesystem path from a directory
picker (`showDirectoryPicker` yields an opaque handle), so this small native
bridge uses the macOS Standard Additions folder chooser through `osascript`.
"""
import logging
from pathlib import Path
import subprocess
from threading import Lock

from artorias_shared.workspace import ConnectorUnavailable

_dialog_lock = Lock()
logger = logging.getLogger(__name__)
_SCRIPT = """
use scripting additions

on run
    try
        set selectedFolder to choose folder with prompt "选择本地工作空间"
        return POSIX path of selectedFolder
    on error number -128
        return ""
    end try
end run
"""


def pick_folder():
    if not _dialog_lock.acquire(blocking=False):
        raise ValueError("文件夹选择窗口已打开")
    try:
        result = subprocess.run(
            ["/usr/bin/osascript", "-e", _SCRIPT],
            capture_output=True, text=True, check=True, timeout=300,
        )
        selected = result.stdout.removesuffix('\n')
        return str(Path(selected).resolve(strict=True)) if selected else None
    except subprocess.TimeoutExpired as error:
        raise ConnectorUnavailable('选择文件夹已超时，请重新浏览或输入本机路径。') from error
    except (OSError, subprocess.CalledProcessError) as error:
        logger.warning('macOS folder chooser failed: %s', getattr(error, 'stderr', None) or error)
        raise ConnectorUnavailable('macOS 文件夹选择器不可用，请输入本机文件夹路径。') from error
    finally:
        _dialog_lock.release()
