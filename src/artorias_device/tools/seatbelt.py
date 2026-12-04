"""Build Seatbelt profiles for native macOS execution."""
import hashlib
import json
from pathlib import Path

SEATBELT = '/usr/bin/sandbox-exec'
DYLD_CACHE_READ_PATHS = (
    '/System/Volumes/Preboot/Cryptexes/OS/System/Library/dyld',
    '/private/preboot/Cryptexes/OS/System/Library/dyld',
    '/System/Cryptexes/OS/System/Library/dyld',
)
DYLD_ROOT_READ_RULE = '(allow file-read-data (literal "/"))'
SYSTEM_READ = ('/System/Library', '/usr/lib', '/usr/share/locale', *DYLD_CACHE_READ_PATHS)
DEVICE_READ = ('/dev/null', '/dev/urandom', '/dev/random', '/private/etc/localtime')
PROTECTED_WRITE = (r'/[.]git(/|$)', r'/[.]artorias(/|$)')
PROTECTED_PRIVATE = (r'/([.]env([.][^/]*)?|[.]ssh|[.]aws|[.]gnupg|[.]config/gh)(/|$)',)


def build_profile(read_roots, write_roots, *, executables=(), allow_exec_all=False,
                  allow_fork=False, install=False, protect_workspace=False,
                  system_read=(), device_read=(), bound_paths=()):
    pinned = {Path(path) for path in (*bound_paths, *DYLD_CACHE_READ_PATHS)}

    def policy_path(value):
        path = Path(value)
        return path if path in pinned else path.resolve()

    def rules(op, values, match='subpath'):
        paths = dict.fromkeys(policy_path(value) for value in values)
        return [f'(allow {op} ({match} {json.dumps(str(path), ensure_ascii=False)}))' for path in paths]

    readable = [*SYSTEM_READ, *(Path(path).resolve() for path in DYLD_CACHE_READ_PATHS),
                *system_read, *read_roots]
    ancestors = sorted({parent for root in [*readable, *write_roots, *executables]
                        for parent in policy_path(root).parents})
    lines = [
        '(version 1)', '(deny default)', '(allow sysctl-read)',
        *rules('file-read*', readable),
        DYLD_ROOT_READ_RULE,
        *rules('file-read*', [*DEVICE_READ, *device_read], 'literal'),
        '(allow file-write-data (literal "/dev/null"))',
        *rules('file-read-metadata', ancestors, 'literal'),
        *rules('file-write*', write_roots),
    ]
    # Shell commands need general exec for pipelines. Python lists exact executables.
    lines.extend(['(allow process-exec)'] if allow_exec_all else rules('process-exec', executables, 'literal'))
    if allow_fork:
        lines.append('(allow process-fork)')
    if install:
        lines.extend([
            '(allow network-outbound)',
            *rules('file-read*', ['/private/etc/resolv.conf', '/private/etc/hosts'], 'literal'),
            '(allow mach-lookup (global-name "com.apple.system.opendirectoryd.libinfo") (global-name "com.apple.mDNSResponder"))',
        ])
    else:
        lines.append('(deny network*)')
    if protect_workspace:
        lines.extend(f'(deny file-write* (regex #"{pattern}"))' for pattern in PROTECTED_WRITE)
        lines.extend(f'(deny file-read* file-write* (regex #"{pattern}"))' for pattern in PROTECTED_PRIVATE)
    return '\n'.join(lines)


def wrap(argv, profile, *, network='none'):
    return [SEATBELT, '-p', profile, *map(str, argv)], {
        'backend': 'seatbelt', 'enforcement': 'full',
        'profile_hash': hashlib.sha256(profile.encode()).hexdigest(), 'network': network,
    }
