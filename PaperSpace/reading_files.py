"""Safe filename generation and atomic archive storage for reading exports."""

from pathlib import Path, PurePosixPath
import os
import re
import secrets
import stat
from threading import Lock

ARCHIVE_FOLDER = '阅读成果'
FILENAME_SUFFIX = '-阅读成果'
VALID_FORMATS = ('md', 'docx')
VALID_POLICIES = ('version', 'overwrite')
MAX_STEM_LEN = 60
MAX_FULL_PATH_LEN = 240
MAX_VERSION_ATTEMPTS = 10000

_INVALID_CHARS = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*]+')
_WS_RUN = re.compile(r'\s+')
_DOT_RUN = re.compile(r'\.{2,}')
_UNDERSCORE_RUN = re.compile(r'_{2,}')

_WIN_RESERVED = frozenset({
    'CON', 'PRN', 'AUX', 'NUL', 'CLOCK$', 'CONIN$', 'CONOUT$',
    *(f'COM{i}' for i in range(0, 10)),
    *(f'LPT{i}' for i in range(0, 10)),
})

_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x0400)
_IO_REPARSE_TAG_SYMLINK = getattr(stat, 'IO_REPARSE_TAG_SYMLINK', 0xA000000C)
_IO_REPARSE_TAG_MOUNT_POINT = getattr(stat, 'IO_REPARSE_TAG_MOUNT_POINT', 0xA0000003)

_PUBLISH_LOCK = Lock()


class ReadingFileError(Exception):
    """User-safe storage error without leaking local filesystem paths."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _same_path(left, right):
    return os.path.normcase(str(left)) == os.path.normcase(str(right))


def _is_link_or_junction(path):
    """Return True if path is a symbolic link or Windows NTFS junction/mount point."""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, 'st_file_attributes', 0)
    if attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
        tag = getattr(st, 'st_reparse_tag', 0)
        if tag in (_IO_REPARSE_TAG_SYMLINK, _IO_REPARSE_TAG_MOUNT_POINT):
            return True
    return False


def _is_win_reserved_name(name):
    head = name.split('.', 1)[0].rstrip(' ').upper()
    if head in _WIN_RESERVED:
        return True
    try:
        return Path(name).is_reserved()
    except (ValueError, OSError):
        return True


def sanitize_title(title, fallback='论文', max_len=MAX_STEM_LEN):
    """Normalize a paper title into a Windows-safe filename stem."""
    text = title if isinstance(title, str) else ''
    text = _WS_RUN.sub(' ', text).strip()
    text = _DOT_RUN.sub('_', text)
    text = _INVALID_CHARS.sub('_', text)
    text = _UNDERSCORE_RUN.sub('_', text)
    text = text.strip(' ._')
    if max_len < 1:
        max_len = 1
    text = text[:max_len].rstrip(' ._')
    if not text or not text.strip(' ._'):
        text = fallback
    if _is_win_reserved_name(text):
        prefixed = f'{fallback}-{text}'[:max_len].rstrip(' ._')
        text = prefixed if prefixed and not _is_win_reserved_name(prefixed) else fallback
    return text


def build_filename(title, fmt, fallback='论文', max_stem_len=MAX_STEM_LEN, index=1):
    """Build a Windows-safe export filename: <标题>-阅读成果(.md|.docx) or numbered."""
    if fmt not in VALID_FORMATS:
        raise ValueError('不支持的导出格式')
    if type(index) is not int or index < 1:
        raise ValueError('文件编号无效')
    stem = sanitize_title(title, fallback=fallback, max_len=max_stem_len)
    suffix = FILENAME_SUFFIX if index == 1 else f'{FILENAME_SUFFIX}-{index}'
    filename = f'{stem}{suffix}.{fmt}'
    if (
        '/' in filename
        or '\\' in filename
        or '\x00' in filename
        or Path(filename).name != filename
        or _is_win_reserved_name(filename)
    ):
        filename = f'{fallback}{suffix}.{fmt}'
    return filename


def _validate_relative_paper_path(rel_path):
    if not isinstance(rel_path, str) or not rel_path or '\x00' in rel_path:
        raise ReadingFileError('论文路径记录无效，无法保存阅读成果', status=400)
    if rel_path.startswith(('/', '\\')):
        raise ReadingFileError('论文路径记录无效，无法保存阅读成果', status=400)
    posix_path = PurePosixPath(rel_path.replace('\\', '/'))
    if posix_path.is_absolute():
        raise ReadingFileError('论文路径记录无效，无法保存阅读成果', status=400)
    parts = posix_path.parts
    if not parts:
        raise ReadingFileError('论文路径记录无效，无法保存阅读成果', status=400)
    for part in parts:
        if part in ('', '.', '..') or ':' in part or '/' in part or '\\' in part:
            raise ReadingFileError('论文路径记录不安全，已拒绝保存阅读成果', status=400)
    if not parts[-1].lower().endswith('.pdf'):
        raise ReadingFileError('论文原始 PDF 路径无效，无法保存阅读成果', status=400)
    return parts


def resolve_archive_dir(lib_home, paper_rel_path, create=True):
    """Resolve and validate <paper_dir>/阅读成果 without following symlinks or junctions."""
    home = Path(lib_home)
    if _is_link_or_junction(home):
        raise ReadingFileError('论文库根目录存在不安全的链接，已拒绝保存阅读成果', status=400)
    try:
        home_st = os.lstat(home)
    except OSError as exc:
        raise ReadingFileError('论文库目录不可访问，无法保存阅读成果', status=500) from exc
    if not stat.S_ISDIR(home_st.st_mode):
        raise ReadingFileError('论文库目录无效，无法保存阅读成果', status=500)

    root_real = Path(os.path.realpath(home))
    parts = _validate_relative_paper_path(paper_rel_path)

    cur = root_real
    for part in parts:
        cur = cur / part
        if _is_link_or_junction(cur):
            raise ReadingFileError('论文目录存在不安全的链接，已拒绝保存阅读成果', status=400)

    pdf_path = cur
    try:
        pdf_st = os.lstat(pdf_path)
    except FileNotFoundError as exc:
        raise LookupError('论文原始 PDF 文件不存在，无法保存阅读成果') from exc
    except OSError as exc:
        raise ReadingFileError('无法访问论文原始 PDF 文件，请检查权限后重试', status=500) from exc

    if not stat.S_ISREG(pdf_st.st_mode):
        raise LookupError('论文原始 PDF 文件不存在，无法保存阅读成果')

    pdf_real = Path(os.path.realpath(pdf_path))
    if not pdf_real.is_relative_to(root_real) or not _same_path(pdf_real, pdf_path):
        raise ReadingFileError('论文文件路径校验失败，已拒绝保存阅读成果', status=400)

    paper_dir = pdf_path.parent
    paper_dir_real = Path(os.path.realpath(paper_dir))
    if not paper_dir_real.is_relative_to(root_real) or not _same_path(paper_dir_real, paper_dir):
        raise ReadingFileError('论文目录校验失败，已拒绝保存阅读成果', status=400)

    archive_dir = paper_dir / ARCHIVE_FOLDER
    if _is_link_or_junction(archive_dir):
        raise ReadingFileError('阅读成果目录存在不安全的链接，已拒绝保存', status=400)

    try:
        arc_st = os.lstat(archive_dir)
    except FileNotFoundError:
        arc_st = None
    except OSError as exc:
        raise ReadingFileError('无法访问阅读成果目录，请检查文件夹权限后重试', status=500) from exc

    if arc_st is not None:
        if not stat.S_ISDIR(arc_st.st_mode):
            raise ReadingFileError('论文目录中存在同名的「阅读成果」文件，无法保存', status=400)
    elif create:
        try:
            archive_dir.mkdir(exist_ok=True)
        except OSError as exc:
            raise ReadingFileError('创建「阅读成果」目录失败，请检查文件夹权限后重试', status=500) from exc

    if _is_link_or_junction(archive_dir):
        raise ReadingFileError('阅读成果目录存在不安全的链接，已拒绝保存', status=400)

    archive_real = Path(os.path.realpath(archive_dir))
    if (
        not archive_real.is_relative_to(root_real)
        or not archive_real.is_relative_to(paper_dir_real)
        or not _same_path(archive_real, archive_dir)
    ):
        raise ReadingFileError('阅读成果目录校验失败，已拒绝保存', status=400)

    return root_real, paper_dir_real, archive_real


def _verify_archive_dir_live(root_real, paper_dir_real, archive_dir):
    if _is_link_or_junction(paper_dir_real) or _is_link_or_junction(archive_dir):
        raise ReadingFileError('阅读成果目录存在不安全的链接，已拒绝保存', status=400)
    try:
        st = os.lstat(archive_dir)
    except OSError as exc:
        raise ReadingFileError('无法访问阅读成果目录，请检查文件夹权限后重试', status=500) from exc
    if not stat.S_ISDIR(st.st_mode):
        raise ReadingFileError('阅读成果目录无效，无法保存', status=400)
    live_real = Path(os.path.realpath(archive_dir))
    if (
        not live_real.is_relative_to(root_real)
        or not live_real.is_relative_to(paper_dir_real)
        or not _same_path(live_real, archive_dir)
    ):
        raise ReadingFileError('阅读成果目录校验失败，已拒绝保存', status=400)


def _verify_target_file(root_real, archive_dir, filename, allow_existing=False):
    if '/' in filename or '\\' in filename or '\x00' in filename or Path(filename).name != filename:
        raise ReadingFileError('导出文件名无效，已拒绝保存', status=400)
    dest = archive_dir / filename
    if not _same_path(dest.parent, archive_dir):
        raise ReadingFileError('导出文件路径无效，已拒绝保存', status=400)
    if _is_link_or_junction(dest):
        raise ReadingFileError('目标文件为符号链接或挂载点，已拒绝保存', status=400)
    dest_real = Path(os.path.realpath(dest))
    if not dest_real.is_relative_to(root_real) or not _same_path(dest_real.parent, archive_dir):
        raise ReadingFileError('目标文件路径校验失败，已拒绝保存', status=400)
    try:
        st = os.lstat(dest)
    except FileNotFoundError:
        return dest, False
    except OSError as exc:
        raise ReadingFileError('无法检查目标文件状态，请稍后重试', status=500) from exc
    if not allow_existing:
        return dest, True
    if stat.S_ISDIR(st.st_mode):
        raise ReadingFileError('阅读成果目录中存在同名文件夹，无法覆盖保存', status=400)
    if not stat.S_ISREG(st.st_mode):
        raise ReadingFileError('目标位置不是普通文件，已拒绝覆盖保存', status=400)
    return dest, True


def _write_temp_file(archive_dir, data):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, 'O_BINARY'):
        flags |= os.O_BINARY
    for _ in range(32):
        tmp = archive_dir / f'.reading-export-{secrets.token_hex(12)}.tmp'
        try:
            fd = os.open(str(tmp), flags, 0o600)
        except FileExistsError:
            continue
        except OSError as exc:
            raise ReadingFileError('写入临时文件失败，请检查磁盘空间和文件夹权限', status=500) from exc
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            return tmp
        except OSError as exc:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise ReadingFileError('写入阅读成果内容失败，请检查磁盘空间和文件夹权限', status=500) from exc
    raise ReadingFileError('创建临时文件失败，请稍后重试', status=500)


def _max_stem_for_dir(archive_dir, fmt):
    # Reserve space for separator, "-阅读成果-9999.<fmt>" (up to ~18 chars).
    budget = MAX_FULL_PATH_LEN - len(str(archive_dir)) - len(FILENAME_SUFFIX) - len(fmt) - 10
    if budget >= MAX_STEM_LEN:
        return MAX_STEM_LEN
    return max(12, budget)


def save_archive(lib_home, paper_rel_path, title, fmt, data, policy='version'):
    """Atomically save rendered bytes into <paper_dir>/阅读成果/.

    - policy='version': auto-number on name collision, concurrency-safe without overwrite.
    - policy='overwrite': atomically replace only the exact base filename.
    Returns the saved filename (basename only, never a filesystem path).
    """
    if fmt not in VALID_FORMATS:
        raise ValueError('不支持的导出格式')
    if policy not in VALID_POLICIES:
        raise ValueError('不支持的文件重名处理方式')
    if not isinstance(data, bytes) or not data:
        raise ValueError('导出内容为空，无法保存')

    root_real, paper_dir_real, archive_dir = resolve_archive_dir(lib_home, paper_rel_path, create=True)
    max_stem = _max_stem_for_dir(archive_dir, fmt)
    tmp = _write_temp_file(archive_dir, data)
    published = False
    try:
        with _PUBLISH_LOCK:
            _verify_archive_dir_live(root_real, paper_dir_real, archive_dir)
            if policy == 'overwrite':
                filename = build_filename(title, fmt, max_stem_len=max_stem, index=1)
                dest, _ = _verify_target_file(root_real, archive_dir, filename, allow_existing=True)
                try:
                    os.replace(str(tmp), str(dest))
                    published = True
                    return filename
                except PermissionError as exc:
                    raise ReadingFileError(
                        '覆盖保存失败，目标文件可能正被其他程序占用或没有写入权限，请关闭占用程序后重试',
                        status=500,
                    ) from exc
                except OSError as exc:
                    raise ReadingFileError('保存阅读成果失败，请检查磁盘空间和文件夹权限后重试', status=500) from exc

            # policy == 'version': never overwrite an existing file, even across processes.
            for index in range(1, MAX_VERSION_ATTEMPTS + 1):
                filename = build_filename(title, fmt, max_stem_len=max_stem, index=index)
                try:
                    dest, exists = _verify_target_file(root_real, archive_dir, filename, allow_existing=False)
                except ReadingFileError:
                    # If an existing entry is a symlink/junction/etc., reject rather than silently bypassing?
                    # Wait: only skip normal existing files; if a symlink/junction sits at the candidate name,
                    # rejecting immediately prevents writing near a tampered directory.
                    raise
                if exists:
                    continue
                try:
                    if os.name == 'nt':
                        os.rename(str(tmp), str(dest))
                    else:
                        os.link(str(tmp), str(dest))
                        tmp.unlink(missing_ok=True)
                    published = True
                    return filename
                except FileExistsError:
                    continue
                except PermissionError as exc:
                    if os.path.lexists(str(dest)):
                        continue
                    raise ReadingFileError(
                        '保存阅读成果失败，没有目录写入权限或文件被占用，请稍后重试',
                        status=500,
                    ) from exc
                except OSError as exc:
                    raise ReadingFileError('保存阅读成果失败，请检查磁盘空间和文件夹权限后重试', status=500) from exc

            raise ReadingFileError('同名阅读成果文件数量过多，请整理目录后重试', status=500)
    finally:
        if not published:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
