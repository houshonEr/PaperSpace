"""Batch read-only reading export (per-paper ZIP or merged report) for PaperSpace.

This module never writes to the library archive or SQLite and never loads or
starts any local translation/LLM model. It validates every requested paper
against library.db and library root safety rules, reuses ``reading_data.collect``
and ``reading_format.render`` / ``reading_format.render_merged``, skips papers
that lack all requested sections, and streams output via an auto-deleted
TemporaryFile.
"""

from contextlib import closing
import os
from pathlib import Path, PurePosixPath
import stat
import tempfile
import time
import zipfile

import reading_files
import reading_format

MAX_BATCH_PAPERS = 30
MAX_BATCH_BODY = 8 * 1024
MAX_DOC_BYTES = 16 * 1024 * 1024
MAX_BATCH_UNCOMPRESSED_BYTES = 64 * 1024 * 1024
MAX_BATCH_ZIP_BYTES = 32 * 1024 * 1024
MAX_MERGED_BYTES = MAX_BATCH_ZIP_BYTES

VALID_FORMATS = ('md', 'docx')
VALID_MODES = ('zip', 'merged')
SECTION_ORDER = tuple(reading_format.SECTION_ORDER)
SECTION_TITLES = dict(reading_format.SECTION_TITLES)
BATCH_FIELDS = frozenset({'keys', 'sections', 'format', 'mode'})
MANIFEST_FILENAME = '00-导出清单.md'
MAX_ZIP_STEM_LEN = 36

_FORMAT_LABELS = {
    'md': 'Markdown (.md)',
    'docx': 'Word (.docx)',
}
_CONTENT_TYPES = {
    'zip': 'application/zip',
    'md': 'text/markdown; charset=utf-8',
    'docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
}


def validate_batch_payload(payload, sha_re):
    """Strictly validate POST /reading-batch JSON payload."""
    if not isinstance(payload, dict):
        raise ValueError('批量导出参数必须为 JSON 对象')
    if not set(payload).issubset(BATCH_FIELDS):
        raise ValueError('批量导出参数包含不支持的字段')
    for req in ('keys', 'sections', 'format'):
        if req not in payload:
            raise ValueError('批量导出参数缺少必要字段')

    raw_keys = payload['keys']
    if type(raw_keys) is not list or not raw_keys:
        raise ValueError('请至少选择一篇论文进行批量导出')
    if len(raw_keys) > MAX_BATCH_PAPERS:
        raise ValueError(f'单次批量导出最多支持 {MAX_BATCH_PAPERS} 篇论文')

    keys = []
    seen_keys = set()
    for key in raw_keys:
        if type(key) is not str or not sha_re.fullmatch(key):
            raise ValueError('待导出论文标识无效')
        if key in seen_keys:
            raise ValueError('待导出论文列表不能包含重复项')
        seen_keys.add(key)
        keys.append(key)

    raw_sections = payload['sections']
    if type(raw_sections) is not list or not raw_sections:
        raise ValueError('请至少选择一个导出区块')
    if len(raw_sections) > len(SECTION_ORDER):
        raise ValueError('导出区块参数无效')

    seen_sections = set()
    for sec in raw_sections:
        if type(sec) is not str:
            raise ValueError('导出区块标识必须为字符串')
        if sec in seen_sections:
            raise ValueError('导出区块不能重复')
        if sec not in SECTION_TITLES:
            raise ValueError('包含不支持的导出区块')
        seen_sections.add(sec)

    ordered_sections = [sec for sec in SECTION_ORDER if sec in seen_sections]

    fmt = payload['format']
    if type(fmt) is not str or fmt not in VALID_FORMATS:
        raise ValueError('不支持的导出格式，仅支持 Markdown 或 Word')

    if 'mode' in payload:
        mode = payload['mode']
        if type(mode) is not str or mode not in VALID_MODES:
            raise ValueError('不支持的输出方式，仅支持分篇打包（ZIP）或合并报告')
    else:
        mode = 'zip'

    return keys, ordered_sections, fmt, mode


def _validate_paper_file_safety(lib_home, paper_rel_path):
    """Ensure a library paper's path is safe, inside lib_home, and not an illegal file."""
    home = Path(lib_home)
    if reading_files._is_link_or_junction(home):
        raise ValueError('论文库根目录存在不安全的链接，已拒绝批量导出')
    try:
        home_st = os.lstat(home)
    except OSError as exc:
        raise RuntimeError('论文库目录不可访问，无法批量导出') from exc
    if not stat.S_ISDIR(home_st.st_mode):
        raise RuntimeError('论文库目录无效，无法批量导出')

    try:
        parts = reading_files._validate_relative_paper_path(paper_rel_path)
    except reading_files.ReadingFileError as exc:
        raise ValueError('包含非法论文文件路径，已拒绝批量导出') from exc

    root_real = Path(os.path.realpath(home))
    cur = root_real
    for idx, part in enumerate(parts):
        cur = cur / part
        if reading_files._is_link_or_junction(cur):
            raise ValueError('论文目录存在不安全的符号链接或挂载点，已拒绝批量导出')
        if idx < len(parts) - 1:
            try:
                dir_st = os.lstat(cur)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise ValueError('论文目录不可访问，已拒绝批量导出') from exc
            if not stat.S_ISDIR(dir_st.st_mode):
                raise ValueError('包含非法论文目录结构，已拒绝批量导出')

    pdf_path = cur
    try:
        pdf_st = os.lstat(pdf_path)
    except FileNotFoundError:
        pdf_st = None
    except OSError as exc:
        raise ValueError('无法读取论文文件状态，已拒绝批量导出') from exc

    if pdf_st is not None:
        if not stat.S_ISREG(pdf_st.st_mode):
            raise ValueError('包含非普通文件的非法论文记录，已拒绝批量导出')
        pdf_real = Path(os.path.realpath(pdf_path))
        if not pdf_real.is_relative_to(root_real) or not reading_files._same_path(pdf_real, pdf_path):
            raise ValueError('论文文件路径超出论文库范围，已拒绝批量导出')
        try:
            with pdf_path.open('rb') as f:
                header = f.read(1024)
        except OSError as exc:
            raise ValueError('论文 PDF 文件不可读，已拒绝批量导出') from exc
        if b'%PDF-' not in header:
            raise ValueError('包含非有效 PDF 文件，已拒绝批量导出')

    # Also reject symlinked/junctioned sidecar files in the paper directory.
    paper_dir = pdf_path.parent
    if paper_dir.exists():
        for sidecar in ('metadata.json', 'notes.md'):
            side_path = paper_dir / sidecar
            if reading_files._is_link_or_junction(side_path):
                raise ValueError('论文目录包含不安全的附加文件链接，已拒绝批量导出')


def _lookup_batch_papers(app, keys):
    """Look up all requested keys in library.db and verify their file safety."""
    reader = getattr(app, '_read_db', None)
    if not callable(reader):
        raise RuntimeError('本地数据库读取接口未就绪')
    placeholders = ','.join('?' for _ in keys)
    with closing(reader()) as db:
        rows = db.execute(
            f'SELECT sha256, title, path, original_name FROM papers WHERE sha256 IN ({placeholders})',
            tuple(keys),
        ).fetchall()
    by_key = {row['sha256']: dict(row) for row in rows}
    ordered = []
    for key in keys:
        paper = by_key.get(key)
        if not paper:
            raise LookupError('包含未找到的论文，请刷新页面后重试')
        _validate_paper_file_safety(app.lib.home, paper.get('path'))
        ordered.append(paper)
    return ordered


def _section_has_renderable_content(sections_map, sec_id):
    blocks = sections_map.get(sec_id)
    if not isinstance(blocks, list) or not blocks:
        return False
    checker = getattr(reading_format, '_block_has_content', None)
    if callable(checker):
        return any(checker(b) for b in blocks)
    return True


def _resolve_paper_title(report, paper):
    report_title = report.get('title') if isinstance(report, dict) and isinstance(report.get('title'), str) else ''
    raw = (
        report_title.strip()
        or (paper.get('title') or '').strip()
        or Path(paper.get('original_name') or '').stem
        or '未命名论文'
    )
    return ' '.join(raw.split()) or '未命名论文'


def build_zip_entry_name(seq_index, title, fmt, used_names_ci, max_stem_len=MAX_ZIP_STEM_LEN):
    """Build a flat, numbered, short, Windows-safe, unique filename inside the ZIP."""
    if fmt not in VALID_FORMATS:
        raise ValueError('不支持的导出格式')
    if type(seq_index) is not int or seq_index < 1:
        raise ValueError('文件序号无效')

    stem = reading_files.sanitize_title(title, fallback='论文', max_len=max_stem_len)
    prefix = f'{seq_index:02d}-'
    base_stem = stem

    for attempt in range(1, 1000):
        dup_suffix = '' if attempt == 1 else f'-{attempt}'
        cur_stem = base_stem
        max_allowed = max(1, max_stem_len - len(dup_suffix))
        if len(cur_stem) > max_allowed:
            cur_stem = cur_stem[:max_allowed].rstrip(' ._') or '论文'
        candidate = f'{prefix}{cur_stem}{dup_suffix}.{fmt}'
        if (
            '/' in candidate
            or '\\' in candidate
            or '\x00' in candidate
            or '..' in candidate
            or ':' in candidate
            or PurePosixPath(candidate).name != candidate
            or Path(candidate).name != candidate
            or reading_files._is_win_reserved_name(candidate)
            or reading_files._is_win_reserved_name(f'{prefix}{cur_stem}{dup_suffix}')
        ):
            candidate = f'{prefix}论文{dup_suffix}.{fmt}'
        norm = candidate.casefold()
        if norm not in used_names_ci and norm != MANIFEST_FILENAME.casefold():
            used_names_ci.add(norm)
            return candidate
    raise RuntimeError('无法生成唯一的导出文件名')


def _format_section_list(sec_ids):
    if not sec_ids:
        return '无'
    return '、'.join(SECTION_TITLES.get(sec, sec) for sec in sec_ids)


def _escape_md_inline(text):
    return str(text or '').replace('\r', ' ').replace('\n', ' ').replace('<', '&lt;').strip()


def _build_manifest_markdown(fmt, requested_sections, exported_items, skipped_items, exported_at):
    lines = [
        '# 批量阅读成果导出清单',
        '',
        f'- 导出时间：{exported_at}',
        f'- 导出格式：{_FORMAT_LABELS.get(fmt, fmt)}',
        f'- 勾选导出区块：{_format_section_list(requested_sections)}',
        f'- 导出汇总：共请求 {len(exported_items) + len(skipped_items)} 篇｜已导出 {len(exported_items)} 篇｜已跳过 {len(skipped_items)} 篇',
        '',
        f'## 已导出论文（{len(exported_items)} 篇）',
        '',
    ]
    for item in exported_items:
        lines.append(f'### {item["seq"]:02d}. {_escape_md_inline(item["title"])}')
        lines.append(f'- 导出文件：`{item["filename"]}`')
        lines.append(f'- 已包含区块：{_format_section_list(item["present"])}')
        lines.append(f'- 缺失区块：{_format_section_list(item["missing"])}')
        lines.append('')

    lines.append(f'## 已跳过论文（{len(skipped_items)} 篇）')
    lines.append('')
    if not skipped_items:
        lines.append('无。所选论文均已导出。')
        lines.append('')
    else:
        for idx, item in enumerate(skipped_items, start=1):
            lines.append(f'{idx}. **{_escape_md_inline(item["title"])}**')
            lines.append(f'   - 跳过原因：{item["reason"]}')
            lines.append(f'   - 缺失区块：{_format_section_list(item["missing"])}')
        lines.append('')

    lines.append('---')
    lines.append('')
    lines.append('说明：本次批量导出仅读取本机已保存的阅读成果，未启动本地模型，也不会写入论文归档目录。')
    return ('\n'.join(lines).rstrip('\n') + '\n').encode('utf-8')


def _zip_info(filename, dt_tuple):
    zi = zipfile.ZipInfo(filename=filename, date_time=dt_tuple)
    zi.compress_type = zipfile.ZIP_DEFLATED
    zi.external_attr = 0o644 << 16
    return zi


def _build_zip_download_name(now_struct):
    stamp = time.strftime('%Y%m%d-%H%M%S', now_struct)
    return f'PaperSpace-批量阅读成果-{stamp}.zip'


def _build_merged_download_name(fmt, now_struct):
    stamp = time.strftime('%Y%m%d-%H%M%S', now_struct)
    return f'PaperSpace-合并阅读报告-{stamp}.{fmt}'


def _estimate_sections_bytes(sections_map, sec_ids):
    total = 0
    for sec in sec_ids:
        blocks = sections_map.get(sec)
        if not isinstance(blocks, list):
            continue
        for block in blocks:
            if not isinstance(block, dict):
                continue
            txt = block.get('text')
            if isinstance(txt, str):
                total += len(txt.encode('utf-8', errors='ignore'))
            url = block.get('url')
            if isinstance(url, str):
                total += len(url.encode('utf-8', errors='ignore'))
    return total


def _export_batch_merged(app, papers, ordered_sections, fmt, links_enabled, fmt_mod, now_struct, exported_at):
    render_merged_fn = getattr(fmt_mod, 'render_merged', None)
    if not callable(render_merged_fn):
        raise RuntimeError('合并阅读报告渲染模块未就绪')

    merged_entries = []
    skipped_items = []
    estimated_bytes = 0

    for paper in papers:
        key = paper['sha256']
        report = app._collect_reading_report(key)
        sections_map = report.get('sections') if isinstance(report, dict) else {}
        if not isinstance(sections_map, dict):
            sections_map = {}

        title = _resolve_paper_title(report, paper)
        present = [sec for sec in ordered_sections if _section_has_renderable_content(sections_map, sec)]
        missing = [sec for sec in ordered_sections if sec not in present]

        if not present:
            skipped_items.append({
                'title': title,
                'missing': missing,
                'reason': '所选导出区块均暂无已保存内容',
            })
            continue

        est = _estimate_sections_bytes(sections_map, present)
        if est > MAX_DOC_BYTES:
            raise ValueError('单篇导出内容超出大小限制，请取消部分区块后重试')
        if estimated_bytes + est > MAX_BATCH_UNCOMPRESSED_BYTES:
            raise ValueError('合并报告总内容超出大小限制，请分批导出或减少勾选区块')
        estimated_bytes += est

        seq = len(merged_entries) + 1
        base_url = f'http://{app.HOST}/reader/{key}' if links_enabled else ''
        merged_entries.append({
            'seq': seq,
            'title': title,
            'report': report,
            'sections': present,
            'missing': missing,
            'base_url': base_url,
        })

    if not merged_entries:
        raise ValueError('所选论文均无勾选的可导出内容，未生成下载文件')

    exported_count = len(merged_entries)
    merged_bytes = render_merged_fn(
        merged_entries,
        fmt,
        title='合并阅读报告',
        exported_at=exported_at,
        requested_sections=ordered_sections,
        skipped=skipped_items,
    )
    merged_entries.clear()

    if isinstance(merged_bytes, bytearray):
        merged_bytes = bytes(merged_bytes)
    if not isinstance(merged_bytes, bytes) or not merged_bytes or (fmt == 'md' and not merged_bytes.strip()):
        raise ValueError('所选论文均无勾选的可导出内容，未生成下载文件')

    merged_size = len(merged_bytes)
    if merged_size > MAX_MERGED_BYTES:
        raise ValueError('合并报告文件超出大小限制，请分批导出或减少勾选区块')

    spool = tempfile.TemporaryFile(mode='w+b')
    keep_spool = False
    try:
        spool.write(merged_bytes)
        del merged_bytes
        spool.seek(0)
        keep_spool = True
        return {
            'filename': _build_merged_download_name(fmt, now_struct),
            'fallback_filename': f'reading-merged.{fmt}',
            'content_type': _CONTENT_TYPES[fmt],
            'mode': 'merged',
            'format': fmt,
            'stream': spool,
            'size': merged_size,
            'exported': exported_count,
            'skipped': len(skipped_items),
        }
    finally:
        if not keep_spool:
            try:
                spool.close()
            except OSError:
                pass


def export_batch(app, payload):
    """Collect, render, and package selected papers into a streamed ZIP or merged report.

    Returns a dict:
        {
            'filename': str,
            'fallback_filename': str,
            'content_type': str,
            'mode': 'zip' | 'merged',
            'format': 'md' | 'docx',
            'stream': TemporaryFile (positioned at 0; caller must close),
            'size': int,
            'exported': int,
            'skipped': int,
        }
    """
    sha_re = getattr(app, 'SHA256')
    keys, ordered_sections, fmt, mode = validate_batch_payload(payload, sha_re)
    papers = _lookup_batch_papers(app, keys)

    caps_fn = getattr(app, '_reading_export_caps', None)
    caps = caps_fn() if callable(caps_fn) else {'links': True}
    links_enabled = bool(caps.get('links', True))
    fmt_mod = app._get_reading_format_module()

    now_struct = time.localtime()
    dt_tuple = (
        max(1980, now_struct.tm_year),
        now_struct.tm_mon,
        now_struct.tm_mday,
        now_struct.tm_hour,
        now_struct.tm_min,
        now_struct.tm_sec,
    )
    exported_at = time.strftime('%Y-%m-%d %H:%M:%S', now_struct)

    if mode == 'merged':
        return _export_batch_merged(
            app, papers, ordered_sections, fmt, links_enabled, fmt_mod, now_struct, exported_at
        )

    spool = tempfile.TemporaryFile(mode='w+b')
    exported_items = []
    skipped_items = []
    used_names_ci = set()
    total_uncompressed = 0
    keep_spool = False

    try:
        with zipfile.ZipFile(spool, mode='w', compression=zipfile.ZIP_DEFLATED) as zf:
            for paper in papers:
                key = paper['sha256']
                report = app._collect_reading_report(key)
                sections_map = report.get('sections') if isinstance(report, dict) else {}
                if not isinstance(sections_map, dict):
                    sections_map = {}

                title = _resolve_paper_title(report, paper)
                present = [sec for sec in ordered_sections if _section_has_renderable_content(sections_map, sec)]
                missing = [sec for sec in ordered_sections if sec not in present]

                if not present:
                    skipped_items.append({
                        'title': title,
                        'missing': missing,
                        'reason': '所选导出区块均暂无已保存内容',
                    })
                    continue

                base_url = f'http://{app.HOST}/reader/{key}' if links_enabled else ''
                doc_bytes = fmt_mod.render(report, present, fmt, base_url)
                if isinstance(doc_bytes, bytearray):
                    doc_bytes = bytes(doc_bytes)
                if not isinstance(doc_bytes, bytes) or not doc_bytes or (fmt == 'md' and not doc_bytes.strip()):
                    skipped_items.append({
                        'title': title,
                        'missing': ordered_sections,
                        'reason': '所选导出区块渲染结果为空',
                    })
                    continue

                doc_len = len(doc_bytes)
                if doc_len > MAX_DOC_BYTES:
                    raise ValueError('单篇导出内容超出大小限制，请取消部分区块后重试')
                if total_uncompressed + doc_len > MAX_BATCH_UNCOMPRESSED_BYTES:
                    raise ValueError('批量导出总内容超出大小限制，请分批导出或减少勾选区块')

                seq = len(exported_items) + 1
                entry_name = build_zip_entry_name(seq, title, fmt, used_names_ci)
                zf.writestr(_zip_info(entry_name, dt_tuple), doc_bytes)
                total_uncompressed += doc_len

                # Release per-paper payloads promptly before processing next paper.
                del doc_bytes
                del report

                if spool.tell() > MAX_BATCH_ZIP_BYTES:
                    raise ValueError('批量导出压缩包超出大小限制，请分批导出')

                exported_items.append({
                    'seq': seq,
                    'title': title,
                    'filename': entry_name,
                    'present': present,
                    'missing': missing,
                })

            if not exported_items:
                raise ValueError('所选论文均无勾选的可导出内容，未生成下载文件')

            manifest_bytes = _build_manifest_markdown(
                fmt, ordered_sections, exported_items, skipped_items, exported_at
            )
            if total_uncompressed + len(manifest_bytes) > MAX_BATCH_UNCOMPRESSED_BYTES:
                raise ValueError('批量导出总内容超出大小限制，请分批导出')
            zf.writestr(_zip_info(MANIFEST_FILENAME, dt_tuple), manifest_bytes)
            del manifest_bytes

        zip_size = spool.tell()
        if zip_size <= 0:
            raise RuntimeError('生成批量导出压缩包失败')
        if zip_size > MAX_BATCH_ZIP_BYTES:
            raise ValueError('批量导出压缩包超出大小限制，请分批导出')

        spool.seek(0)
        keep_spool = True
        return {
            'filename': _build_zip_download_name(now_struct),
            'fallback_filename': 'reading-batch.zip',
            'content_type': _CONTENT_TYPES['zip'],
            'mode': 'zip',
            'format': fmt,
            'stream': spool,
            'size': zip_size,
            'exported': len(exported_items),
            'skipped': len(skipped_items),
        }
    finally:
        if not keep_spool:
            try:
                spool.close()
            except OSError:
                pass
