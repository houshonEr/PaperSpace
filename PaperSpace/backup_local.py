"""Local scheduled and manual backup engine for PaperSpace (8.1).

Standard library only. All operations stay strictly inside the configured
library root, writing independent timestamped ZIP archives into <root>/本地备份
with SQLite online consistency backup, quick_check, manifest SHA-256 verification,
symlink/reparse-point refusal, atomic non-overwriting commit, mutual exclusion,
failure backoff, startup catch-up, and graceful shutdown protection.
"""

from contextlib import closing
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import zipfile

BACKUP_DIR_NAME = '本地备份'
LIBRARY_DIR_NAME = '论文库'
LOCAL_DATA_DIR_NAME = '本机数据'
CONFIG_FILE_NAME = 'backup_config.json'
WATCH_CONFIG_NAME = 'watch_config.json'
DB_FILE_NAME = 'library.db'
GLOSSARY_FILE_NAME = '英汉术语表.txt'
READING_ARCHIVE_DIR_NAME = '阅读成果'

INCLUDE_LIBRARY_AREAS = ('已归档', '待确认')
SCHEDULE_MODES = ('off', 'daily', 'weekly')
SCHEDULE_LABELS = {
    'off': '关闭',
    'daily': '每天',
    'weekly': '每周',
}
SCHEDULE_INTERVALS = {
    'daily': timedelta(days=1),
    'weekly': timedelta(days=7),
}
BACKOFF_SECONDS = (60, 300, 900, 1800, 3600)

MANIFEST_NAME = 'manifest.json'
MANIFEST_SCHEMA_VERSION = 1
APP_BACKUP_VERSION = '8.1'
BACKUP_PREFIX = 'PaperSpace-备份-'
TEMP_STAGE_PREFIX = '.backup-tmp-'

_SHA256_RE = re.compile(r'^[0-9a-f]{64}$')
_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x0400)
_TEMP_SUFFIXES = frozenset({
    '.tmp', '.part', '.crdownload', '.bak', '.swp', '.swo', '.temp', '.lock',
})
_BLOCKED_OUTPUT_SUFFIXES = frozenset({
    '.tmp', '.part', '.crdownload', '.bak', '.swp', '.swo', '.temp', '.lock',
    '.gguf', '.argosmodel', '.zip', '.7z', '.rar', '.exe', '.dll', '.pyd', '.so',
})
_IGNORED_FILENAMES = frozenset({'thumbs.db', 'desktop.ini', '.ds_store'})
_CHUNK_SIZE = 256 * 1024


class BackupError(Exception):
    """User-safe backup error."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


class BackupBusyError(BackupError):
    """Raised when a backup task is already running."""

    def __init__(self, message, current=None):
        super().__init__(message, status=409)
        self.current = current


def _format_iso(dt):
    return dt.replace(microsecond=0).strftime('%Y-%m-%dT%H:%M:%S')


def _parse_iso(raw):
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return datetime.fromisoformat(raw.strip())
    except ValueError:
        return None


def _same_norm_path(left, right):
    return os.path.normcase(os.path.normpath(str(left))) == os.path.normcase(os.path.normpath(str(right)))


def is_reparse_or_symlink(path):
    """Return True if path is a symlink, Windows junction, or any NTFS reparse point."""
    target = Path(path)
    try:
        if os.path.islink(target):
            return True
    except OSError:
        return True
    if hasattr(os.path, 'isjunction'):
        try:
            if os.path.isjunction(target):
                return True
        except OSError:
            return True
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    if getattr(st, 'st_file_attributes', 0) & _FILE_ATTRIBUTE_REPARSE_POINT:
        return True
    return False


def _is_temp_or_ignored_name(name):
    if not name:
        return True
    low = name.lower()
    if low in _IGNORED_FILENAMES:
        return True
    if name.startswith('.') or name.startswith('~$'):
        return True
    suffix = Path(name).suffix.lower()
    if suffix in _TEMP_SUFFIXES:
        return True
    return False


def _verify_inside_root(path, root_real):
    """Verify path is not a reparse/symlink and every segment under root_real stays inside root_real."""
    target = Path(os.path.normpath(str(path)))
    try:
        rel = target.relative_to(root_real)
    except ValueError:
        return False
    cur = root_real
    for part in rel.parts:
        cur = cur / part
        if is_reparse_or_symlink(cur):
            return False
    try:
        real = Path(os.path.realpath(target))
    except OSError:
        return False
    if not real.is_relative_to(root_real):
        return False
    return _same_norm_path(real, target)


def _validate_indexed_pdf_rel(rel_path):
    if not isinstance(rel_path, str) or not rel_path or '\x00' in rel_path:
        raise BackupError('数据库论文路径记录无效，已中止备份', status=500)
    if rel_path.startswith(('/', '\\')):
        raise BackupError('数据库论文路径记录包含绝对路径，已中止备份', status=500)
    posix = PurePosixPath(rel_path.replace('\\', '/'))
    if posix.is_absolute():
        raise BackupError('数据库论文路径记录包含绝对路径，已中止备份', status=500)
    parts = posix.parts
    if len(parts) < 2:
        raise BackupError('数据库论文路径层级异常，已中止备份', status=500)
    for part in parts:
        if part in ('', '.', '..') or ':' in part or '/' in part or '\\' in part:
            raise BackupError('数据库论文路径包含不安全片段，已中止备份', status=500)
    if parts[0] not in INCLUDE_LIBRARY_AREAS:
        raise BackupError('数据库论文路径不在正式归档或待确认目录内，已中止备份', status=500)
    if not parts[-1].lower().endswith('.pdf'):
        raise BackupError('数据库论文路径不是 PDF 文件，已中止备份', status=500)
    return posix.as_posix()


def _atomic_commit_no_overwrite(src, dest):
    """Atomically publish src to dest without overwriting an existing dest."""
    if os.name == 'nt':
        # On Windows, os.rename raises FileExistsError if dest already exists.
        os.rename(src, dest)
        return
    os.link(src, dest)
    try:
        os.unlink(src)
    except OSError:
        pass


def _default_config():
    return {
        'version': 1,
        'schedule': 'off',
        'next_due_at': '',
        'next_retry_at': '',
        'consecutive_failures': 0,
        'last_attempt_at': '',
        'last_success_at': '',
        'last_success': None,
        'last_error': '',
        'updated_at': '',
    }


def _normalize_last_success(raw):
    if not isinstance(raw, dict):
        return None
    filename = raw.get('filename')
    at = raw.get('at')
    size_bytes = raw.get('size_bytes')
    if not isinstance(filename, str) or not filename.strip():
        return None
    if not isinstance(at, str):
        at = ''
    if type(size_bytes) is not int or size_bytes < 0:
        size_bytes = 0
    raw_items = raw.get('items')
    items = [str(x) for x in raw_items if isinstance(x, str) and x.strip()] if isinstance(raw_items, list) else []
    raw_counts = raw.get('counts')
    counts = {}
    if isinstance(raw_counts, dict):
        for k, v in raw_counts.items():
            if isinstance(k, str) and type(v) is int and v >= 0:
                counts[k] = v
    trigger = raw.get('trigger') if isinstance(raw.get('trigger'), str) else ''
    return {
        'at': at,
        'filename': filename.strip(),
        'size_bytes': size_bytes,
        'trigger': trigger,
        'items': items,
        'counts': counts,
    }


def _normalize_config(raw):
    cfg = _default_config()
    if not isinstance(raw, dict):
        return cfg
    sched = raw.get('schedule')
    cfg['schedule'] = sched if sched in SCHEDULE_MODES else 'off'
    for key in ('next_due_at', 'next_retry_at', 'last_attempt_at', 'last_success_at', 'last_error', 'updated_at'):
        val = raw.get(key)
        cfg[key] = val if isinstance(val, str) else ''
    fails = raw.get('consecutive_failures', 0)
    cfg['consecutive_failures'] = fails if type(fails) is int and fails >= 0 else 0
    cfg['last_success'] = _normalize_last_success(raw.get('last_success'))
    if cfg['last_success'] and not cfg['last_success_at']:
        cfg['last_success_at'] = cfg['last_success']['at']
    if cfg['schedule'] == 'off':
        cfg['next_due_at'] = ''
        cfg['next_retry_at'] = ''
        cfg['consecutive_failures'] = 0
    return cfg


def _format_items_summary(counts):
    items = []
    if counts.get('database', 0) > 0:
        items.append('数据库 (library.db)')
    if counts.get('pdfs', 0) > 0:
        items.append(f'论文 PDF ({counts["pdfs"]})')
    if counts.get('metadata', 0) > 0:
        items.append(f'元数据 ({counts["metadata"]})')
    if counts.get('notes', 0) > 0:
        items.append(f'笔记 ({counts["notes"]})')
    if counts.get('reading_outputs', 0) > 0:
        items.append(f'阅读成果 ({counts["reading_outputs"]})')
    if counts.get('glossary', 0) > 0:
        items.append('本机术语表')
    if counts.get('watch_config', 0) > 0:
        items.append('自动导入配置')
    return items


class BackupManager:
    """Manages local backups for a single PaperSpace library root."""

    def __init__(self, root, *, glossary_getter=None, now_fn=None):
        self.root = Path(root).resolve()
        self.home = self.root / LIBRARY_DIR_NAME
        self.local = self.root / LOCAL_DATA_DIR_NAME
        self.backup_dir = self.root / BACKUP_DIR_NAME
        self.config_path = self.local / CONFIG_FILE_NAME
        self._glossary_getter = glossary_getter
        self._now_fn = now_fn or datetime.now

        self._lock = threading.RLock()
        self._running = False
        self._stopping = False
        self._active_thread = None
        self._phase = ''
        self._phase_message = ''
        self._current_trigger = ''
        self._started_at = ''
        self._runtime_error = ''
        self._config = self._load_config()

    def _now(self):
        return self._now_fn().replace(microsecond=0)

    def _load_config(self):
        with self._lock:
            if not self.config_path.exists():
                self._runtime_error = ''
                return _default_config()
            try:
                if is_reparse_or_symlink(self.local) or is_reparse_or_symlink(self.config_path):
                    raise ValueError('备份配置文件存在不安全的链接')
                raw = json.loads(self.config_path.read_text(encoding='utf-8-sig'))
                if not isinstance(raw, dict):
                    raise ValueError('备份配置文件格式异常')
                cfg = _normalize_config(raw)
                # Ensure a valid next_due_at when schedule is enabled on startup.
                if cfg['schedule'] in SCHEDULE_INTERVALS and not _parse_iso(cfg['next_due_at']):
                    interval = SCHEDULE_INTERVALS[cfg['schedule']]
                    base_dt = _parse_iso(cfg['last_success_at']) or self._now()
                    cfg['next_due_at'] = _format_iso(base_dt + interval)
                self._runtime_error = ''
                return cfg
            except Exception:
                self._runtime_error = '备份配置文件损坏或不可读，已恢复为关闭状态，请重新保存定期设置'
                return _default_config()

    def _save_config_unlocked(self, cfg):
        if is_reparse_or_symlink(self.root):
            raise BackupError('库根目录存在不安全的链接，无法保存备份配置', status=400)
        self.local.mkdir(parents=True, exist_ok=True)
        if is_reparse_or_symlink(self.local):
            raise BackupError('本机数据目录存在不安全的链接，无法保存备份配置', status=400)
        if self.config_path.exists() and is_reparse_or_symlink(self.config_path):
            raise BackupError('备份配置文件存在不安全的链接，无法保存备份配置', status=400)
        tmp = self.local / f'.{CONFIG_FILE_NAME}.{secrets.token_hex(6)}.tmp'
        data = json.dumps(cfg, ensure_ascii=False, indent=2).encode('utf-8')
        try:
            with tmp.open('wb') as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.config_path)
        finally:
            tmp.unlink(missing_ok=True)

    def _scan_backup_dir_stats(self):
        count = 0
        total_bytes = 0
        if not self.backup_dir.exists() or is_reparse_or_symlink(self.backup_dir):
            return 0, 0
        try:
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
                    count += 1
                    total_bytes += int(st.st_size)
        except OSError:
            return 0, 0
        return count, total_bytes

    def _build_status_unlocked(self, include_dir_stats=True):
        cfg = self._config
        schedule = cfg.get('schedule', 'off')
        if schedule not in SCHEDULE_MODES:
            schedule = 'off'
        error = self._runtime_error or cfg.get('last_error', '')
        if self._running:
            state = 'running'
            state_label = self._phase_message or '正在后台备份…'
        elif error:
            state = 'error'
            if schedule != 'off' and cfg.get('next_retry_at'):
                state_label = '最近备份失败（将退避重试）'
            else:
                state_label = '最近备份失败'
        elif schedule != 'off':
            state = 'scheduled'
            state_label = f'已开启（{SCHEDULE_LABELS[schedule]}自动备份）'
        else:
            state = 'idle'
            state_label = '定期备份已关闭（可随时手动备份）'

        backup_count, total_backup_bytes = self._scan_backup_dir_stats() if include_dir_stats else (0, 0)
        last_success = dict(cfg['last_success']) if isinstance(cfg.get('last_success'), dict) else None
        if last_success is not None:
            last_success['items'] = list(last_success.get('items') or [])
            last_success['counts'] = dict(last_success.get('counts') or {})

        return {
            'schedule': schedule,
            'schedule_label': SCHEDULE_LABELS[schedule],
            'state': state,
            'state_label': state_label,
            'running': bool(self._running),
            'phase': self._phase if self._running else '',
            'phase_message': self._phase_message if self._running else '',
            'current_trigger': self._current_trigger if self._running else '',
            'started_at': self._started_at if self._running else '',
            'next_due_at': cfg.get('next_due_at', '') if schedule != 'off' else '',
            'next_retry_at': cfg.get('next_retry_at', '') if schedule != 'off' else '',
            'consecutive_failures': int(cfg.get('consecutive_failures', 0)),
            'last_attempt_at': cfg.get('last_attempt_at', ''),
            'last_success_at': cfg.get('last_success_at', ''),
            'last_success': last_success,
            'last_error': error,
            'error': error,
            'backup_dir_name': BACKUP_DIR_NAME,
            'backup_dir': str(self.backup_dir),
            'backup_count': backup_count,
            'total_backup_bytes': total_backup_bytes,
            'updated_at': cfg.get('updated_at', ''),
        }

    def get_status(self):
        with self._lock:
            return self._build_status_unlocked(include_dir_stats=True)

    def get_summary(self):
        with self._lock:
            full = self._build_status_unlocked(include_dir_stats=True)
            return {
                'schedule': full['schedule'],
                'schedule_label': full['schedule_label'],
                'state': full['state'],
                'state_label': full['state_label'],
                'running': full['running'],
                'phase_message': full['phase_message'],
                'last_success_at': full['last_success_at'],
                'last_error': full['last_error'],
                'next_due_at': full['next_due_at'],
                'backup_count': full['backup_count'],
                'total_backup_bytes': full['total_backup_bytes'],
            }

    def update_settings(self, schedule):
        if type(schedule) is not str or schedule not in SCHEDULE_MODES:
            raise BackupError('定期备份周期仅支持关闭（off）、每天（daily）或每周（weekly）', status=400)
        with self._lock:
            cfg = self._config
            now = self._now()
            now_iso = _format_iso(now)
            prev_schedule = cfg.get('schedule', 'off')
            cfg['schedule'] = schedule
            cfg['updated_at'] = now_iso
            cfg['consecutive_failures'] = 0
            cfg['next_retry_at'] = ''
            self._runtime_error = ''
            if schedule == 'off':
                cfg['next_due_at'] = ''
            else:
                interval = SCHEDULE_INTERVALS[schedule]
                if prev_schedule != schedule or not _parse_iso(cfg.get('next_due_at')):
                    # First due time after enabling or switching schedule.
                    cfg['next_due_at'] = _format_iso(now + interval)
            self._save_config_unlocked(cfg)
            return self._build_status_unlocked(include_dir_stats=True)

    def _ensure_safe_backup_dir(self):
        if is_reparse_or_symlink(self.root):
            raise BackupError('库根目录存在不安全的链接或重解析点，已拒绝访问备份目录', status=400)
        root_real = Path(os.path.realpath(self.root))
        if is_reparse_or_symlink(self.backup_dir):
            raise BackupError('「本地备份」目录是符号链接或重解析点，已拒绝操作', status=400)
        if self.backup_dir.exists():
            st = os.lstat(self.backup_dir)
            if not stat.S_ISDIR(st.st_mode):
                raise BackupError('存在同名的「本地备份」文件而非文件夹，请先手动处理', status=400)
        else:
            try:
                self.backup_dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise BackupError('无法创建「本地备份」目录，请检查磁盘空间和权限', status=500) from exc
        if is_reparse_or_symlink(self.backup_dir):
            raise BackupError('「本地备份」目录是符号链接或重解析点，已拒绝操作', status=400)
        bdir_real = Path(os.path.realpath(self.backup_dir))
        if not bdir_real.is_relative_to(root_real) or not _same_norm_path(bdir_real, self.backup_dir):
            raise BackupError('「本地备份」目录路径校验失败，已拒绝操作', status=400)
        return root_real, bdir_real

    def open_backup_dir(self):
        _, bdir_real = self._ensure_safe_backup_dir()
        try:
            if hasattr(os, 'startfile'):
                os.startfile(str(bdir_real))
            elif sys.platform == 'darwin':
                subprocess.Popen(['open', str(bdir_real)])
            else:
                subprocess.Popen(['xdg-open', str(bdir_real)])
        except OSError as exc:
            raise BackupError('无法打开本地备份目录，请手动前往库根目录查看', status=500) from exc
        with self._lock:
            data = self._build_status_unlocked(include_dir_stats=True)
            data['opened'] = True
            return data

    def start_backup(self, trigger='manual', *, background=True):
        with self._lock:
            if self._stopping:
                raise BackupError('程序正在退出，暂不启动新的备份任务', status=503)
            if self._running:
                raise BackupBusyError(
                    '已有备份任务正在后台进行，请等待当前备份完成',
                    current=self._build_status_unlocked(include_dir_stats=True),
                )
            now_iso = _format_iso(self._now())
            self._running = True
            self._current_trigger = trigger
            self._started_at = now_iso
            self._phase = 'preparing'
            self._phase_message = '正在准备本机备份…'
            self._runtime_error = ''
            if background:
                t = threading.Thread(
                    target=self._run_worker,
                    args=(trigger,),
                    name='PaperSpaceLocalBackup',
                    daemon=True,
                )
                self._active_thread = t
                t.start()
                status = self._build_status_unlocked(include_dir_stats=True)
                status['started'] = True
                return status
        # Synchronous execution path (primarily for direct logic checks/tests).
        self._run_worker(trigger)
        with self._lock:
            status = self._build_status_unlocked(include_dir_stats=True)
            status['started'] = True
            return status

    def check_due(self, *, startup=False):
        """Check whether a scheduled backup is due (or ready for backoff retry) and start it."""
        with self._lock:
            if self._stopping or self._running:
                return False
            cfg = self._config
            schedule = cfg.get('schedule', 'off')
            if schedule not in SCHEDULE_INTERVALS:
                return False
            now = self._now()
            due_dt = _parse_iso(cfg.get('next_due_at'))
            if due_dt is None:
                interval = SCHEDULE_INTERVALS[schedule]
                base_dt = _parse_iso(cfg.get('last_success_at')) or now
                due_dt = base_dt + interval
                cfg['next_due_at'] = _format_iso(due_dt)
                try:
                    self._save_config_unlocked(cfg)
                except Exception:
                    pass
            if now < due_dt:
                return False
            retry_dt = _parse_iso(cfg.get('next_retry_at'))
            if retry_dt is not None and now < retry_dt:
                return False
            trigger = 'catchup' if startup else 'scheduled'
        try:
            self.start_backup(trigger=trigger, background=True)
            return True
        except BackupError:
            return False

    def wait_for_idle(self, timeout=60.0):
        with self._lock:
            t = self._active_thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)
        with self._lock:
            return not self._running

    def shutdown(self, timeout=120.0):
        """Block new backups and wait for any in-flight backup to finish safely."""
        with self._lock:
            self._stopping = True
            t = self._active_thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)
        with self._lock:
            return not self._running

    def _set_phase(self, phase, message):
        with self._lock:
            self._phase = phase
            self._phase_message = message

    def _run_worker(self, trigger):
        try:
            result = self._execute_backup(trigger)
        except Exception as exc:
            err_msg = str(exc).strip() if isinstance(exc, BackupError) else ''
            if not err_msg:
                if isinstance(exc, PermissionError):
                    err_msg = '本地文件被占用或缺少写入权限，备份未完成'
                elif isinstance(exc, OSError):
                    err_msg = '本地磁盘读写失败（请检查剩余空间和权限），备份未完成'
                elif isinstance(exc, sqlite3.Error):
                    err_msg = '本地数据库暂时繁忙或校验失败，备份未完成'
                else:
                    err_msg = '本机备份执行失败，请稍后重试'
            with self._lock:
                now = self._now()
                now_iso = _format_iso(now)
                cfg = self._config
                cfg['last_attempt_at'] = now_iso
                cfg['last_error'] = err_msg
                cfg['updated_at'] = now_iso
                if cfg.get('schedule') in SCHEDULE_INTERVALS:
                    fails = int(cfg.get('consecutive_failures', 0)) + 1
                    cfg['consecutive_failures'] = fails
                    delay = BACKOFF_SECONDS[min(fails - 1, len(BACKOFF_SECONDS) - 1)]
                    cfg['next_retry_at'] = _format_iso(now + timedelta(seconds=delay))
                else:
                    cfg['consecutive_failures'] = 0
                    cfg['next_retry_at'] = ''
                try:
                    self._save_config_unlocked(cfg)
                except Exception:
                    self._runtime_error = err_msg
                self._running = False
                self._phase = ''
                self._phase_message = ''
                self._current_trigger = ''
                self._started_at = ''
                self._active_thread = None
            return

        with self._lock:
            now = self._now()
            now_iso = _format_iso(now)
            cfg = self._config
            cfg['last_attempt_at'] = now_iso
            cfg['last_success_at'] = result['at']
            cfg['last_success'] = result
            cfg['last_error'] = ''
            cfg['consecutive_failures'] = 0
            cfg['next_retry_at'] = ''
            cfg['updated_at'] = now_iso
            self._runtime_error = ''
            if cfg.get('schedule') in SCHEDULE_INTERVALS:
                interval = SCHEDULE_INTERVALS[cfg['schedule']]
                cfg['next_due_at'] = _format_iso(now + interval)
            try:
                self._save_config_unlocked(cfg)
            except Exception as save_exc:
                self._runtime_error = str(save_exc) or '备份包已生成，但保存备份记录失败'
            self._running = False
            self._phase = ''
            self._phase_message = ''
            self._current_trigger = ''
            self._started_at = ''
            self._active_thread = None

    def _resolve_safe_glossary(self, root_real):
        candidates = []
        if callable(self._glossary_getter):
            try:
                raw = self._glossary_getter()
                if raw:
                    candidates.append(Path(raw))
            except Exception:
                pass
        candidates.append(self.root / 'PaperSpace' / '翻译模型' / GLOSSARY_FILE_NAME)
        candidates.append(self.local / GLOSSARY_FILE_NAME)

        seen = set()
        for cand in candidates:
            norm = os.path.normcase(os.path.normpath(str(cand)))
            if norm in seen:
                continue
            seen.add(norm)
            try:
                cand_rel = Path(os.path.normpath(str(cand))).relative_to(root_real)
            except ValueError:
                # Never follow or include glossary outside this library root.
                continue
            if not _verify_inside_root(cand, root_real):
                continue
            try:
                st = os.lstat(cand)
            except FileNotFoundError:
                continue
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                return cand, cand_rel.as_posix()
        return None, None

    def _snapshot_sqlite(self, root_real, stage_dir):
        if is_reparse_or_symlink(self.local):
            raise BackupError('「本机数据」目录是符号链接或重解析点，已拒绝备份', status=400)
        db_src = self.local / DB_FILE_NAME
        if is_reparse_or_symlink(db_src):
            raise BackupError('「library.db」是符号链接或重解析点，已拒绝备份', status=400)
        if not db_src.exists():
            raise BackupError('未找到本机数据库 library.db，无法完成一致性备份', status=500)
        if not _verify_inside_root(db_src, root_real):
            raise BackupError('本机数据库路径安全校验失败，已拒绝备份', status=400)
        st = os.lstat(db_src)
        if not stat.S_ISREG(st.st_mode):
            raise BackupError('library.db 不是常规文件，已拒绝备份', status=400)

        db_dst = stage_dir / DB_FILE_NAME
        src_conn = None
        dst_conn = None
        try:
            src_conn = sqlite3.connect(str(db_src), timeout=30.0)
            src_conn.execute('PRAGMA busy_timeout = 30000')
            src_conn.execute('PRAGMA query_only = ON')
            dst_conn = sqlite3.connect(str(db_dst), timeout=30.0)
            src_conn.backup(dst_conn, pages=256, sleep=0.01)
            dst_conn.commit()
        except sqlite3.Error as exc:
            raise BackupError('SQLite 在线备份失败，数据库可能繁忙或损坏', status=500) from exc
        finally:
            if dst_conn is not None:
                try:
                    dst_conn.close()
                except sqlite3.Error:
                    pass
            if src_conn is not None:
                try:
                    src_conn.close()
                except sqlite3.Error:
                    pass

        # Verify snapshot consistency via PRAGMA quick_check and read indexed PDF paths.
        indexed_pdfs = {}
        try:
            with closing(sqlite3.connect(str(db_dst), timeout=15.0)) as chk:
                rows = chk.execute('PRAGMA quick_check').fetchall()
                if not rows or any((r[0] or '').lower() != 'ok' for r in rows):
                    raise BackupError('备份数据库一致性校验（quick_check）未通过', status=500)
                has_papers = chk.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='papers'"
                ).fetchone()
                if has_papers:
                    for sha, raw_path in chk.execute('SELECT sha256, path FROM papers'):
                        norm_rel = _validate_indexed_pdf_rel(raw_path)
                        arc_path = f'{LIBRARY_DIR_NAME}/{norm_rel}'
                        sha_s = sha.lower() if isinstance(sha, str) and _SHA256_RE.fullmatch(sha.lower()) else ''
                        indexed_pdfs[arc_path] = sha_s
        except BackupError:
            raise
        except sqlite3.Error as exc:
            raise BackupError('备份数据库校验读取失败，已中止备份', status=500) from exc

        return db_dst, indexed_pdfs

    def _collect_library_files(self, root_real):
        entries = []
        skipped_links = 0
        if not self.home.exists():
            return entries, skipped_links
        if is_reparse_or_symlink(self.home) or not _verify_inside_root(self.home, root_real):
            raise BackupError('「论文库」目录是符号链接或重解析点，已拒绝备份', status=400)
        st_home = os.lstat(self.home)
        if not stat.S_ISDIR(st_home.st_mode):
            raise BackupError('「论文库」不是有效文件夹，已拒绝备份', status=400)

        def walk_dir(cur_dir, in_reading_archive):
            nonlocal skipped_links
            try:
                with os.scandir(cur_dir) as it:
                    children = sorted(it, key=lambda e: e.name)
            except OSError as exc:
                raise BackupError('读取论文库目录失败，请检查文件权限', status=500) from exc

            for entry in children:
                name = entry.name
                child_path = Path(entry.path)
                if is_reparse_or_symlink(child_path):
                    skipped_links += 1
                    continue
                try:
                    st = os.lstat(child_path)
                except OSError as exc:
                    raise BackupError('读取论文库文件状态失败，请稍后重试', status=500) from exc
                if stat.S_ISLNK(st.st_mode) or (getattr(st, 'st_file_attributes', 0) & _FILE_ATTRIBUTE_REPARSE_POINT):
                    skipped_links += 1
                    continue
                if not _verify_inside_root(child_path, root_real):
                    skipped_links += 1
                    continue

                if stat.S_ISDIR(st.st_mode):
                    if name.startswith('.'):
                        continue
                    next_reading = in_reading_archive or (name == READING_ARCHIVE_DIR_NAME)
                    walk_dir(child_path, next_reading)
                    continue

                if not stat.S_ISREG(st.st_mode):
                    continue
                if _is_temp_or_ignored_name(name):
                    continue

                rel_posix = child_path.relative_to(root_real).as_posix()
                low = name.lower()
                suffix = Path(name).suffix.lower()

                if in_reading_archive:
                    if suffix in _BLOCKED_OUTPUT_SUFFIXES:
                        continue
                    entries.append((child_path, rel_posix, 'reading_output'))
                else:
                    if suffix == '.pdf':
                        entries.append((child_path, rel_posix, 'pdf'))
                    elif low == 'metadata.json':
                        entries.append((child_path, rel_posix, 'metadata'))
                    elif low == 'notes.md' or suffix == '.md':
                        entries.append((child_path, rel_posix, 'note'))

        for area in INCLUDE_LIBRARY_AREAS:
            area_dir = self.home / area
            if not area_dir.exists():
                continue
            if is_reparse_or_symlink(area_dir) or not _verify_inside_root(area_dir, root_real):
                raise BackupError(f'「论文库/{area}」目录是符号链接或重解析点，已拒绝备份', status=400)
            st_area = os.lstat(area_dir)
            if not stat.S_ISDIR(st_area.st_mode):
                raise BackupError(f'「论文库/{area}」不是有效文件夹，已拒绝备份', status=400)
            walk_dir(area_dir, False)

        return entries, skipped_links

    def _collect_optional_configs(self, root_real):
        entries = []
        watch_cfg = self.local / WATCH_CONFIG_NAME
        if watch_cfg.exists() and not is_reparse_or_symlink(watch_cfg) and _verify_inside_root(watch_cfg, root_real):
            try:
                if stat.S_ISREG(os.lstat(watch_cfg).st_mode):
                    entries.append((watch_cfg, f'{LOCAL_DATA_DIR_NAME}/{WATCH_CONFIG_NAME}', 'watch_config'))
            except OSError:
                pass

        glossary_path, glossary_rel = self._resolve_safe_glossary(root_real)
        if glossary_path is not None and glossary_rel is not None:
            entries.append((glossary_path, glossary_rel, 'glossary'))

        return entries

    def _stream_into_zip(self, zf, src_path, arcname, *, verify_root=None):
        if verify_root is not None:
            if is_reparse_or_symlink(src_path) or not _verify_inside_root(src_path, verify_root):
                raise BackupError(f'检测到不安全的链接或路径跳出：{arcname}', status=400)
        hasher = hashlib.sha256()
        total = 0
        zinfo = zipfile.ZipInfo(arcname)
        zinfo.compress_type = zipfile.ZIP_DEFLATED
        try:
            st = os.lstat(src_path)
            if not stat.S_ISREG(st.st_mode):
                raise BackupError(f'备份源不是常规文件：{arcname}', status=400)
            dt = datetime.fromtimestamp(st.st_mtime)
            zinfo.date_time = (
                max(1980, dt.year), dt.month, dt.day, dt.hour, dt.minute, dt.second,
            )
            zinfo.external_attr = 0o644 << 16
        except BackupError:
            raise
        except OSError as exc:
            raise BackupError(f'读取备份文件失败：{arcname}', status=500) from exc

        with src_path.open('rb') as src_fh, zf.open(zinfo, 'w') as dst_fh:
            while True:
                chunk = src_fh.read(_CHUNK_SIZE)
                if not chunk:
                    break
                hasher.update(chunk)
                dst_fh.write(chunk)
                total += len(chunk)
        return total, hasher.hexdigest()

    def _verify_temp_zip(self, tmp_zip, manifest_expected, indexed_pdfs):
        with zipfile.ZipFile(tmp_zip, 'r') as zf:
            bad_member = zf.testzip()
            if bad_member is not None:
                raise BackupError(f'备份包完整性校验失败（损坏成员：{bad_member}）', status=500)

            names = zf.namelist()
            if len(names) != len(set(names)):
                raise BackupError('备份包包含重复条目，已中止提交', status=500)
            if MANIFEST_NAME not in names:
                raise BackupError('备份包缺少 manifest.json，已中止提交', status=500)

            manifest_loaded = json.loads(zf.read(MANIFEST_NAME).decode('utf-8'))
            files_list = manifest_loaded.get('files')
            if not isinstance(files_list, list):
                raise BackupError('manifest.json 文件列表格式无效，已中止提交', status=500)

            manifest_by_path = {}
            for item in files_list:
                p = item.get('path')
                if not isinstance(p, str) or not p or p in manifest_by_path:
                    raise BackupError('manifest.json 条目无效或重复，已中止提交', status=500)
                manifest_by_path[p] = item

            expected_member_set = set(manifest_by_path.keys()) | {MANIFEST_NAME}
            if set(names) != expected_member_set:
                raise BackupError('备份包条目与 manifest.json 不一致，已中止提交', status=500)

            if f'{LOCAL_DATA_DIR_NAME}/{DB_FILE_NAME}' not in manifest_by_path:
                raise BackupError('备份包缺少数据库文件 library.db，已中止提交', status=500)

            # Re-hash every file from the written ZIP to guarantee zero silent corruption.
            for arc_path, meta in manifest_by_path.items():
                hasher = hashlib.sha256()
                size = 0
                with zf.open(arc_path, 'r') as stream:
                    while True:
                        chunk = stream.read(_CHUNK_SIZE)
                        if not chunk:
                            break
                        hasher.update(chunk)
                        size += len(chunk)
                if size != meta.get('bytes') or hasher.hexdigest() != meta.get('sha256'):
                    raise BackupError(f'备份包内容哈希校验不匹配：{arc_path}', status=500)

            # Verify every indexed PDF in library.db is present, non-empty, and matches SHA-256.
            missing_pdfs = []
            mismatched_pdfs = []
            for arc_path, expected_sha in indexed_pdfs.items():
                entry = manifest_by_path.get(arc_path)
                if entry is None or entry.get('category') != 'pdf' or (entry.get('bytes') or 0) <= 0:
                    missing_pdfs.append(arc_path)
                elif expected_sha and entry.get('sha256') != expected_sha:
                    mismatched_pdfs.append(arc_path)
            if missing_pdfs:
                raise BackupError(
                    f'索引中的 {len(missing_pdfs)} 篇 PDF 缺失或未进入备份包，已取消本次备份',
                    status=500,
                )
            if mismatched_pdfs:
                raise BackupError(
                    f'索引中的 {len(mismatched_pdfs)} 篇 PDF 内容与数据库哈希不一致，已取消本次备份',
                    status=500,
                )

            if manifest_loaded.get('counts') != manifest_expected.get('counts'):
                raise BackupError('manifest.json 统计计数校验不一致，已中止提交', status=500)

    def _allocate_and_commit_zip(self, tmp_zip, bdir_real, created_dt):
        stamp = created_dt.strftime('%Y%m%d-%H%M%S')
        for attempt in range(1, 100):
            if attempt == 1:
                filename = f'{BACKUP_PREFIX}{stamp}.zip'
            else:
                filename = f'{BACKUP_PREFIX}{stamp}-{attempt:02d}.zip'
            dest = bdir_real / filename
            if dest.exists() or is_reparse_or_symlink(dest):
                continue
            try:
                _atomic_commit_no_overwrite(tmp_zip, dest)
                return filename, dest
            except FileExistsError:
                continue
        # Fallback with short random hex suffix if 99 backups happened in the same second.
        for _ in range(16):
            filename = f'{BACKUP_PREFIX}{stamp}-{secrets.token_hex(3)}.zip'
            dest = bdir_real / filename
            if dest.exists() or is_reparse_or_symlink(dest):
                continue
            try:
                _atomic_commit_no_overwrite(tmp_zip, dest)
                return filename, dest
            except FileExistsError:
                continue
        raise BackupError('无法分配唯一的备份文件名，请稍后重试', status=500)

    def _execute_backup(self, trigger):
        root_real, bdir_real = self._ensure_safe_backup_dir()
        uid = secrets.token_hex(8)
        stage_dir = bdir_real / f'{TEMP_STAGE_PREFIX}{uid}'
        stage_dir.mkdir(mode=0o700, exist_ok=False)

        try:
            self._set_phase('db_backup', '正在执行数据库在线一致性备份与校验…')
            db_snapshot_path, indexed_pdfs = self._snapshot_sqlite(root_real, stage_dir)

            self._set_phase('scanning', '正在收集论文 PDF、元数据、笔记与阅读成果…')
            lib_entries, skipped_links = self._collect_library_files(root_real)
            opt_entries = self._collect_optional_configs(root_real)

            # Pre-check that all indexed PDFs were found before spending time compressing.
            collected_pdf_paths = {rel for _, rel, cat in lib_entries if cat == 'pdf'}
            missing_before = [p for p in indexed_pdfs if p not in collected_pdf_paths]
            if missing_before:
                raise BackupError(
                    f'检测到 {len(missing_before)} 篇索引中的 PDF 缺失或为不安全链接，已取消本次备份',
                    status=500,
                )

            # Deduplicate and sort deterministically.
            all_sources = [(db_snapshot_path, f'{LOCAL_DATA_DIR_NAME}/{DB_FILE_NAME}', 'database', False)]
            seen_rel = {f'{LOCAL_DATA_DIR_NAME}/{DB_FILE_NAME}'}
            for src_path, rel_posix, cat in sorted(lib_entries + opt_entries, key=lambda x: x[1]):
                if rel_posix in seen_rel:
                    continue
                seen_rel.add(rel_posix)
                all_sources.append((src_path, rel_posix, cat, True))

            self._set_phase('packing', f'正在打包 {len(all_sources)} 个文件并计算校验摘要…')
            tmp_zip = stage_dir / 'backup.zip.tmp'
            created_dt = self._now()
            created_iso = _format_iso(created_dt)
            manifest_files = []
            counts = {
                'total_files': 0,
                'pdfs': 0,
                'indexed_pdfs': len(indexed_pdfs),
                'metadata': 0,
                'notes': 0,
                'reading_outputs': 0,
                'database': 0,
                'glossary': 0,
                'watch_config': 0,
            }
            cat_count_key = {
                'pdf': 'pdfs',
                'metadata': 'metadata',
                'note': 'notes',
                'reading_output': 'reading_outputs',
                'database': 'database',
                'glossary': 'glossary',
                'watch_config': 'watch_config',
            }
            total_uncompressed = 0

            with tmp_zip.open('wb') as raw_zip:
                with zipfile.ZipFile(
                    raw_zip,
                    'w',
                    compression=zipfile.ZIP_DEFLATED,
                    compresslevel=6,
                    allowZip64=True,
                ) as zf:
                    for src_path, rel_posix, cat, verify_live in all_sources:
                        nbytes, sha_hex = self._stream_into_zip(
                            zf,
                            src_path,
                            rel_posix,
                            verify_root=root_real if verify_live else None,
                        )
                        manifest_files.append({
                            'path': rel_posix,
                            'bytes': nbytes,
                            'sha256': sha_hex,
                            'category': cat,
                        })
                        counts['total_files'] += 1
                        counts[cat_count_key[cat]] += 1
                        total_uncompressed += nbytes

                    manifest_files.sort(key=lambda item: item['path'])
                    items_summary = _format_items_summary(counts)
                    manifest = {
                        'schema_version': MANIFEST_SCHEMA_VERSION,
                        'version': MANIFEST_SCHEMA_VERSION,
                        'app_version': APP_BACKUP_VERSION,
                        'format': 'paperspace-local-backup',
                        'created_at': created_iso,
                        'trigger': trigger,
                        'db_quick_check': 'ok',
                        'skipped_links': skipped_links,
                        'counts': counts,
                        'total_bytes': total_uncompressed,
                        'items_included': items_summary,
                        'files': manifest_files,
                    }
                    m_info = zipfile.ZipInfo(MANIFEST_NAME)
                    m_info.compress_type = zipfile.ZIP_DEFLATED
                    m_info.date_time = (
                        max(1980, created_dt.year), created_dt.month, created_dt.day,
                        created_dt.hour, created_dt.minute, created_dt.second,
                    )
                    m_info.external_attr = 0o644 << 16
                    zf.writestr(m_info, json.dumps(manifest, ensure_ascii=False, indent=2).encode('utf-8'))
                raw_zip.flush()
                os.fsync(raw_zip.fileno())

            self._set_phase('verifying', '正在校验备份包完整性与 PDF 索引一致性…')
            self._verify_temp_zip(tmp_zip, manifest, indexed_pdfs)

            self._set_phase('committing', '正在原子提交备份包…')
            filename, final_path = self._allocate_and_commit_zip(tmp_zip, bdir_real, created_dt)
            zip_size = int(os.lstat(final_path).st_size)

            return {
                'at': created_iso,
                'filename': filename,
                'size_bytes': zip_size,
                'trigger': trigger,
                'items': items_summary,
                'counts': counts,
            }
        finally:
            # Always clean up only this task's temporary staging directory.
            shutil.rmtree(stage_dir, ignore_errors=True)
