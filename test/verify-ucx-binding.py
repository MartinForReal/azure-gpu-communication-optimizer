"""CPU-only Linux check: python3 -B test/verify-ucx-binding.py bin/agent

Use a clean image with libucp.so.0 and no installed ucx.conf. No UCP context,
device initialization, endpoints or traffic.
This verifies environment parsing only, not a NIXL backend/version, transfer
or throughput. NIXL source: e72c52c7 and cf2461e0 pass NULL; 957c3eb adds NIXL.
https://github.com/ai-dynamo/nixl/commit/957c3eb838ad6a5aa682e8b1d221c2073e99dbc5

Primary UCX references (v1.16.0): public ABI and print flags, prefix construction
and printed key, then application of global before scoped variables:
https://github.com/openucx/ucx/blob/v1.16.0/src/ucp/api/ucp.h#L1795-L1893
https://github.com/openucx/ucx/blob/v1.16.0/src/ucs/config/types.h#L78-L88
https://github.com/openucx/ucx/blob/v1.16.0/src/ucp/core/ucp_context.c#L545-L698
https://github.com/openucx/ucx/blob/v1.16.0/src/ucs/config/parser.c#L1383-L1448
"""

import ctypes as C
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
from tempfile import TemporaryDirectory


GLOBAL, SCOPED = 'mlx5_ib3:1', 'mlx5_ib7:1'
# Disable UCX's optional local monitoring socket even at library load.
# https://github.com/openucx/ucx/blob/v1.16.0/src/ucs/vfs/fuse/vfs_fuse.c#L483-L489
BASE_ENV = {'LC_ALL': 'C', 'UCX_VFS_ENABLE': 'n'}
CASES = (
    ('clean defaults', {}, ('all', 'all')),
    ('NIXL_UCX_NET_DEVICES only', {'NIXL_UCX_NET_DEVICES': SCOPED}, ('all', SCOPED)),
    ('UCX_NET_DEVICES only (global fallback)', {'UCX_NET_DEVICES': GLOBAL}, (GLOBAL, GLOBAL)),
    ('both distinct', {'UCX_NET_DEVICES': GLOBAL, 'NIXL_UCX_NET_DEVICES': SCOPED}, (GLOBAL, SCOPED)),
)
SONAME = rb'libucp\.so\.0(?:\.[0-9]+)*'
VERSION = rb'[0-9]+\.[0-9]+\.[0-9]+'
VALUES = tuple(value.encode('ascii') for value in ('all', GLOBAL, SCOPED))
RESULT = re.compile(rb'(' + VERSION + rb'\t' + SONAME + rb'\t[0-9a-f]{64})\t([^\n]+)\n')


def bind(lib, name, result, *args):
    function = getattr(lib, name)
    function.restype, function.argtypes = result, args
    return function


def mapped_library(function):
    # CDLL._name is only the requested soname. Find the file backing the symbol.
    address = C.cast(function, C.c_void_p).value
    with open('/proc/self/maps', 'rb') as maps:
        for line in maps:
            span, perms, _, dev, inode, *paths = line.rstrip(b'\n').split(None, 5)
            start, end = (int(bound, 16) for bound in span.split(b'-'))
            if not start <= address < end:
                continue
            path = paths[0] if paths else b''
            name = os.path.basename(path)
            if b'x' not in perms or not path.startswith(b'/') or not re.fullmatch(SONAME, name):
                break
            with open(path, 'rb') as library:
                info = os.fstat(library.fileno())
                device = tuple(int(part, 16) for part in dev.split(b':'))
                if (os.major(info.st_dev), os.minor(info.st_dev)) != device or info.st_ino != int(inode):
                    break
                return name, hashlib.sha256(library.read()).hexdigest().encode('ascii')
    raise RuntimeError('cannot identify the mapped libucp.so.0')


def probe(prefix):
    # Called only in the clean child. Keep the native dump in memory, off stdio.
    if not any(os.environ == {**BASE_ENV, **env} for _, env, _ in CASES):
        raise RuntimeError('unexpected probe environment')
    p, s = C.c_void_p, C.c_char_p
    ucp, libc = C.CDLL('libucp.so.0'), C.CDLL(None)
    # ucs_status_t is a packed signed enum (ucs/type/status.h).
    read = bind(ucp, 'ucp_config_read', C.c_int8, s, s, C.POINTER(p))
    dump = bind(ucp, 'ucp_config_print', None, p, p, s, C.c_uint)
    release = bind(ucp, 'ucp_config_release', None, p)
    get_version = bind(ucp, 'ucp_get_version_string', s)
    memstream = bind(libc, 'open_memstream', p, C.POINTER(p), C.POINTER(C.c_size_t))
    fclose = bind(libc, 'fclose', C.c_int, p)
    free = bind(libc, 'free', None, p)

    version = get_version()
    if not version or not re.fullmatch(VERSION, version):
        raise RuntimeError('unknown UCP version')
    identity = mapped_library(read)
    config, buf, size = p(), p(), C.c_size_t()
    if read(prefix, None, C.byref(config)) != 0 or not config:
        raise RuntimeError('ucp_config_read failed')
    try:
        stream = memstream(C.byref(buf), C.byref(size))
        if not stream:
            raise RuntimeError('open_memstream failed')
        try:
            # UCS_CONFIG_PRINT_CONFIG; both prefixes print the canonical UCX_ key.
            dump(config, stream, None, 1)
        finally:
            status = fclose(stream)
        if status != 0 or not buf:
            raise RuntimeError('native config capture failed')
        rows = re.findall(rb'^UCX_NET_DEVICES=([^\n]*)$', C.string_at(buf, size.value), re.M)
        if len(rows) != 1 or rows[0] not in VALUES:
            raise RuntimeError('missing, duplicate or unexpected NET_DEVICES value')
        sys.stdout.buffer.write(b'\t'.join((version, *identity, rows[0])) + b'\n')
    finally:
        free(buf)
        release(config)


def planned_settings(agent):
    """Feed real AGCO NRI decisions on synthetic devices to the UCX parser."""
    reporting = runpy.run_path(str(Path(__file__).with_name('verify-reporting.py')))
    with TemporaryDirectory() as folder:
        root = Path(folder)
        reporting['fixture'](root)
        args = [agent, '--plan', '--sku', reporting['SKU'], '--sysfs', root / 'sys',
                '--gpu-proc', root / 'proc', '--state', root / 'state', '--inference', '--allow-ucx']
        answers = {}
        for mode, minor, verbs in [('ucx', 3, 6), ('nixl', 7, 2)]:
            dev = root / f'sys/bus/pci/devices/010{minor + 1}:00:00.0/infiniband_verbs/uverbs{verbs}'
            dev.mkdir(parents=True)
            (dev / 'dev').write_text(f'231:{verbs}')
            prefix = 'gpu-topology.aks.azure.com/'
            pod = dict(namespace='test', annotations={prefix + 'inject': 'true', prefix + 'inference': mode})
            devices = [dict(path=f'/dev/nvidia{minor}', type='c', major=195, minor=minor),
                       dict(path=f'/dev/infiniband/uverbs{verbs}', type='c', major=231, minor=verbs)]
            request = dict(pod=pod, container=dict(linux=dict(devices=devices)))
            command = subprocess.run(args, input=json.dumps(request), text=True, capture_output=True, timeout=10)
            if command.returncode or command.stderr:
                raise RuntimeError('could not obtain an AGCO inference plan')
            decision = json.loads(command.stdout)
            if decision['decision'] != 'requested':
                raise RuntimeError('expected an opt-in AGCO plan')
            entry, = decision['adjustment']['env']
            answers[mode] = {entry['key']: entry['value']}
        return answers


def check(agent):
    if sys.platform != 'linux' or os.path.lexists('/ucx.conf'):
        raise RuntimeError('requires Linux with no /ucx.conf in the probe working directory')
    settings = planned_settings(agent)
    if settings != {'nixl': CASES[1][1], 'ucx': CASES[2][1]}:
        raise RuntimeError('AGCO did not select the expected scope and port')
    identity, results = None, []
    inputs = ({}, settings['nixl'], settings['ucx'], settings['nixl'] | settings['ucx'])
    for (case, _, expected), env in zip(CASES, inputs, strict=True):
        for prefix, want in zip(('NULL', 'NIXL'), expected, strict=True):
            child = subprocess.run(
                [sys.executable, '-I', '-B', '-S', str(Path(__file__).resolve()), '--probe', prefix],
                env={**BASE_ENV, **env}, cwd='/', stdin=subprocess.DEVNULL,
                capture_output=True, timeout=10,
            )
            match = RESULT.fullmatch(child.stdout)
            if child.returncode or child.stderr or not match:
                raise RuntimeError(f'{case} / {prefix}: no valid native result (exit {child.returncode})')
            seen, value = match.groups()
            if identity is not None and seen != identity:
                raise RuntimeError('native UCP library changed between probes')
            identity = seen
            if value != want.encode('ascii'):
                raise RuntimeError(f'{case} / {prefix}: NET_DEVICES did not equal {want}')
        results.append(f'{case}: NULL={expected[0]}, NIXL={expected[1]}')
    version, library, sha = identity.decode('ascii').split('\t')
    print(f'PASS: UCX {version}, {library} (SHA-256 {sha})')
    print('\n'.join(results))


if __name__ == '__main__':
    args = sys.argv[1:]
    if len(args) == 2 and args[0] == '--probe' and args[1] in ('NULL', 'NIXL'):
        try:
            probe(None if args[1] == 'NULL' else b'NIXL')
        except (AttributeError, OSError, RuntimeError, ValueError):
            sys.exit(1)  # Do not expose native or loader diagnostics.
    elif len(args) == 1 and not args[0].startswith('-'):
        try:
            check(Path(args[0]).resolve(strict=True))
        except RuntimeError as error:
            sys.exit(f'FAIL: {error}')
        except (KeyError, ValueError, TypeError, OSError, subprocess.SubprocessError):
            sys.exit('FAIL: could not run the isolated native probe')
    else:
        sys.exit('Usage: python3 -B test/verify-ucx-binding.py bin/agent')
