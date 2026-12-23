"""Local backup verification and isolated restore engine for PaperSpace (8.2).

Standard library only. Reuses 8.1 backup_local constants and safety primitives.
Strictly accepts only 8.1 local ZIP backups inside <root>/本地备份, validates
archive structure, path whitelist, manifest file set/sizes/SHA-256, SQLite
PRAGMA quick_check, and indexed PDF hashes without using ZipFile.extractall().
Restores only into a fresh timestamped directory under <root>/恢复副本, never
modifying, replacing, or executing anything in the active library.
"""

from contextlib import closing
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import zipfile
import zlib

import backup_local

BACKUP_DIR_NAME = backup_local.BACKUP_DIR_NAME
LIBRARY_DIR_NAME = backup_local.LIBRARY_DIR_NAME
LOCAL_DATA_DIR_NAME = backup_local.LOCAL_DATA_DIR_NAME
DB_FILE_NAME = backup_local.DB_FILE_NAME
WATCH_CONFIG_NAME = backup_local.WATCH_CONFIG_NAME
GLOSSARY_FILE_NAME = backup_local.GLOSSARY_FILE_NAME
READING_ARCHIVE_DIR_NAME = backup_local.READING_ARCHIVE_DIR_NAME
INCLUDE_LIBRARY_AREAS = backup_local.INCLUDE_LIBRARY_AREAS
MANIFEST_NAME = backup_local.MANIFEST_NAME
MANIFEST_SCHEMA_VERSION = backup_local.MANIFEST_SCHEMA_VERSION
APP_BACKUP_VERSION = backup_local.APP_BACKUP_VERSION
BACKUP_PREFIX = backup_local.BACKUP_PREFIX

RESTORE_DIR_NAME = '恢复副本'
RESTORE_PREFIX = 'PaperSpace-恢复-'
RESTORE_STAGE_PREFIX = '.restore-tmp-'
RESTORE_README_NAME = '恢复使用说明.txt'
BACKUP_FORMAT_ID = 'paperspace-local-backup'

DB_ARC_PATH = f'{LOCAL_DATA_DIR_NAME}/{DB_FILE_NAME}'
WATCH_ARC_PATH = f'{LOCAL_DATA_DIR_NAME}/{WATCH_CONFIG_NAME}'
ALLOWED_GLOSSARY_PATHS = frozenset({
    f'PaperSpace/翻译模型/{GLOSSARY_FILE_NAME}',
    f'{LOCAL_DATA_DIR_NAME}/{GLOSSARY_FILE_NAME}',
})
VALID_CATEGORIES = frozenset({
    'database', 'pdf', 'metadata', 'note', 'reading_output', 'glossary', 'watch_config',
})
_CAT_COUNT_KEY = {
    'pdf': 'pdfs',
    'metadata': 'metadata',
    'note': 'notes',
    'reading_output': 'reading_outputs',
    'database': 'database',
    'glossary': 'glossary',
    'watch_config': 'watch_config',
}

_BLOCKED_SCRIPT_SUFFIXES = frozenset({
    '.bat', '.cmd', '.ps1', '.vbs', '.vbe', '.js', '.jse', '.mjs', '.cjs',
    '.wsf', '.wsh', '.py', '.pyw', '.sh', '.msi', '.msp', '.com', '.scr',
    '.lnk', '.reg', '.hta', '.pif', '.cpl', '.jar',
})
_BLOCKED_RESTORE_OUTPUT_SUFFIXES = backup_local._BLOCKED_OUTPUT_SUFFIXES | _BLOCKED_SCRIPT_SUFFIXES

_WIN_RESERVED_NAMES = frozenset({
    'CON', 'PRN', 'AUX', 'NUL', 'CLOCK$', 'CONIN$', 'CONOUT$',
    *(f'COM{i}' for i in range(0, 10)),
    *(f'LPT{i}' for i in range(0, 10)),
})
_INVALID_SEG_CHARS_RE = re.compile(r'[\x00-\x1f\x7f<>:"|?*]')
_SQLITE_MAGIC = b'SQLite format 3\x00'
_CHUNK_SIZE = backup_local._CHUNK_SIZE
_SHA256_RE = backup_local._SHA256_RE
_FILE_ATTRIBUTE_REPARSE_POINT = backup_local._FILE_ATTRIBUTE_REPARSE_POINT

DEFAULT_LIMITS = {
    'max_entries': 50_000,
    'max_manifest_bytes': 16 * 1024 * 1024,
    'max_single_file_bytes': 512 * 1024 * 1024,
    'max_total_bytes': 10 * 1024 * 1024 * 1024,
    'max_ratio': 100,
    'ratio_min_bytes': 1 * 1024 * 1024,
    'total_ratio_min_bytes': 5 * 1024 * 1024,
    'max_memory_db_bytes': 64 * 1024 * 1024,
}


class RestoreError(Exception):
    """User-safe verification/restore error."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


class RestoreBusyError(RestoreError):
    """Raised when a verify or restore task is already running."""

    def __init__(self, message, current=None):
        super().__init__(message, status=409)
        self.current = current


def _is_win_reserved_segment(segment):
    head = segment.split('.', 1)[0].rstrip(' ').upper()
    if head in _WIN_RESERVED_NAMES:
        return True
    try:
        return Path(segment).is_reserved()
    except (ValueError, OSError):
        return True


def _validate_single_name(name, label='名称'):
    if type(name) is not str or not name or name != name.strip():
        raise RestoreError(f'{label}无效', status=400)
    if len(name) > 255:
        raise RestoreError(f'{label}过长', status=400)
    if '/' in name or '\\' in name or ':' in name:
        raise RestoreError(f'{label}不能包含路径分隔符或外部路径', status=400)
    if name in ('.', '..') or name.startswith('.'):
        raise RestoreError(f'{label}不能为隐藏名或相对跳转名', status=400)
    if name.endswith(('.', ' ')):
        raise RestoreError(f'{label}包含不安全的结尾字符', status=400)
    if _INVALID_SEG_CHARS_RE.search(name) or _is_win_reserved_segment(name):
        raise RestoreError(f'{label}包含非法或保留字符', status=400)
    return name


def _validate_zip_member_path(raw_name):
    if type(raw_name) is not str or not raw_name:
        raise RestoreError('备份包包含空路径条目，已拒绝处理', status=400)
    if len(raw_name) > 512:
        raise RestoreError('备份包包含超长路径条目，已拒绝处理', status=400)
    if '\\' in raw_name or ':' in raw_name:
        raise RestoreError('备份包包含非法分隔符或盘符路径，已拒绝处理', status=400)
    if raw_name.startswith('/') or raw_name.endswith('/') or '//' in raw_name:
        raise RestoreError('备份包包含绝对路径或空目录段，已拒绝处理', status=400)
    if _INVALID_SEG_CHARS_RE.search(raw_name):
        raise RestoreError('备份包路径包含非法或控制字符，已拒绝处理', status=400)
    parts = raw_name.split('/')
    if len(parts) > 16:
        raise RestoreError('备份包路径层级过深，已拒绝处理', status=400)
    for part in parts:
        if part in ('', '.', '..'):
            raise RestoreError('备份包包含路径穿越条目，已拒绝处理', status=400)
        if part.endswith(('.', ' ')) or _is_win_reserved_segment(part):
            raise RestoreError('备份包包含系统保留名或不安全结尾字符，已拒绝处理', status=400)
    return parts


def _validate_whitelisted_entry(arc_path, category):
    if arc_path == MANIFEST_NAME:
        raise RestoreError('manifest.json 不得出现在文件清单中', status=400)
    if type(category) is not str or category not in VALID_CATEGORIES:
        raise RestoreError(f'manifest.json 包含未知文件类别：{category}', status=400)

    parts = _validate_zip_member_path(arc_path)
    if any(seg.startswith('.') for seg in parts[:-1]):
        raise RestoreError(f'备份包包含隐藏目录路径：{arc_path}', status=400)

    if category == 'database':
        if arc_path != DB_ARC_PATH:
            raise RestoreError(f'数据库路径不在白名单内：{arc_path}', status=400)
        return
    if category == 'watch_config':
        if arc_path != WATCH_ARC_PATH:
            raise RestoreError(f'自动导入配置路径不在白名单内：{arc_path}', status=400)
        return
    if category == 'glossary':
        if arc_path not in ALLOWED_GLOSSARY_PATHS:
            raise RestoreError(f'术语表路径不在白名单内：{arc_path}', status=400)
        return

    # Library areas: 论文库/(已归档|待确认)/...
    if len(parts) < 3 or parts[0] != LIBRARY_DIR_NAME or parts[1] not in INCLUDE_LIBRARY_AREAS:
        raise RestoreError(f'备份路径超出论文库允许范围：{arc_path}', status=400)

    name = parts[-1]
    if backup_local._is_temp_or_ignored_name(name):
        raise RestoreError(f'备份包包含临时或忽略文件：{arc_path}', status=400)

    low = name.lower()
    suffix = Path(name).suffix.lower()
    in_reading = READING_ARCHIVE_DIR_NAME in parts[2:-1]

    if category == 'reading_output':
        if not in_reading or len(parts) < 4:
            raise RestoreError(f'阅读成果路径不在允许目录内：{arc_path}', status=400)
        if suffix in _BLOCKED_RESTORE_OUTPUT_SUFFIXES:
            raise RestoreError(f'阅读成果包含被禁止的文件类型：{arc_path}', status=400)
        return

    if in_reading:
        raise RestoreError(f'阅读成果目录中存在类别不匹配的条目：{arc_path}', status=400)
    if category == 'pdf':
        if suffix != '.pdf':
            raise RestoreError(f'PDF 条目扩展名不匹配：{arc_path}', status=400)
    elif category == 'metadata':
        if low != 'metadata.json':
            raise RestoreError(f'元数据文件名不在白名单内：{arc_path}', status=400)
    elif category == 'note':
        if suffix != '.md':
            raise RestoreError(f'笔记文件扩展名不在白名单内：{arc_path}', status=400)


def _check_ratio_bomb(actual_bytes, compress_size, *, min_bytes, max_ratio, label):
    if actual_bytes >= min_bytes:
        denom = compress_size if compress_size > 0 else 1
        if actual_bytes > denom * max_ratio:
            raise RestoreError(f'{label}检测到异常压缩比，疑似解压炸弹，已拒绝处理', status=400)


def _ensure_safe_stage_parents(stage_real, rel_parts):
    """Create intermediate directories inside stage_real while rejecting any symlink/reparse."""
    cur = stage_real
    for seg in rel_parts[:-1]:
        cur = cur / seg
        if backup_local.is_reparse_or_symlink(cur):
            raise RestoreError('恢复暂存目录存在不安全的链接，已中止恢复', status=500)
        if cur.exists():
            st = os.lstat(cur)
            if not stat.S_ISDIR(st.st_mode):
                raise RestoreError('恢复路径发生文件与目录冲突，已中止恢复', status=400)
        else:
            cur.mkdir(exist_ok=False)
        if backup_local.is_reparse_or_symlink(cur) or not backup_local._verify_inside_root(cur, stage_real):
            raise RestoreError('恢复暂存目录路径安全校验失败，已中止恢复', status=500)
    dest = cur / rel_parts[-1]
    if dest.exists() or backup_local.is_reparse_or_symlink(dest):
        raise RestoreError('检测到危险覆盖冲突，已中止恢复', status=400)
    return dest


def _build_restore_readme(*, restored_at, source_filename, manifest_created_at, dir_name, counts, items, total_bytes):
    lines = [
        'PaperSpace 独立恢复副本使用说明',
        '================================',
        '',
        f'恢复时间：{restored_at}',
        f'来源备份：{source_filename}',
        f'备份时间：{manifest_created_at or "未知"}',
        f'恢复目录：{RESTORE_DIR_NAME}/{dir_name}',
        '',
        '【安全说明】',
        '1. 本目录为完全独立的恢复副本，本次操作未修改、未覆盖、未替换您当前的正式论文库。',
        '2. 系统已对备份包完成 8.1 格式、路径白名单、manifest 清单与每项 SHA-256、',
        '   SQLite 数据库 quick_check 以及论文索引与实际 PDF 哈希一致性校验。',
        '3. 恢复出的配置与数据文件仅按原相对结构静默存放，不会被自动加载、生效或执行。',
        '',
        '【恢复内容摘要】',
        f'- 校验结果：全部通过（db quick_check = ok）',
        f'- 文件总数：{counts.get("total_files", 0)} 个（共 {total_bytes} 字节）',
        f'- 论文 PDF：{counts.get("pdfs", 0)} 篇（数据库索引核对 {counts.get("indexed_pdfs", 0)} 篇）',
        f'- 元数据：{counts.get("metadata", 0)} 份 / 笔记：{counts.get("notes", 0)} 份 / 阅读成果：{counts.get("reading_outputs", 0)} 份',
        f'- 包含项目：{"、".join(items) if items else "数据库与论文库数据"}',
        '',
        '【目录结构】',
        f'- {LIBRARY_DIR_NAME}/已归档 与 {LIBRARY_DIR_NAME}/待确认：恢复的论文 PDF、metadata.json、笔记与阅读成果。',
        f'- {LOCAL_DATA_DIR_NAME}/{DB_FILE_NAME}：恢复的论文索引数据库快照。',
        f'- {LOCAL_DATA_DIR_NAME}/{WATCH_CONFIG_NAME}（如备份包含）：自动导入配置副本（未生效）。',
        f'- PaperSpace/翻译模型/{GLOSSARY_FILE_NAME} 或 {LOCAL_DATA_DIR_NAME}/{GLOSSARY_FILE_NAME}（如备份包含）：术语表副本（未生效）。',
        '',
        '【如何使用本恢复副本】',
        '方式一（仅取回部分文件，推荐）：',
        f'  直接浏览本目录的「{LIBRARY_DIR_NAME}」，将需要的 PDF、笔记或阅读成果手动复制回正式库，或重新导入 PaperSpace。',
        '',
        '方式二（整库回退，请谨慎操作）：',
        '  1. 先完全退出正在运行的 PaperSpace（点击页面右上角「退出程序」）。',
        f'  2. 将当前库根目录的「{LIBRARY_DIR_NAME}」和「{LOCAL_DATA_DIR_NAME}」先手动备份或重命名留存。',
        f'  3. 确认无误后，再手动将本目录中的「{LIBRARY_DIR_NAME}」与「{LOCAL_DATA_DIR_NAME}/{DB_FILE_NAME}」复制至库根目录。',
        '  4. 重新启动 PaperSpace 并核对论文数量与阅读记录。',
        '',
    ]
    return '\n'.join(lines)


class RestoreManager:
    """Manages local backup verification and isolated restore for a single PaperSpace root."""

    def __init__(self, root, *, now_fn=None, limits=None):
        self.root = Path(root).resolve()
        self.backup_dir = self.root / BACKUP_DIR_NAME
        self.restore_root = self.root / RESTORE_DIR_NAME
        self._now_fn = now_fn or datetime.now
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
        self._phase = ''
        self._phase_message = ''
        self._started_at = ''
        self._last_verify = None
        self._last_restore = None
        self._last_result = None
        self._last_error = ''

    def _now(self):
        return self._now_fn().replace(microsecond=0)

    def _set_phase(self, phase, message):
        with self._lock:
            self._phase = phase
            self._phase_message = message

    def _scan_backups(self):
        items = []
        if backup_local.is_reparse_or_symlink(self.root):
            return items
        root_real = Path(os.path.realpath(self.root))
        if not self.backup_dir.exists() or backup_local.is_reparse_or_symlink(self.backup_dir):
            return items
        if not backup_local._verify_inside_root(self.backup_dir, root_real):
            return items
        try:
            if not stat.S_ISDIR(os.lstat(self.backup_dir).st_mode):
                return items
            with os.scandir(self.backup_dir) as it:
                for entry in it:
                    name = entry.name
                    if name.startswith('.') or not name.lower().endswith('.zip'):
                        continue
                    try:
                        if entry.is_symlink():
                            continue
                        st = os.lstat(entry.path)
                    except OSError:
                        continue
                    if stat.S_ISLNK(st.st_mode) or (getattr(st, 'st_file_attributes', 0) & _FILE_ATTRIBUTE_REPARSE_POINT):
                        continue
                    if not stat.S_ISREG(st.st_mode):
                        continue
                    mtime = backup_local._format_iso(datetime.fromtimestamp(st.st_mtime))
                    items.append({
                        'filename': name,
                        'size_bytes': int(st.st_size),
                        'modified_at': mtime,
                        'is_standard_name': name.startswith(BACKUP_PREFIX),
                    })
        except OSError:
            return []
        items.sort(key=lambda x: (x['modified_at'], x['filename']), reverse=True)
        return items

    def _scan_restored_copies(self):
        copies = []
        if backup_local.is_reparse_or_symlink(self.root):
            return copies
        root_real = Path(os.path.realpath(self.root))
        if not self.restore_root.exists() or backup_local.is_reparse_or_symlink(self.restore_root):
            return copies
        if not backup_local._verify_inside_root(self.restore_root, root_real):
            return copies
        try:
            if not stat.S_ISDIR(os.lstat(self.restore_root).st_mode):
                return copies
            with os.scandir(self.restore_root) as it:
                for entry in it:
                    name = entry.name
                    if name.startswith('.'):
                        continue
                    try:
                        if entry.is_symlink():
                            continue
                        st = os.lstat(entry.path)
                    except OSError:
                        continue
                    if stat.S_ISLNK(st.st_mode) or (getattr(st, 'st_file_attributes', 0) & _FILE_ATTRIBUTE_REPARSE_POINT):
                        continue
                    if not stat.S_ISDIR(st.st_mode):
                        continue
                    mtime = backup_local._format_iso(datetime.fromtimestamp(st.st_mtime))
                    copies.append({
                        'dir_name': name,
                        'modified_at': mtime,
                    })
        except OSError:
            return []
        copies.sort(key=lambda x: (x['modified_at'], x['dir_name']), reverse=True)
        return copies

    def _copy_result(self, res):
        if not isinstance(res, dict):
            return None
        out = dict(res)
        if 'counts' in out and isinstance(out['counts'], dict):
            out['counts'] = dict(out['counts'])
        if 'items' in out and isinstance(out['items'], list):
            out['items'] = list(out['items'])
        return out

    def _build_status_unlocked(self):
        backups = self._scan_backups()
        copies = self._scan_restored_copies()
        if self._running:
            state = 'running'
            state_label = self._phase_message or (
                '正在独立校验备份包…' if self._current_action == 'verify' else '正在恢复备份到新目录…'
            )
        elif self._last_error:
            state = 'error'
            state_label = '最近校验或恢复未通过'
        elif isinstance(self._last_result, dict) and self._last_result.get('ok'):
            if self._last_result.get('action') == 'restore':
                state = 'restored'
                state_label = f'已独立恢复至 {self._last_result.get("target_rel", RESTORE_DIR_NAME)}（未改动正式库）'
            else:
                state = 'verified'
                state_label = f'备份包校验通过：{self._last_result.get("filename", "")}'
        else:
            state = 'idle'
            state_label = '可选择本地备份进行独立校验或恢复到新目录（不会改动正式库）'

        return {
            'state': state,
            'state_label': state_label,
            'running': bool(self._running),
            'action': self._current_action if self._running else '',
            'filename': self._current_filename if self._running else '',
            'phase': self._phase if self._running else '',
            'phase_message': self._phase_message if self._running else '',
            'started_at': self._started_at if self._running else '',
            'backup_dir_name': BACKUP_DIR_NAME,
            'restore_dir_name': RESTORE_DIR_NAME,
            'restore_dir': str(self.restore_root),
            'backups': backups,
            'backup_count': len(backups),
            'restored_copies': copies,
            'restored_count': len(copies),
            'last_result': self._copy_result(self._last_result),
            'last_verify': self._copy_result(self._last_verify),
            'last_restore': self._copy_result(self._last_restore),
            'last_error': self._last_error,
            'error': self._last_error,
        }

    def get_status(self):
        with self._lock:
            return self._build_status_unlocked()

    def _resolve_root_real(self):
        if backup_local.is_reparse_or_symlink(self.root):
            raise RestoreError('库根目录存在不安全的链接或重解析点，已拒绝操作', status=400)
        return Path(os.path.realpath(self.root))

    def _resolve_backup_zip(self, filename):
        name = _validate_single_name(filename, label='备份文件名')
        if not name.lower().endswith('.zip'):
            raise RestoreError('仅支持校验或恢复「本地备份」中的 .zip 备份包', status=400)

        root_real = self._resolve_root_real()
        if not self.backup_dir.exists():
            raise RestoreError('未找到「本地备份」目录', status=404)
        if backup_local.is_reparse_or_symlink(self.backup_dir):
            raise RestoreError('「本地备份」目录是符号链接或重解析点，已拒绝操作', status=400)
        if not backup_local._verify_inside_root(self.backup_dir, root_real):
            raise RestoreError('「本地备份」目录路径校验失败，已拒绝操作', status=400)
        st_dir = os.lstat(self.backup_dir)
        if not stat.S_ISDIR(st_dir.st_mode):
            raise RestoreError('「本地备份」不是有效目录，已拒绝操作', status=400)

        bdir_real = Path(os.path.realpath(self.backup_dir))
        matched_path = None
        try:
            with os.scandir(bdir_real) as it:
                for entry in it:
                    if entry.name == name:
                        matched_path = Path(entry.path)
                        break
        except OSError as exc:
            raise RestoreError('读取「本地备份」目录失败，请检查权限', status=500) from exc

        if matched_path is None:
            raise RestoreError(f'未在「本地备份」中找到备份文件：{name}', status=404)
        if backup_local.is_reparse_or_symlink(matched_path):
            raise RestoreError('目标备份文件是符号链接或重解析点，已拒绝操作', status=400)
        if not backup_local._verify_inside_root(matched_path, bdir_real) or not backup_local._verify_inside_root(matched_path, root_real):
            raise RestoreError('目标备份文件路径安全校验失败，已拒绝操作', status=400)
        st = os.lstat(matched_path)
        if not stat.S_ISREG(st.st_mode):
            raise RestoreError('目标备份不是常规文件，已拒绝操作', status=400)
        if st.st_size <= 0:
            raise RestoreError('备份文件为空，无法校验或恢复', status=400)
        return root_real, matched_path, int(st.st_size)

    def _ensure_safe_restore_root(self, root_real, *, create=False):
        created = False
        if backup_local.is_reparse_or_symlink(self.restore_root):
            raise RestoreError('「恢复副本」目录是符号链接或重解析点，已拒绝操作', status=400)
        if self.restore_root.exists():
            st = os.lstat(self.restore_root)
            if not stat.S_ISDIR(st.st_mode):
                raise RestoreError('存在同名的「恢复副本」文件而非文件夹，请先手动处理', status=400)
        else:
            if not create:
                raise RestoreError('尚未创建「恢复副本」目录', status=404)
            try:
                self.restore_root.mkdir(parents=False, exist_ok=True)
                created = True
            except OSError as exc:
                raise RestoreError('无法创建「恢复副本」目录，请检查磁盘空间和权限', status=500) from exc
        if backup_local.is_reparse_or_symlink(self.restore_root):
            raise RestoreError('「恢复副本」目录是符号链接或重解析点，已拒绝操作', status=400)
        rroot_real = Path(os.path.realpath(self.restore_root))
        if not rroot_real.is_relative_to(root_real) or not backup_local._same_norm_path(rroot_real, self.restore_root):
            raise RestoreError('「恢复副本」目录路径校验失败，已拒绝操作', status=400)
        return rroot_real, created

    def open_restore_dir(self, dir_name=None):
        root_real = self._resolve_root_real()
        target_dir = None
        target_name = RESTORE_DIR_NAME

        if dir_name is not None and dir_name != '':
            clean_name = _validate_single_name(dir_name, label='恢复目录名')
            rroot_real, _ = self._ensure_safe_restore_root(root_real, create=False)
            matched = None
            try:
                with os.scandir(rroot_real) as it:
                    for entry in it:
                        if entry.name == clean_name:
                            matched = Path(entry.path)
                            break
            except OSError as exc:
                raise RestoreError('读取「恢复副本」目录失败，请检查权限', status=500) from exc
            if matched is None:
                raise RestoreError(f'未找到恢复副本目录：{clean_name}', status=404)
            if backup_local.is_reparse_or_symlink(matched) or not backup_local._verify_inside_root(matched, rroot_real):
                raise RestoreError('目标恢复目录存在不安全的链接，已拒绝打开', status=400)
            if not stat.S_ISDIR(os.lstat(matched).st_mode):
                raise RestoreError('目标不是有效的恢复副本目录', status=400)
            target_dir = Path(os.path.realpath(matched))
            target_name = f'{RESTORE_DIR_NAME}/{clean_name}'
        else:
            with self._lock:
                last_name = self._last_restore.get('dir_name') if isinstance(self._last_restore, dict) else ''
            rroot_real, _ = self._ensure_safe_restore_root(root_real, create=True)
            if last_name:
                cand = rroot_real / last_name
                if (
                    cand.exists()
                    and not backup_local.is_reparse_or_symlink(cand)
                    and backup_local._verify_inside_root(cand, rroot_real)
                    and stat.S_ISDIR(os.lstat(cand).st_mode)
                ):
                    target_dir = Path(os.path.realpath(cand))
                    target_name = f'{RESTORE_DIR_NAME}/{last_name}'
            if target_dir is None:
                target_dir = rroot_real
                target_name = RESTORE_DIR_NAME

        try:
            if hasattr(os, 'startfile'):
                os.startfile(str(target_dir))
            elif sys.platform == 'darwin':
                subprocess.Popen(['open', str(target_dir)])
            else:
                subprocess.Popen(['xdg-open', str(target_dir)])
        except OSError as exc:
            raise RestoreError('无法打开恢复副本目录，请手动前往库根目录查看', status=500) from exc

        with self._lock:
            data = self._build_status_unlocked()
            data['opened'] = True
            data['opened_dir_name'] = target_name
            data['opened_dir'] = str(target_dir)
            return data

    def start_task(self, action, filename, *, background=True):
        if action not in ('verify', 'restore'):
            raise RestoreError('不支持的校验或恢复操作', status=400)
        with self._lock:
            if self._stopping:
                raise RestoreError('程序正在退出，暂不启动新的校验或恢复任务', status=503)
        # Validate filename & presence synchronously so invalid requests fail immediately with 400/404.
        clean_name = _validate_single_name(filename, label='备份文件名')
        self._resolve_backup_zip(clean_name)

        with self._lock:
            if self._stopping:
                raise RestoreError('程序正在退出，暂不启动新的校验或恢复任务', status=503)
            if self._running:
                raise RestoreBusyError(
                    '已有校验或恢复任务正在后台进行，请等待当前任务完成',
                    current=self._build_status_unlocked(),
                )
            self._running = True
            self._current_action = action
            self._current_filename = clean_name
            self._started_at = backup_local._format_iso(self._now())
            self._phase = 'preparing'
            self._phase_message = (
                f'正在准备校验 {clean_name}…' if action == 'verify' else f'正在准备独立恢复 {clean_name}…'
            )
            self._last_error = ''
            if background:
                t = threading.Thread(
                    target=self._run_worker,
                    args=(action, clean_name),
                    name=f'PaperSpaceLocalRestore-{action}',
                    daemon=True,
                )
                self._active_thread = t
                t.start()
                status = self._build_status_unlocked()
                status['started'] = True
                return status

        self._run_worker(action, clean_name)
        with self._lock:
            status = self._build_status_unlocked()
            status['started'] = True
            return status

    def start_verify(self, filename, *, background=True):
        return self.start_task('verify', filename, background=background)

    def start_restore(self, filename, *, background=True):
        return self.start_task('restore', filename, background=background)

    def wait_for_idle(self, timeout=60.0):
        with self._lock:
            t = self._active_thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)
        with self._lock:
            return not self._running

    def shutdown(self, timeout=120.0):
        """Block new verify/restore tasks and wait for any in-flight task to finish safely."""
        with self._lock:
            self._stopping = True
            t = self._active_thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)
        with self._lock:
            return not self._running

    def _run_worker(self, action, filename):
        try:
            result = self._execute_verify_or_restore(action, filename)
        except Exception as exc:
            err_msg = str(exc).strip() if isinstance(exc, RestoreError) else ''
            if not err_msg:
                if isinstance(exc, (zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error, EOFError)):
                    err_msg = '备份包不是有效的 ZIP 文件或数据已损坏'
                elif isinstance(exc, PermissionError):
                    err_msg = '本地文件被占用或缺少访问权限，操作未完成'
                elif isinstance(exc, OSError):
                    err_msg = '本地磁盘读写失败（请检查剩余空间和权限），操作未完成'
                elif isinstance(exc, sqlite3.Error):
                    err_msg = '备份包内数据库校验失败，操作已中止'
                else:
                    err_msg = '备份校验或恢复失败，请检查备份包完整性'
            now_iso = backup_local._format_iso(self._now())
            fail_rec = {
                'action': action,
                'ok': False,
                'at': now_iso,
                'filename': filename,
                'error': err_msg,
                'message': err_msg,
            }
            with self._lock:
                self._last_error = err_msg
                self._last_result = fail_rec
                if action == 'verify':
                    self._last_verify = fail_rec
                self._running = False
                self._current_action = ''
                self._current_filename = ''
                self._phase = ''
                self._phase_message = ''
                self._started_at = ''
                self._active_thread = None
            return

        with self._lock:
            self._last_error = ''
            self._last_result = result
            if action == 'verify':
                self._last_verify = result
            else:
                self._last_restore = result
            self._running = False
            self._current_action = ''
            self._current_filename = ''
            self._phase = ''
            self._phase_message = ''
            self._started_at = ''
            self._active_thread = None

    def _inspect_zip_infos(self, zf):
        limits = self._limits
        infos = zf.infolist()
        if not infos:
            raise RestoreError('备份包为空，不含任何文件', status=400)
        if len(infos) > limits['max_entries']:
            raise RestoreError('备份包条目数量超出安全限制，疑似解压炸弹，已拒绝处理', status=400)

        info_by_name = {}
        seen_lower = set()
        seen_dir_case = {}
        total_declared = 0
        total_compressed = 0

        for zinfo in infos:
            if zinfo.flag_bits & 0x1:
                raise RestoreError('备份包包含加密条目，不符合 8.1 备份格式', status=400)
            if zinfo.is_dir() or zinfo.filename.endswith('/'):
                raise RestoreError('备份包包含非预期的目录条目，不符合 8.1 备份格式', status=400)
            if zinfo.external_attr & 0x10:
                raise RestoreError('备份包包含目录属性条目，已拒绝处理', status=400)

            unix_mode = (zinfo.external_attr >> 16) & 0xFFFF
            file_type = stat.S_IFMT(unix_mode)
            if file_type == stat.S_IFLNK:
                raise RestoreError('备份包包含符号链接条目，已拒绝处理', status=400)
            if file_type != 0 and file_type != stat.S_IFREG:
                raise RestoreError('备份包包含非常规文件条目，已拒绝处理', status=400)

            raw_name = zinfo.filename
            parts = _validate_zip_member_path(raw_name)
            if raw_name in info_by_name:
                raise RestoreError(f'备份包包含重复条目：{raw_name}', status=400)
            low = raw_name.lower()
            if low in seen_lower:
                raise RestoreError(f'备份包包含大小写冲突条目：{raw_name}', status=400)

            for i in range(1, len(parts)):
                prefix = '/'.join(parts[:i])
                prefix_low = prefix.lower()
                prev = seen_dir_case.get(prefix_low)
                if prev is not None and prev != prefix:
                    raise RestoreError(f'备份包包含目录大小写冲突：{prefix}', status=400)
                seen_dir_case[prefix_low] = prefix

            if zinfo.file_size < 0 or zinfo.compress_size < 0:
                raise RestoreError(f'备份包条目大小异常：{raw_name}', status=400)
            if zinfo.file_size > limits['max_single_file_bytes']:
                raise RestoreError(f'备份包单文件超出安全大小限制：{raw_name}', status=400)
            _check_ratio_bomb(
                zinfo.file_size,
                zinfo.compress_size,
                min_bytes=limits['ratio_min_bytes'],
                max_ratio=limits['max_ratio'],
                label=f'条目 {raw_name} ',
            )

            info_by_name[raw_name] = zinfo
            seen_lower.add(low)
            total_declared += zinfo.file_size
            total_compressed += zinfo.compress_size
            if total_declared > limits['max_total_bytes']:
                raise RestoreError('备份包解压总大小超出安全限制，疑似解压炸弹，已拒绝处理', status=400)

        if seen_lower & set(seen_dir_case.keys()):
            raise RestoreError('备份包存在文件与目录路径冲突，已拒绝处理', status=400)

        _check_ratio_bomb(
            total_declared,
            total_compressed,
            min_bytes=limits['total_ratio_min_bytes'],
            max_ratio=limits['max_ratio'],
            label='备份包整体',
        )

        if MANIFEST_NAME not in info_by_name:
            raise RestoreError('备份包缺少 manifest.json，不是有效的 PaperSpace 8.1 备份', status=400)

        return info_by_name, total_compressed

    def _read_and_validate_manifest(self, zf, info_by_name):
        limits = self._limits
        m_info = info_by_name[MANIFEST_NAME]
        if m_info.file_size <= 0 or m_info.file_size > limits['max_manifest_bytes']:
            raise RestoreError('manifest.json 大小异常或超出安全限制', status=400)

        chunks = []
        total = 0
        try:
            with zf.open(m_info, 'r') as fh:
                while True:
                    chunk = fh.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > limits['max_manifest_bytes'] or total > m_info.file_size:
                        raise RestoreError('manifest.json 实际解压大小超出声明值，疑似异常压缩包', status=400)
                    chunks.append(chunk)
        except RestoreError:
            raise
        except (zipfile.BadZipFile, zlib.error, RuntimeError, EOFError) as exc:
            raise RestoreError('读取 manifest.json 失败，备份包数据已损坏', status=400) from exc

        if total != m_info.file_size:
            raise RestoreError('manifest.json 解压长度与 ZIP 头声明不一致', status=400)

        try:
            manifest = json.loads(b''.join(chunks).decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RestoreError('manifest.json 不是有效的 UTF-8 JSON', status=400) from exc

        if not isinstance(manifest, dict):
            raise RestoreError('manifest.json 根节点必须为对象', status=400)
        if manifest.get('format') != BACKUP_FORMAT_ID:
            raise RestoreError('备份包格式标识不匹配，仅接受 PaperSpace 8.1 自有备份格式', status=400)
        if type(manifest.get('schema_version')) is not int or manifest.get('schema_version') != MANIFEST_SCHEMA_VERSION:
            raise RestoreError('备份包 schema_version 不受支持，仅接受 8.1 备份格式', status=400)
        if 'version' in manifest and (type(manifest.get('version')) is not int or manifest.get('version') != MANIFEST_SCHEMA_VERSION):
            raise RestoreError('备份包 version 字段不匹配 8.1 备份格式', status=400)
        if manifest.get('app_version') != APP_BACKUP_VERSION:
            raise RestoreError('备份包 app_version 不是 8.1，已拒绝处理', status=400)
        if manifest.get('db_quick_check') != 'ok':
            raise RestoreError('manifest.json 记录的数据库一致性状态非 ok，已拒绝处理', status=400)

        files_list = manifest.get('files')
        if not isinstance(files_list, list) or not files_list:
            raise RestoreError('manifest.json 缺少有效的文件清单', status=400)

        manifest_by_path = {}
        seen_manifest_lower = set()
        actual_counts = {
            'total_files': 0,
            'pdfs': 0,
            'metadata': 0,
            'notes': 0,
            'reading_outputs': 0,
            'database': 0,
            'glossary': 0,
            'watch_config': 0,
        }
        sum_bytes = 0

        for item in files_list:
            if not isinstance(item, dict):
                raise RestoreError('manifest.json 包含无效的文件条目', status=400)
            p = item.get('path')
            nbytes = item.get('bytes')
            sha = item.get('sha256')
            cat = item.get('category')

            _validate_whitelisted_entry(p, cat)
            if p in manifest_by_path:
                raise RestoreError(f'manifest.json 包含重复路径：{p}', status=400)
            low = p.lower()
            if low in seen_manifest_lower:
                raise RestoreError(f'manifest.json 包含大小写冲突路径：{p}', status=400)
            if type(nbytes) is not int or nbytes < 0 or nbytes > limits['max_single_file_bytes']:
                raise RestoreError(f'manifest.json 条目大小无效：{p}', status=400)
            if type(sha) is not str or not _SHA256_RE.fullmatch(sha):
                raise RestoreError(f'manifest.json 条目 SHA-256 格式无效：{p}', status=400)

            manifest_by_path[p] = {
                'path': p,
                'bytes': nbytes,
                'sha256': sha,
                'category': cat,
            }
            seen_manifest_lower.add(low)
            actual_counts['total_files'] += 1
            actual_counts[_CAT_COUNT_KEY[cat]] += 1
            sum_bytes += nbytes
            if sum_bytes > limits['max_total_bytes']:
                raise RestoreError('manifest.json 声明总大小超出安全限制', status=400)

        expected_members = set(manifest_by_path.keys()) | {MANIFEST_NAME}
        if set(info_by_name.keys()) != expected_members:
            raise RestoreError('ZIP 实际文件集合与 manifest.json 不一致，已拒绝处理', status=400)

        if DB_ARC_PATH not in manifest_by_path or manifest_by_path[DB_ARC_PATH]['bytes'] < 100:
            raise RestoreError('备份包缺少有效的数据库文件 library.db', status=400)
        if actual_counts['database'] != 1:
            raise RestoreError('备份包数据库条目数量异常', status=400)
        if actual_counts['glossary'] > 1 or actual_counts['watch_config'] > 1:
            raise RestoreError('备份包配置或术语表条目数量异常', status=400)

        raw_counts = manifest.get('counts')
        if not isinstance(raw_counts, dict):
            raise RestoreError('manifest.json 缺少有效的 counts 统计', status=400)
        for key, expected_val in actual_counts.items():
            if type(raw_counts.get(key)) is not int or raw_counts.get(key) != expected_val:
                raise RestoreError(f'manifest.json 统计项 {key} 与文件清单不一致', status=400)
        if 'indexed_pdfs' in raw_counts:
            if type(raw_counts.get('indexed_pdfs')) is not int or raw_counts['indexed_pdfs'] < 0:
                raise RestoreError('manifest.json 统计项 indexed_pdfs 无效', status=400)
        if 'total_bytes' in manifest:
            if type(manifest.get('total_bytes')) is not int or manifest.get('total_bytes') != sum_bytes:
                raise RestoreError('manifest.json total_bytes 与清单大小汇总不一致', status=400)

        # Pre-check every zip header declared size matches manifest bytes before streaming.
        for arc_path, meta in manifest_by_path.items():
            if info_by_name[arc_path].file_size != meta['bytes']:
                raise RestoreError(f'ZIP 声明大小与 manifest.json 不一致：{arc_path}', status=400)

        return manifest, manifest_by_path, actual_counts, sum_bytes

    def _stream_member(self, zf, zinfo, meta, *, dest_path, running_total, total_compressed, capture_bytes=False):
        limits = self._limits
        expected_bytes = meta['bytes']
        expected_sha = meta['sha256']
        arc_path = meta['path']

        hasher = hashlib.sha256()
        actual_bytes = 0
        captured = bytearray() if capture_bytes else None
        out_fh = None

        try:
            if dest_path is not None:
                out_fh = dest_path.open('xb')
            with zf.open(zinfo, 'r') as src_fh:
                while True:
                    chunk = src_fh.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    actual_bytes += len(chunk)
                    running_total += len(chunk)
                    if actual_bytes > limits['max_single_file_bytes'] or actual_bytes > expected_bytes or actual_bytes > zinfo.file_size:
                        raise RestoreError(f'文件实际解压大小超出声明值或安全限制：{arc_path}', status=400)
                    if running_total > limits['max_total_bytes']:
                        raise RestoreError('备份包实际解压总大小超出安全限制，疑似解压炸弹，已拒绝处理', status=400)
                    _check_ratio_bomb(
                        actual_bytes,
                        zinfo.compress_size,
                        min_bytes=limits['ratio_min_bytes'],
                        max_ratio=limits['max_ratio'],
                        label=f'条目 {arc_path} ',
                    )
                    _check_ratio_bomb(
                        running_total,
                        total_compressed,
                        min_bytes=limits['total_ratio_min_bytes'],
                        max_ratio=limits['max_ratio'],
                        label='备份包实际解压',
                    )
                    hasher.update(chunk)
                    if out_fh is not None:
                        out_fh.write(chunk)
                    if captured is not None:
                        captured.extend(chunk)
            if out_fh is not None:
                out_fh.flush()
        except RestoreError:
            raise
        except FileExistsError as exc:
            raise RestoreError(f'检测到危险覆盖冲突：{arc_path}', status=400) from exc
        except (zipfile.BadZipFile, zlib.error, RuntimeError, EOFError) as exc:
            raise RestoreError(f'解压校验失败，条目数据损坏：{arc_path}', status=400) from exc
        finally:
            if out_fh is not None:
                out_fh.close()

        if actual_bytes != expected_bytes or actual_bytes != zinfo.file_size:
            raise RestoreError(f'文件大小校验不匹配：{arc_path}', status=400)
        digest = hasher.hexdigest()
        if digest != expected_sha:
            raise RestoreError(f'文件 SHA-256 校验不匹配：{arc_path}', status=400)
        return running_total, actual_bytes, digest, (bytes(captured) if captured is not None else None)

    def _inspect_sqlite_conn(self, conn):
        conn.execute('PRAGMA query_only = ON')
        rows = conn.execute('PRAGMA quick_check').fetchall()
        if not rows or any((r[0] or '').lower() != 'ok' for r in rows):
            raise RestoreError('备份数据库一致性校验（quick_check）未通过', status=400)

        indexed_pdfs = {}
        has_papers = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='papers'"
        ).fetchone()
        if has_papers:
            for sha, raw_path in conn.execute('SELECT sha256, path FROM papers'):
                try:
                    norm_rel = backup_local._validate_indexed_pdf_rel(raw_path)
                except backup_local.BackupError as exc:
                    raise RestoreError('备份数据库中的论文路径记录不合法，已中止操作', status=400) from exc
                arc_path = f'{LIBRARY_DIR_NAME}/{norm_rel}'
                _validate_whitelisted_entry(arc_path, 'pdf')
                if not isinstance(sha, str) or not _SHA256_RE.fullmatch(sha.lower()):
                    raise RestoreError(f'备份数据库论文记录缺少有效的 SHA-256：{arc_path}', status=400)
                sha_low = sha.lower()
                prev = indexed_pdfs.get(arc_path)
                if prev is not None and prev != sha_low:
                    raise RestoreError(f'备份数据库存在冲突的论文索引记录：{arc_path}', status=400)
                indexed_pdfs[arc_path] = sha_low
        return indexed_pdfs

    def _verify_sqlite_database(self, *, db_path=None, db_bytes=None):
        if db_bytes is not None:
            if len(db_bytes) < 100 or db_bytes[:16] != _SQLITE_MAGIC:
                raise RestoreError('library.db 不是有效的 SQLite 数据库文件', status=400)
            try:
                with closing(sqlite3.connect(':memory:')) as conn:
                    if hasattr(conn, 'deserialize'):
                        conn.deserialize(db_bytes)
                        return self._inspect_sqlite_conn(conn)
            except RestoreError:
                raise
            except (sqlite3.Error, ValueError) as exc:
                raise RestoreError('备份数据库损坏或 quick_check 校验失败', status=400) from exc
            except (NotImplementedError, AttributeError):
                pass

            # Fallback when sqlite3.Connection.deserialize is unavailable (e.g. Python < 3.11)
            tmp_dir = tempfile.mkdtemp(prefix='.ps-verify-')
            try:
                tmp_db = Path(tmp_dir) / DB_FILE_NAME
                tmp_db.write_bytes(db_bytes)
                return self._verify_sqlite_file(tmp_db)
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)

        if db_path is not None:
            with db_path.open('rb') as fh:
                head = fh.read(100)
            if len(head) < 100 or head[:16] != _SQLITE_MAGIC:
                raise RestoreError('library.db 不是有效的 SQLite 数据库文件', status=400)
            return self._verify_sqlite_file(db_path)

        raise RestoreError('未能加载备份数据库 library.db 进行校验', status=500)

    def _verify_sqlite_file(self, db_path):
        try:
            with closing(sqlite3.connect(str(db_path), timeout=15.0)) as conn:
                return self._inspect_sqlite_conn(conn)
        except RestoreError:
            raise
        except sqlite3.Error as exc:
            raise RestoreError('备份数据库损坏或 quick_check 校验失败', status=400) from exc

    def _verify_indexed_pdfs(self, indexed_pdfs, verified_files, raw_counts):
        if 'indexed_pdfs' in raw_counts and raw_counts['indexed_pdfs'] != len(indexed_pdfs):
            raise RestoreError('manifest.json 记录的索引论文数与数据库实际记录不一致', status=400)

        missing = []
        mismatched = []
        for arc_path, expected_sha in indexed_pdfs.items():
            rec = verified_files.get(arc_path)
            if rec is None or rec['category'] != 'pdf' or rec['bytes'] <= 0:
                missing.append(arc_path)
            elif rec['sha256'] != expected_sha:
                mismatched.append(arc_path)
        if missing:
            raise RestoreError(
                f'数据库索引中的 {len(missing)} 篇 PDF 在备份包中缺失或为空，校验未通过',
                status=400,
            )
        if mismatched:
            raise RestoreError(
                f'数据库索引中的 {len(mismatched)} 篇 PDF 与实际文件 SHA-256 不一致，校验未通过',
                status=400,
            )

    def _execute_verify_or_restore(self, action, filename):
        root_real, zip_path, zip_size = self._resolve_backup_zip(filename)
        is_restore = action == 'restore'

        stage_dir = None
        restore_root_real = None
        created_restore_root = False
        temp_verify_dir = None

        try:
            self._set_phase('inspecting', f'正在检查 {filename} 结构与 8.1 清单…')
            try:
                zf = zipfile.ZipFile(zip_path, 'r')
            except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError) as exc:
                raise RestoreError('备份包不是有效的 ZIP 压缩包或无法打开', status=400) from exc

            with zf:
                info_by_name, total_compressed = self._inspect_zip_infos(zf)
                manifest, manifest_by_path, actual_counts, sum_bytes = self._read_and_validate_manifest(zf, info_by_name)

                if is_restore:
                    restore_root_real, created_restore_root = self._ensure_safe_restore_root(root_real, create=True)
                    stage_dir = restore_root_real / f'{RESTORE_STAGE_PREFIX}{secrets.token_hex(8)}'
                    stage_dir.mkdir(mode=0o700, exist_ok=False)
                    stage_real = Path(os.path.realpath(stage_dir))
                    if not backup_local._verify_inside_root(stage_real, restore_root_real):
                        raise RestoreError('恢复暂存目录路径安全校验失败', status=500)
                else:
                    stage_real = None

                self._set_phase(
                    'extracting' if is_restore else 'hashing',
                    f'正在{"逐项校验并解压" if is_restore else "流式核对"} {len(manifest_by_path)} 个文件的大小与 SHA-256…',
                )
                running_total = 0
                verified_files = {}
                db_bytes = None
                db_file_path = None

                for arc_path in sorted(manifest_by_path.keys()):
                    meta = manifest_by_path[arc_path]
                    zinfo = info_by_name[arc_path]
                    dest_path = None
                    capture_db = False

                    if is_restore:
                        parts = arc_path.split('/')
                        dest_path = _ensure_safe_stage_parents(stage_real, parts)
                        if arc_path == DB_ARC_PATH:
                            db_file_path = dest_path
                    elif arc_path == DB_ARC_PATH:
                        if meta['bytes'] <= self._limits['max_memory_db_bytes']:
                            capture_db = True
                        else:
                            temp_verify_dir = Path(tempfile.mkdtemp(prefix='.ps-verify-'))
                            db_file_path = temp_verify_dir / DB_FILE_NAME
                            dest_path = db_file_path

                    running_total, actual_bytes, digest, captured = self._stream_member(
                        zf,
                        zinfo,
                        meta,
                        dest_path=dest_path,
                        running_total=running_total,
                        total_compressed=total_compressed,
                        capture_bytes=capture_db,
                    )
                    if capture_db:
                        db_bytes = captured
                    verified_files[arc_path] = {
                        'bytes': actual_bytes,
                        'sha256': digest,
                        'category': meta['category'],
                    }

                if running_total != sum_bytes:
                    raise RestoreError('备份包实际解压总字节数与 manifest.json 不一致', status=400)

                self._set_phase('db_check', '正在校验数据库 quick_check 与论文索引 PDF 哈希…')
                indexed_pdfs = self._verify_sqlite_database(db_path=db_file_path, db_bytes=db_bytes)
                raw_counts = manifest.get('counts') or {}
                self._verify_indexed_pdfs(indexed_pdfs, verified_files, raw_counts)

                counts_out = dict(actual_counts)
                counts_out['indexed_pdfs'] = len(indexed_pdfs)
                items_summary = backup_local._format_items_summary(counts_out)
                created_at = manifest.get('created_at') if isinstance(manifest.get('created_at'), str) else ''
                now_dt = self._now()
                now_iso = backup_local._format_iso(now_dt)

                if not is_restore:
                    return {
                        'action': 'verify',
                        'ok': True,
                        'at': now_iso,
                        'filename': filename,
                        'size_bytes': zip_size,
                        'created_at': created_at,
                        'db_quick_check': 'ok',
                        'counts': counts_out,
                        'items': items_summary,
                        'total_bytes': sum_bytes,
                        'message': (
                            f'校验通过：{counts_out["total_files"]} 个文件 SHA-256 全部一致，'
                            f'数据库 quick_check 正常，{counts_out["indexed_pdfs"]} 篇索引 PDF 核对通过'
                        ),
                    }

                self._set_phase('committing', '正在写入恢复使用说明并提交独立恢复目录…')
                # Pre-allocate target dir name after writing README inside stage_dir,
                # or write README with accurate final directory name after checking free candidate.
                # To ensure README matches final dir_name atomically, allocate candidate inside commit helper.
                readme_path = stage_real / RESTORE_README_NAME
                if readme_path.exists() or backup_local.is_reparse_or_symlink(readme_path):
                    raise RestoreError('恢复说明文件发生路径冲突，已中止恢复', status=400)

                # Pick target dir name and write README before atomic rename.
                stamp = now_dt.strftime('%Y%m%d-%H%M%S')
                candidates = [f'{RESTORE_PREFIX}{stamp}']
                candidates.extend(f'{RESTORE_PREFIX}{stamp}-{idx:02d}' for idx in range(2, 100))
                candidates.extend(f'{RESTORE_PREFIX}{stamp}-{secrets.token_hex(3)}' for _ in range(16))

                committed_name = None
                committed_path = None
                for dir_name in candidates:
                    dest = restore_root_real / dir_name
                    if dest.exists() or backup_local.is_reparse_or_symlink(dest):
                        continue
                    readme_text = _build_restore_readme(
                        restored_at=now_iso,
                        source_filename=filename,
                        manifest_created_at=created_at,
                        dir_name=dir_name,
                        counts=counts_out,
                        items=items_summary,
                        total_bytes=sum_bytes,
                    )
                    with readme_path.open('wb') as fh:
                        fh.write(readme_text.encode('utf-8'))
                        fh.flush()
                        os.fsync(fh.fileno())
                    try:
                        os.rename(stage_real, dest)
                        committed_name = dir_name
                        committed_path = dest
                        stage_dir = None  # Committed; do not delete in finally.
                        break
                    except FileExistsError:
                        continue
                    except OSError:
                        if dest.exists():
                            continue
                        raise

                if committed_name is None or committed_path is None:
                    raise RestoreError('无法分配唯一的恢复副本目录名，请稍后重试', status=500)

                target_rel = f'{RESTORE_DIR_NAME}/{committed_name}'
                return {
                    'action': 'restore',
                    'ok': True,
                    'at': now_iso,
                    'filename': filename,
                    'size_bytes': zip_size,
                    'created_at': created_at,
                    'db_quick_check': 'ok',
                    'counts': counts_out,
                    'items': items_summary,
                    'total_bytes': sum_bytes,
                    'dir_name': committed_name,
                    'target_rel': target_rel,
                    'target_dir': str(committed_path),
                    'readme_name': RESTORE_README_NAME,
                    'message': f'已独立恢复至「{target_rel}」（未改动正式库，内含 {RESTORE_README_NAME}）',
                }
        finally:
            if temp_verify_dir is not None:
                shutil.rmtree(temp_verify_dir, ignore_errors=True)
            if stage_dir is not None:
                shutil.rmtree(stage_dir, ignore_errors=True)
                if created_restore_root and restore_root_real is not None:
                    try:
                        if not any(restore_root_real.iterdir()):
                            restore_root_real.rmdir()
                    except OSError:
                        pass
