"""Path rules and receipt checks for files delivered by CUR."""
import hashlib
from pathlib import PurePosixPath
import re


def workspace_path(path):
    if (not path or path.startswith('/') or ':' in path or '\\' in path
            or any(ord(character) < 32 or ord(character) == 127 for character in path)
            or any(part in ('', '.', '..') for part in path.split('/'))):
        raise ValueError('Use a nonempty workspace-relative file path')
    return path


def normalize_capture_path(path, workspace_root=None):
    if (not path or ':' in path or '\\' in path or path.startswith('~')
            or any(ord(character) < 32 or ord(character) == 127 for character in path)
            or '..' in path.split('/')):
        raise ValueError('Use a workspace-relative path without parent traversal')
    normalized = PurePosixPath(path)
    if normalized.is_absolute():
        if not workspace_root:
            raise ValueError('This workspace requires a relative capture path')
        try:
            normalized = normalized.relative_to(PurePosixPath(workspace_root))
        except ValueError:
            raise ValueError('Capture destination is outside the bound workspace') from None
    return workspace_path(normalized.as_posix())


def screenshot_directory(delegation_id):
    directory = hashlib.sha256(delegation_id.encode()).hexdigest()[:24]
    return f'.artorias/cur/{directory}'


def screenshot_path(job, action, seq, *, workspace_root=None):
    if action.path is not None:
        path = normalize_capture_path(action.path, workspace_root)
    else:
        filename = workspace_path(action.filename or f'screenshot-{seq}.png')
        if '/' in filename:
            raise ValueError('filename must be a basename')
        path = f'{screenshot_directory(job.delegation_id)}/{filename}'
    if PurePosixPath(path).suffix.lower() != '.png':
        raise ValueError('Screenshot destination must have a .png extension')
    return path


_SCREENSHOT = re.compile(r'截图|截屏|屏幕快照|screenshots?|screen[ -]capture', re.I)
_DELIVER = re.compile(r'生成|保存|存为|写入|发布|交付|产出|附件|落盘|\bsave\b|\bdeliver\b|\bpublish\b|\battach\b|\bexport\b', re.I)
_PNG_PATH = re.compile(r'(?<![A-Za-z0-9_.-])/?(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.png(?![A-Za-z0-9_.-])', re.I)
_QUOTED_PNG = re.compile(r'[`"“]([^`"”\r\n]+\.png)[`"”]', re.I)
_WORKSPACE_ROOT = re.compile(r'工作区根目录|workspace root|root of the workspace', re.I)


def required_screenshots(request, *claims):
    """Recognize explicit screenshot delivery clauses in free-form goals."""
    for text in (request.goal, *request.success_criteria, *claims):
        for clause in re.split(r'[。；;\n]|[.!?](?:\s|$)', text):
            if not (_SCREENSHOT.search(clause) and _DELIVER.search(clause)):
                continue
            if re.search(r'无需保存|不(?:要|得|用|应)?(?:执行)?(?:保存|发布|导出)|\b(?:do not|don\x27t|without)\s+(?:save|publish|export|deliver|attach)', clause, re.I):
                continue
            quoted = tuple(_QUOTED_PNG.findall(clause))
            paths = tuple(dict.fromkeys(quoted or _PNG_PATH.findall(clause)))
            if paths:
                if _WORKSPACE_ROOT.search(clause):
                    paths = tuple(f'./{path}' if '/' not in path else path for path in paths)
                return paths
            return ('screenshot',)
    return ()


def missing_screenshots(request, published, *claims, workspace_root=None):
    paths = {item["path"] for item in published if item["action"] == "capture"}
    names = {PurePosixPath(path).name for path in paths}
    required = required_screenshots(request, *claims)
    missing = []
    for name in required:
        if name == 'screenshot' and paths:
            continue
        if '/' not in name:
            if name not in names:
                missing.append(name)
            continue
        try:
            path = normalize_capture_path(name, workspace_root)
        except ValueError:
            missing.append(name)
        else:
            if path not in paths:
                missing.append(path)
    return missing
