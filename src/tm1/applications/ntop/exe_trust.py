"""Admit a local nTop executable before any version or notebook command."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import ctypes as ct
from pathlib import Path, PureWindowsPath
import re
import struct
import sys
import uuid

from . import bridge

_PTR, _U32, _WSTR = ct.c_void_p, ct.c_uint32, ct.c_wchar_p
_INVALID = _PTR(-1).value
_TRUSTED_OWNERS = frozenset({
    'S-1-5-18',  # LocalSystem
    'S-1-5-32-544',  # Administrators
    'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464',  # TrustedInstaller
})


def _function(lib, name, result, *args):
    func = getattr(lib, name)
    func.restype = result
    func.argtypes = args
    return func


def _require(ok):
    if not ok:
        raise ValueError('engine_untrusted')


def _local_path(value):
    text = str(value).replace('/', '\\')
    if (not re.fullmatch(r'[A-Za-z]:\\[^:*?"<>|\x00-\x1f]+', text)
            or any(p in ('', '.', '..') or p.endswith((' ', '.')) for p in text[3:].split('\\'))
            or PureWindowsPath(text).name.casefold() != 'ntopcl.exe'):
        raise ValueError('engine_untrusted')
    return Path(text)


def _program_folders():
    if sys.platform != 'win32':
        return
    get = _function(ct.WinDLL('shell32'), 'SHGetFolderPathW', ct.c_long,
                    _PTR, ct.c_int, _PTR, _U32, _WSTR)
    for folder in (38, 42):
        path = ct.create_unicode_buffer(260)
        if get(None, folder, None, 0, path) == 0:
            yield Path(path.value)


def discover_candidates(parent_path='', *, selected=None):
    """Use only the explicit parent PATH and Windows installation folders."""
    if sys.platform != 'win32':
        return []
    if selected is not None:
        return [_local_path(selected)]
    paths = [root / 'nTopology' / product / 'ntopcl.exe' for root in _program_folders()
             for product in ('nTop', 'nTopology', 'nTop Platform')]
    for folder in parent_path.split(';'):
        if PureWindowsPath(folder).is_absolute() and not folder.startswith(('\\\\', '//')):
            try:
                paths.append(_local_path(folder.rstrip('\\/') + '\\ntopcl.exe'))
            except ValueError:
                continue
    fixed = _function(ct.WinDLL('kernel32'), 'GetDriveTypeW', _U32, _WSTR)
    return [path for path in dict.fromkeys(paths) if fixed(path.anchor) == 3 and path.is_file()]


def _trusted_acl(handle, *, root=False):
    """Reject writable objects, unknown ACE types and owners outside the system allowlist."""
    adv = ct.WinDLL('advapi32')
    free = _function(ct.WinDLL('kernel32'), 'LocalFree', _PTR, _PTR)
    security = _function(adv, 'GetSecurityInfo', _U32, _PTR, _U32, _U32, *([_PTR] * 5))
    get_ace = _function(adv, 'GetAce', _U32, _PTR, _U32, _PTR)
    sid_text = _function(adv, 'ConvertSidToStringSidW', _U32, _PTR, _PTR)

    def sid_string(sid):
        result = _WSTR()
        _require(sid_text(sid, ct.byref(result)))
        try:
            return result.value
        finally:
            free(result)

    owner, acl, descriptor = _PTR(), _PTR(), _PTR()
    _require(security(handle, 1, 5, ct.byref(owner), None, ct.byref(acl), None, ct.byref(descriptor)) == 0)
    try:
        _require(acl.value and owner.value and sid_string(owner) in _TRUSTED_OWNERS)
        count = ct.c_uint16.from_address(acl.value + 4).value
        # At a volume root, only replacement and ACL changes affect the pinned path.
        forbidden = 0x500D0040 if root else 0x500D0156
        for i in range(count):
            ace = _PTR()
            _require(get_ace(acl, i, ct.byref(ace)))
            kind, flags, length, mask = struct.unpack('<BBHI', ct.string_at(ace, 8))
            if flags & 8 or kind == 1:  # INHERIT_ONLY_ACE or ACCESS_DENIED_ACE
                continue
            _require(kind == 0 and length >= 16)
            if mask & forbidden:
                _require(sid_string(ace.value + 8) in _TRUSTED_OWNERS)
    finally:
        free(descriptor)


@contextmanager
def _pin(exe):
    """Pin each name and the executable until the last process exits."""
    if sys.platform != 'win32':
        raise ValueError('engine_untrusted')
    path = _local_path(exe)
    kernel = ct.WinDLL('kernel32')
    create = _function(kernel, 'CreateFileW', _PTR, _WSTR, _U32, _U32, _PTR, _U32, _U32, _PTR)
    close = _function(kernel, 'CloseHandle', _U32, _PTR)
    final = _function(kernel, 'GetFinalPathNameByHandleW', _U32, _PTR, _WSTR, _U32, _U32)
    _require(_function(kernel, 'GetDriveTypeW', _U32, _WSTR)(path.anchor) == 3)
    with ExitStack() as stack:
        for part in (*reversed(path.parents), path):
            directory = part != path
            _require(bridge._ordinary(part, directory=directory))
            # READ_CONTROL, FILE_READ_ATTRIBUTES, OPEN_REPARSE_POINT and BACKUP_SEMANTICS.
            handle = create(str(part), 0x20080 if directory else 0x80020080,
                            1, None, 3, 0x02200000, None)
            _require(handle and handle != _INVALID)
            stack.callback(close, handle)
            name = ct.create_unicode_buffer(32768)
            _require(0 < final(handle, name, len(name), 0) < len(name))
            _require(name.value.casefold() == ('\\\\?\\' + str(part)).casefold())
            _require(bridge._ordinary(part, directory=directory))
            _trusted_acl(handle, root=part.parent == part)
        with path.open('rb') as stream:
            header = stream.read(64)
            _require(len(header) == 64 and header[:2] == b'MZ')
            stream.seek(struct.unpack_from('<I', header, 60)[0])
            image = stream.read(26)
            _require(len(image) == 26 and image[:6] == b'PE\0\0d\x86'
                     and struct.unpack_from('<H', image, 22)[0] & 0x2002 == 2
                     and image[24:] == b'\x0b\x02')
        yield path, handle


class _FileInfo(ct.Structure):
    _fields_ = [('size', _U32), ('path', _WSTR), ('handle', _PTR), ('subject', _PTR)]


class _TrustData(ct.Structure):
    _fields_ = [('size', _U32), ('callback', _PTR), ('client', _PTR), ('ui', _U32),
                ('revocation', _U32), ('choice', _U32), ('file', ct.POINTER(_FileInfo)),
                ('action', _U32), ('state', _PTR), ('url', _WSTR), ('flags', _U32),
                ('context', _U32), ('settings', _PTR)]


class _ProviderCert(ct.Structure):
    # Only the first two fields of CRYPT_PROVIDER_CERT are needed.
    _fields_ = [('size', _U32), ('cert', _PTR)]


def _authenticode(path, handle):
    """Read CN and O from the actual leaf that WinVerifyTrust accepted."""
    trust = ct.WinDLL('wintrust')
    crypto = ct.WinDLL('crypt32')
    verify = _function(trust, 'WinVerifyTrust', ct.c_long, _PTR, _PTR, _PTR)
    provider = _function(trust, 'WTHelperProvDataFromStateData', _PTR, _PTR)
    signer = _function(trust, 'WTHelperGetProvSignerFromChain', _PTR, _PTR, _U32, _U32, _U32)
    leaf = _function(trust, 'WTHelperGetProvCertFromChain', ct.POINTER(_ProviderCert), _PTR, _U32)
    query = _function(crypto, 'CryptQueryObject', _U32, _U32, _WSTR, _U32, _U32, _U32, *([_PTR] * 6))
    name = _function(crypto, 'CertGetNameStringW', _U32, _PTR, _U32, _U32, ct.c_char_p, _WSTR, _U32)
    # Require an embedded signed PKCS#7 object. Do not select an arbitrary cert from its store.
    _require(query(1, str(path), 1 << 10, 1 << 1, 0, None, None, None, None, None, None))
    action = ct.create_string_buffer(uuid.UUID('00aac56b-cd44-11d0-8cc2-00c04fc295ee').bytes_le)
    source = _FileInfo(ct.sizeof(_FileInfo), str(path), handle, None)
    data = _TrustData(size=ct.sizeof(_TrustData), ui=2, choice=1, file=ct.pointer(source), action=1,
                      flags=0x1000 | 0x2000)  # Cache-only retrieval. Disable MD2 and MD4.
    try:
        _require(verify(_INVALID, action, ct.byref(data)) == 0 and data.state)
        state = provider(data.state)
        _require(state)
        chain = signer(state, 0, 0, 0)
        _require(chain)
        ctx = leaf(chain, 0)
        _require(ctx and ctx.contents.size >= ct.sizeof(_ProviderCert) and ctx.contents.cert)
        values = []
        for oid in (b'2.5.4.3', b'2.5.4.10'):
            text = ct.create_unicode_buffer(1024)
            length = name(ctx.contents.cert, 3, 0, oid, text, len(text))
            _require(0 < length < len(text) and length == len(text.value) + 1)
            if text.value:
                values.append(text.value)
        return tuple(values)
    finally:
        if data.state:
            data.action = 2
            verify(_INVALID, action, ct.byref(data))


def parse_version(text, policy):
    match = re.fullmatch(r'(?:nTop(?: Automate)? )?(\d+\.\d+\.\d+)', text, re.ASCII)
    _require(match and match[1] in policy['ntop_versions'])
    return match[1]


@contextmanager
def trusted_executable(exe, policy, work_dir, *, cancel=None):
    """Do not run even the version command until the signature and policy agree."""
    with _pin(exe) as (path, handle):
        digest = bridge._sha256_file(path)
        allowed = policy['allowed_exe_sha256']
        _require(isinstance(allowed, list) and (not allowed or digest in allowed))
        publishers = {item.casefold() for item in policy['publishers']}
        names = _authenticode(path, handle)
        _require(names and all(name.casefold() in publishers for name in names))
        version = parse_version(bridge.engine_version([str(path)], work_dir, cancel=cancel), policy)
        _require(bridge._sha256_file(path) == digest)
        yield path, digest, version
