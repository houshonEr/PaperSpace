"""Manual Jianguoyun WebDAV backup upload & multi-device sync engine for PaperSpace (8.3 / 8.4).

Standard library only. Strictly fixed to HTTPS dav.jianguoyun.com/dav/PaperSpace/
with standard TLS verification, no redirects, HTTP Basic auth, PROPFIND Depth: 0
connectivity testing, PROPFIND Depth: 1 remote backup listing with safe DTD/entity-free
XML parsing and strict same-directory filename filtering, on-demand MKCOL, pre-upload
and pre-commit 8.2 ZIP integrity & path safety verification, streaming PUT/GET with
size & disk-space limits, duplicate/conflict preservation without overwriting or
touching active data, no remote deletion, mutual exclusion, sanitized errors,
zero credential persistence, and graceful shutdown waiting.
"""

import base64
from datetime import datetime
from email.utils import parsedate_to_datetime
import hashlib
import http.client
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import sqlite3
import ssl
import stat
import threading
from urllib.parse import unquote, urlsplit
from xml.parsers import expat
import zipfile
import zlib

import backup_local
import restore_local

DAV_SCHEME = 'https'
DAV_HOST = 'dav.jianguoyun.com'
DAV_PORT = 443
DAV_BASE_PATH = '/dav/PaperSpace/'
DAV_ROOT_URL = f'{DAV_SCHEME}://{DAV_HOST}{DAV_BASE_PATH}'
DAV_NS = 'DAV:'

BACKUP_DIR_NAME = backup_local.BACKUP_DIR_NAME
LOCAL_DATA_DIR_NAME = backup_local.LOCAL_DATA_DIR_NAME
DEVICE_ID_FILE_NAME = 'cloud_device_id.txt'
REMOTE_PREFIX = 'PaperSpace-backup-'

CONNECT_TIMEOUT = 15.0
UPLOAD_TIMEOUT = 60.0
DOWNLOAD_TIMEOUT = 60.0
STREAM_CHUNK_SIZE = 256 * 1024
MAX_ACCOUNT_CHARS = 256
MAX_PASSWORD_CHARS = 256

DEFAULT_LIMITS = {
    'max_propfind_bytes': 2 * 1024 * 1024,
    'max_propfind_responses': 1000,
    'max_propfind_items': 500,
    'max_xml_depth': 32,
    'max_xml_elements': 50_000,
    'max_xml_field_chars': 2048,
    'max_xml_entry_chars': 16384,
    'max_href_chars': 512,
    'max_download_bytes': 2 * 1024 * 1024 * 1024,
    'min_free_disk_bytes': 64 * 1024 * 1024,
}
_DISK_CHECK_INTERVAL_BYTES = 4 * 1024 * 1024

_ALLOWED_METHODS = frozenset({'PROPFIND', 'MKCOL', 'PUT', 'GET'})
_DEVICE_ID_RE = re.compile(r'^[0-9a-f]{8,16}$')
_REMOTE_FILE_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,180}\.zip$')
_REMOTE_UPLOAD_FILE_RE = re.compile(
    r'^PaperSpace-backup-(\d{8}-\d{6})-dev([0-9a-f]{8,16})-([0-9a-f]{8,16})\.zip$'
)
_STAMP_IN_NAME_RE = re.compile(r'(\d{8}-\d{6})')
_CTRL_CHAR_RE = re.compile(r'[\x00-\x1f\x7f]')
_ENCODED_UNSAFE_RE = re.compile(r'%(?:00|2[ef]|5c)', re.IGNORECASE)
_HTTP_2XX_STATUS_RE = re.compile(r'^HTTP/\d+(?:\.\d+)?\s+2\d\d(?:\s|$)')
_DTD_OR_ENTITY_RE = re.compile(rb'<!\s*(?:DOCTYPE|ENTITY)\b', re.IGNORECASE)
_AUTH_LEAK_RE = re.compile(r'(?i)(?:authorization\s*:\s*\S+(?:\s+\S+)?|basic\s+[A-Za-z0-9+/=]{4,})')
_PATH_LEAK_RE = re.compile(r'(?:[A-Za-z]:\\|\\\\|/(?:Users|home|tmp|var|etc|opt|mnt)/)')
_PROPFIND_BODY = (
    b'<?xml version="1.0" encoding="utf-8"?>'
    b'<d:propfind xmlns:d="DAV:"><d:prop><d:resourcetype/></d:prop></d:propfind>'
)
_PROPFIND_LIST_BODY = (
    b'<?xml version="1.0" encoding="utf-8"?>'
    b'<d:propfind xmlns:d="DAV:"><d:prop>'
    b'<d:resourcetype/><d:getcontentlength/><d:getlastmodified/><d:getetag/>'
    b'</d:prop></d:propfind>'
)


class CloudDavError(Exception):
    """User-safe, credential-free WebDAV error."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


class CloudDavBusyError(CloudDavError):
    """Raised when a cloud test, upload, list, or download task is already running."""

    def __init__(self, message, current=None):
        super().__init__(message, status=409)
        self.current = current


def _validate_credentials(username, password):
    if type(username) is not str:
        raise CloudDavError('请输入有效的坚果云账号', status=400)
    user = username.strip()
    if not user or len(user) > MAX_ACCOUNT_CHARS:
        raise CloudDavError('请输入有效的坚果云账号', status=400)
    if ':' in user or _CTRL_CHAR_RE.search(user):
        raise CloudDavError('坚果云账号包含非法字符', status=400)

    if type(password) is not str:
        raise CloudDavError('请输入有效的坚果云专用应用密码', status=400)
    if not password or not password.strip() or len(password) > MAX_PASSWORD_CHARS:
        raise CloudDavError('请输入有效的坚果云专用应用密码', status=400)
    if _CTRL_CHAR_RE.search(password):
        raise CloudDavError('专用应用密码包含非法控制字符', status=400)

    return user, password


def _make_basic_auth(username, password):
    raw = f'{username}:{password}'.encode('utf-8')
    token = base64.b64encode(raw).decode('ascii')
    return f'Basic {token}', token


def _sanitize_error_message(message, secrets_to_scrub=(), fallback='坚果云 WebDAV 操作失败，请稍后重试'):
    text = str(message or '').strip()
    if not text:
        return fallback
    for secret in secrets_to_scrub:
        if secret and isinstance(secret, str):
            text = text.replace(secret, '***')
    text = _AUTH_LEAK_RE.sub('[REDACTED]', text)
    text = re.sub(r'[\r\n\t]+', ' ', text).strip()
    if not text or _PATH_LEAK_RE.search(text):
        return fallback
    if len(text) > 240:
        text = text[:240].rstrip() + '…'
    return text


def _create_tls_context():
    ctx = ssl.create_default_context()
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    if hasattr(ssl, 'TLSVersion'):
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _assert_allowed_dav_path(path):
    if type(path) is not str or not path.startswith(DAV_BASE_PATH):
        raise CloudDavError('云端目标路径不在固定允许目录内，已中止操作', status=400)
    if any(ch in path for ch in ('\\', '?', '#', '\r', '\n', '\x00')) or '..' in path or '//' in path:
        raise CloudDavError('云端目标路径包含非法字符，已中止操作', status=400)
    if path == DAV_BASE_PATH:
        return path
    rel = path[len(DAV_BASE_PATH):]
    if '/' in rel or not _REMOTE_FILE_RE.fullmatch(rel):
        raise CloudDavError('云端目标文件名不符合安全规则，已中止操作', status=400)
    return path


def _parse_remote_backup_filename(name):
    """Validate and parse a PaperSpace-uploaded remote backup ZIP filename.

    Returns dict(filename, stamp, backup_at, device_id, nonce) or None.
    """
    if type(name) is not str or not name or len(name) > 190:
        return None
    if name != name.strip() or _CTRL_CHAR_RE.search(name):
        return None
    if '/' in name or '\\' in name or ':' in name or '..' in name:
        return None
    m = _REMOTE_UPLOAD_FILE_RE.fullmatch(name)
    if not m:
        return None
    stamp, dev_id, nonce = m.group(1), m.group(2), m.group(3)
    try:
        dt = datetime.strptime(stamp, '%Y%m%d-%H%M%S')
    except ValueError:
        return None
    try:
        restore_local._validate_single_name(name, label='云端备份文件名')
        _assert_allowed_dav_path(DAV_BASE_PATH + name)
    except (restore_local.RestoreError, CloudDavError):
        return None
    return {
        'filename': name,
        'stamp': stamp,
        'backup_at': backup_local._format_iso(dt),
        'device_id': dev_id,
        'nonce': nonce,
    }


def _validate_remote_backup_filename(name):
    parsed = _parse_remote_backup_filename(name)
    if parsed is None:
        raise CloudDavError('仅允许下载固定目录内本软件上传格式的备份 ZIP 文件', status=400)
    return parsed


def _extract_safe_remote_filename_from_href(raw_href, *, max_href_chars=512):
    """Extract a valid PaperSpace backup filename from a WebDAV <href>.

    Strictly ignores external hosts/schemes/ports, query/fragment, subpaths,
    directory traversal, encoded separators/dots, illegal characters, and
    filenames outside PaperSpace's upload format.
    """
    if type(raw_href) is not str:
        return None
    href = raw_href.strip()
    if not href or len(href) > max_href_chars:
        return None
    if _CTRL_CHAR_RE.search(href) or any(ch in href for ch in (' ', '\t', '\\', '?', '#')):
        return None
    if href.startswith('//'):
        return None

    try:
        parts = urlsplit(href)
    except ValueError:
        return None

    if parts.scheme or parts.netloc:
        if parts.scheme.lower() != DAV_SCHEME:
            return None
        if parts.username is not None or parts.password is not None:
            return None
        host = (parts.hostname or '').lower()
        if host != DAV_HOST:
            return None
        try:
            port = parts.port
        except ValueError:
            return None
        if port not in (None, DAV_PORT):
            return None
    if parts.query or parts.fragment:
        return None

    raw_path = parts.path
    if not raw_path or '//' in raw_path or '\\' in raw_path or '..' in raw_path:
        return None
    if _ENCODED_UNSAFE_RE.search(raw_path):
        return None

    decoded_path = unquote(raw_path)
    if _CTRL_CHAR_RE.search(decoded_path) or '//' in decoded_path or '\\' in decoded_path or '..' in decoded_path:
        return None
    if not decoded_path.startswith(DAV_BASE_PATH):
        return None
    rel = decoded_path[len(DAV_BASE_PATH):]
    if not rel or '/' in rel:
        return None
    return _parse_remote_backup_filename(rel)


def _parse_http_datetime(raw):
    if type(raw) is not str:
        return ''
    text = raw.strip()
    if not text or len(text) > 128 or _CTRL_CHAR_RE.search(text):
        return ''
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return ''
    if dt is None:
        return ''
    if dt.tzinfo is not None:
        try:
            dt = dt.astimezone().replace(tzinfo=None)
        except (OSError, OverflowError, ValueError):
            dt = dt.replace(tzinfo=None)
    if not (1970 <= dt.year <= 2100):
        return ''
    return backup_local._format_iso(dt)


def _sanitize_etag(raw):
    if type(raw) is not str:
        return ''
    text = raw.strip()
    if text.startswith('W/'):
        text = text[2:].strip()
    text = text.strip('"').strip()
    if not text or len(text) > 128 or _CTRL_CHAR_RE.search(text):
        return ''
    return text


def _get_resp_header(resp, name):
    getheader = getattr(resp, 'getheader', None)
    if callable(getheader):
        val = getheader(name)
        if val is not None:
            return val
    hdrs = getattr(resp, 'headers', None)
    if hdrs is not None and hasattr(hdrs, 'get'):
        val = hdrs.get(name)
        if val is not None:
            return val
        low = name.lower()
        try:
            for k, v in hdrs.items():
                if str(k).lower() == low:
                    return v
        except Exception:
            pass
    return None


def _parse_propfind_xml(xml_bytes, *, limits=None):
    """Safely parse WebDAV PROPFIND Depth: 1 XML with Expat.

    Forbids DTD and entity declarations/expansions, enforces byte/entry/depth/field
    limits, ignores external hrefs, subpaths, traversal, illegal chars, collections,
    and non-PaperSpace filenames.
    """
    lim = dict(DEFAULT_LIMITS)
    if isinstance(limits, dict):
        lim.update(limits)

    if not isinstance(xml_bytes, (bytes, bytearray)) or not xml_bytes:
        raise CloudDavError('云端目录列表响应为空，无法解析', status=502)
    if len(xml_bytes) > lim['max_propfind_bytes']:
        raise CloudDavError('云端目录列表响应超出安全大小限制，已中止解析', status=502)
    if b'\x00' in xml_bytes:
        raise CloudDavError('云端目录列表响应包含非法空字节，已拒绝解析', status=502)
    if _DTD_OR_ENTITY_RE.search(xml_bytes):
        raise CloudDavError('云端 XML 响应包含禁止的 DTD 或实体声明，已拒绝解析', status=502)

    ns_multistatus = f'{DAV_NS} multistatus'
    ns_response = f'{DAV_NS} response'
    ns_href = f'{DAV_NS} href'
    ns_propstat = f'{DAV_NS} propstat'
    ns_prop = f'{DAV_NS} prop'
    ns_status = f'{DAV_NS} status'
    ns_resourcetype = f'{DAV_NS} resourcetype'
    ns_collection = f'{DAV_NS} collection'
    ns_length = f'{DAV_NS} getcontentlength'
    ns_lastmod = f'{DAV_NS} getlastmodified'
    ns_etag = f'{DAV_NS} getetag'

    stack = []
    elem_count = 0
    response_count = 0
    root_seen = False
    cur_resp = None
    cur_propstat = None
    capture_key = None
    text_buf = []
    text_len = 0
    resp_chars = 0
    raw_entries = []

    max_depth = int(lim['max_xml_depth'])
    max_elems = int(lim['max_xml_elements'])
    max_responses = int(lim['max_propfind_responses'])
    max_items = int(lim['max_propfind_items'])
    max_field_chars = int(lim['max_xml_field_chars'])
    max_entry_chars = int(lim['max_xml_entry_chars'])
    max_href_chars = int(lim['max_href_chars'])

    def _forbid_dtd(*_args, **_kwargs):
        raise CloudDavError('云端 XML 响应包含禁止的 DTD 或实体声明，已拒绝解析', status=502)

    def _forbid_entity(*_args, **_kwargs):
        raise CloudDavError('云端 XML 响应包含禁止的外部或自定义实体，已拒绝解析', status=502)

    def on_start(name, _attrs):
        nonlocal elem_count, response_count, root_seen, cur_resp, cur_propstat, capture_key, text_buf, text_len, resp_chars
        elem_count += 1
        if elem_count > max_elems:
            raise CloudDavError('云端 XML 响应节点数超出安全限制，已中止解析', status=502)
        if len(stack) >= max_depth:
            raise CloudDavError('云端 XML 响应嵌套层级过深，已中止解析', status=502)
        if not root_seen:
            root_seen = True
            if name != ns_multistatus:
                raise CloudDavError('云端目录列表格式不符合 WebDAV multistatus 规范', status=502)
        stack.append(name)

        depth = len(stack)
        if depth == 2 and name == ns_response:
            response_count += 1
            if response_count > max_responses:
                raise CloudDavError('云端目录列表条目数量超出安全限制，已中止解析', status=502)
            resp_chars = 0
            cur_resp = {
                'href': None,
                'is_collection': False,
                'size_raw': '',
                'lastmod_raw': '',
                'etag_raw': '',
            }
            cur_propstat = None
        elif cur_resp is not None:
            if depth == 3 and name == ns_href and cur_resp['href'] is None:
                capture_key = 'href'
                text_buf = []
                text_len = 0
            elif depth == 3 and name == ns_propstat:
                cur_propstat = {
                    'status_raw': '',
                    'is_collection': False,
                    'size_raw': '',
                    'lastmod_raw': '',
                    'etag_raw': '',
                }
            elif cur_propstat is not None:
                if depth == 4 and name == ns_status:
                    capture_key = 'status'
                    text_buf = []
                    text_len = 0
                elif depth == 5 and stack[3] == ns_prop:
                    if name == ns_length:
                        capture_key = 'size'
                        text_buf = []
                        text_len = 0
                    elif name == ns_lastmod:
                        capture_key = 'lastmod'
                        text_buf = []
                        text_len = 0
                    elif name == ns_etag:
                        capture_key = 'etag'
                        text_buf = []
                        text_len = 0
                elif depth == 6 and stack[3] == ns_prop and stack[4] == ns_resourcetype and name == ns_collection:
                    cur_propstat['is_collection'] = True

    def on_data(data):
        nonlocal text_len, resp_chars
        if cur_resp is not None:
            resp_chars += len(data)
            if resp_chars > max_entry_chars:
                raise CloudDavError('云端目录列表单条条目长度超出安全限制，已中止解析', status=502)
        if capture_key is None:
            return
        text_len += len(data)
        if text_len > max_field_chars:
            raise CloudDavError('云端目录列表单条属性长度超出安全限制，已中止解析', status=502)
        text_buf.append(data)

    def on_end(name):
        nonlocal cur_resp, cur_propstat, capture_key, text_buf, text_len
        depth = len(stack)
        if capture_key is not None:
            val = ''.join(text_buf)
            if capture_key == 'href' and depth == 3 and name == ns_href and cur_resp is not None:
                cur_resp['href'] = val
            elif capture_key == 'status' and depth == 4 and name == ns_status and cur_propstat is not None:
                cur_propstat['status_raw'] = val
            elif capture_key == 'size' and depth == 5 and name == ns_length and cur_propstat is not None:
                cur_propstat['size_raw'] = val
            elif capture_key == 'lastmod' and depth == 5 and name == ns_lastmod and cur_propstat is not None:
                cur_propstat['lastmod_raw'] = val
            elif capture_key == 'etag' and depth == 5 and name == ns_etag and cur_propstat is not None:
                cur_propstat['etag_raw'] = val
            capture_key = None
            text_buf = []
            text_len = 0

        if depth == 3 and name == ns_propstat and cur_resp is not None and cur_propstat is not None:
            st_raw = cur_propstat['status_raw'].strip()
            if not st_raw or _HTTP_2XX_STATUS_RE.match(st_raw):
                if cur_propstat['is_collection']:
                    cur_resp['is_collection'] = True
                if cur_propstat['size_raw'].strip() and not cur_resp['size_raw']:
                    cur_resp['size_raw'] = cur_propstat['size_raw'].strip()
                if cur_propstat['lastmod_raw'].strip() and not cur_resp['lastmod_raw']:
                    cur_resp['lastmod_raw'] = cur_propstat['lastmod_raw'].strip()
                if cur_propstat['etag_raw'].strip() and not cur_resp['etag_raw']:
                    cur_resp['etag_raw'] = cur_propstat['etag_raw'].strip()
            cur_propstat = None
        elif depth == 2 and name == ns_response and cur_resp is not None:
            raw_entries.append(cur_resp)
            cur_resp = None
            cur_propstat = None

        if stack:
            stack.pop()

    parser = expat.ParserCreate(namespace_separator=' ')
    parser.buffer_text = True
    if hasattr(parser, 'SetParamEntityParsing'):
        parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    parser.StartDoctypeDeclHandler = _forbid_dtd
    parser.EntityDeclHandler = _forbid_entity
    parser.UnparsedEntityDeclHandler = _forbid_entity
    parser.NotationDeclHandler = _forbid_entity
    parser.ExternalEntityRefHandler = _forbid_entity
    parser.SkippedEntityHandler = _forbid_entity
    parser.StartElementHandler = on_start
    parser.EndElementHandler = on_end
    parser.CharacterDataHandler = on_data

    try:
        parser.Parse(bytes(xml_bytes), True)
    except CloudDavError:
        raise
    except expat.ExpatError:
        raise CloudDavError('云端目录列表 XML 解析失败或格式异常', status=502)

    if not root_seen:
        raise CloudDavError('云端目录列表响应缺少有效根节点', status=502)

    items = []
    seen_names = set()
    ignored_count = 0
    for rec in raw_entries:
        if rec['is_collection']:
            ignored_count += 1
            continue
        parsed = _extract_safe_remote_filename_from_href(rec['href'], max_href_chars=max_href_chars)
        if parsed is None:
            ignored_count += 1
            continue
        fname = parsed['filename']
        if fname in seen_names:
            continue
        seen_names.add(fname)

        size_bytes = None
        sraw = rec['size_raw'].strip()
        if sraw and sraw.isdigit():
            try:
                sval = int(sraw)
                if sval >= 0:
                    size_bytes = sval
            except ValueError:
                size_bytes = None

        last_modified = _parse_http_datetime(rec['lastmod_raw'])
        etag = _sanitize_etag(rec['etag_raw'])

        items.append({
            'filename': fname,
            'backup_at': parsed['backup_at'],
            'last_modified': last_modified,
            'display_time': last_modified or parsed['backup_at'],
            'size_bytes': size_bytes,
            'device_id': parsed['device_id'],
            'nonce': parsed['nonce'],
            'etag': etag,
        })
        if len(items) > max_items:
            raise CloudDavError('云端符合格式的备份数量超出安全限制，已中止解析', status=502)

    items.sort(key=lambda x: (x['display_time'], x['backup_at'], x['filename']), reverse=True)
    return items, ignored_count


def _sha256_file(path):
    hasher = hashlib.sha256()
    with path.open('rb') as fh:
        while True:
            chunk = fh.read(STREAM_CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


class _StreamingFileReader:
    """File-like streaming reader for http.client.HTTPSConnection.request()."""

    def __init__(self, fh, total_bytes, *, chunk_size=STREAM_CHUNK_SIZE, on_progress=None):
        self._fh = fh
        self._total = int(total_bytes)
        self._chunk_size = max(8192, int(chunk_size))
        self._on_progress = on_progress
        self.bytes_sent = 0

    def read(self, size=-1):
        rem = self._total - self.bytes_sent
        if rem <= 0:
            return b''
        if size is None or size < 0:
            parts = []
            while rem > 0:
                chunk = self._fh.read(min(rem, self._chunk_size))
                if not chunk:
                    raise CloudDavError('本地备份文件在上传过程中发生变动，已中止上传', status=409)
                self.bytes_sent += len(chunk)
                rem -= len(chunk)
                if self._on_progress is not None:
                    self._on_progress(self.bytes_sent, self._total)
                parts.append(chunk)
            return b''.join(parts)

        want = min(rem, int(size))
        if want <= 0:
            return b''
        chunk = self._fh.read(want)
        if not chunk:
            raise CloudDavError('本地备份文件在上传过程中发生变动，已中止上传', status=409)
        self.bytes_sent += len(chunk)
        if self._on_progress is not None:
            self._on_progress(self.bytes_sent, self._total)
        return chunk


class CloudDavManager:
    """Manages manual Jianguoyun WebDAV test, upload, list, and verified download."""

    def __init__(
        self,
        root,
        *,
        now_fn=None,
        connect_timeout=CONNECT_TIMEOUT,
        upload_timeout=UPLOAD_TIMEOUT,
        download_timeout=DOWNLOAD_TIMEOUT,
        connection_factory=None,
        verify_limits=None,
        limits=None,
    ):
        self.root = Path(root).resolve()
        self.backup_dir = self.root / BACKUP_DIR_NAME
        self._now_fn = now_fn or datetime.now
        self._connect_timeout = float(connect_timeout)
        self._upload_timeout = float(upload_timeout)
        self._download_timeout = float(download_timeout)
        self._connection_factory = connection_factory
        self._verify_limits = dict(verify_limits) if isinstance(verify_limits, dict) else None
        merged_limits = dict(DEFAULT_LIMITS)
        if isinstance(limits, dict):
            merged_limits.update(limits)
        self._limits = merged_limits

        self._lock = threading.RLock()
        self._running = False
        self._stopping = False
        self._active_thread = None
        self._current_action = ''
        self._current_filename = ''
        self._current_remote_filename = ''
        self._phase = ''
        self._phase_message = ''
        self._started_at = ''
        self._bytes_sent = 0
        self._bytes_received = 0
        self._bytes_total = 0
        self._last_result = None
        self._last_test = None
        self._last_upload = None
        self._last_list = None
        self._last_download = None
        self._remote_backups = []
        self._remote_listed_at = ''
        self._remote_dir_exists = None
        self._last_error = ''
        self._device_id = ''

    def _now(self):
        return self._now_fn().replace(microsecond=0)

    def _set_phase(
        self,
        phase,
        message,
        *,
        remote_filename=None,
        bytes_sent=None,
        bytes_received=None,
        bytes_total=None,
    ):
        with self._lock:
            self._phase = phase
            self._phase_message = message
            if remote_filename is not None:
                self._current_remote_filename = remote_filename
            if bytes_sent is not None:
                self._bytes_sent = int(bytes_sent)
            if bytes_received is not None:
                self._bytes_received = int(bytes_received)
            if bytes_total is not None:
                self._bytes_total = int(bytes_total)

    def _new_verifier(self, root_override=None):
        target = self.root if root_override is None else Path(root_override)
        return restore_local.RestoreManager(target, now_fn=self._now_fn, limits=self._verify_limits)

    def _copy_result(self, res):
        if not isinstance(res, dict):
            return None
        out = dict(res)
        if 'items' in out and isinstance(out['items'], list):
            out['items'] = list(out['items'])
        if 'counts' in out and isinstance(out['counts'], dict):
            out['counts'] = dict(out['counts'])
        if 'remote_backups' in out and isinstance(out['remote_backups'], list):
            out['remote_backups'] = [dict(x) for x in out['remote_backups']]
        return out

    def _enrich_remote_items(self, raw_items, local_backups):
        local_by_name = {b['filename']: b for b in local_backups}
        local_latest_at = local_backups[0]['modified_at'] if local_backups else ''
        dev_id = self._get_or_create_device_id()
        max_dl = int(self._limits['max_download_bytes'])

        enriched = []
        multi_dev_count = 0
        same_name_count = 0

        for item in raw_items:
            rec = dict(item)
            fname = rec['filename']
            r_dev = rec.get('device_id', '')
            is_cur_dev = bool(r_dev and r_dev == dev_id)
            rec['is_current_device'] = is_cur_dev
            rec['device_label'] = f'本机 ({r_dev})' if is_cur_dev else f'其他设备 ({r_dev})'

            local_match = local_by_name.get(fname)
            rec['local_exists'] = local_match is not None
            rec['local_size_bytes'] = int(local_match['size_bytes']) if local_match is not None else None
            r_size = rec.get('size_bytes')
            oversized = r_size is not None and int(r_size) > max_dl
            rec['oversized'] = oversized

            if not is_cur_dev:
                multi_dev_count += 1
            if local_match is not None:
                same_name_count += 1

            if oversized:
                rec['conflict_type'] = 'oversized'
                rec['conflict_level'] = 'warn'
                rec['conflict_hint'] = '文件超出安全下载大小上限，已禁止下载'
            elif local_match is not None:
                l_size = int(local_match['size_bytes'])
                if r_size is not None and int(r_size) != l_size:
                    rec['conflict_type'] = 'same_name_diff_size'
                    rec['conflict_level'] = 'warn'
                    rec['conflict_hint'] = '本地已存在同名备份且大小不同：下载校验后将保留两份（另存新副本，绝不覆盖原文件）'
                else:
                    rec['conflict_type'] = 'same_name'
                    rec['conflict_level'] = 'info'
                    rec['conflict_hint'] = '本地已存在同名备份：下载时将比对内容，相同内容不重复保存，不同内容保留两份'
            elif not is_cur_dev:
                r_time = rec.get('display_time') or rec.get('backup_at') or ''
                rec['conflict_type'] = 'other_device'
                rec['conflict_level'] = 'warn'
                if local_latest_at and r_time and r_time < local_latest_at:
                    rec['conflict_hint'] = '来自其他设备且早于本机最新备份：下载仅存入「本地备份」，请按版本手动校验恢复（不做跨库合并）'
                else:
                    rec['conflict_hint'] = '来自其他设备的备份版本：下载仅存入「本地备份」，不会修改正式库（不做跨库合并）'
            else:
                rec['conflict_type'] = 'none'
                rec['conflict_level'] = 'none'
                rec['conflict_hint'] = '来自本设备的云端备份，本地暂无同名文件'

            enriched.append(rec)

        summary_parts = []
        if multi_dev_count > 0:
            summary_parts.append(f'发现 {multi_dev_count} 个来自其他设备的云端备份版本')
        if same_name_count > 0:
            summary_parts.append(f'{same_name_count} 个与本地备份同名（相同内容不重复保存，不同内容保留两份）')
        conflict_summary = (
            '；'.join(summary_parts) + '。下载仅保存至「本地备份」并执行 8.2 校验，不修改正式库、不做跨库合并。'
            if summary_parts
            else ''
        )
        return enriched, conflict_summary

    def _build_status_unlocked(self):
        backups = self._new_verifier()._scan_backups()
        remote_items, conflict_summary = self._enrich_remote_items(self._remote_backups, backups)
        cur_dev = self._get_or_create_device_id()

        if self._running:
            state = 'running'
            default_labels = {
                'test': '正在测试坚果云 WebDAV 连接…',
                'upload': '正在上传备份至坚果云…',
                'list': '正在获取坚果云备份列表…',
                'download': '正在下载并校验云端备份…',
            }
            state_label = self._phase_message or default_labels.get(self._current_action, '正在执行坚果云任务…')
        elif self._last_error:
            state = 'error'
            state_label = '最近坚果云操作未完成'
        elif isinstance(self._last_result, dict) and self._last_result.get('ok'):
            act = self._last_result.get('action')
            if act == 'upload':
                state = 'uploaded'
                state_label = self._last_result.get('message') or '备份已上传至坚果云'
            elif act == 'download':
                state = 'downloaded'
                state_label = self._last_result.get('message') or '云端备份已处理完成'
            elif act == 'list':
                state = 'listed'
                state_label = self._last_result.get('message') or '已获取坚果云备份列表'
            else:
                state = 'tested'
                state_label = self._last_result.get('message') or '坚果云连接测试通过'
        else:
            state = 'idle'
            state_label = '默认未开启；可手动测试连接、上传本地备份或获取云端列表下载'

        return {
            'enabled': False,
            'auto_upload': False,
            'auto_sync': False,
            'provider': '坚果云 WebDAV',
            'endpoint': DAV_ROOT_URL,
            'current_device_id': cur_dev,
            'state': state,
            'state_label': state_label,
            'running': bool(self._running),
            'action': self._current_action if self._running else '',
            'filename': self._current_filename if self._running else '',
            'remote_filename': self._current_remote_filename if self._running else '',
            'phase': self._phase if self._running else '',
            'phase_message': self._phase_message if self._running else '',
            'started_at': self._started_at if self._running else '',
            'bytes_sent': int(self._bytes_sent) if self._running else 0,
            'bytes_received': int(self._bytes_received) if self._running else 0,
            'bytes_total': int(self._bytes_total) if self._running else 0,
            'backup_dir_name': BACKUP_DIR_NAME,
            'backups': backups,
            'backup_count': len(backups),
            'remote_backups': remote_items,
            'remote_count': len(remote_items),
            'remote_listed_at': self._remote_listed_at,
            'remote_dir_exists': self._remote_dir_exists,
            'conflict_summary': conflict_summary,
            'last_result': self._copy_result(self._last_result),
            'last_test': self._copy_result(self._last_test),
            'last_upload': self._copy_result(self._last_upload),
            'last_list': self._copy_result(self._last_list),
            'last_download': self._copy_result(self._last_download),
            'last_error': self._last_error,
            'error': self._last_error,
        }

    def get_status(self):
        with self._lock:
            return self._build_status_unlocked()

    def _get_or_create_device_id(self):
        with self._lock:
            if self._device_id:
                return self._device_id

        dev_id = ''
        local_dir = self.root / LOCAL_DATA_DIR_NAME
        id_file = local_dir / DEVICE_ID_FILE_NAME
        try:
            if not backup_local.is_reparse_or_symlink(self.root):
                root_real = Path(os.path.realpath(self.root))
                if (
                    local_dir.exists()
                    and not backup_local.is_reparse_or_symlink(local_dir)
                    and backup_local._verify_inside_root(local_dir, root_real)
                    and stat.S_ISDIR(os.lstat(local_dir).st_mode)
                ):
                    if (
                        id_file.exists()
                        and not backup_local.is_reparse_or_symlink(id_file)
                        and backup_local._verify_inside_root(id_file, root_real)
                        and stat.S_ISREG(os.lstat(id_file).st_mode)
                    ):
                        raw = id_file.read_text(encoding='utf-8').strip().lower()
                        if _DEVICE_ID_RE.fullmatch(raw):
                            dev_id = raw
                    if not dev_id:
                        cand = secrets.token_hex(4)
                        tmp = local_dir / f'.cloud-dev-{secrets.token_hex(6)}.tmp'
                        try:
                            with tmp.open('xb') as fh:
                                fh.write((cand + '\n').encode('ascii'))
                            if not id_file.exists() and not backup_local.is_reparse_or_symlink(id_file):
                                os.replace(tmp, id_file)
                                dev_id = cand
                            elif not backup_local.is_reparse_or_symlink(id_file) and id_file.exists():
                                raw = id_file.read_text(encoding='utf-8').strip().lower()
                                dev_id = raw if _DEVICE_ID_RE.fullmatch(raw) else cand
                            else:
                                dev_id = cand
                        finally:
                            tmp.unlink(missing_ok=True)
        except OSError:
            pass

        if not dev_id:
            dev_id = secrets.token_hex(4)
        with self._lock:
            if not self._device_id:
                self._device_id = dev_id
            return self._device_id

    def _ensure_safe_backup_dir(self):
        if backup_local.is_reparse_or_symlink(self.root):
            raise CloudDavError('库根目录存在不安全的链接或重解析点，已拒绝访问本地备份目录', status=400)
        root_real = Path(os.path.realpath(self.root))
        if backup_local.is_reparse_or_symlink(self.backup_dir):
            raise CloudDavError('「本地备份」目录是符号链接或重解析点，已拒绝操作', status=400)
        if self.backup_dir.exists():
            st = os.lstat(self.backup_dir)
            if not stat.S_ISDIR(st.st_mode):
                raise CloudDavError('存在同名的「本地备份」文件而非文件夹，请先手动处理', status=400)
        else:
            try:
                self.backup_dir.mkdir(parents=False, exist_ok=True)
            except OSError as exc:
                raise CloudDavError('无法创建「本地备份」目录，请检查磁盘空间和权限', status=500) from exc
        if backup_local.is_reparse_or_symlink(self.backup_dir):
            raise CloudDavError('「本地备份」目录是符号链接或重解析点，已拒绝操作', status=400)
        bdir_real = Path(os.path.realpath(self.backup_dir))
        if not bdir_real.is_relative_to(root_real) or not backup_local._same_norm_path(bdir_real, self.backup_dir):
            raise CloudDavError('「本地备份」目录路径校验失败，已拒绝操作', status=400)
        return root_real, bdir_real

    def _check_free_disk_space(self, target_dir, required_bytes=0):
        min_margin = int(self._limits['min_free_disk_bytes'])
        need = max(0, int(required_bytes)) + max(0, min_margin)
        try:
            free = int(shutil.disk_usage(target_dir).free)
        except OSError as exc:
            raise CloudDavError('无法检查本地磁盘剩余空间，已中止下载', status=500) from exc
        if free < need:
            raise CloudDavError('本地磁盘剩余空间不足，已中止云端备份下载', status=507)

    def _build_remote_filename(self, local_filename):
        match = _STAMP_IN_NAME_RE.search(local_filename or '')
        stamp = match.group(1) if match else self._now().strftime('%Y%m%d-%H%M%S')
        dev_id = self._get_or_create_device_id()
        nonce = secrets.token_hex(4)
        remote_name = f'{REMOTE_PREFIX}{stamp}-dev{dev_id}-{nonce}.zip'
        _assert_allowed_dav_path(DAV_BASE_PATH + remote_name)
        return remote_name

    def _open_connection(self, timeout):
        factory = self._connection_factory or http.client.HTTPSConnection
        return factory(DAV_HOST, DAV_PORT, timeout=timeout, context=_create_tls_context())

    def _send_dav_request(
        self,
        method,
        path,
        *,
        auth_header,
        headers=None,
        body=None,
        timeout=None,
        read_body_limit=None,
    ):
        if method not in _ALLOWED_METHODS:
            raise CloudDavError('不允许的 WebDAV 请求方法', status=400)
        safe_path = _assert_allowed_dav_path(path)
        req_timeout = self._connect_timeout if timeout is None else float(timeout)
        req_headers = {
            'Host': DAV_HOST,
            'Authorization': auth_header,
            'User-Agent': 'PaperSpace/8.4',
            'Connection': 'close',
        }
        if headers:
            req_headers.update(headers)

        conn = None
        resp_body = b''
        try:
            conn = self._open_connection(req_timeout)
            conn.request(method, safe_path, body=body, headers=req_headers)
            resp = conn.getresponse()
            status = int(resp.status)
            if 300 <= status < 400:
                raise CloudDavError('云端返回重定向响应，已按安全策略禁止跟随并中止操作', status=502)

            if read_body_limit is not None:
                limit = int(read_body_limit)
                raw_cl = _get_resp_header(resp, 'Content-Length')
                if raw_cl is not None:
                    s_cl = str(raw_cl).strip()
                    if s_cl.isdigit() and int(s_cl) > limit:
                        raise CloudDavError('云端响应内容超出安全大小限制，已中止解析', status=502)
                chunks = []
                total = 0
                while True:
                    want = min(STREAM_CHUNK_SIZE, limit - total + 1)
                    chunk = resp.read(want)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > limit:
                        raise CloudDavError('云端响应内容超出安全大小限制，已中止解析', status=502)
                    chunks.append(chunk)
                resp_body = b''.join(chunks)
            else:
                try:
                    resp.read(4096)
                except Exception:
                    pass
        except CloudDavError:
            raise
        except ssl.SSLError:
            raise CloudDavError('HTTPS TLS 证书校验或安全连接失败，已中止操作', status=502)
        except (TimeoutError, socket.timeout):
            raise CloudDavError('连接坚果云超时，请检查网络后重试', status=504)
        except socket.gaierror:
            raise CloudDavError('无法解析坚果云域名，请检查网络连接', status=502)
        except (http.client.HTTPException, OSError):
            raise CloudDavError('连接坚果云失败或网络传输中断，请稍后重试', status=502)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

        if read_body_limit is not None:
            return status, resp_body
        return status

    def _stream_download_to_file(self, remote_path, dest_file, bdir_real, *, auth_header, on_progress=None):
        safe_path = _assert_allowed_dav_path(remote_path)
        max_bytes = int(self._limits['max_download_bytes'])
        self._check_free_disk_space(bdir_real, required_bytes=0)

        req_headers = {
            'Host': DAV_HOST,
            'Authorization': auth_header,
            'User-Agent': 'PaperSpace/8.4',
            'Accept-Encoding': 'identity',
            'Connection': 'close',
        }

        conn = None
        hasher = hashlib.sha256()
        bytes_received = 0
        expected_len = None
        next_disk_check = _DISK_CHECK_INTERVAL_BYTES

        try:
            conn = self._open_connection(self._download_timeout)
            conn.request('GET', safe_path, body=None, headers=req_headers)
            resp = conn.getresponse()
            status = int(resp.status)

            if 300 <= status < 400:
                raise CloudDavError('云端返回重定向响应，已按安全策略禁止跟随并中止操作', status=502)
            if status == 404:
                raise CloudDavError('云端未找到该备份文件，请先刷新云端列表', status=404)
            if status != 200:
                self._raise_for_common_status(status, '云端下载')

            raw_cl = _get_resp_header(resp, 'Content-Length')
            if raw_cl is not None and str(raw_cl).strip() != '':
                s_cl = str(raw_cl).strip()
                if not s_cl.isdigit():
                    raise CloudDavError('云端响应文件大小头异常，已中止下载', status=502)
                expected_len = int(s_cl)
                if expected_len <= 0:
                    raise CloudDavError('云端备份文件为空，已中止下载', status=400)
                if expected_len > max_bytes:
                    raise CloudDavError('云端备份文件超出安全下载大小上限，已中止下载', status=413)
                self._check_free_disk_space(bdir_real, required_bytes=expected_len)

            if on_progress is not None:
                on_progress(0, expected_len or 0)

            with dest_file.open('xb') as out_fh:
                while True:
                    chunk = resp.read(STREAM_CHUNK_SIZE)
                    if not chunk:
                        break
                    bytes_received += len(chunk)
                    if bytes_received > max_bytes:
                        raise CloudDavError('云端备份文件实际大小超出安全下载上限，已中止下载', status=413)
                    if expected_len is not None and bytes_received > expected_len:
                        raise CloudDavError('云端下载字节数超出响应头声明，已中止并丢弃临时文件', status=502)
                    if bytes_received >= next_disk_check:
                        rem = (expected_len - bytes_received) if expected_len is not None else 0
                        self._check_free_disk_space(bdir_real, required_bytes=max(0, rem))
                        next_disk_check = bytes_received + _DISK_CHECK_INTERVAL_BYTES
                    hasher.update(chunk)
                    out_fh.write(chunk)
                    if on_progress is not None:
                        on_progress(bytes_received, expected_len or 0)
                out_fh.flush()
                os.fsync(out_fh.fileno())
        except CloudDavError:
            raise
        except ssl.SSLError:
            raise CloudDavError('HTTPS TLS 证书校验或安全连接失败，已中止下载', status=502)
        except (TimeoutError, socket.timeout):
            raise CloudDavError('从坚果云下载超时，请检查网络后重试', status=504)
        except socket.gaierror:
            raise CloudDavError('无法解析坚果云域名，请检查网络连接', status=502)
        except (http.client.HTTPException, OSError):
            raise CloudDavError('下载云端备份失败或本地写入受阻，已中止并清理临时文件', status=502)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

        if bytes_received <= 0:
            raise CloudDavError('云端备份文件为空，已丢弃临时文件', status=400)
        if expected_len is not None and bytes_received != expected_len:
            raise CloudDavError('云端下载数据不完整（长度与响应头不一致），已丢弃临时文件', status=502)
        return bytes_received, hasher.hexdigest()

    def _raise_for_common_status(self, status, context_label):
        if status == 401:
            raise CloudDavError('坚果云账号或专用应用密码无效，请核对后重试', status=401)
        if status == 403:
            raise CloudDavError('坚果云拒绝访问目标目录，请检查应用密码与权限', status=403)
        if status == 429:
            raise CloudDavError('坚果云请求过于频繁，请稍后重试', status=429)
        if 500 <= status <= 599:
            raise CloudDavError('坚果云服务暂时不可用，请稍后重试', status=502)
        raise CloudDavError(f'{context_label}返回异常状态（HTTP {status}），请稍后重试', status=502)

    def _propfind_target_dir(self, auth_header):
        status = self._send_dav_request(
            'PROPFIND',
            DAV_BASE_PATH,
            auth_header=auth_header,
            headers={
                'Depth': '0',
                'Content-Type': 'application/xml; charset=utf-8',
                'Content-Length': str(len(_PROPFIND_BODY)),
            },
            body=_PROPFIND_BODY,
            timeout=self._connect_timeout,
        )
        if status in (200, 207):
            return True
        if status == 404:
            return False
        self._raise_for_common_status(status, '坚果云目录探测')

    def _mkcol_target_dir(self, auth_header):
        status = self._send_dav_request(
            'MKCOL',
            DAV_BASE_PATH,
            auth_header=auth_header,
            headers={'Content-Length': '0'},
            body=b'',
            timeout=self._connect_timeout,
        )
        if status in (200, 201, 204, 405):
            return True
        if status == 409:
            raise CloudDavError('无法在坚果云创建 PaperSpace 目录，请确认已开启 WebDAV 权限', status=409)
        self._raise_for_common_status(status, '创建云端目录')

    def _execute_test(self, auth_header):
        self._set_phase('testing', '正在测试坚果云 WebDAV 连接（PROPFIND Depth 0）…')
        dir_exists = self._propfind_target_dir(auth_header)
        now_iso = backup_local._format_iso(self._now())
        msg = (
            '坚果云连接测试通过，目标目录 /dav/PaperSpace/ 可访问'
            if dir_exists
            else '坚果云连接测试通过（云端 PaperSpace 目录将在首次上传时按需创建）'
        )
        return {
            'action': 'test',
            'ok': True,
            'at': now_iso,
            'endpoint': DAV_ROOT_URL,
            'dir_exists': dir_exists,
            'message': msg,
        }

    def _execute_list(self, auth_header):
        self._set_phase('listing', '正在获取坚果云备份列表（PROPFIND Depth 1）…')
        status, body = self._send_dav_request(
            'PROPFIND',
            DAV_BASE_PATH,
            auth_header=auth_header,
            headers={
                'Depth': '1',
                'Content-Type': 'application/xml; charset=utf-8',
                'Content-Length': str(len(_PROPFIND_LIST_BODY)),
            },
            body=_PROPFIND_LIST_BODY,
            timeout=self._connect_timeout,
            read_body_limit=int(self._limits['max_propfind_bytes']),
        )
        now_iso = backup_local._format_iso(self._now())
        if status == 404:
            return {
                'action': 'list',
                'ok': True,
                'at': now_iso,
                'endpoint': DAV_ROOT_URL,
                'dir_exists': False,
                'remote_backups': [],
                'remote_count': 0,
                'ignored_count': 0,
                'conflict_summary': '',
                'message': '云端目录 /dav/PaperSpace/ 尚未创建，暂无可下载的云端备份',
            }
        if status not in (200, 207):
            self._raise_for_common_status(status, '获取云端备份列表')

        self._set_phase('parsing', '正在安全解析云端备份列表并检测多设备冲突…')
        raw_items, ignored_count = _parse_propfind_xml(body, limits=self._limits)
        local_backups = self._new_verifier()._scan_backups()
        enriched, conflict_summary = self._enrich_remote_items(raw_items, local_backups)
        msg = (
            f'已获取 {len(enriched)} 个云端备份版本'
            + (f'（已忽略 {ignored_count} 项非本软件格式或目录项）' if ignored_count else '')
            if enriched
            else '云端 /dav/PaperSpace/ 中暂无本软件上传格式的 ZIP 备份'
        )
        return {
            'action': 'list',
            'ok': True,
            'at': now_iso,
            'endpoint': DAV_ROOT_URL,
            'dir_exists': True,
            'remote_backups': enriched,
            'remote_count': len(enriched),
            'ignored_count': ignored_count,
            'conflict_summary': conflict_summary,
            'message': msg,
        }

    def _find_local_duplicate(self, bdir_real, target_size, target_sha256, preferred_name=None):
        """Return existing local backup filename in bdir_real with identical SHA-256, or None."""
        checked = set()
        if preferred_name:
            cand = bdir_real / preferred_name
            checked.add(preferred_name)
            try:
                if (
                    cand.exists()
                    and not backup_local.is_reparse_or_symlink(cand)
                    and backup_local._verify_inside_root(cand, bdir_real)
                ):
                    st = os.lstat(cand)
                    if stat.S_ISREG(st.st_mode) and int(st.st_size) == target_size:
                        if _sha256_file(cand) == target_sha256:
                            return preferred_name
            except OSError:
                pass

        try:
            with os.scandir(bdir_real) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            return None

        for entry in entries:
            name = entry.name
            if name in checked or name.startswith('.') or not name.lower().endswith('.zip'):
                continue
            cand = Path(entry.path)
            try:
                if entry.is_symlink() or backup_local.is_reparse_or_symlink(cand):
                    continue
                if not backup_local._verify_inside_root(cand, bdir_real):
                    continue
                st = os.lstat(cand)
                if not stat.S_ISREG(st.st_mode) or int(st.st_size) != target_size:
                    continue
                if _sha256_file(cand) == target_sha256:
                    return name
            except OSError:
                continue
        return None

    def _commit_downloaded_backup(self, tmp_zip_path, bdir_real, remote_filename, dl_size, dl_sha256):
        """Commit verified temp ZIP atomically without overwriting existing files.

        Returns tuple: (outcome, saved_filename, existing_filename)
        where outcome is one of 'duplicate_skipped', 'saved', 'saved_conflict_copy'.
        """
        dup_name = self._find_local_duplicate(bdir_real, dl_size, dl_sha256, preferred_name=remote_filename)
        if dup_name is not None:
            return 'duplicate_skipped', '', dup_name

        primary_dest = bdir_real / remote_filename
        if not primary_dest.exists() and not backup_local.is_reparse_or_symlink(primary_dest):
            try:
                backup_local._atomic_commit_no_overwrite(tmp_zip_path, primary_dest)
                return 'saved', remote_filename, ''
            except FileExistsError:
                dup_name = self._find_local_duplicate(bdir_real, dl_size, dl_sha256, preferred_name=remote_filename)
                if dup_name is not None:
                    return 'duplicate_skipped', '', dup_name

        # Same filename already exists locally with different content: keep both!
        stem = remote_filename[:-4]
        stamp = self._now().strftime('%Y%m%d-%H%M%S')
        candidates = [f'{stem}-conflict-{stamp}.zip']
        candidates.extend(f'{stem}-conflict-{stamp}-{idx:02d}.zip' for idx in range(2, 100))
        candidates.extend(f'{stem}-conflict-{stamp}-{secrets.token_hex(3)}.zip' for _ in range(16))

        for cand_name in candidates:
            try:
                restore_local._validate_single_name(cand_name, label='冲突副本文件名')
            except restore_local.RestoreError:
                continue
            dest = bdir_real / cand_name
            if dest.exists() or backup_local.is_reparse_or_symlink(dest):
                continue
            try:
                backup_local._atomic_commit_no_overwrite(tmp_zip_path, dest)
                return 'saved_conflict_copy', cand_name, remote_filename
            except FileExistsError:
                continue
            except OSError:
                if dest.exists():
                    continue
                raise

        raise CloudDavError('无法为同名不同内容备份分配冲突副本文件名，请稍后重试', status=500)

    def _execute_download(self, remote_filename, auth_header):
        parsed = _validate_remote_backup_filename(remote_filename)
        remote_path = DAV_BASE_PATH + remote_filename
        _, bdir_real = self._ensure_safe_backup_dir()
        self._check_free_disk_space(bdir_real, required_bytes=0)

        stage_root = None
        try:
            stage_root = bdir_real / f'.cdl-{secrets.token_hex(6)}'
            stage_root.mkdir(mode=0o700, exist_ok=False)
            stage_real = Path(os.path.realpath(stage_root))
            if not backup_local._verify_inside_root(stage_real, bdir_real):
                raise CloudDavError('下载暂存目录路径校验失败，已中止下载', status=500)
            stage_backup_dir = stage_real / BACKUP_DIR_NAME
            stage_backup_dir.mkdir(mode=0o700, exist_ok=False)
            tmp_zip_path = stage_backup_dir / remote_filename

            self._set_phase(
                'downloading',
                f'正在流式下载云端备份 {remote_filename}…',
                remote_filename=remote_filename,
                bytes_received=0,
                bytes_total=0,
            )

            last_reported = [0]

            def on_progress(received, total):
                if received == 0 or (total > 0 and received >= total) or received - last_reported[0] >= STREAM_CHUNK_SIZE:
                    last_reported[0] = received
                    with self._lock:
                        self._bytes_received = received
                        self._bytes_total = total

            dl_size, dl_sha256 = self._stream_download_to_file(
                remote_path,
                tmp_zip_path,
                bdir_real,
                auth_header=auth_header,
                on_progress=on_progress,
            )

            self._set_phase(
                'verifying',
                f'正在使用 8.2 校验引擎核对 {remote_filename} 完整性与安全性…',
                remote_filename=remote_filename,
                bytes_received=dl_size,
                bytes_total=dl_size,
            )
            verifier = self._new_verifier(root_override=stage_real)
            try:
                verify_res = verifier._execute_verify_or_restore('verify', remote_filename)
            except restore_local.RestoreError as exc:
                raise CloudDavError(f'下载的云端备份未通过 8.2 完整性校验，已丢弃：{exc}', status=exc.status)
            except (zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error, EOFError):
                raise CloudDavError('下载的云端备份不是有效的 ZIP 文件或数据已损坏，已丢弃', status=400)
            except sqlite3.Error:
                raise CloudDavError('下载的云端备份数据库校验失败，已丢弃', status=400)
            except OSError:
                raise CloudDavError('校验下载的云端备份时读取失败，已丢弃', status=500)

            if int(verify_res.get('size_bytes', -1)) != dl_size:
                raise CloudDavError('下载的临时备份文件在校验过程中发生变化，已丢弃', status=409)

            self._set_phase('committing', '正在比对本地备份并安全提交至「本地备份」…')
            outcome, saved_filename, existing_filename = self._commit_downloaded_backup(
                tmp_zip_path,
                bdir_real,
                remote_filename,
                dl_size,
                dl_sha256,
            )

            now_iso = backup_local._format_iso(self._now())
            counts = verify_res.get('counts') or {}
            items = list(verify_res.get('items') or [])
            if outcome == 'duplicate_skipped':
                if existing_filename == remote_filename:
                    msg = f'本地已存在内容完全相同的备份文件 {existing_filename}，本次未重复保存（未覆盖原文件）'
                else:
                    msg = f'本地已存在内容完全相同的备份文件 {existing_filename}（SHA-256 一致），本次未重复保存'
            elif outcome == 'saved_conflict_copy':
                msg = (
                    f'检测到同名不同内容冲突：已保留原文件 {existing_filename}，'
                    f'并将云端版本另存为 {saved_filename}（已通过 8.2 校验，未修改正式库）'
                )
            else:
                msg = f'已下载并通过 8.2 校验，保存至「本地备份/{saved_filename}」（未修改正式库）'

            return {
                'action': 'download',
                'ok': True,
                'at': now_iso,
                'endpoint': DAV_ROOT_URL,
                'remote_filename': remote_filename,
                'remote_path': remote_path,
                'device_id': parsed['device_id'],
                'backup_at': parsed['backup_at'],
                'outcome': outcome,
                'saved': outcome != 'duplicate_skipped',
                'duplicate': outcome == 'duplicate_skipped',
                'conflict': outcome == 'saved_conflict_copy',
                'saved_filename': saved_filename,
                'existing_filename': existing_filename,
                'size_bytes': dl_size,
                'sha256': dl_sha256,
                'verified_files': int(counts.get('total_files', 0)),
                'indexed_pdfs': int(counts.get('indexed_pdfs', 0)),
                'counts': dict(counts),
                'items': items,
                'message': msg,
            }
        finally:
            if stage_root is not None:
                shutil.rmtree(stage_root, ignore_errors=True)

    def _execute_upload(self, filename, auth_header):
        self._set_phase('verifying', f'正在上传前校验 {filename} 完整性与路径安全…')
        verifier = self._new_verifier()
        try:
            verify_res = verifier._execute_verify_or_restore('verify', filename)
            _, zip_path, zip_size = verifier._resolve_backup_zip(filename)
        except restore_local.RestoreError as exc:
            raise CloudDavError(f'上传前 8.2 校验未通过：{exc}', status=exc.status)
        except (zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error, EOFError):
            raise CloudDavError('上传前校验未通过：备份包不是有效的 ZIP 文件或数据已损坏', status=400)
        except sqlite3.Error:
            raise CloudDavError('上传前校验未通过：备份包内数据库校验失败', status=400)
        except OSError:
            raise CloudDavError('上传前读取本地备份文件失败，请检查权限或文件占用', status=500)

        if int(verify_res.get('size_bytes', -1)) != zip_size or zip_size <= 0:
            raise CloudDavError('本地备份文件在校验后发生变化，已中止上传', status=409)

        self._set_phase('connecting', '正在连接坚果云并检查 PaperSpace 目录…', bytes_sent=0, bytes_total=zip_size)
        dir_exists = self._propfind_target_dir(auth_header)
        created_dir = False
        if not dir_exists:
            self._set_phase('creating_dir', '云端目录尚未创建，正在按需创建 PaperSpace 目录…')
            self._mkcol_target_dir(auth_header)
            created_dir = True

        remote_name = self._build_remote_filename(filename)
        remote_path = DAV_BASE_PATH + remote_name
        self._set_phase(
            'uploading',
            f'正在流式上传至坚果云 {remote_name}…',
            remote_filename=remote_name,
            bytes_sent=0,
            bytes_total=zip_size,
        )

        last_reported = [0]

        def on_progress(sent, total):
            if sent >= total or sent - last_reported[0] >= STREAM_CHUNK_SIZE:
                last_reported[0] = sent
                with self._lock:
                    self._bytes_sent = sent
                    self._bytes_total = total

        try:
            if backup_local.is_reparse_or_symlink(zip_path):
                raise CloudDavError('目标备份文件为符号链接或重解析点，已中止上传', status=400)
            with zip_path.open('rb') as fh:
                st = os.fstat(fh.fileno())
                if not stat.S_ISREG(st.st_mode) or int(st.st_size) != zip_size:
                    raise CloudDavError('本地备份文件状态异常或已发生变化，已中止上传', status=409)
                reader = _StreamingFileReader(fh, zip_size, chunk_size=STREAM_CHUNK_SIZE, on_progress=on_progress)
                status = self._send_dav_request(
                    'PUT',
                    remote_path,
                    auth_header=auth_header,
                    headers={
                        'Content-Type': 'application/zip',
                        'Content-Length': str(zip_size),
                        'If-None-Match': '*',
                    },
                    body=reader,
                    timeout=self._upload_timeout,
                )
        except CloudDavError:
            raise
        except OSError:
            raise CloudDavError('读取本地备份文件失败，上传已中止', status=500)

        if status == 412:
            raise CloudDavError('云端已存在同名文件，已按防覆盖策略中止上传（未覆盖或删除云端文件）', status=409)
        if status in (404, 409):
            raise CloudDavError('云端目标目录不存在或状态冲突，上传未完成，请重试', status=409)
        if status in (413, 507):
            raise CloudDavError('坚果云存储空间不足或超出单文件限制，上传未完成', status=507)
        if status not in (200, 201, 204):
            self._raise_for_common_status(status, '云端上传')
        if reader.bytes_sent != zip_size:
            raise CloudDavError('流式上传字节数不完整，请重试', status=502)

        now_iso = backup_local._format_iso(self._now())
        counts = verify_res.get('counts') or {}
        return {
            'action': 'upload',
            'ok': True,
            'at': now_iso,
            'filename': filename,
            'remote_filename': remote_name,
            'remote_path': remote_path,
            'endpoint': DAV_ROOT_URL,
            'size_bytes': zip_size,
            'created_dir': created_dir,
            'verified_files': int(counts.get('total_files', 0)),
            'indexed_pdfs': int(counts.get('indexed_pdfs', 0)),
            'items': list(verify_res.get('items') or []),
            'message': f'已上传至坚果云 PaperSpace/{remote_name}（未覆盖或删除云端旧文件）',
        }

    def _run_worker(self, action, filename, auth_header, scrub_secrets):
        try:
            if action == 'test':
                result = self._execute_test(auth_header)
            elif action == 'list':
                result = self._execute_list(auth_header)
            elif action == 'download':
                result = self._execute_download(filename, auth_header)
            else:
                result = self._execute_upload(filename, auth_header)
        except Exception as exc:
            raw_msg = str(exc) if isinstance(exc, CloudDavError) else ''
            err_msg = _sanitize_error_message(
                raw_msg,
                secrets_to_scrub=scrub_secrets,
                fallback='坚果云 WebDAV 操作失败，请检查账号、专用应用密码与网络连接后重试',
            )
            now_iso = backup_local._format_iso(self._now())
            fail_rec = {
                'action': action,
                'ok': False,
                'at': now_iso,
                'endpoint': DAV_ROOT_URL,
                'error': err_msg,
                'message': err_msg,
            }
            if filename:
                if action == 'download':
                    fail_rec['remote_filename'] = filename
                else:
                    fail_rec['filename'] = filename
            with self._lock:
                self._last_error = err_msg
                self._last_result = fail_rec
                if action == 'test':
                    self._last_test = fail_rec
                elif action == 'list':
                    self._last_list = fail_rec
                elif action == 'download':
                    self._last_download = fail_rec
                else:
                    self._last_upload = fail_rec
                self._running = False
                self._current_action = ''
                self._current_filename = ''
                self._current_remote_filename = ''
                self._phase = ''
                self._phase_message = ''
                self._started_at = ''
                self._bytes_sent = 0
                self._bytes_received = 0
                self._bytes_total = 0
                self._active_thread = None
            return
        finally:
            auth_header = ''
            scrub_secrets = ()

        with self._lock:
            self._last_error = ''
            self._last_result = result
            if action == 'test':
                self._last_test = result
            elif action == 'list':
                self._last_list = result
                self._remote_backups = [dict(x) for x in (result.get('remote_backups') or [])]
                self._remote_listed_at = result.get('at') or ''
                self._remote_dir_exists = result.get('dir_exists')
            elif action == 'download':
                self._last_download = result
            else:
                self._last_upload = result
            self._running = False
            self._current_action = ''
            self._current_filename = ''
            self._current_remote_filename = ''
            self._phase = ''
            self._phase_message = ''
            self._started_at = ''
            self._bytes_sent = 0
            self._bytes_received = 0
            self._bytes_total = 0
            self._active_thread = None

    def _start_task(
        self,
        action,
        filename,
        remote_filename,
        phase,
        phase_message,
        auth_header,
        scrub,
        *,
        background=True,
    ):
        with self._lock:
            if self._stopping:
                raise CloudDavError('程序正在退出，暂不启动坚果云任务', status=503)
            if self._running:
                raise CloudDavBusyError(
                    '已有坚果云任务正在后台进行，请等待当前任务完成',
                    current=self._build_status_unlocked(),
                )
            self._running = True
            self._current_action = action
            self._current_filename = filename
            self._current_remote_filename = remote_filename
            self._started_at = backup_local._format_iso(self._now())
            self._phase = phase
            self._phase_message = phase_message
            self._bytes_sent = 0
            self._bytes_received = 0
            self._bytes_total = 0
            self._last_error = ''
            if background:
                t = threading.Thread(
                    target=self._run_worker,
                    args=(action, filename or remote_filename, auth_header, scrub),
                    name=f'PaperSpaceCloudDav-{action}',
                    daemon=True,
                )
                self._active_thread = t
                t.start()
                status = self._build_status_unlocked()
                status['started'] = True
                return status

        self._run_worker(action, filename or remote_filename, auth_header, scrub)
        with self._lock:
            status = self._build_status_unlocked()
            status['started'] = True
            return status

    def start_test(self, username, password, *, background=True):
        with self._lock:
            if self._stopping:
                raise CloudDavError('程序正在退出，暂不启动坚果云连接测试', status=503)
        user, pwd = _validate_credentials(username, password)
        auth_header, b64_token = _make_basic_auth(user, pwd)
        scrub = (user, pwd, auth_header, b64_token)
        del user, pwd, b64_token
        return self._start_task(
            'test',
            '',
            '',
            'testing',
            '正在测试坚果云 WebDAV 连接…',
            auth_header,
            scrub,
            background=background,
        )

    def start_list(self, username, password, *, background=True):
        with self._lock:
            if self._stopping:
                raise CloudDavError('程序正在退出，暂不启动坚果云列表获取任务', status=503)
        user, pwd = _validate_credentials(username, password)
        auth_header, b64_token = _make_basic_auth(user, pwd)
        scrub = (user, pwd, auth_header, b64_token)
        del user, pwd, b64_token
        return self._start_task(
            'list',
            '',
            '',
            'listing',
            '正在获取坚果云备份列表…',
            auth_header,
            scrub,
            background=background,
        )

    def start_download(self, filename, username, password, *, confirm=False, background=True):
        if confirm is not True:
            raise CloudDavError('请先明确确认下载该云端备份到本地备份目录后再继续', status=400)
        with self._lock:
            if self._stopping:
                raise CloudDavError('程序正在退出，暂不启动坚果云下载任务', status=503)
        user, pwd = _validate_credentials(username, password)
        auth_header, b64_token = _make_basic_auth(user, pwd)
        scrub = (user, pwd, auth_header, b64_token)
        del user, pwd, b64_token

        parsed = _validate_remote_backup_filename(filename)
        clean_name = parsed['filename']
        return self._start_task(
            'download',
            clean_name,
            clean_name,
            'downloading',
            f'正在准备下载云端备份 {clean_name}…',
            auth_header,
            scrub,
            background=background,
        )

    def start_upload(self, filename, username, password, *, confirm=False, background=True):
        if confirm is not True:
            raise CloudDavError('请先明确确认备份包包含原文与私人笔记且未加密后再上传', status=400)
        with self._lock:
            if self._stopping:
                raise CloudDavError('程序正在退出，暂不启动坚果云上传任务', status=503)
        user, pwd = _validate_credentials(username, password)
        auth_header, b64_token = _make_basic_auth(user, pwd)
        scrub = (user, pwd, auth_header, b64_token)
        del user, pwd, b64_token

        try:
            clean_name = restore_local._validate_single_name(filename, label='备份文件名')
            self._new_verifier()._resolve_backup_zip(clean_name)
        except restore_local.RestoreError as exc:
            raise CloudDavError(str(exc), status=exc.status)

        return self._start_task(
            'upload',
            clean_name,
            '',
            'verifying',
            f'正在准备校验并上传 {clean_name}…',
            auth_header,
            scrub,
            background=background,
        )

    def wait_for_idle(self, timeout=60.0):
        with self._lock:
            t = self._active_thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)
        with self._lock:
            return not self._running

    def shutdown(self, timeout=120.0):
        """Block new cloud tasks and wait for any in-flight task to finish safely."""
        with self._lock:
            self._stopping = True
            t = self._active_thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)
        with self._lock:
            return not self._running
