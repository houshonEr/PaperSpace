import os, sys, json, math, time, webbrowser, msvcrt, secrets, sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlsplit
from threading import Event, Lock, Semaphore, Thread
from library import (
    ROOT,
    Library,
    safe,
    clean as _clean_meta,
    META_FILL_FIELDS,
    META_FILL_LABELS,
    extract_metadata_candidates,
    build_paper_pdf_filename,
)
import bilingual
import backup_local
import restore_local
import cloud_dav
import summary
import summary_files
import paper_qa
import reading_files
try:
    import reading_data
except ImportError:
    reading_data = None
try:
    import reading_format
except ImportError:
    reading_format = None
try:
    import reading_batch
except ImportError:
    reading_batch = None
from pathlib import Path
from contextlib import closing, contextmanager
import inspect
import re
import select
import socket

HOST = '127.0.0.1:18763'
URL = 'http://' + HOST
TOKEN = secrets.token_hex(24)
SHA256 = re.compile(r'[0-9a-f]{64}')
ANNO_ID = re.compile(r'[0-9a-f]{24}')
ANNO_COLORS = ('yellow', 'green', 'blue', 'pink', 'purple')
MAX_NOTE_BODY = 384 * 1024
MAX_NOTE_CHARS = 100_000
MAX_ANNO_BODY = 64 * 1024
MAX_ANNO_UPDATE_BODY = 48 * 1024
MAX_ANNO_QUOTE = 4000
MAX_ANNO_NOTE = 10_000
MAX_ANNO_RECTS = 200
MAX_TRANSLATE_BODY = 16 * 1024
MAX_TRANSLATE_CHARS = 2000
TRANSLATE_TIMEOUT = 45.0
TRANSLATE_PROVIDER = '本机离线翻译'
MAX_TRANSLATE_CONCURRENCY = 8
MAX_BILINGUAL_CONCURRENCY = 2
MAX_BILINGUAL_BODY = 8 * 1024
MAX_GLOSSARY_BODY = 16 * 1024
MAX_SUMMARY_BODY = 4 * 1024
MAX_READING_EXPORT_BODY = 4 * 1024
MAX_READING_BATCH_BODY = 8 * 1024
MAX_METADATA_FILL_BODY = 2 * 1024
MAX_WATCH_BODY = 4 * 1024
WATCH_CONFIG_FIELDS = frozenset({'enabled', 'path'})
MAX_BACKUP_BODY = 2 * 1024
BACKUP_ACTIONS = frozenset({'now', 'settings', 'open'})
_backup_mgr_lock = Lock()
_backup_mgr = None
MAX_RESTORE_BODY = 2 * 1024
RESTORE_ACTIONS = frozenset({'verify', 'restore', 'open'})
_restore_mgr_lock = Lock()
_restore_mgr = None
MAX_CLOUD_BODY = 4 * 1024
CLOUD_ACTIONS = frozenset({'test', 'upload', 'list', 'download'})
_cloud_mgr_lock = Lock()
_cloud_mgr = None
MAX_READING_SEARCH_CHARS = 200
MAX_READING_SEARCH_HITS_PER_PAPER = 5
MAX_READING_SEARCH_SNIPPET_CHARS = 140
_READING_SEARCH_SOURCE_ORDER = ('imported', 'ai', 'note', 'annotation', 'highlight')
_READING_SEARCH_SOURCE_LABELS = {
    'imported': '导入总结',
    'ai': '本机 AI 总结',
    'note': '整篇笔记',
    'annotation': '批注',
    'highlight': '高亮原文',
}
_SNIPPET_BREAK_WS = re.compile(r'[\r\n\t\x0b\x0c\x1c-\x1f\x85\u2028\u2029]+')
_SNIPPET_MULTI_SPACE = re.compile(r' {2,}')
_AI_SUMMARY_SEARCH_SECTIONS = (
    'overview', 'problem', 'method', 'results_conclusions',
    'results', 'conclusions', 'limitations',
)
READING_EXPORT_STAGE = 4
READING_EXPORT_ALL_SECTIONS = (
    'meta', 'abstract', 'imported', 'ai', 'outline', 'notes', 'annotations', 'bilingual',
)
READING_EXPORT_STAGE1_SECTIONS = ('meta', 'imported', 'notes', 'annotations')
READING_EXPORT_FORMATS = ('md', 'docx')
READING_EXPORT_DESTINATIONS = ('download', 'archive')
READING_EXPORT_POLICIES = ('version', 'overwrite')
READING_EXPORT_FIELDS = frozenset({'sections', 'format', 'destination', 'policy'})
READING_EXPORT_CONTENT_TYPES = {
    'md': 'text/markdown; charset=utf-8',
    'docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
}
_PATH_LEAK = re.compile(r'(?:[A-Za-z]:\\|\\\\|/(?:Users|home|tmp|var|etc|opt|mnt)/)')
PARA_ID = re.compile(r'p[1-9]\d*_[1-9]\d*')
JOB_ID = re.compile(r'[A-Za-z0-9_-]{4,64}')
DIRS = ['待导入', '已归档', '待确认', '重复文件', '回收站']
stop = Event()
wake = Event()
guard = Lock()
_results_epoch_lock = Lock()
_results_epoch = 0
translate_slots = Semaphore(MAX_TRANSLATE_CONCURRENCY)
bilingual_slots = Semaphore(MAX_BILINGUAL_CONCURRENCY)
READER = Path(__file__).resolve().parent / 'reader'
TYPES = {'.mjs': 'text/javascript', '.js': 'text/javascript', '.css': 'text/css',
         '.svg': 'image/svg+xml', '.gif': 'image/gif', '.wasm': 'application/wasm',
         '.bcmap': 'application/octet-stream', '.pfb': 'application/octet-stream',
         '.icc': 'application/octet-stream', '.ttf': 'font/ttf'}


_TRIM_WS = (
    ' \t\n\r\x0b\x0c\x1c\x1d\x1e\x1f\x85\u00a0\u1680'
    '\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a'
    '\u2028\u2029\u202f\u205f\u3000'
)


def _parse_valid_ai_summary(summary_json, coverage_json):
    try:
        summary_obj = json.loads(summary_json)
        json.loads(coverage_json or '{}')
    except (TypeError, ValueError):
        return None
    if (isinstance(summary_obj, dict)
            and 'overview' in summary_obj
            and (bool(summary_obj['overview']) or isinstance(summary_obj['overview'], (dict, list)))):
        return summary_obj
    return None


def _valid_page_num(val):
    return val if type(val) is int and val > 0 else None


def _find_casefold_span(text, needle, start=0):
    if not text or not needle or start >= len(text):
        return None
    sub = text[start:]
    folded = sub.casefold()
    pos = folded.find(needle)
    if pos < 0:
        return None
    if len(folded) == len(sub):
        return start + pos, start + pos + len(needle)
    orig_start = None
    orig_end = None
    f_idx = 0
    target_end = pos + len(needle)
    for i, ch in enumerate(sub):
        f_len = len(ch.casefold())
        if orig_start is None and f_idx + f_len > pos:
            orig_start = start + i
        f_idx += f_len
        if f_idx >= target_end:
            orig_end = start + i + 1
            break
    if orig_start is None or orig_end is None:
        return None
    return orig_start, orig_end


def _find_all_casefold_spans(text, needle, limit=20):
    ranges = []
    pos = 0
    while len(ranges) < limit and pos < len(text):
        span = _find_casefold_span(text, needle, pos)
        if not span:
            break
        s, e = span
        ranges.append([s, e])
        pos = max(e, pos + 1)
    return ranges


def _clean_snippet_chunk(chunk, collapse_spaces=True):
    cleaned = _SNIPPET_BREAK_WS.sub(' ', chunk)
    if collapse_spaces:
        cleaned = _SNIPPET_MULTI_SPACE.sub(' ', cleaned)
    return cleaned


def _build_snippet_hit(text, needle, match_start, match_end, max_len=MAX_READING_SEARCH_SNIPPET_CHARS):
    pad = max_len * 2
    slice_start = max(0, match_start - pad)
    slice_end = min(len(text), match_end + pad)
    prefix = _clean_snippet_chunk(text[slice_start:match_start], collapse_spaces=True)
    matched = _clean_snippet_chunk(text[match_start:match_end], collapse_spaces=False)
    suffix = _clean_snippet_chunk(text[match_end:slice_end], collapse_spaces=True)
    body_max = max(20, max_len - 2)
    if len(matched) > body_max:
        clipped_match = matched[:body_max].rstrip() or matched[:body_max]
        lead = '…' if (slice_start > 0 or bool(prefix.strip())) else ''
        trail = '…'
        snippet = lead + clipped_match + trail
        ranges = [[len(lead), len(lead) + len(clipped_match)]]
        next_pos = match_end
        return snippet, ranges, next_pos

    rem = body_max - len(matched)
    before_len = min(len(prefix), min(38, rem // 3))
    after_len = min(len(suffix), rem - before_len)
    extra = rem - before_len - after_len
    if extra > 0 and len(prefix) > before_len:
        before_len = min(len(prefix), before_len + extra)
    clipped_left = (slice_start > 0) or (len(prefix) > before_len)
    clipped_right = (slice_end < len(text)) or (len(suffix) > after_len)
    prefix_out = (prefix[len(prefix) - before_len:] if before_len > 0 else '').lstrip()
    suffix_out = (suffix[:after_len] if after_len > 0 else '').rstrip()
    lead = '…' if clipped_left else ''
    trail = '…' if clipped_right else ''
    snippet = lead + prefix_out + matched + suffix_out + trail
    ranges = _find_all_casefold_spans(snippet, needle)
    if not ranges:
        m_start = len(lead) + len(prefix_out)
        ranges = [[m_start, m_start + len(matched)]]
    next_pos = match_end + max(40, after_len)
    return snippet, ranges, next_pos


def _extract_text_snippets(text, needle, max_hits=1):
    if not text or not text.strip(_TRIM_WS):
        return []
    results = []
    seen = set()
    pos = 0
    while len(results) < max_hits and pos < len(text):
        span = _find_casefold_span(text, needle, pos)
        if not span:
            break
        m_start, m_end = span
        snippet, ranges, next_pos = _build_snippet_hit(text, needle, m_start, m_end)
        if snippet and snippet not in seen:
            seen.add(snippet)
            results.append((snippet, ranges))
        pos = max(next_pos, m_end)
    return results


def _make_search_hit(sha, source, snippet, ranges, page=None, annotation_id=None):
    return dict(
        paper_id=sha,
        source=source,
        source_label=_READING_SEARCH_SOURCE_LABELS[source],
        snippet=snippet,
        page=_valid_page_num(page),
        annotation_id=annotation_id if isinstance(annotation_id, str) and annotation_id else None,
        ranges=ranges,
    )


def _select_diverse_hits(by_source, limit=MAX_READING_SEARCH_HITS_PER_PAPER):
    selected = []
    idx = 0
    while len(selected) < limit:
        progressed = False
        for src in _READING_SEARCH_SOURCE_ORDER:
            bucket = by_source.get(src)
            if bucket and idx < len(bucket):
                selected.append(bucket[idx])
                progressed = True
                if len(selected) >= limit:
                    break
        if not progressed:
            break
        idx += 1
    return selected


def _iter_ai_evidences_entries(evidences):
    if not isinstance(evidences, list):
        return
    for ev in evidences:
        if not isinstance(ev, dict):
            continue
        page = _valid_page_num(ev.get('page'))
        full_ex = ev.get('full_excerpt')
        ex = ev.get('excerpt')
        primary = full_ex if isinstance(full_ex, str) and full_ex else None
        fallback = ex if isinstance(ex, str) and ex and ex != primary else None
        if primary is not None or fallback is not None:
            yield primary, fallback, page


def _iter_ai_evidences_texts(evidences):
    for primary, fallback, _ in _iter_ai_evidences_entries(evidences):
        if primary:
            yield primary
        if fallback:
            yield fallback


def _iter_ai_summary_entries(summary_obj):
    if not isinstance(summary_obj, dict):
        return
    for sec_key in _AI_SUMMARY_SEARCH_SECTIONS:
        raw = summary_obj.get(sec_key)
        if raw is None:
            continue
        if isinstance(raw, str):
            if raw:
                yield raw, None, None
            continue
        if isinstance(raw, list):
            for entry in raw:
                if isinstance(entry, str) and entry:
                    yield entry, None, None
                elif isinstance(entry, dict):
                    txt = entry.get('text')
                    if isinstance(txt, str) and txt:
                        yield txt, None, None
                    yield from _iter_ai_evidences_entries(entry.get('evidences'))
            continue
        if isinstance(raw, dict):
            txt = raw.get('text')
            if isinstance(txt, str) and txt:
                yield txt, None, None
            if not (sec_key == 'limitations' and raw.get('not_stated') is True and not raw.get('items')):
                note = raw.get('note')
                if isinstance(note, str) and note:
                    yield note, None, None
            items = raw.get('items')
            if isinstance(items, list):
                for entry in items:
                    if isinstance(entry, str) and entry:
                        yield entry, None, None
                    elif isinstance(entry, dict):
                        it_txt = entry.get('text')
                        if isinstance(it_txt, str) and it_txt:
                            yield it_txt, None, None
                        yield from _iter_ai_evidences_entries(entry.get('evidences'))
            yield from _iter_ai_evidences_entries(raw.get('evidences'))


def _iter_ai_summary_texts(summary_obj):
    for primary, fallback, _ in _iter_ai_summary_entries(summary_obj):
        if primary:
            yield primary
        if fallback:
            yield fallback


def search_reading_results(raw_q=''):
    if raw_q is None:
        raw_q = ''
    if not isinstance(raw_q, str):
        raise ValueError('搜索关键词必须为文本')
    if '\x00' in raw_q:
        raise ValueError('搜索关键词包含非法空字符')
    if len(raw_q) > MAX_READING_SEARCH_CHARS:
        raise ValueError(f'搜索关键词长度不能超过 {MAX_READING_SEARCH_CHARS} 字')
    query = raw_q.strip(_TRIM_WS)
    with closing(_read_db()) as db:
        ordered_ids = [
            r['sha256']
            for r in db.execute('SELECT sha256 FROM papers ORDER BY imported_at DESC, rowid DESC')
        ]
        if not query:
            return dict(query='', matches=ordered_ids, count=len(ordered_ids), unrestricted=True, hits={})

        valid_ids = set(ordered_ids)
        candidates = {}
        needle = query.casefold()

        def add_hit(sha, source, hit):
            bucket = candidates.setdefault(sha, {}).setdefault(source, [])
            if len(bucket) < MAX_READING_SEARCH_HITS_PER_PAPER:
                bucket.append(hit)

        for r in db.execute('SELECT sha256, content FROM imported_summaries'):
            sha = r['sha256']
            if sha not in valid_ids:
                continue
            for snippet, ranges in _extract_text_snippets(
                r['content'] or '', needle, max_hits=MAX_READING_SEARCH_HITS_PER_PAPER
            ):
                add_hit(sha, 'imported', _make_search_hit(sha, 'imported', snippet, ranges))

        for r in db.execute('SELECT sha256, content FROM paper_notes'):
            sha = r['sha256']
            if sha not in valid_ids:
                continue
            for snippet, ranges in _extract_text_snippets(
                r['content'] or '', needle, max_hits=MAX_READING_SEARCH_HITS_PER_PAPER
            ):
                add_hit(sha, 'note', _make_search_hit(sha, 'note', snippet, ranges))

        for r in db.execute(
            """SELECT id, sha256, page, quote, note
               FROM annotations
               ORDER BY page ASC, anchor_y ASC, created_at ASC, rowid ASC"""
        ):
            sha = r['sha256']
            if sha not in valid_ids:
                continue
            anno_id = r['id']
            page = _valid_page_num(r['page'])
            paper_buckets = candidates.get(sha)
            anno_bucket = paper_buckets.get('annotation') if paper_buckets else None
            if not anno_bucket or len(anno_bucket) < MAX_READING_SEARCH_HITS_PER_PAPER:
                for snippet, ranges in _extract_text_snippets(r['note'] or '', needle, max_hits=1):
                    add_hit(
                        sha,
                        'annotation',
                        _make_search_hit(sha, 'annotation', snippet, ranges, page=page, annotation_id=anno_id),
                    )
            paper_buckets = candidates.get(sha)
            hl_bucket = paper_buckets.get('highlight') if paper_buckets else None
            if not hl_bucket or len(hl_bucket) < MAX_READING_SEARCH_HITS_PER_PAPER:
                for snippet, ranges in _extract_text_snippets(r['quote'] or '', needle, max_hits=1):
                    add_hit(
                        sha,
                        'highlight',
                        _make_search_hit(sha, 'highlight', snippet, ranges, page=page, annotation_id=anno_id),
                    )

        model_name, _, _ = _summary_model_info()
        for r in db.execute(
            """SELECT ps.sha256, ps.summary_json, ps.coverage_json
               FROM paper_summaries ps
               JOIN papers p USING(sha256)
               WHERE ps.model_id=? AND ps.summary_version=?""",
            (model_name, summary.SUMMARY_VERSION),
        ):
            sha = r['sha256']
            if sha not in valid_ids:
                continue
            summary_obj = _parse_valid_ai_summary(r['summary_json'], r['coverage_json'])
            if summary_obj is None:
                continue
            seen_ai = set()
            ai_count = 0
            for primary, fallback, page in _iter_ai_summary_entries(summary_obj):
                if ai_count >= MAX_READING_SEARCH_HITS_PER_PAPER:
                    break
                extracted = _extract_text_snippets(primary, needle, max_hits=1) if primary else []
                if not extracted and fallback:
                    extracted = _extract_text_snippets(fallback, needle, max_hits=1)
                for snippet, ranges in extracted:
                    sig = (page, snippet)
                    if sig in seen_ai:
                        continue
                    seen_ai.add(sig)
                    add_hit(sha, 'ai', _make_search_hit(sha, 'ai', snippet, ranges, page=page))
                    ai_count += 1
                    if ai_count >= MAX_READING_SEARCH_HITS_PER_PAPER:
                        break

    matches = []
    hits = {}
    for sha in ordered_ids:
        by_source = candidates.get(sha)
        if not by_source:
            continue
        picked = _select_diverse_hits(by_source, MAX_READING_SEARCH_HITS_PER_PAPER)
        if picked:
            matches.append(sha)
            hits[sha] = picked
    return dict(query=query, matches=matches, count=len(matches), unrestricted=False, hits=hits)


def _bump_reading_results_epoch():
    global _results_epoch
    with _results_epoch_lock:
        _results_epoch += 1
        return _results_epoch


def reading_results_version(db=None, model_name=None):
    if model_name is None:
        model_name, _, _ = _summary_model_info()

    def _query(conn):
        parts = [
            str(_results_epoch),
            ':'.join(str(x) for x in conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(version),0), COALESCE(MAX(updated_at),''), "
                "COALESCE(SUM(length(content)),0) FROM imported_summaries"
            ).fetchone()),
            ':'.join(str(x) for x in conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(version),0), COALESCE(MAX(updated_at),''), "
                "COALESCE(SUM(length(content)),0) FROM paper_notes"
            ).fetchone()),
            ':'.join(str(x) for x in conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(version),0), COALESCE(MAX(updated_at),''), "
                "COALESCE(SUM(length(quote)+length(note)),0) FROM annotations"
            ).fetchone()),
            ':'.join(str(x) for x in conn.execute(
                "SELECT COUNT(*), COALESCE(MAX(updated_at),''), COALESCE(SUM(length(summary_json)),0) "
                "FROM paper_summaries WHERE model_id=? AND summary_version=?",
                (model_name, summary.SUMMARY_VERSION),
            ).fetchone()),
            ':'.join(str(x) for x in conn.execute(
                "SELECT COUNT(*), COALESCE(MAX(imported_at),''), COALESCE(MAX(rowid),0) FROM papers"
            ).fetchone()),
        ]
        return '|'.join(parts)

    if db is not None:
        return _query(db)
    with closing(_read_db()) as conn:
        return _query(conn)


def _catalog_with_version():
    model_name, _, _ = _summary_model_info()
    with closing(sqlite3.connect(lib.local / 'library.db', timeout=10)) as db:
        db.row_factory = sqlite3.Row
        rows = [dict(r) for r in db.execute("""
            SELECT p.sha256,title,author,coalesce(p.journal,'') AS journal,year,doi,pages,status,reason,original_name,imported_at,
                   coalesce(favorite,0) AS favorite, coalesce(reading,'未读') AS reading,
                   coalesce(topics,'[]') AS topics,
                   rp.page AS last_page, rp.offset AS last_offset, rp.updated_at AS last_read_at,
                   CASE WHEN trim(coalesce(imp.content,''), ?) != '' THEN 1 ELSE 0 END AS has_imported_summary,
                   coalesce(ann.annotation_count, 0) AS annotation_count,
                   CASE WHEN trim(coalesce(pn.content,''), ?) != '' THEN 1 ELSE 0 END AS has_notes
            FROM papers p
            LEFT JOIN preferences USING(sha256)
            LEFT JOIN reading_positions rp USING(sha256)
            LEFT JOIN imported_summaries imp USING(sha256)
            LEFT JOIN paper_notes pn USING(sha256)
            LEFT JOIN (
                SELECT sha256, COUNT(*) AS annotation_count
                FROM annotations
                GROUP BY sha256
            ) ann USING(sha256)
            ORDER BY imported_at DESC, p.rowid DESC""", (_TRIM_WS, _TRIM_WS))]
        ai_ready = set()
        for r in db.execute(
            """SELECT ps.sha256, ps.summary_json, ps.coverage_json
               FROM paper_summaries ps
               JOIN papers p USING(sha256)
               WHERE ps.model_id=? AND ps.summary_version=?""",
            (model_name, summary.SUMMARY_VERSION),
        ):
            if _parse_valid_ai_summary(r['summary_json'], r['coverage_json']) is not None:
                ai_ready.add(r['sha256'])
        results_ver = reading_results_version(db=db, model_name=model_name)
    for row in rows:
        row['topics'] = json.loads(row['topics'])
        row['has_imported_summary'] = bool(row['has_imported_summary'])
        row['has_ai_summary'] = row['sha256'] in ai_ready
        row['annotation_count'] = int(row['annotation_count'] or 0)
        row['has_notes'] = bool(row['has_notes'])
        row['suggested_filename'] = build_paper_pdf_filename(row, row['sha256'])
    return rows, results_ver


def catalog():
    return _catalog_with_version()[0]


def get_position(key):
    if not SHA256.fullmatch(key):
        raise LookupError('未找到论文')
    with closing(sqlite3.connect(lib.local / 'library.db')) as db:
        db.row_factory = sqlite3.Row
        if not db.execute('SELECT 1 FROM papers WHERE sha256=?', (key,)).fetchone():
            raise LookupError('未找到论文')
        row = db.execute('SELECT page,offset,updated_at FROM reading_positions WHERE sha256=?', (key,)).fetchone()
    return dict(row) if row else None


def save_position(key, payload):
    if not SHA256.fullmatch(key):
        raise ValueError('无效的文档标识')
    if not isinstance(payload, dict) or not payload:
        raise ValueError('阅读位置参数无效')
    if set(payload) == {'reset'} and payload['reset'] is True:
        with closing(sqlite3.connect(lib.local / 'library.db')) as db, db:
            if not db.execute('SELECT 1 FROM papers WHERE sha256=?', (key,)).fetchone():
                raise LookupError('未找到论文，请刷新后重试')
            db.execute('DELETE FROM reading_positions WHERE sha256=?', (key,))
        return None
    if not set(payload).issubset({'page', 'offset'}) or 'page' not in payload:
        raise ValueError('阅读位置参数无效')
    page = payload['page']
    offset = payload.get('offset', 0.0)
    if type(page) is not int:
        raise ValueError('页码必须为整数')
    if type(offset) not in (int, float) or not math.isfinite(offset):
        raise ValueError('页内偏移必须为有效数字')
    offset = float(offset)
    if not 0.0 <= offset <= 1.0:
        raise ValueError('页内偏移必须在 0 到 1 之间')
    with closing(sqlite3.connect(lib.local / 'library.db')) as db, db:
        row = db.execute('SELECT pages FROM papers WHERE sha256=?', (key,)).fetchone()
        if not row:
            raise LookupError('未找到论文，请刷新后重试')
        total = row[0] or 0
        if total <= 0:
            raise ValueError('该文档页数无效，无法保存阅读位置')
        if not 1 <= page <= total:
            raise ValueError(f'页码超出范围（1-{total}）')
        updated_at = time.strftime('%Y-%m-%dT%H:%M:%S')
        offset = round(offset, 6)
        db.execute("""INSERT INTO reading_positions(sha256,page,offset,updated_at)
                      VALUES(?,?,?,?)
                      ON CONFLICT(sha256) DO UPDATE SET
                        page=excluded.page, offset=excluded.offset, updated_at=excluded.updated_at""",
                   (key, page, offset, updated_at))
    return dict(page=page, offset=offset, updated_at=updated_at)


def research_maps(payload=None):
    """One versioned document per project. Never change the paper records."""
    with closing(sqlite3.connect(lib.local / 'library.db')) as db, db:
        if payload is None:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_maps'").fetchone():
                return []
            return [dict(json.loads(body), rev=rev) for body, rev in db.execute(
                "SELECT body,rev FROM research_maps ORDER BY rowid DESC")]
        def check(ok):
            if not ok:
                raise ValueError('脉络数据不完整，请检查目录、关系与论文范围')
        def valid(t,n=100):
            return isinstance(t,str) and 0<len(t.strip())<=n
        p=payload
        check(set(p)-{'paperLinks'}=={'id','name','keys','nodes','edges','rev'})
        rev=p.pop('rev')
        check(type(rev)==int and rev>=0 and valid(p['name']) and valid(p['id']) and re.fullmatch('[a-f0-9-]{36}',p['id']))
        check(all(isinstance(p[k],list) for k in ('keys','nodes','edges')))
        check(all(isinstance(k,str) and re.fullmatch('[a-f0-9]{64}',k) for k in p['keys']))
        keys=set(p['keys'])
        check(len(keys)==len(p['keys']))
        ids=set()
        for node in p['nodes']:
            check(isinstance(node,dict) and set(node)=={'id','name','x','y','refs'})
            check(valid(node['id']) and node['id'] not in ids and valid(node['name']))
            ids.add(node['id'])
            check(all(type(node[k])==int and 0<=node[k]<=1000000 for k in ('x','y')))
            check(isinstance(node['refs'],dict) and node['refs'].keys()<=keys)
            for entry in node['refs'].values():
                check(isinstance(entry,dict) and set(entry)<= {'evidence'})
                records=entry.get('evidence',[])
                check(isinstance(records,list) and len(records)<=100)
                for r in records:
                    check(isinstance(r,dict) and set(r)=={'role','page','note','quote'})
                    check(r['role'] in ('支持','反驳','补充','方法','背景','待验证'))
                    check(type(r['page'])==int and 0<=r['page']<=100000)
                    check(isinstance(r['note'],str) and len(r['note'])<=3000)
                    check(isinstance(r['quote'],str) and len(r['quote'])<=10000)
                    check(r['note'].strip() or r['quote'].strip())
        pairs=set()
        for edge in p['edges']:
            check(isinstance(edge,dict) and set(edge)=={'a','b','label'})
            a,b=edge['a'],edge['b']
            check(valid(a) and valid(b) and a in ids and b in ids and a!=b and valid(edge['label'],20))
            check((a,b) not in pairs)
            pairs.add((a,b))
        links=p.get('paperLinks',[])
        check(isinstance(links,list))
        seen=set()
        for link in links:
            check(isinstance(link,dict) and set(link)=={'kind','sources','reason','label'})
            check(link['kind']=='link' and valid(link['reason'],500) and link['label'] in paper_qa.MAP_RELATIONS)
            check(isinstance(link['sources'],list) and len(link['sources'])==2)
            for src in link['sources']:
                check(isinstance(src,dict) and set(src)=={'key','page','quote'})
                check(valid(src['key']) and src['key'] in keys and valid(src['quote'],500))
                check(type(src['page'])==int and 1<=src['page']<=100000)
            pair=frozenset(src['key'] for src in link['sources'])
            check(len(pair)==2 and pair not in seen)
            seen.add(pair)
        body=json.dumps(p,ensure_ascii=False,separators=(',',':'))
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS research_maps (id TEXT PRIMARY KEY, rev INTEGER NOT NULL, body TEXT NOT NULL)')
        row=db.execute('SELECT rev FROM research_maps WHERE id=?',(p['id'],)).fetchone()
        if rev != (row[0] if row else 0):
            raise ConflictError('其他页面已修改此脉络，请另存副本或刷新后再编辑')
        db.execute('INSERT INTO research_maps VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET rev=excluded.rev,body=excluded.body',(p['id'],rev+1,body))
        return {'rev':rev+1}


def save_preference(key, change):
    if not isinstance(change, dict) or len(change) != 1:
        raise ValueError('每次只能修改一个字段')
    field, value = next(iter(change.items()))
    if field == 'topics' and isinstance(value, list) and len(value) <= 30:
        if not all(isinstance(t, str) and 0 < len(t.strip()) <= 32 for t in value):
            raise ValueError('每个研究方向需要 1 到 32 个字符')
        value = json.dumps(list(dict.fromkeys(t.strip() for t in value)), ensure_ascii=False)
    elif field == 'reading' and value in ('未读', '在读', '已读'):
        pass
    elif field == 'favorite' and isinstance(value, bool):
        value = int(value)
    else:
        raise ValueError('请检查所选内容，研究方向最多 30 个')
    with closing(sqlite3.connect(lib.local / 'library.db')) as db, db:
        if not db.execute('SELECT 1 FROM papers WHERE sha256=?', (key,)).fetchone():
            raise ValueError('未找到论文，请刷新后重试')
        db.execute('INSERT OR IGNORE INTO preferences(sha256) VALUES(?)', (key,))
        db.execute(f'UPDATE preferences SET {field}=? WHERE sha256=?', (value, key))


class ConflictError(Exception):
    def __init__(self, message, current=None):
        super().__init__(message)
        self.current = current


def _load_translation_module():
    try:
        import translation
    except RuntimeError:
        raise
    except ModuleNotFoundError as exc:
        if exc.name == 'translation':
            raise RuntimeError('本机离线翻译服务尚未就绪')
        raise RuntimeError('本机离线翻译依赖尚未就绪')
    except Exception:
        raise RuntimeError('本机离线翻译服务初始化失败')
    if not callable(getattr(translation, 'translate', None)):
        raise RuntimeError('本机离线翻译服务未正确配置')
    return translation


def _lookup_terms(mod, text):
    fn = getattr(mod, 'lookup_terms', None)
    if not callable(fn):
        return []
    try:
        raw = fn(text)
    except Exception:
        return []
    if not isinstance(raw, list):
        return []
    terms = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        src, tgt = item.get('source'), item.get('target')
        if isinstance(src, str) and isinstance(tgt, str) and src.strip() and tgt.strip():
            terms.append(dict(source=src.strip(), target=tgt.strip()))
            if len(terms) >= 8:
                break
    return terms


def _run_with_timeout(fn, text, timeout):
    if not translate_slots.acquire(blocking=False):
        raise RuntimeError('本机离线翻译当前较忙，请稍候重试')
    done = Event()
    outcome = {}

    def worker():
        try:
            outcome['value'] = fn(text)
        except BaseException as exc:
            outcome['error'] = exc
        finally:
            translate_slots.release()
            done.set()

    t = Thread(target=worker, daemon=True)
    try:
        t.start()
    except Exception:
        translate_slots.release()
        raise RuntimeError('本机离线翻译暂时无法启动，请稍后重试')
    if not done.wait(timeout):
        raise TimeoutError('本机翻译超时，请缩短选中段落后重试')
    if 'error' in outcome:
        raise outcome['error']
    return outcome.get('value')


def translate_text(payload, cancelled=lambda: False):
    if not isinstance(payload, dict):
        raise ValueError('翻译参数无效')
    contextual = payload.get('mode') == 'context'
    if contextual:
        if not {'text', 'mode'} <= set(payload) <= {'text', 'mode', 'before', 'after'}:
            raise ValueError('翻译参数无效')
        before, after = payload.get('before', ''), payload.get('after', '')
        if any(not isinstance(s, str) or len(s) > 350 or '\x00' in s for s in (before, after)):
            raise ValueError('前后文各限 350 个字符。')
    elif set(payload) != {'text'}:
        raise ValueError('翻译参数无效')
    text = payload['text']
    if not isinstance(text, str):
        raise ValueError('待翻译内容必须为文本')
    if '\x00' in text:
        raise ValueError('待翻译内容包含非法空字符')
    cleaned = text.strip()
    if not cleaned:
        raise ValueError('请先选择需要翻译的文字')
    if len(text) > MAX_TRANSLATE_CHARS:
        raise ValueError(f'待翻译内容超过 {MAX_TRANSLATE_CHARS} 字上限，请分段选择后再试')
    mod = _load_translation_module()
    terms = _lookup_terms(mod, cleaned)
    if contextual:
        def generate(selection):
            return mod.translate_context(selection, before, after, terms, cancelled)
        translated = _run_with_timeout(generate, cleaned, 145)
    else:
        translated = _run_with_timeout(mod.translate, cleaned, TRANSLATE_TIMEOUT)
    if not isinstance(translated, str) or not translated.strip():
        raise RuntimeError('本机离线翻译未返回有效译文，请重试')
    return dict(text=translated, provider='本机语境翻译' if contextual else TRANSLATE_PROVIDER,
                terms=terms)


@contextmanager
def _write_db():
    db = sqlite3.connect(lib.local / 'library.db', timeout=10, isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        db.execute('BEGIN IMMEDIATE')
        yield db
        db.execute('COMMIT')
    except BaseException:
        if db.in_transaction:
            db.execute('ROLLBACK')
        raise
    finally:
        db.close()


def _read_db():
    db = sqlite3.connect(lib.local / 'library.db', timeout=10)
    db.row_factory = sqlite3.Row
    return db


def _read_initial_notes_md(paper_path):
    if not paper_path:
        return ''
    try:
        home_root = lib.home.resolve()
        pdf_path = (lib.home / paper_path).resolve()
        if not pdf_path.is_relative_to(home_root):
            return ''
        notes_path = pdf_path.parent / 'notes.md'
        if not notes_path.exists() or notes_path.is_symlink() or not notes_path.is_file():
            return ''
        resolved = notes_path.resolve()
        if not resolved.is_relative_to(home_root):
            return ''
        with resolved.open('rb') as f:
            raw = f.read(MAX_NOTE_BODY)
        try:
            text = raw.decode('utf-8-sig')
        except UnicodeDecodeError:
            text = raw.decode('utf-8', errors='replace')
        return text.replace('\x00', '')[:MAX_NOTE_CHARS]
    except OSError:
        return ''


def _serialize_annotation(row):
    return dict(
        id=row['id'],
        sha256=row['sha256'],
        page=row['page'],
        color=row['color'],
        quote=row['quote'],
        note=row['note'],
        rects=json.loads(row['rects']),
        anchor_y=row['anchor_y'],
        created_at=row['created_at'],
        updated_at=row['updated_at'],
        version=row['version'],
    )


def _validate_rects(rects):
    if not isinstance(rects, list) or not (1 <= len(rects) <= MAX_ANNO_RECTS):
        raise ValueError(f'高亮选区坐标需包含 1 到 {MAX_ANNO_RECTS} 个矩形')
    cleaned = []
    for rect in rects:
        if not isinstance(rect, dict) or set(rect) != {'x', 'y', 'w', 'h'}:
            raise ValueError('高亮坐标格式无效')
        vals = {}
        for k in ('x', 'y', 'w', 'h'):
            v = rect[k]
            if type(v) not in (int, float) or not math.isfinite(v):
                raise ValueError('高亮坐标必须为有效数字')
            vals[k] = float(v)
        x, y, w, h = vals['x'], vals['y'], vals['w'], vals['h']
        if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0 and 0.0 < w <= 1.0 and 0.0 < h <= 1.0):
            raise ValueError('高亮坐标超出归一化范围 [0, 1]')
        if x + w > 1.001 or y + h > 1.001:
            raise ValueError('高亮区域超出页面边界')
        w = min(w, 1.0 - x)
        h = min(h, 1.0 - y)
        if w <= 0.0 or h <= 0.0:
            raise ValueError('高亮区域尺寸无效')
        cleaned.append(dict(
            x=round(x, 6), y=round(y, 6), w=round(w, 6), h=round(h, 6)
        ))
    return cleaned


def _validate_text(value, field_label, max_len, allow_empty=True):
    if not isinstance(value, str):
        raise ValueError(f'{field_label}必须为文本')
    if '\x00' in value:
        raise ValueError(f'{field_label}包含非法空字符')
    if len(value) > max_len:
        raise ValueError(f'{field_label}长度不能超过 {max_len} 字')
    if not allow_empty and not value.strip():
        raise ValueError(f'{field_label}不能为空')
    return value


def _validate_version(payload):
    if 'version' not in payload:
        raise ValueError('缺少版本号')
    ver = payload['version']
    if type(ver) is not int or ver < 0:
        raise ValueError('版本号无效')
    return ver


def imported_summary(key, payload=None):
    if payload is not None:
        if set(payload) != {'version', 'content'}:
            raise ValueError('导入总结参数无效')
        content = _validate_text(payload['content'], '总结', MAX_NOTE_CHARS, allow_empty=False).strip()
        version = _validate_version(payload)
    with (_write_db() if payload is not None else closing(_read_db())) as db:
        if not db.execute('SELECT 1 FROM papers WHERE sha256=?', (key,)).fetchone():
            raise LookupError('未找到论文')
        row = db.execute('SELECT content, updated_at, version FROM imported_summaries WHERE sha256=?',
                         (key,)).fetchone()
        current = dict(row) if row else dict(content='', updated_at=None, version=0)
        if payload is None:
            return current
        if version != current['version']:
            raise ConflictError('此论文的总结已在其他窗口更新。请先复制草稿，再取消编辑查看最新内容。', current=current)
        stamp = time.strftime('%Y-%m-%dT%H:%M:%S')
        db.execute("""INSERT INTO imported_summaries(sha256,content,updated_at,version)
                      VALUES(?,?,?,?) ON CONFLICT(sha256) DO UPDATE SET
                      content=excluded.content, updated_at=excluded.updated_at, version=excluded.version""",
                   (key, content, stamp, version + 1))
        result = dict(content=content, updated_at=stamp, version=version + 1)
    _bump_reading_results_epoch()
    return result


def get_paper_note(key):
    if not SHA256.fullmatch(key):
        raise LookupError('未找到论文')
    with closing(_read_db()) as db:
        paper = db.execute('SELECT path FROM papers WHERE sha256=?', (key,)).fetchone()
        if not paper:
            raise LookupError('未找到论文')
        row = db.execute('SELECT content,updated_at,version FROM paper_notes WHERE sha256=?', (key,)).fetchone()
    if row:
        return dict(content=row['content'], updated_at=row['updated_at'],
                    version=row['version'], from_notes_md=False)
    seed = _read_initial_notes_md(paper['path'])
    return dict(content=seed, updated_at=None, version=0, from_notes_md=bool(seed))


def save_paper_note(key, payload):
    if not SHA256.fullmatch(key):
        raise ValueError('无效的文档标识')
    if not isinstance(payload, dict) or not set(payload).issubset({'content', 'version'}) or 'content' not in payload:
        raise ValueError('笔记参数无效')
    content = _validate_text(payload['content'], '笔记内容', MAX_NOTE_CHARS, allow_empty=True)
    expected_version = _validate_version(payload)
    updated_at = time.strftime('%Y-%m-%dT%H:%M:%S')
    with _write_db() as db:
        if not db.execute('SELECT 1 FROM papers WHERE sha256=?', (key,)).fetchone():
            raise LookupError('未找到论文，请刷新后重试')
        existing = db.execute('SELECT content,updated_at,version FROM paper_notes WHERE sha256=?', (key,)).fetchone()
        current_version = existing['version'] if existing else 0
        if expected_version != current_version:
            current = dict(
                content=existing['content'] if existing else '',
                updated_at=existing['updated_at'] if existing else None,
                version=current_version,
                from_notes_md=False,
            )
            raise ConflictError('笔记已在其他窗口更新，请先刷新后再保存，避免覆盖', current=current)
        next_version = current_version + 1
        if existing:
            cur = db.execute(
                'UPDATE paper_notes SET content=?, updated_at=?, version=? WHERE sha256=? AND version=?',
                (content, updated_at, next_version, key, current_version),
            )
            if cur.rowcount != 1:
                raise ConflictError('笔记已在其他窗口更新，请先刷新后再保存，避免覆盖')
        else:
            db.execute(
                'INSERT INTO paper_notes(sha256,content,updated_at,version) VALUES(?,?,?,?)',
                (key, content, updated_at, next_version),
            )
    _bump_reading_results_epoch()
    return dict(content=content, updated_at=updated_at, version=next_version, from_notes_md=False)


def get_reader_bundle(key):
    if not SHA256.fullmatch(key):
        raise LookupError('未找到论文')
    with closing(_read_db()) as db:
        paper = db.execute('SELECT path FROM papers WHERE sha256=?', (key,)).fetchone()
        if not paper:
            raise LookupError('未找到论文')
        rows = db.execute(
            """SELECT id,sha256,page,color,quote,note,rects,anchor_y,created_at,updated_at,version
               FROM annotations WHERE sha256=?
               ORDER BY page ASC, anchor_y ASC, created_at ASC, id ASC""",
            (key,),
        ).fetchall()
        note_row = db.execute(
            'SELECT content,updated_at,version FROM paper_notes WHERE sha256=?', (key,)
        ).fetchone()
    if note_row:
        note = dict(content=note_row['content'], updated_at=note_row['updated_at'],
                    version=note_row['version'], from_notes_md=False)
    else:
        seed = _read_initial_notes_md(paper['path'])
        note = dict(content=seed, updated_at=None, version=0, from_notes_md=bool(seed))
    return dict(annotations=[_serialize_annotation(r) for r in rows], note=note)


def create_annotation(key, payload):
    if not SHA256.fullmatch(key):
        raise ValueError('无效的文档标识')
    allowed = {'page', 'color', 'quote', 'note', 'rects'}
    if not isinstance(payload, dict) or not set(payload).issubset(allowed):
        raise ValueError('批注参数无效')
    for req in ('page', 'color', 'quote', 'rects'):
        if req not in payload:
            raise ValueError('缺少必要批注字段')
    page = payload['page']
    if type(page) is not int:
        raise ValueError('页码必须为整数')
    color = payload['color']
    if not isinstance(color, str) or color not in ANNO_COLORS:
        raise ValueError('不支持的高亮颜色')
    quote = _validate_text(payload['quote'], '原文摘录', MAX_ANNO_QUOTE, allow_empty=False).strip()
    note = _validate_text(payload.get('note', ''), '批注内容', MAX_ANNO_NOTE, allow_empty=True)
    rects = _validate_rects(payload['rects'])
    anchor_y = min(r['y'] for r in rects)
    now = time.strftime('%Y-%m-%dT%H:%M:%S')
    anno_id = secrets.token_hex(12)
    with _write_db() as db:
        row = db.execute('SELECT pages FROM papers WHERE sha256=?', (key,)).fetchone()
        if not row:
            raise LookupError('未找到论文，请刷新后重试')
        total = row['pages'] or 0
        if total <= 0:
            raise ValueError('该文档页数无效，无法保存批注')
        if not 1 <= page <= total:
            raise ValueError(f'页码超出范围（1-{total}）')
        db.execute(
            """INSERT INTO annotations(id,sha256,page,color,quote,note,rects,anchor_y,created_at,updated_at,version)
               VALUES(?,?,?,?,?,?,?,?,?,?,1)""",
            (anno_id, key, page, color, quote, note, json.dumps(rects), anchor_y, now, now),
        )
    _bump_reading_results_epoch()
    return dict(
        id=anno_id, sha256=key, page=page, color=color, quote=quote, note=note,
        rects=rects, anchor_y=anchor_y, created_at=now, updated_at=now, version=1,
    )


def update_annotation(key, anno_id, payload):
    if not SHA256.fullmatch(key):
        raise ValueError('无效的文档标识')
    if not ANNO_ID.fullmatch(anno_id):
        raise ValueError('无效的批注标识')
    if not isinstance(payload, dict) or not set(payload).issubset({'color', 'note', 'version'}):
        raise ValueError('批注更新参数无效')
    if 'color' not in payload and 'note' not in payload:
        raise ValueError('未提供需要修改的批注字段')
    new_color = None
    if 'color' in payload:
        color = payload['color']
        if not isinstance(color, str) or color not in ANNO_COLORS:
            raise ValueError('不支持的高亮颜色')
        new_color = color
    new_note = None
    if 'note' in payload:
        new_note = _validate_text(payload['note'], '批注内容', MAX_ANNO_NOTE, allow_empty=True)
    expected_version = _validate_version(payload)
    now = time.strftime('%Y-%m-%dT%H:%M:%S')
    with _write_db() as db:
        if not db.execute('SELECT 1 FROM papers WHERE sha256=?', (key,)).fetchone():
            raise LookupError('未找到论文，请刷新后重试')
        row = db.execute(
            """SELECT id,sha256,page,color,quote,note,rects,anchor_y,created_at,updated_at,version
               FROM annotations WHERE id=? AND sha256=?""",
            (anno_id, key),
        ).fetchone()
        if not row:
            raise LookupError('未找到该批注')
        if expected_version != row['version']:
            raise ConflictError('批注已在其他窗口更新，请先刷新后再保存，避免覆盖',
                                current=_serialize_annotation(row))
        final_color = new_color if new_color is not None else row['color']
        final_note = new_note if new_note is not None else row['note']
        next_version = row['version'] + 1
        cur = db.execute(
            """UPDATE annotations SET color=?, note=?, updated_at=?, version=?
               WHERE id=? AND sha256=? AND version=?""",
            (final_color, final_note, now, next_version, anno_id, key, row['version']),
        )
        if cur.rowcount != 1:
            raise ConflictError('批注已在其他窗口更新，请先刷新后再保存，避免覆盖')
        updated = db.execute(
            """SELECT id,sha256,page,color,quote,note,rects,anchor_y,created_at,updated_at,version
               FROM annotations WHERE id=? AND sha256=?""",
            (anno_id, key),
        ).fetchone()
    _bump_reading_results_epoch()
    return _serialize_annotation(updated)


def delete_annotation(key, anno_id, payload):
    if not SHA256.fullmatch(key):
        raise ValueError('无效的文档标识')
    if not ANNO_ID.fullmatch(anno_id):
        raise ValueError('无效的批注标识')
    if not isinstance(payload, dict) or not set(payload).issubset({'version'}):
        raise ValueError('删除参数无效')
    expected_version = _validate_version(payload)
    with _write_db() as db:
        if not db.execute('SELECT 1 FROM papers WHERE sha256=?', (key,)).fetchone():
            raise LookupError('未找到论文，请刷新后重试')
        row = db.execute(
            """SELECT id,sha256,page,color,quote,note,rects,anchor_y,created_at,updated_at,version
               FROM annotations WHERE id=? AND sha256=?""",
            (anno_id, key),
        ).fetchone()
        if not row:
            raise LookupError('未找到该批注')
        if expected_version != row['version']:
            raise ConflictError('批注已在其他窗口更新，请先刷新后再删除',
                                current=_serialize_annotation(row))
        cur = db.execute(
            'DELETE FROM annotations WHERE id=? AND sha256=? AND version=?',
            (anno_id, key, expected_version),
        )
        if cur.rowcount != 1:
            raise ConflictError('批注已在其他窗口更新，请先刷新后再删除')
    _bump_reading_results_epoch()
    return dict(deleted=True, id=anno_id)


def _normalize_bilingual_mode(mode):
    if mode is None or mode == '':
        return 'context'
    if mode not in ('context', 'fast'):
        raise ValueError('翻译模式仅支持语境翻译或快速直译')
    return mode


def _resolve_paper_pdf(key):
    if not SHA256.fullmatch(key):
        raise LookupError('未找到论文')
    with closing(_read_db()) as db:
        row = db.execute(
            "SELECT title,author,coalesce(journal,'') AS journal,year,doi,pages,path,original_name FROM papers WHERE sha256=?",
            (key,),
        ).fetchone()
    if not row:
        raise LookupError('未找到论文')
    pdf_path = (lib.home / row['path']).resolve()
    if not pdf_path.is_relative_to(lib.home.resolve()) or not pdf_path.is_file() or pdf_path.suffix != '.pdf':
        raise LookupError('论文原始 PDF 文件不存在')
    return dict(row), pdf_path


def _resolve_trusted_paper_pdf(key):
    if not isinstance(key, str) or not SHA256.fullmatch(key):
        raise LookupError('未找到论文')
    meta, pdf_path = _resolve_paper_pdf(key)
    try:
        reading_files._validate_relative_paper_path(meta['path'])
    except reading_files.ReadingFileError:
        raise LookupError('论文原始 PDF 文件不存在')
    if reading_files._is_link_or_junction(lib.home):
        raise ValueError('论文库目录存在不安全链接，已拒绝读取')
    raw_pdf = lib.home / meta['path']
    cur = raw_pdf
    home_resolved = lib.home.resolve()
    while True:
        if reading_files._is_link_or_junction(cur):
            raise LookupError('论文原始 PDF 文件不存在')
        parent = cur.parent
        if parent == cur or parent.resolve() == home_resolved:
            break
        cur = parent
    if pdf_path.suffix.lower() != '.pdf' or not pdf_path.is_file():
        raise LookupError('论文原始 PDF 文件不存在')
    return meta, pdf_path


def preview_metadata_fill(key):
    meta, pdf_path = _resolve_trusted_paper_pdf(key)
    result = extract_metadata_candidates(pdf_path, existing=meta)
    candidates = [
        result['candidates'][field]
        for field in META_FILL_FIELDS
        if field in result['candidates']
    ]
    conflicts = result['conflicts']
    missing_fields = result['missing_fields']
    if not missing_fields:
        message = '当前文献信息已完整，无需补全。'
    elif candidates:
        message = ''
    elif conflicts:
        message = '未识别到可安全补全的缺失字段（检测到冲突信息，已自动跳过，避免误填）。'
    else:
        message = '未从本地 PDF 中识别到可补全的缺失文献信息。'
    return dict(
        sha256=key,
        existing=result['existing'],
        missing_fields=missing_fields,
        candidates=candidates,
        conflicts=conflicts,
        conflict_labels=[META_FILL_LABELS[f] for f in conflicts],
        message=message,
    )


def apply_metadata_fill(key, payload):
    if not isinstance(key, str) or not SHA256.fullmatch(key):
        raise LookupError('未找到论文')
    if not isinstance(payload, dict) or set(payload) != {'fields'}:
        raise ValueError('文献补全参数无效')
    raw_fields = payload['fields']
    if type(raw_fields) is not list or not (1 <= len(raw_fields) <= len(META_FILL_FIELDS)):
        raise ValueError('请至少选择一项需要补全的字段')
    selected = []
    seen = set()
    for field in raw_fields:
        if type(field) is not str or field not in META_FILL_FIELDS:
            raise ValueError('包含不支持的文献字段')
        if field in seen:
            raise ValueError('待补全字段不能重复')
        seen.add(field)
        selected.append(field)

    _, pdf_path = _resolve_trusted_paper_pdf(key)
    applied = {}
    skipped = []
    with _write_db() as db:
        row = db.execute(
            "SELECT title, author, coalesce(journal,'') AS journal, year, doi, path FROM papers WHERE sha256=?",
            (key,),
        ).fetchone()
        if not row:
            raise LookupError('未找到论文，请刷新后重试')
        current = dict(row)
        extracted = extract_metadata_candidates(pdf_path, existing=current)
        cand_map = extracted['candidates']
        for field in selected:
            if _clean_meta(current.get(field)) or field not in cand_map:
                skipped.append(field)
                continue
            applied[field] = cand_map[field]

        if applied:
            prev = db.execute(
                'SELECT author, journal, year, doi, sources_json FROM metadata_overrides WHERE sha256=?',
                (key,),
            ).fetchone()
            merged = {
                f: _clean_meta(prev[f]) if prev else ''
                for f in META_FILL_FIELDS
            }
            try:
                sources = json.loads(prev['sources_json']) if prev and prev['sources_json'] else {}
                if not isinstance(sources, dict):
                    sources = {}
            except (TypeError, ValueError):
                sources = {}
            for field, info in applied.items():
                if not merged[field]:
                    merged[field] = info['value']
                    sources[field] = info['source']
            updated_at = time.strftime('%Y-%m-%dT%H:%M:%S')
            db.execute(
                """INSERT INTO metadata_overrides(sha256, author, journal, year, doi, sources_json, updated_at)
                   VALUES(?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(sha256) DO UPDATE SET
                     author=excluded.author,
                     journal=excluded.journal,
                     year=excluded.year,
                     doi=excluded.doi,
                     sources_json=excluded.sources_json,
                     updated_at=excluded.updated_at""",
                (
                    key,
                    merged['author'],
                    merged['journal'],
                    merged['year'],
                    merged['doi'],
                    json.dumps(sources, ensure_ascii=False),
                    updated_at,
                ),
            )
            for field, info in applied.items():
                db.execute(
                    f"UPDATE papers SET {field}=? WHERE sha256=? AND COALESCE({field}, '')=''",
                    (info['value'], key),
                )
        final_row = db.execute(
            "SELECT author, coalesce(journal,'') AS journal, year, doi FROM papers WHERE sha256=?",
            (key,),
        ).fetchone()
        final_paper = {f: _clean_meta(final_row[f]) for f in META_FILL_FIELDS}

    if applied:
        _bump_reading_results_epoch()
    return dict(
        sha256=key,
        applied=applied,
        skipped=skipped,
        paper=final_paper,
        message=(
            f'已补全 {len(applied)} 项文献信息。'
            if applied
            else '所选字段已有值或无可补全候选，未做修改。'
        ),
    )


MAX_TOPIC_SUGGESTIONS = 8
MAX_TOPIC_LEN = 32
_TOPIC_SOURCE_LABELS = {
    'title': '标题',
    'imported_summary': '导入总结',
    'ai_summary': '本机总结',
    'notes': '笔记',
    'annotations': '批注',
    'journal': '期刊',
}
_TOPIC_SYNONYM_GROUPS = (
    ('铜合金', (
        '铜合金', '铜基合金', '铜基复合材料', '铬锆铜', '铍铜', '青铜', '黄铜', '白铜', '高强高导铜',
        'copper alloy', 'copper alloys', 'cu alloy', 'cu alloys', 'cu-based alloy', 'cu-based alloys',
        'cu-cr-zr', 'cu-cr', 'cu-ni-si', 'cu-be', 'cu-ti', 'cu-ag', 'cu-sn', 'cu-zn', 'bronze', 'brass',
    )),
    ('铝合金', (
        '铝合金', '铝基合金', '铝锂合金',
        'aluminum alloy', 'aluminium alloy', 'aluminum alloys', 'aluminium alloys',
        'al alloy', 'al alloys', 'al-si', 'al-mg', 'al-zn', 'al-cu',
    )),
    ('钛合金', (
        '钛合金', '钛基合金', 'titanium alloy', 'titanium alloys', 'ti alloy', 'ti alloys', 'ti-6al-4v', 'ti6al4v', 'tc4',
    )),
    ('高温合金', (
        '高温合金', '镍基高温合金', '镍基合金', 'superalloy', 'superalloys',
        'nickel-based superalloy', 'ni-based superalloy', 'inconel',
    )),
    ('钢铁材料', (
        '钢铁材料', '不锈钢', '高强钢', '碳钢', '合金钢', '双相钢', '奥氏体钢', '马氏体钢',
        'stainless steel', 'carbon steel', 'alloy steel', 'high-strength steel', 'dual-phase steel',
        'austenitic steel', 'martensitic steel',
    )),
    ('高熵合金', (
        '高熵合金', '多主元合金', '中熵合金',
        'high-entropy alloy', 'high-entropy alloys', 'high entropy alloy', 'high entropy alloys',
        'medium-entropy alloy',
    )),
    ('热处理', (
        '热处理', '固溶处理', '时效处理', '退火处理', '退火', '淬火', '回火', '正火', '形变热处理', '热机械处理', '等温时效',
        'heat treatment', 'heat-treatment', 'heat treated', 'heat-treated', 'thermal treatment',
        'annealing', 'annealed', 'solution treatment', 'solution-treated', 'aging treatment', 'ageing treatment',
        'age hardening', 'age-hardening', 'quenching', 'tempering', 'thermomechanical',
    )),
    ('材料科学', (
        '材料科学', '材料工程', '金属材料', '结构材料', '功能材料', '先进材料', '材料表征', '冶金工程', '物理冶金',
        'materials science', 'material science', 'materials engineering', 'metallic materials',
        'structural materials', 'functional materials', 'materials characterization', 'metallurgy', 'physical metallurgy',
    )),
    ('光学传感', (
        '光学传感', '光学传感器', '光纤传感', '光纤传感器', '光传感', '光学生物传感', '表面等离子体共振',
        '折射率传感', '荧光传感', '拉曼传感', '光栅传感', '光纤布拉格光栅',
        'optical sensing', 'optical sensor', 'optical sensors', 'fiber optic sensor', 'fiber-optic sensor',
        'optical fiber sensor', 'optical fibre sensor', 'optical fiber sensing', 'photonic sensor',
        'plasmonic sensor', 'spr sensor', 'surface plasmon resonance', 'refractive index sensing',
        'optical biosensor', 'fiber bragg grating', 'fbg sensor',
    )),
    ('光子学', (
        '光子学', '光子晶体', '超材料', '超表面', '微纳光学', '硅光子', '集成光学', '光波导',
        'photonics', 'photonic crystal', 'metamaterial', 'metamaterials', 'metasurface',
        'nanophotonics', 'silicon photonics', 'plasmonics', 'optical waveguide',
    )),
    ('激光技术', (
        '激光技术', '激光加工', '激光熔覆', '激光焊接', '飞秒激光', '超快激光', '激光诱导', '选区激光熔化',
        'laser cladding', 'laser welding', 'femtosecond laser', 'ultrafast laser', 'laser-induced',
        'selective laser melting', 'laser processing', 'laser ablation',
    )),
    ('微观组织', (
        '微观组织', '显微组织', '微观结构', '显微结构', '析出相', '沉淀相', '晶界工程', '晶粒细化', '再结晶', '织构',
        'microstructure', 'microstructural', 'precipitate', 'precipitates', 'precipitation',
        'grain boundary', 'grain refinement', 'recrystallization', 'crystallographic texture',
    )),
    ('力学性能', (
        '力学性能', '机械性能', '强塑性', '抗拉强度', '屈服强度', '显微硬度', '断裂韧性', '蠕变性能',
        'mechanical properties', 'mechanical property', 'tensile strength', 'yield strength',
        'strength-ductility', 'fracture toughness', 'microhardness', 'creep resistance',
    )),
    ('晶体缺陷', (
        '晶体缺陷', '位错', '层错', '孪晶', '空位缺陷', '晶格畸变',
        'crystal defect', 'crystal defects', 'dislocation', 'dislocations', 'stacking fault', 'twinning',
        'point defect', 'lattice distortion',
    )),
    ('相变', (
        '相变', '马氏体相变', '固态相变', '相图', '相稳定性',
        'phase transformation', 'phase transition', 'martensitic transformation', 'phase diagram',
        'phase stability', 'spinodal decomposition',
    )),
    ('增材制造', (
        '增材制造', '3d打印', '金属增材制造', '定向能量沉积', '电弧增材', '激光选区熔化',
        'additive manufacturing', '3d printing', 'laser powder bed fusion', 'lpbf',
        'directed energy deposition', 'wire arc additive manufacturing',
    )),
    ('表面工程', (
        '表面改性', '表面工程', '涂层技术', '热障涂层', '气相沉积', '磁控溅射', '等离子喷涂', '电镀', '阳极氧化',
        'surface modification', 'surface engineering', 'thermal barrier coating', 'vapor deposition',
        'magnetron sputtering', 'plasma spraying', 'thin film', 'thin films',
    )),
    ('腐蚀防护', (
        '腐蚀防护', '耐蚀性', '电化学腐蚀', '应力腐蚀', '点蚀', '缓蚀剂', '防腐涂层',
        'corrosion resistance', 'corrosion protection', 'electrochemical corrosion', 'stress corrosion',
        'pitting corrosion', 'corrosion inhibitor', 'anticorrosion',
    )),
    ('摩擦磨损', (
        '摩擦磨损', '摩擦学', '耐磨性', '固体润滑',
        'tribology', 'tribological', 'wear resistance', 'friction and wear',
    )),
    ('疲劳断裂', (
        '疲劳断裂', '疲劳寿命', '裂纹扩展', '断裂力学',
        'fatigue life', 'fatigue crack', 'crack propagation', 'fracture mechanics',
        'high-cycle fatigue', 'low-cycle fatigue',
    )),
    ('第一性原理', (
        '第一性原理', '密度泛函理论', '密度泛函', '从头算',
        'first-principles', 'first principles', 'ab initio', 'density functional theory', 'dft calculations',
    )),
    ('分子动力学', (
        '分子动力学', '原子模拟', '原子尺度模拟', '分子模拟',
        'molecular dynamics', 'atomistic simulation', 'atomic simulation', 'lammps',
    )),
    ('有限元分析', (
        '有限元', '有限元分析', '有限元模拟', '多物理场仿真',
        'finite element', 'finite-element', 'fem simulation', 'multiphysics',
    )),
    ('纳米材料', (
        '纳米材料', '纳米颗粒', '纳米线', '纳米片', '二维材料', '石墨烯', '碳纳米管', '量子点',
        'nanomaterial', 'nanomaterials', 'nanoparticle', 'nanoparticles', 'nanowire',
        '2d materials', 'graphene', 'carbon nanotube', 'quantum dot', 'mxene',
    )),
    ('复合材料', (
        '复合材料', '金属基复合材料', '陶瓷基复合材料', '碳纤维增强',
        'composite material', 'composite materials', 'metal matrix composite',
        'ceramic matrix composite', 'carbon fiber reinforced', 'nanocomposite',
    )),
    ('陶瓷材料', (
        '陶瓷材料', '结构陶瓷', '功能陶瓷', '压电陶瓷', '氧化锆', '氮化硅', '碳化硅',
        'ceramic materials', 'ceramics', 'piezoelectric ceramic', 'zirconia', 'silicon carbide', 'silicon nitride',
    )),
    ('高分子材料', (
        '高分子材料', '聚合物', '水凝胶', '弹性体', '环氧树脂',
        'polymer', 'polymers', 'hydrogel', 'elastomer', 'macromolecule', 'epoxy resin',
    )),
    ('电池储能', (
        '电池储能', '锂离子电池', '固态电池', '钠离子电池', '锂硫电池', '储能材料', '超级电容器', '固态电解质',
        'lithium-ion battery', 'li-ion battery', 'solid-state battery', 'sodium-ion battery',
        'energy storage', 'supercapacitor', 'cathode material', 'anode material', 'solid electrolyte',
    )),
    ('电化学催化', (
        '电化学催化', '电催化', '光催化', '多相催化', '析氢反应', '析氧反应', '燃料电池',
        'electrocatalysis', 'photocatalysis', 'heterogeneous catalysis', 'hydrogen evolution',
        'oxygen evolution', 'fuel cell', 'co2 reduction',
    )),
    ('半导体器件', (
        '半导体器件', '半导体', '宽禁带半导体', '氮化镓', '场效应晶体管', '光电探测器', '钙钛矿太阳能电池', '太阳能电池',
        'semiconductor', 'wide-bandgap', 'field-effect transistor', 'photodetector',
        'perovskite solar cell', 'solar cell', 'photovoltaic',
    )),
    ('机器学习', (
        '机器学习', '监督学习', '无监督学习', '迁移学习', '集成学习', '随机森林', '支持向量机',
        'machine learning', 'supervised learning', 'unsupervised learning', 'transfer learning',
        'random forest', 'support vector machine',
    )),
    ('深度学习', (
        '深度学习', '神经网络', '卷积神经网络', '循环神经网络', '注意力机制', '自监督学习',
        'deep learning', 'neural network', 'neural networks', 'convolutional neural network',
        'attention mechanism', 'self-supervised learning',
    )),
    ('大语言模型', (
        '大语言模型', '大模型', '检索增强生成', '提示工程', '指令微调',
        'large language model', 'large language models', 'llm', 'llms',
        'retrieval-augmented generation', 'instruction tuning', 'prompt engineering',
    )),
    ('自然语言处理', (
        '自然语言处理', '文本挖掘', '机器翻译', '信息抽取', '情感分析', '问答系统',
        'natural language processing', 'nlp', 'machine translation', 'text mining',
        'information extraction', 'question answering',
    )),
    ('计算机视觉', (
        '计算机视觉', '目标检测', '图像分割', '图像识别', '图像分类', '视觉跟踪', '三维重建',
        'computer vision', 'object detection', 'image segmentation', 'semantic segmentation',
        'image classification', 'visual tracking', '3d reconstruction',
    )),
    ('图神经网络', (
        '图神经网络', '图学习', '图卷积', '知识图谱',
        'graph neural network', 'graph neural networks', 'gnn', 'graph convolutional', 'knowledge graph',
    )),
    ('强化学习', (
        '强化学习', '深度强化学习', '多智能体强化学习',
        'reinforcement learning', 'deep reinforcement learning', 'policy gradient',
    )),
    ('医学影像', (
        '医学影像', '医学图像', '病理图像', '影像分割',
        'medical imaging', 'medical image', 'radiology', 'pathology image',
    )),
    ('生物医学', (
        '生物医学', '生物材料', '组织工程', '药物递送', '生物传感器', '基因编辑', '蛋白质结构',
        'biomedical', 'biomaterial', 'biomaterials', 'tissue engineering', 'drug delivery',
        'biosensor', 'gene editing', 'protein structure',
    )),
    ('信号处理', (
        '信号处理', '频谱分析', '小波变换', '时频分析',
        'signal processing', 'spectral analysis', 'wavelet transform', 'time-frequency',
    )),
    ('机器人控制', (
        '机器人控制', '机器人', '自主导航', '路径规划', '运动控制',
        'robotics', 'autonomous navigation', 'path planning', 'motion control', 'slam',
    )),
    ('无损检测', (
        '无损检测', '超声检测', '涡流检测', '射线检测', '缺陷检测', '结构健康监测',
        'nondestructive testing', 'non-destructive testing', 'ultrasonic testing',
        'defect detection', 'structural health monitoring',
    )),
    ('微流控', (
        '微流控', '微流控芯片', '片上实验室',
        'microfluidic', 'microfluidics', 'lab-on-a-chip',
    )),
    ('太赫兹技术', (
        '太赫兹技术', '太赫兹', '太赫兹光谱', '太赫兹成像',
        'terahertz', 'thz spectroscopy', 'thz imaging',
    )),
)

_TOPIC_SECTION_HEADINGS = frozenset({
    '相关研究方向', '研究方向', '启发与研究方向', '可借鉴方向', '可借鉴的研究方向', '延伸研究方向',
    '相关方向', '后续研究方向', '未来方向', '未来研究方向', '研究领域', '所属领域', '适用领域',
    '领域标签', '分类标签', '主题标签', '主题词', '关键词', '关键字', '标签', '分类',
    'related research directions', 'research directions', 'related directions', 'future directions',
    'research areas', 'research fields', 'research topics', 'topics', 'keywords', 'index terms', 'tags',
})

_TOPIC_EN_STOPWORDS = frozenset({
    'a', 'an', 'the', 'and', 'or', 'of', 'in', 'on', 'at', 'to', 'for', 'with', 'by', 'via',
    'from', 'into', 'onto', 'over', 'under', 'during', 'between', 'among', 'through', 'without',
    'within', 'about', 'after', 'before', 'across', 'toward', 'towards', 'against', 'as', 'is',
    'are', 'was', 'were', 'be', 'been', 'being', 'this', 'that', 'these', 'those', 'its', 'their',
    'our', 'we', 'can', 'may', 'using', 'used', 'use', 'based', 'study', 'studies', 'research',
    'analysis', 'investigation', 'investigations', 'review', 'survey', 'overview', 'effect', 'effects',
    'influence', 'impact', 'method', 'methods', 'methodology', 'approach', 'approaches', 'model',
    'models', 'system', 'systems', 'framework', 'novel', 'new', 'high', 'low', 'improved', 'enhanced',
    'performance', 'property', 'properties', 'behavior', 'behaviour', 'characteristic', 'characteristics',
    'application', 'applications', 'development', 'design', 'fabrication', 'preparation', 'synthesis',
    'characterization', 'evaluation', 'prediction', 'optimization', 'simulation', 'experimental',
    'numerical', 'theoretical', 'recent', 'advance', 'advances', 'progress', 'paper', 'article',
    'document', 'sample', 'test', 'untitled', 'pdf', 'draft', 'result', 'results', 'conclusion',
    'conclusions', 'discussion', 'introduction', 'background', 'abstract', 'section', 'chapter',
    'two', 'three', 'multi', 'different', 'various', 'large', 'small', 'fast', 'efficient', 'effective',
    'simple', 'general', 'direct', 'robust', 'accurate', 'real', 'time', 'data', 'type', 'case',
    'process', 'processing', 'state', 'level', 'rate', 'factor', 'factors', 'mechanism', 'mechanisms',
    'structure', 'structures', 'evolution', 'growth', 'formation', 'control', 'detection', 'measurement',
})

_TOPIC_ZH_STOPWORDS = frozenset({
    '研究', '分析', '综述', '探讨', '进展', '现状', '影响', '作用', '机理', '机制', '规律', '行为',
    '特性', '特征', '性能', '设计', '制备', '合成', '加工', '表征', '优化', '调控', '控制', '模拟',
    '仿真', '计算', '预测', '检测', '监测', '评估', '评价', '应用', '方法', '技术', '系统', '模型',
    '算法', '实验', '试验', '测试', '策略', '方案', '论文', '文档', '样本', '测试论文', '研究方法',
    '相关', '方向', '领域', '问题', '背景', '结果', '结论', '总结', '笔记', '摘要', '引言', '内容',
    '基于', '面向', '针对', '关于', '一种', '新型', '高效', '高性能', '不同', '多种', '及其', '以及',
    '过程', '条件', '参数', '因素', '变化', '关系', '对比', '比较', '改进', '提升', '提高', '增强',
    '实现', '构建', '建立', '提出', '开展', '进行', '用于', '结合', '利用', '通过', '具有', '可以',
    '能够', '表明', '显示', '未来', '后续', '进一步', '本文', '该文', '文献', '资料', '参考', '未知',
    '暂无', '无', '未命名', '默认', '其他', '其它', '通用', '综合', '基础', '关键', '核心', '主要',
})

_TOPIC_ZH_TITLE_SPLIT_RE = re.compile(
    r'(?:基于|面向|针对|关于|一种|新型|高效|高性能|不同|及其|以及|与|和|及|在|对|的|中|下|上|内|间|'
    r'研究进展|实验研究|数值模拟|规律研究|机理研究|性能研究|影响研究|应用研究|优化设计|'
    r'研究|分析|综述|探讨|进展|现状|影响|作用|机理|机制|规律|行为|特性|特征|性能|'
    r'设计|制备|合成|加工|表征|优化|调控|控制|模拟|仿真|计算|预测|检测|监测|评估|评价|'
    r'应用|方法|技术|系统|模型|算法|实验|试验|测试|策略|方案|条件|变化|关系|对比|提升|提高|增强|过程)'
)

_TOPIC_ZH_TECH_SUFFIXES = (
    '合金', '材料', '涂层', '薄膜', '传感', '传感器', '激光', '光学', '光纤', '网络', '算法',
    '电池', '催化', '焊接', '制造', '处理', '组织', '缺陷', '力学', '相变', '腐蚀', '疲劳',
    '断裂', '磨损', '陶瓷', '纤维', '晶体', '芯片', '光谱', '成像', '识别', '检索', '分类',
    '语义', '语言', '视觉', '影像', '医疗', '药物', '基因', '蛋白', '纳米', '量子', '磁学',
    '声学', '流体', '热学', '电子', '电路', '界面', '表面', '耐磨', '耐蚀', '导电', '导热',
    '储能', '光伏', '超材料', '微流控', '机器人', '动力学', '有限元', '图谱', '学习', '检测',
)

_TOPIC_SHORT_ACRONYMS = frozenset({
    'ai', 'ml', 'dl', 'cv', 'cu', 'al', 'ti', 'fe', 'ni', 'mg', 'zn', 'si', 'ag', 'au',
    'ir', 'uv', 'rf', 'thz', 'spr', 'fbg', 'dft', 'fem', 'fea', 'sem', 'tem', 'xrd',
    'ebsd', 'eds', 'xps', 'afm', 'llm', 'nlp', 'gnn', 'cnn', 'rnn', 'gan', 'rag', 'ocr',
    'mri', 'ct', 'ndt', 'hea', 'mmc', 'slm', 'ded', 'pvd', 'cvd', 'led', 'fet', 'gan',
})

_TOPIC_PROSE_HINT_RE = re.compile(
    r'(?:可以|能够|通过|用于|实现|表明|显示|本文|该研究|进一步|探索|结合.*进行|如何|是否|。|！|？)'
)
_TOPIC_TERM_RE_CACHE = {}
_TOPIC_ALIAS_TO_GROUP = {}
_TOPIC_CANONICAL_TO_ALIASES = {}
for _canon, _aliases in _TOPIC_SYNONYM_GROUPS:
    _norm_aliases = tuple(dict.fromkeys([_canon, *_aliases]))
    _TOPIC_CANONICAL_TO_ALIASES[_canon] = _norm_aliases
    for _al in _norm_aliases:
        _TOPIC_ALIAS_TO_GROUP[_al.casefold()] = _canon


def _norm_topic_key(text):
    s = re.sub(r'[\s\-_]+', ' ', str(text or '').strip()).casefold()
    return s


def _topic_contains_term(text, term):
    if not text or not term:
        return False
    key = term.casefold()
    pat = _TOPIC_TERM_RE_CACHE.get(key)
    if pat is None:
        if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9\s\-+/().]*', term):
            parts = [re.escape(p) for p in re.split(r'[\s\-]+', term.strip()) if p]
            body = r'[\s\-]+'.join(parts) if parts else re.escape(term)
            pat = re.compile(r'(?<![A-Za-z0-9])' + body + r'(?![A-Za-z0-9])', re.IGNORECASE)
        else:
            pat = re.compile(re.escape(term), re.IGNORECASE)
        _TOPIC_TERM_RE_CACHE[key] = pat
    return bool(pat.search(text))


def _resolve_synonym_group(term):
    raw = str(term or '').strip()
    if not raw:
        return ''
    cf = raw.casefold()
    direct = _TOPIC_ALIAS_TO_GROUP.get(cf)
    if direct:
        return direct
    compact = re.sub(r'[\s\-_]+', ' ', cf)
    direct = _TOPIC_ALIAS_TO_GROUP.get(compact)
    if direct:
        return direct
    for canon, aliases in _TOPIC_CANONICAL_TO_ALIASES.items():
        if len(raw) >= 2 and any(
            (len(al) >= 3 or re.search(r'[\u4e00-\u9fff]', al)) and _topic_contains_term(raw, al)
            for al in aliases
        ):
            if len(raw) <= len(canon) + 6 or raw.isascii():
                return canon
    return ''


def _clean_candidate_topic(raw):
    s = str(raw or '').replace('\x00', '').strip()
    if not s:
        return ''
    s = re.sub(r'^(?:[-*+•·▪◦]\s+|(?:\d+|[一二三四五六七八九十]+)[、.．)）]\s*|[（(](?:\d+|[一二三四五六七八九十]+)[）)]\s*)', '', s)
    s = re.sub(r'^\s*(?:\*\*|__|`|【|\[|《|“|"|\')+', '', s)
    s = re.sub(r'(?:\*\*|__|`|】|\]|》|”|"|\')+\s*$', '', s)
    s = re.sub(r'\s+', ' ', s).strip(' \t\r\n,，.。;；:：!！?？|/\\·•—–-')
    if not s or len(s) > MAX_TOPIC_LEN:
        return ''
    if re.search(r'[\x00-\x1f\x7f]', s):
        return ''
    if re.search(r'(?i)(?:https?://|www\.|\.pdf$|\.docx?$|doi\s*:)', s):
        return ''
    if re.fullmatch(r'[\d\s.,;:()\-–—/+%]+', s):
        return ''
    return s


def _is_valid_new_candidate(term):
    if not term or len(term) < 2 or len(term) > MAX_TOPIC_LEN:
        return False
    cf = term.casefold()
    if cf in _TOPIC_EN_STOPWORDS or term in _TOPIC_ZH_STOPWORDS:
        return False
    if _TOPIC_PROSE_HINT_RE.search(term):
        return False
    if re.search(r'[\u4e00-\u9fff]', term):
        if len(term) > 16:
            return False
        zh_only = re.findall(r'[\u4e00-\u9fff]+', term)
        if zh_only and all(seg in _TOPIC_ZH_STOPWORDS for seg in zh_only) and not re.search(r'[A-Za-z]', term):
            return False
    else:
        words = [w for w in re.findall(r'[A-Za-z0-9]+', cf) if w]
        if not words or len(words) > 4:
            return False
        if all(w in _TOPIC_EN_STOPWORDS or w.isdigit() for w in words):
            return False
        if len(words) == 1 and len(words[0]) < 3 and words[0] not in _TOPIC_SHORT_ACRONYMS:
            return False
    return True


def _normalize_heading_for_topics(raw):
    s = str(raw or '').strip()
    if not s or len(s) > 64:
        return ''
    for _ in range(4):
        prev = s
        s = re.sub(r'^#{1,6}\s+', '', s)
        s = re.sub(r'\s*#+$', '', s).strip()
        s = re.sub(r'^[-*+•·▪◦]\s+', '', s).strip()
        m = re.fullmatch(r'(?:\*\*|__|【|\[|《)(.+?)(?:\*\*|__|】|\]|》)', s)
        if m:
            s = m.group(1).strip()
        s = re.sub(
            r'^(?:第\s*[一二三四五六七八九十\d]+\s*[部分节条项]?\s*|'
            r'(?:(?:\d+(?:\.\d+)*|[一二三四五六七八九十]+)[、.．)）]\s*)|'
            r'(?:[（(](?:\d+|[一二三四五六七八九十]+)[）)]\s*)|'
            r'(?:[①②③④⑤⑥⑦⑧⑨⑩]\s*))+',
            '',
            s,
        ).strip()
        s = s.rstrip('：:｜|—–-。.;；').strip()
        if s == prev:
            break
    if not s:
        return ''
    low = re.sub(r'\s+', ' ', s).casefold()
    if low in _TOPIC_SECTION_HEADINGS or low.replace(' ', '') in _TOPIC_SECTION_HEADINGS:
        return low
    return ''


def _extract_direction_section_terms(text):
    if not text or not isinstance(text, str):
        return []
    cleaned = text.replace('\r\n', '\n').replace('\r', '\n').replace('\x00', '')
    lines = cleaned.split('\n')
    in_section = False
    in_fence = False
    blank_after_items = 0
    raw_items = []

    def add_inline(body):
        if not body or not body.strip():
            return
        for part in re.split(r'[、，,;；｜|/\n]+', body):
            part = part.strip()
            if part:
                raw_items.append(part)

    for line in lines:
        trimmed = line.strip()
        if trimmed.startswith('```'):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if not trimmed:
            if in_section and raw_items:
                blank_after_items += 1
                if blank_after_items >= 2:
                    in_section = False
            continue
        blank_after_items = 0

        hm = re.match(r'^(#{1,6})\s+(.+?)\s*#*\s*$', trimmed)
        if hm:
            if _normalize_heading_for_topics(hm.group(2)):
                in_section = True
            else:
                in_section = False
            continue

        if len(trimmed) <= 60 and _normalize_heading_for_topics(trimmed):
            in_section = True
            continue

        work = re.sub(r'^[-*+•·▪◦]\s+', '', trimmed).strip()
        work = re.sub(
            r'^(?:(?:\d+(?:\.\d+)*|[一二三四五六七八九十]+)[、.．)）]\s*|[（(](?:\d+|[一二三四五六七八九十]+)[）)]\s*)',
            '',
            work,
        ).strip()
        bm = re.match(r'^(?:\*\*|__)([^*\n_]{1,40})(?:\*\*|__)\s*(?:[：:｜|—–-]\s*|\s+)(.*)$', work)
        if bm and _normalize_heading_for_topics(bm.group(1)):
            in_section = True
            add_inline(bm.group(2))
            continue
        brm = re.match(r'^[【\[]([^\]】\n]{1,32})[】\]]\s*(?:[：:｜|—–-]\s*)?(.*)$', work)
        if brm and _normalize_heading_for_topics(brm.group(1)):
            in_section = True
            add_inline(brm.group(2))
            continue
        sm = re.match(r'^([^：:｜|\n]{1,32}?)\s*[：:｜|]\s*(.*)$', work)
        if sm and _normalize_heading_for_topics(sm.group(1)):
            in_section = True
            add_inline(sm.group(2))
            continue

        if in_section:
            if re.match(r'^(?:[-*+•·▪◦]\s+)?(?:\*\*|__|【)[^*\n_】]{1,24}(?:\*\*|__|】)\s*[：:｜|]?\s*$', trimmed):
                if not _normalize_heading_for_topics(trimmed):
                    in_section = False
                    continue
            item_line = re.sub(
                r'^(?:[-*+•·▪◦]\s+|(?:\d+|[一二三四五六七八九十]+)[、.．)）]\s*|[（(](?:\d+|[一二三四五六七八九十]+)[）)]\s*)',
                '',
                trimmed,
            ).strip()
            colon_split = re.match(r'^(?:\*\*|__|【)?([^：:\n]{2,22})(?:\*\*|__|】)?\s*[：:]\s*(.+)$', item_line)
            if colon_split:
                head = colon_split.group(1).strip()
                if not _TOPIC_PROSE_HINT_RE.search(head):
                    raw_items.append(head)
                else:
                    add_inline(item_line)
            else:
                add_inline(item_line)

    out = []
    seen = set()
    for raw in raw_items:
        cand = _clean_candidate_topic(raw)
        if not cand:
            continue
        if not _is_valid_new_candidate(cand):
            # If the line is longer prose inside the section, still harvest known synonym concepts from it.
            for canon, aliases in _TOPIC_CANONICAL_TO_ALIASES.items():
                if any(_topic_contains_term(raw, al) for al in aliases):
                    ck = _norm_topic_key(canon)
                    if ck not in seen:
                        seen.add(ck)
                        out.append(canon)
            continue
        ck = _norm_topic_key(cand)
        if ck not in seen:
            seen.add(ck)
            out.append(cand)
        if len(out) >= 12:
            break
    return out


def _extract_title_keywords(title, body_text=''):
    raw = str(title or '').strip()
    if not raw:
        return []
    raw = re.sub(r'(?i)\.pdf$', '', raw).strip()
    candidates = []
    seen = set()

    def push(term, bonus=0.0):
        cand = _clean_candidate_topic(term)
        if not cand or not _is_valid_new_candidate(cand):
            return
        ck = _norm_topic_key(cand)
        if ck in seen:
            return
        seen.add(ck)
        in_body = bool(body_text and _topic_contains_term(body_text, cand))
        score = 1.6 + bonus + (1.2 if in_body else 0.0)
        candidates.append((cand, score, in_body))

    # Chinese title phrases
    for zh_run in re.findall(r'[\u4e00-\u9fff]{2,}', raw):
        for seg in _TOPIC_ZH_TITLE_SPLIT_RE.split(zh_run):
            seg = seg.strip()
            if not (2 <= len(seg) <= 10):
                continue
            if seg in _TOPIC_ZH_STOPWORDS:
                continue
            has_tech_suffix = any(seg.endswith(suf) for suf in _TOPIC_ZH_TECH_SUFFIXES)
            bonus = 0.8 if has_tech_suffix else (0.3 if 3 <= len(seg) <= 6 else 0.0)
            if has_tech_suffix or (2 <= len(seg) <= 6 and (body_text and _topic_contains_term(body_text, seg))):
                push(seg, bonus=bonus)
            elif 3 <= len(seg) <= 6 and not _TOPIC_PROSE_HINT_RE.search(seg):
                push(seg, bonus=0.1)

    # English title phrases (contiguous technical noun chunks)
    for chunk in re.split(r'[,;:()\[\]{}|/·•—–]+|\s+-\s+', raw):
        tokens = re.findall(r"[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)*", chunk)
        buf = []
        for tok in tokens:
            low = tok.casefold()
            is_stop = low in _TOPIC_EN_STOPWORDS or (len(low) < 2) or (len(low) == 2 and low not in _TOPIC_SHORT_ACRONYMS)
            if is_stop:
                if len(buf) >= 2:
                    phrase = ' '.join(buf[:3])
                    push(phrase, bonus=0.5)
                elif len(buf) == 1 and '-' in buf[0] and len(buf[0]) >= 4:
                    push(buf[0], bonus=0.4)
                buf = []
            else:
                buf.append(tok)
        if len(buf) >= 2:
            phrase = ' '.join(buf[:3])
            push(phrase, bonus=0.5)
        elif len(buf) == 1 and '-' in buf[0] and len(buf[0]) >= 4:
            push(buf[0], bonus=0.4)

    candidates.sort(key=lambda item: (-item[1], item[0].casefold()))
    return candidates[:6]


def _extract_similarity_features(title, body_text):
    feats = {}

    def add_text(txt, weight):
        if not txt:
            return
        # Domain synonym concepts (bridges Chinese and English papers)
        for canon, aliases in _TOPIC_CANONICAL_TO_ALIASES.items():
            if any(_topic_contains_term(txt, al) for al in aliases):
                key = 'syn:' + canon
                feats[key] = feats.get(key, 0.0) + weight * 2.4
        # English words
        for tok in re.findall(r'[A-Za-z][A-Za-z0-9\-]{1,28}', txt):
            low = tok.casefold().strip('-')
            if not low or low in _TOPIC_EN_STOPWORDS:
                continue
            if len(low) < 3 and low not in _TOPIC_SHORT_ACRONYMS:
                continue
            key = 'en:' + low
            feats[key] = min(feats.get(key, 0.0) + weight, weight * 4.0)
        # Chinese bigrams from meaningful runs
        for run in re.findall(r'[\u4e00-\u9fff]{2,}', txt):
            for seg in _TOPIC_ZH_TITLE_SPLIT_RE.split(run):
                seg = seg.strip()
                if len(seg) < 2 or seg in _TOPIC_ZH_STOPWORDS:
                    continue
                if len(seg) <= 4:
                    key = 'zh:' + seg
                    feats[key] = min(feats.get(key, 0.0) + weight * 1.1, weight * 4.0)
                for i in range(len(seg) - 1):
                    bg = seg[i:i + 2]
                    if bg in _TOPIC_ZH_STOPWORDS:
                        continue
                    key = 'zh:' + bg
                    feats[key] = min(feats.get(key, 0.0) + weight * 0.7, weight * 3.5)

    add_text(title, 2.8)
    add_text(body_text[:12000], 1.0)
    return feats


def _is_default_note_stub(content, title):
    lines = [ln.strip() for ln in str(content or '').replace('\r\n', '\n').split('\n') if ln.strip()]
    if len(lines) != 1 or not lines[0].startswith('#'):
        return False
    heading = re.sub(r'^#+\s*', '', lines[0]).strip().casefold()
    norm_title = re.sub(r'\s+', ' ', str(title or '')).strip().casefold()
    return bool(heading) and heading == norm_title


def _short_title_snippet(title, max_len=16):
    s = re.sub(r'\s+', ' ', str(title or '').strip())
    if len(s) <= max_len:
        return s
    return s[:max_len - 1].rstrip() + '…'


def _format_source_list(sources):
    order = ('title', 'imported_summary', 'ai_summary', 'notes', 'annotations', 'journal')
    labels = [_TOPIC_SOURCE_LABELS[s] for s in order if s in sources]
    if not labels:
        return '本机文本'
    if len(labels) == 1:
        return labels[0]
    if len(labels) == 2:
        return labels[0] + '与' + labels[1]
    return labels[0] + '、' + labels[1] + '等'


def _safe_parse_topics(raw_topics):
    try:
        arr = json.loads(raw_topics or '[]')
    except (TypeError, ValueError):
        return []
    if not isinstance(arr, list):
        return []
    out = []
    seen = set()
    for item in arr:
        if isinstance(item, str):
            t = item.strip()
            if 0 < len(t) <= MAX_TOPIC_LEN and not re.search(r'[\x00-\x1f\x7f]', t):
                nk = _norm_topic_key(t)
                if nk not in seen:
                    seen.add(nk)
                    out.append(t)
    return out


def suggest_topics(key):
    if not isinstance(key, str) or not SHA256.fullmatch(key):
        raise LookupError('未找到论文')

    model_name, _, _ = _summary_model_info()
    with closing(_read_db()) as db:
        rows = [dict(r) for r in db.execute("""
            SELECT p.sha256, p.title, coalesce(p.journal, '') AS journal,
                   p.original_name, p.path, coalesce(pref.topics, '[]') AS topics
            FROM papers p
            LEFT JOIN preferences pref USING(sha256)
            ORDER BY p.imported_at DESC, p.rowid DESC
        """)]
        target = next((r for r in rows if r['sha256'] == key), None)
        if not target:
            raise LookupError('未找到论文')

        imported_map = {
            r['sha256']: (r['content'] or '')
            for r in db.execute('SELECT sha256, content FROM imported_summaries')
        }
        notes_map = {
            r['sha256']: (r['content'] or '')
            for r in db.execute('SELECT sha256, content FROM paper_notes')
        }
        ai_map = {}
        for r in db.execute(
            """SELECT ps.sha256, ps.summary_json, ps.coverage_json
               FROM paper_summaries ps
               JOIN papers p USING(sha256)
               WHERE ps.model_id=? AND ps.summary_version=?""",
            (model_name, summary.SUMMARY_VERSION),
        ):
            summary_obj = _parse_valid_ai_summary(r['summary_json'], r['coverage_json'])
            if summary_obj is None:
                continue
            main_parts = []
            ev_parts = []
            for primary, fallback, page in _iter_ai_summary_entries(summary_obj):
                piece = primary or fallback or ''
                if not piece:
                    continue
                if page is None:
                    main_parts.append(piece)
                elif len(ev_parts) < 12:
                    ev_parts.append(piece)
            ai_map[r['sha256']] = '\n'.join(main_parts + ev_parts)

        anno_parts = []
        for r in db.execute(
            'SELECT quote, note FROM annotations WHERE sha256=? ORDER BY page ASC, anchor_y ASC, created_at ASC LIMIT 40',
            (key,),
        ):
            if r['note'] and r['note'].strip():
                anno_parts.append(r['note'].strip())
            if r['quote'] and r['quote'].strip():
                anno_parts.append(r['quote'].strip()[:300])

    # Target local text fields
    target_title = (target.get('title') or '').strip()
    target_journal = (target.get('journal') or '').strip()
    target_imported = (imported_map.get(key) or '').strip()
    target_ai = (ai_map.get(key) or '').strip()
    target_note = (notes_map.get(key) or '').strip()
    if not target_note and key not in notes_map:
        seed_note = _read_initial_notes_md(target.get('path') or '').strip()
        if seed_note and not _is_default_note_stub(seed_note, target_title):
            target_note = seed_note
    target_anno = '\n'.join(anno_parts).strip()

    target_fields = {
        'title': target_title,
        'imported_summary': target_imported,
        'ai_summary': target_ai,
        'notes': target_note,
        'annotations': target_anno,
        'journal': target_journal,
    }
    sources_used = [k for k in ('title', 'imported_summary', 'ai_summary', 'notes', 'annotations') if target_fields[k]]
    target_body = '\n'.join(
        t for t in (target_imported, target_ai, target_note, target_anno) if t
    )

    existing_topics = _safe_parse_topics(target.get('topics'))
    existing_norm = {_norm_topic_key(t) for t in existing_topics}
    existing_groups = {g for g in (_resolve_synonym_group(t) for t in existing_topics) if g}

    # Build library topic vocabulary from OTHER papers (excluding self)
    lib_topics = {}  # norm_key -> {'topic': str, 'count': int, 'group': str}
    group_to_lib_topic = {}  # canonical_group -> norm_key (most frequent library topic in that group)
    other_papers = []
    for row in rows:
        sid = row['sha256']
        if sid == key:
            continue
        p_topics = _safe_parse_topics(row.get('topics'))
        other_papers.append((row, p_topics))
        for t in p_topics:
            nk = _norm_topic_key(t)
            entry = lib_topics.get(nk)
            if entry is None:
                lib_topics[nk] = {'topic': t, 'count': 1, 'group': _resolve_synonym_group(t)}
            else:
                entry['count'] += 1

    for nk, info in sorted(lib_topics.items(), key=lambda kv: (-kv[1]['count'], kv[1]['topic'].casefold())):
        grp = info['group']
        if grp and grp not in group_to_lib_topic and nk not in existing_norm:
            group_to_lib_topic[grp] = nk

    # Candidate accumulator keyed by normalized topic name
    cands = {}

    def get_cand(topic_str, is_existing=False):
        nk = _norm_topic_key(topic_str)
        if nk in existing_norm:
            return None
        grp = _resolve_synonym_group(topic_str)
        if not is_existing and grp and grp in existing_groups:
            return None
        # Prefer existing library spelling if same normalized key or same synonym group
        if nk in lib_topics:
            topic_str = lib_topics[nk]['topic']
            is_existing = True
        elif grp and grp in group_to_lib_topic:
            mapped_nk = group_to_lib_topic[grp]
            if mapped_nk in existing_norm:
                return None
            topic_str = lib_topics[mapped_nk]['topic']
            nk = mapped_nk
            is_existing = True
        rec = cands.get(nk)
        if rec is None:
            rec = {
                'topic': topic_str,
                'existing': is_existing,
                'group': grp,
                'score': 0.0,
                'direct_sources': set(),
                'syn_sources': set(),
                'syn_alias': '',
                'similar_titles': [],
                'similar_score': 0.0,
                'section_sources': set(),
                'domain_sources': set(),
                'domain_alias': '',
                'keyword_in_body': False,
                'from_keyword': False,
            }
            cands[nk] = rec
        elif is_existing:
            rec['existing'] = True
        return rec

    field_weights = {
        'title': 4.8,
        'imported_summary': 3.2,
        'ai_summary': 3.0,
        'notes': 2.6,
        'annotations': 1.8,
        'journal': 1.4,
    }

    # 1. Existing library topics direct & synonym matching
    for nk, info in lib_topics.items():
        if nk in existing_norm:
            continue
        topic_str = info['topic']
        grp = info['group']
        direct_hits = set()
        direct_score = 0.0
        for fname, text in target_fields.items():
            if not text:
                continue
            if _topic_contains_term(text, topic_str):
                direct_hits.add(fname)
                direct_score += field_weights[fname]
        syn_hits = set()
        syn_score = 0.0
        syn_alias = ''
        if grp and grp not in existing_groups:
            aliases = _TOPIC_CANONICAL_TO_ALIASES.get(grp, ())
            for fname, text in target_fields.items():
                if not text or fname in direct_hits:
                    continue
                for al in aliases:
                    if _norm_topic_key(al) == nk:
                        continue
                    if _topic_contains_term(text, al):
                        syn_hits.add(fname)
                        syn_score += field_weights[fname] * 0.85
                        if not syn_alias or fname == 'title':
                            syn_alias = al
                        break
        if direct_hits or syn_hits:
            rec = get_cand(topic_str, is_existing=True)
            if rec is not None:
                freq_bonus = min(1.2, 0.3 * info['count'])
                rec['score'] += 3.0 + direct_score + syn_score + freq_bonus
                rec['direct_sources'].update(direct_hits)
                rec['syn_sources'].update(syn_hits)
                if syn_alias and not rec['syn_alias']:
                    rec['syn_alias'] = syn_alias

    # 2. Similar papers' classifications (excluding self)
    target_feats = _extract_similarity_features(target_title, target_body)
    if target_feats and other_papers:
        corpus_feats = []
        df = {}
        for f in target_feats:
            df[f] = df.get(f, 0) + 1
        for row, p_topics in other_papers:
            sid = row['sha256']
            p_body = '\n'.join(
                t for t in (imported_map.get(sid, ''), ai_map.get(sid, ''), notes_map.get(sid, '')) if t
            )
            p_feats = _extract_similarity_features(row.get('title') or '', p_body)
            corpus_feats.append((row, p_topics, p_feats))
            for f in p_feats:
                df[f] = df.get(f, 0) + 1

        total_docs = len(corpus_feats) + 1
        idf = {f: math.log((total_docs + 1.0) / (cnt + 1.0)) + 1.0 for f, cnt in df.items()}

        def vec_norm(feats):
            return math.sqrt(sum((w * idf.get(f, 1.0)) ** 2 for f, w in feats.items()))

        t_norm = vec_norm(target_feats)
        similar_matches = []
        if t_norm > 0:
            for row, p_topics, p_feats in corpus_feats:
                if not p_topics or not p_feats:
                    continue
                shared = [f for f in target_feats if f in p_feats]
                if not shared:
                    continue
                shared_syn = [f for f in shared if f.startswith('syn:')]
                shared_tok = [f for f in shared if not f.startswith('syn:')]
                if not shared_syn and len(shared_tok) < 2:
                    continue
                p_norm = vec_norm(p_feats)
                if p_norm <= 0:
                    continue
                dot = sum(target_feats[f] * p_feats[f] * (idf.get(f, 1.0) ** 2) for f in shared)
                sim = dot / (t_norm * p_norm)
                if sim >= 0.14 or (shared_syn and sim >= 0.10):
                    similar_matches.append((sim, row['sha256'], row.get('title') or '', p_topics))

        similar_matches.sort(key=lambda x: (-x[0], x[1]))
        for sim, _, sim_title, p_topics in similar_matches[:5]:
            for t in p_topics:
                nk = _norm_topic_key(t)
                if nk in existing_norm:
                    continue
                rec = get_cand(t, is_existing=True)
                if rec is None:
                    continue
                add_s = min(5.5, sim * 9.0) + (2.4 if rec['score'] == 0.0 else 1.2)
                rec['score'] += add_s
                rec['similar_score'] += sim
                if sim_title and sim_title not in rec['similar_titles']:
                    rec['similar_titles'].append(sim_title)

    # 3. Explicit research direction sections from imported_summary & notes
    for src_key in ('imported_summary', 'notes'):
        src_text = target_fields[src_key]
        if not src_text:
            continue
        for term in _extract_direction_section_terms(src_text):
            rec = get_cand(term, is_existing=False)
            if rec is None:
                continue
            rec['section_sources'].add(src_key)
            rec['score'] += 4.2 if rec['existing'] else 4.6

    # 4. Domain synonym concepts (when not already covered by existing library topics or target's own topics)
    for canon, aliases in _TOPIC_CANONICAL_TO_ALIASES.items():
        if canon in existing_groups or _norm_topic_key(canon) in existing_norm:
            continue
        hit_sources = set()
        hit_alias = ''
        hit_score = 0.0
        for fname in ('title', 'imported_summary', 'ai_summary', 'notes', 'annotations'):
            text = target_fields[fname]
            if not text:
                continue
            for al in aliases:
                if _topic_contains_term(text, al):
                    hit_sources.add(fname)
                    hit_score += field_weights[fname] * 0.78
                    if not hit_alias or fname == 'title':
                        hit_alias = al
                    break
        # Require strong evidence: title hit, or >= 2 local sources, or imported/ai summary hit
        if hit_sources and ('title' in hit_sources or len(hit_sources) >= 2 or 'imported_summary' in hit_sources or 'ai_summary' in hit_sources):
            rec = get_cand(canon, is_existing=False)
            if rec is None:
                continue
            rec['domain_sources'].update(hit_sources)
            if hit_alias and not rec['domain_alias']:
                rec['domain_alias'] = hit_alias
            rec['score'] += hit_score

    # 5. Meaningful Chinese/English title keyword phrases (kept sparse & deduplicated against groups)
    covered_groups = {
        rec['group'] for rec in cands.values() if rec['group']
    } | existing_groups
    covered_aliases = {
        al.casefold()
        for grp in covered_groups
        for al in _TOPIC_CANONICAL_TO_ALIASES.get(grp, ())
    }
    kw_added = 0
    for kw, kw_score, in_body in _extract_title_keywords(target_title, target_body):
        if kw_added >= 3:
            break
        grp = _resolve_synonym_group(kw)
        if grp and grp in covered_groups:
            continue
        nk = _norm_topic_key(kw)
        if nk in cands or nk in existing_norm:
            continue
        # Skip if keyword words are already mostly covered by a matched domain alias
        kw_low = kw.casefold()
        if any(
            len(al) >= 4 and (al in kw_low or kw_low in al)
            for al in covered_aliases
        ):
            continue
        if kw.isascii():
            kw_words = {w for w in re.findall(r'[a-z0-9]{3,}', kw_low) if w not in _TOPIC_EN_STOPWORDS}
            if kw_words and any(
                len(kw_words & set(re.findall(r'[a-z0-9]{3,}', al))) >= max(1, len(kw_words) - 1)
                and len(set(re.findall(r'[a-z0-9]{3,}', al))) >= 2
                for al in covered_aliases
                if al.isascii()
            ):
                continue
        # Avoid suggesting a substring/superstring duplicate of an already-strong candidate
        if any(
            (kw_low in other['topic'].casefold() or other['topic'].casefold() in kw_low)
            and other['score'] >= 4.0
            for other in cands.values()
        ):
            continue
        rec = get_cand(kw, is_existing=False)
        if rec is None:
            continue
        rec['from_keyword'] = True
        rec['keyword_in_body'] = in_body
        rec['score'] += kw_score
        kw_added += 1

    # Build final ranked list with concise, understandable reasons
    def build_suggestion_item(rec):
        kind = 'keyword'
        reason = ''
        if rec['existing']:
            if rec['direct_sources']:
                kind = 'existing'
                src_txt = _format_source_list(rec['direct_sources'])
                if rec['similar_titles']:
                    reason = f'已有方向 · 命中{src_txt}，且 {len(rec["similar_titles"])} 篇相似文献使用'
                else:
                    reason = f'已有方向 · 命中{src_txt}'
            elif rec['syn_sources']:
                kind = 'existing'
                src_txt = _format_source_list(rec['syn_sources'])
                alias_note = f'“{rec["syn_alias"]}”' if rec['syn_alias'] and len(rec['syn_alias']) <= 20 else ''
                reason = f'已有方向 · {src_txt}命中同义词{alias_note}'
                if rec['similar_titles']:
                    reason += f'（{len(rec["similar_titles"])} 篇相似文献使用）'
            elif rec['section_sources']:
                kind = 'existing'
                src_txt = _format_source_list(rec['section_sources'])
                reason = f'已有方向 · 提取自{src_txt}研究方向小节'
            elif rec['similar_titles']:
                kind = 'similar'
                first_title = _short_title_snippet(rec['similar_titles'][0])
                if len(rec['similar_titles']) > 1:
                    reason = f'相似文献常用 · 与《{first_title}》等 {len(rec["similar_titles"])} 篇相近'
                else:
                    reason = f'相似文献常用 · 与《{first_title}》相近'
            else:
                kind = 'existing'
                reason = '已有方向 · 与本篇内容相关'
        elif rec['section_sources']:
            kind = 'section'
            src_txt = _format_source_list(rec['section_sources'])
            reason = f'提取自{src_txt}「研究方向」小节'
        elif rec['domain_sources']:
            kind = 'domain'
            src_txt = _format_source_list(rec['domain_sources'])
            al = rec['domain_alias']
            if al and _norm_topic_key(al) != _norm_topic_key(rec['topic']) and len(al) <= 22:
                reason = f'{src_txt}命中领域同义词“{al}”'
            else:
                reason = f'{src_txt}命中常见领域词'
        else:
            kind = 'keyword'
            reason = '提取自标题关键词（总结或笔记也有提及）' if rec['keyword_in_body'] else '提取自标题关键词'
        return {
            'topic': rec['topic'],
            'reason': reason,
            'kind': kind,
            'existing': bool(rec['existing']),
            'score': round(rec['score'], 2),
        }

    ranked = sorted(
        cands.values(),
        key=lambda r: (
            0 if r['existing'] else (1 if r['section_sources'] else (2 if r['domain_sources'] else 3)),
            -r['score'],
            r['topic'].casefold(),
            r['topic'],
        ),
    )

    suggestions = []
    seen_out = set()
    for rec in ranked:
        nk = _norm_topic_key(rec['topic'])
        if nk in seen_out or nk in existing_norm:
            continue
        if rec['score'] < 1.5:
            continue
        seen_out.add(nk)
        suggestions.append(build_suggestion_item(rec))
        if len(suggestions) >= MAX_TOPIC_SUGGESTIONS:
            break

    message = ''
    if not suggestions:
        message = '暂无高置信度推荐，可补充总结或笔记后再查看，或直接在上方选择/输入方向。'

    return dict(
        sha256=key,
        existing_topics=existing_topics,
        sources_used=sources_used,
        suggestions=suggestions,
        message=message,
    )


def get_bilingual_state(key, mode='context'):
    mode = _normalize_bilingual_mode(mode)
    meta, pdf_path = _resolve_paper_pdf(key)
    doc_data = bilingual.extract_document_paragraphs(pdf_path, key)
    mod = _load_translation_module()
    model_name = mod.model_id(mode) if callable(getattr(mod, 'model_id', None)) else mode
    g_ver = mod.glossary_version() if callable(getattr(mod, 'glossary_version', None)) else 'empty'
    with closing(_read_db()) as db:
        cached_map = bilingual.get_cached_translations(db, key, mode, model_name, g_ver)
    paragraphs = []
    for p in doc_data['paragraphs']:
        item = dict(p)
        item['translation'] = cached_map.get((p['id'], p['text_hash']))
        paragraphs.append(item)
    return dict(
        sha256=key,
        title=meta['title'],
        total_pages=doc_data['total_pages'],
        has_text=doc_data['has_text'],
        scanned_pages=doc_data['scanned_pages'],
        mode=mode,
        model_id=model_name,
        glossary_version=g_ver,
        paragraphs=paragraphs,
    )


def translate_bilingual_paragraph(key, payload, cancelled=lambda: False):
    if not SHA256.fullmatch(key):
        raise ValueError('无效的文档标识')
    if not isinstance(payload, dict) or not set(payload).issubset({'para_id', 'mode', 'force'}):
        raise ValueError('段落翻译参数无效')
    para_id = payload.get('para_id')
    if not isinstance(para_id, str) or not PARA_ID.fullmatch(para_id):
        raise ValueError('无效的段落标识')
    mode = _normalize_bilingual_mode(payload.get('mode', 'context'))
    force = payload.get('force', False)
    if type(force) is not bool:
        raise ValueError('强制重译参数必须为布尔值')

    _, pdf_path = _resolve_paper_pdf(key)
    doc_data = bilingual.extract_document_paragraphs(pdf_path, key)
    paragraphs = doc_data['paragraphs']
    target = next((p for p in paragraphs if p['id'] == para_id), None)
    if not target:
        raise LookupError('未找到指定段落，请刷新页面后重试')
    if not target['translatable']:
        raise ValueError('该段落不包含英文内容，无法翻译')

    mod = _load_translation_module()
    model_name = mod.model_id(mode) if callable(getattr(mod, 'model_id', None)) else mode
    g_ver = mod.glossary_version() if callable(getattr(mod, 'glossary_version', None)) else 'empty'

    if not force:
        with closing(_read_db()) as db:
            cached = bilingual.get_cached_translations(db, key, mode, model_name, g_ver).get(
                (target['id'], target['text_hash'])
            )
        if cached:
            return dict(
                para_id=target['id'],
                page=target['page'],
                mode=mode,
                model_id=model_name,
                glossary_version=g_ver,
                source_hash=target['text_hash'],
                text=cached['text'],
                provider=cached['provider'],
                terms=cached['terms'],
                updated_at=cached['updated_at'],
                cached=True,
            )

    if not bilingual_slots.acquire(blocking=False):
        raise RuntimeError('本机段落翻译当前较忙，请稍候重试')
    try:
        if cancelled():
            raise TimeoutError('段落翻译已取消')
        result = bilingual.translate_paragraph_with_context(mod, paragraphs, target, mode, cancelled)
    finally:
        bilingual_slots.release()

    with _write_db() as db:
        updated_at = bilingual.save_cached_translation(
            db, key, target, mode, model_name, g_ver, result
        )
    return dict(
        para_id=target['id'],
        page=target['page'],
        mode=mode,
        model_id=model_name,
        glossary_version=g_ver,
        source_hash=target['text_hash'],
        text=result['text'],
        provider=result['provider'],
        terms=result['terms'],
        updated_at=updated_at,
        cached=False,
    )


def clear_bilingual_cache(key, payload):
    if not SHA256.fullmatch(key):
        raise ValueError('无效的文档标识')
    if not isinstance(payload, dict) or not set(payload).issubset({'mode'}):
        raise ValueError('清除译文参数无效')
    mode = payload.get('mode', 'all')
    if mode not in ('all', 'context', 'fast'):
        raise ValueError('无效的清除范围')
    with _write_db() as db:
        if not db.execute('SELECT 1 FROM papers WHERE sha256=?', (key,)).fetchone():
            raise LookupError('未找到论文，请刷新后重试')
        cleared = bilingual.clear_cached_translations(db, key, mode)
    return dict(cleared=cleared, sha256=key, mode=mode)


def export_bilingual_md(key, mode='context'):
    mode = _normalize_bilingual_mode(mode)
    meta, pdf_path = _resolve_paper_pdf(key)
    doc_data = bilingual.extract_document_paragraphs(pdf_path, key)
    mod = _load_translation_module()
    model_name = mod.model_id(mode) if callable(getattr(mod, 'model_id', None)) else mode
    g_ver = mod.glossary_version() if callable(getattr(mod, 'glossary_version', None)) else 'empty'
    with closing(_read_db()) as db:
        cached_map = bilingual.get_cached_translations(db, key, mode, model_name, g_ver)
    md_text = bilingual.export_bilingual_markdown(meta, doc_data, cached_map, mode)
    stem = safe(meta.get('title') or meta.get('original_name') or 'paper') or 'paper'
    filename = f'{stem}-双语对照.md'
    return filename, md_text.encode('utf-8')


def _summary_model_info():
    try:
        mod = _load_translation_module()
        model_name = mod.model_id('context') if callable(getattr(mod, 'model_id', None)) else 'Qwen3-4B-Instruct-2507-Q4_K_M.gguf'
        model_path = getattr(mod, 'CONTEXT_MODEL', None)
        available = bool(model_path and Path(model_path).is_file())
        err = '' if available else '缺少本地大模型文件（Qwen3-4B），请检查 PaperSpace/翻译模型 文件夹。'
        return model_name, available, err
    except Exception as exc:
        return 'Qwen3-4B-Instruct-2507-Q4_K_M.gguf', False, str(exc) or '本机大模型服务尚未就绪'


def get_animation_state(key):
    meta, _ = _resolve_paper_pdf(key)
    saved = lib.get_paper_animation(key)
    _, model_available, _ = _summary_model_info()
    return dict(
        sha256=key,
        title=meta['title'] or '',
        model_available=model_available,
        animation=saved['animation'] if saved else None,
        source=saved['source'] if saved else '',
        updated_at=saved['updated_at'] if saved else '',
    )


def generate_animation_for_paper(key, cancelled=lambda: False):
    meta, pdf_path = _resolve_paper_pdf(key)
    model_name, _, _ = _summary_model_info()
    with closing(_read_db()) as db:
        imp_row = db.execute('SELECT content FROM imported_summaries WHERE sha256=?', (key,)).fetchone()
        imported_text = (imp_row[0] or '').strip() if imp_row else ''
        cached_sum = summary.get_cached_summary(db, key, model_name, summary.SUMMARY_VERSION)
        ai_sum = cached_sum['summary'] if cached_sum else None
    anim, source = summary.generate_paper_animation(
        meta['title'] or '',
        pdf_path,
        key,
        imported_text=imported_text,
        ai_summary=ai_sum,
        cancelled=cancelled,
    )
    saved = lib.save_paper_animation(key, anim, source=source)
    return dict(sha256=key, **saved)


def save_animation_for_paper(key, payload):
    meta, _ = _resolve_paper_pdf(key)
    if not isinstance(payload, dict):
        raise ValueError('动画内容格式无效')
    anim = summary.normalize_animation(payload, title=meta['title'] or '', strict=True)
    saved = lib.save_paper_animation(key, anim, source='edited')
    return dict(sha256=key, **saved)


def delete_animation_for_paper(key):
    _resolve_paper_pdf(key)
    lib.delete_paper_animation(key)
    return dict(sha256=key, deleted=True)


def get_summary_state(key):
    meta, pdf_path = _resolve_paper_pdf(key)
    doc_data = summary.extract_document_structure(pdf_path, key, meta.get('title') or '')
    model_name, model_available, model_error = _summary_model_info()
    with closing(_read_db()) as db:
        cached = summary.get_cached_summary(db, key, model_name, summary.SUMMARY_VERSION)
    return dict(
        sha256=key,
        title=meta['title'],
        total_pages=doc_data['total_pages'],
        has_text=doc_data['has_text'],
        scanned_pages=doc_data['scanned_pages'],
        outline=doc_data['outline'],
        outline_source=doc_data['outline_source'],
        outline_note=doc_data['outline_note'],
        model_id=model_name,
        summary_version=summary.SUMMARY_VERSION,
        model_available=model_available,
        model_error=model_error,
        cached=bool(cached),
        summary=cached['summary'] if cached else None,
        coverage=cached['coverage'] if cached else None,
        updated_at=cached['updated_at'] if cached else None,
    )


def generate_summary_for_paper(key, payload, cancelled=lambda: False):
    if not SHA256.fullmatch(key):
        raise ValueError('无效的文档标识')
    if not isinstance(payload, dict) or not set(payload).issubset({'force', 'job_id'}):
        raise ValueError('总结参数无效')
    force = payload.get('force', False)
    if type(force) is not bool:
        raise ValueError('重新生成参数必须为布尔值')
    job_id = payload.get('job_id', '')
    if job_id:
        if not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id):
            raise ValueError('任务标识格式无效')
    else:
        job_id = ''

    meta, pdf_path = _resolve_paper_pdf(key)
    doc_data = summary.extract_document_structure(pdf_path, key, meta.get('title') or '')
    model_name, model_available, model_error = _summary_model_info()

    if not force:
        with closing(_read_db()) as db:
            cached = summary.get_cached_summary(db, key, model_name, summary.SUMMARY_VERSION)
        if cached:
            return dict(
                sha256=key,
                title=meta['title'],
                total_pages=doc_data['total_pages'],
                has_text=doc_data['has_text'],
                outline=doc_data['outline'],
                outline_source=doc_data['outline_source'],
                outline_note=doc_data['outline_note'],
                model_id=model_name,
                summary_version=summary.SUMMARY_VERSION,
                cached=True,
                summary=cached['summary'],
                coverage=cached['coverage'],
                updated_at=cached['updated_at'],
            )

    if not doc_data['has_text']:
        raise ValueError('当前 PDF 未检测到可提取文本（可能是纯图片扫描件），请先做 OCR 后再生成总结。')
    if not model_available:
        raise RuntimeError(model_error or '缺少本地大模型文件，请检查 PaperSpace/翻译模型 文件夹。')

    cancel_ev = summary.register_job(job_id, key) if job_id else None

    def is_cancelled():
        return bool(cancelled() or (cancel_ev is not None and cancel_ev.is_set()))

    def on_progress(stage, pct, msg):
        if job_id:
            summary.update_job(job_id, stage, pct, msg)

    try:
        gen = summary.generate_paper_summary(meta, doc_data, cancelled=is_cancelled, progress_cb=on_progress)
        if is_cancelled():
            raise TimeoutError('已取消生成总结')
        if job_id:
            summary.update_job(job_id, 'saving', 96, '正在保存到本机缓存…')
        with _write_db() as db:
            updated_at = summary.save_cached_summary(
                db, key, model_name, summary.SUMMARY_VERSION,
                gen['summary'], gen['coverage'], doc_data['outline'],
            )
        _bump_reading_results_epoch()
        if job_id:
            summary.finish_job(job_id, 'done', 100, '总结已生成并缓存到本机')
        return dict(
            sha256=key,
            title=meta['title'],
            total_pages=doc_data['total_pages'],
            has_text=doc_data['has_text'],
            outline=doc_data['outline'],
            outline_source=doc_data['outline_source'],
            outline_note=doc_data['outline_note'],
            model_id=model_name,
            summary_version=summary.SUMMARY_VERSION,
            cached=False,
            summary=gen['summary'],
            coverage=gen['coverage'],
            updated_at=updated_at,
        )
    except TimeoutError as exc:
        if job_id:
            summary.finish_job(job_id, 'cancelled', 0, str(exc))
        raise
    except Exception as exc:
        if job_id:
            summary.finish_job(job_id, 'error', 0, str(exc))
        raise


def cancel_summary_job(key, payload):
    if not SHA256.fullmatch(key):
        raise ValueError('无效的文档标识')
    if not isinstance(payload, dict) or set(payload) != {'job_id'}:
        raise ValueError('取消任务参数无效')
    job_id = payload.get('job_id')
    if not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id):
        raise ValueError('任务标识格式无效')
    cancelled = summary.cancel_job(job_id, key)
    return dict(cancelled=cancelled, job_id=job_id)


def export_summary_md(key):
    meta, pdf_path = _resolve_paper_pdf(key)
    doc_data = summary.extract_document_structure(pdf_path, key, meta.get('title') or '')
    model_name, _, _ = _summary_model_info()
    with closing(_read_db()) as db:
        cached = summary.get_cached_summary(db, key, model_name, summary.SUMMARY_VERSION)
    md_text = summary.export_summary_markdown(meta, doc_data, cached, model_name)
    stem = safe(meta.get('title') or meta.get('original_name') or 'paper') or 'paper'
    filename = f'{stem}-AI总结与大纲.md'
    return filename, md_text.encode('utf-8')


def answer_paper_qa(key, payload, cancelled=lambda: False):
    if not isinstance(key, str) or not SHA256.fullmatch(key):
        raise LookupError('未找到论文')
    question, history = paper_qa.validate_qa_payload(payload)
    meta, pdf_path = _resolve_trusted_paper_pdf(key)
    title = (meta.get('title') or '').strip()
    fn = paper_qa.answer_paper_question
    try:
        params = inspect.signature(fn).parameters
        accepts_cancelled = 'cancelled' in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except (TypeError, ValueError):
        accepts_cancelled = False
    if accepts_cancelled:
        return fn(pdf_path, key, title, question, history, cancelled=cancelled)
    return fn(pdf_path, key, title, question, history)


def _reading_export_caps():
    stage = READING_EXPORT_STAGE
    if type(stage) is not int or stage not in (1, 2, 3, 4):
        raise RuntimeError('阅读成果导出版本配置无效')
    if stage == 1:
        return dict(
            sections=READING_EXPORT_STAGE1_SECTIONS,
            formats=['md'],
            destinations=['download'],
            links=False,
        )
    if stage == 2:
        return dict(
            sections=READING_EXPORT_ALL_SECTIONS,
            formats=['md'],
            destinations=['download'],
            links=False,
        )
    if stage == 3:
        return dict(
            sections=READING_EXPORT_ALL_SECTIONS,
            formats=['md', 'docx'],
            destinations=['download'],
            links=False,
        )
    return dict(
        sections=READING_EXPORT_ALL_SECTIONS,
        formats=['md', 'docx'],
        destinations=['download', 'archive'],
        links=True,
    )


def _get_reading_data_module():
    mod = reading_data
    if mod is None:
        mod = sys.modules.get('reading_data')
    if mod is None:
        try:
            import reading_data as mod
        except ImportError as exc:
            raise RuntimeError('阅读成果数据采集模块未就绪') from exc
    if not callable(getattr(mod, 'collect', None)):
        raise RuntimeError('阅读成果数据采集模块接口无效')
    return mod


def _get_reading_format_module():
    mod = reading_format
    if mod is None:
        mod = sys.modules.get('reading_format')
    if mod is None:
        try:
            import reading_format as mod
        except ImportError as exc:
            raise RuntimeError('阅读成果格式渲染模块未就绪') from exc
    if not callable(getattr(mod, 'render', None)):
        raise RuntimeError('阅读成果格式渲染模块接口无效')
    return mod


def _lookup_paper_for_export(key):
    if not isinstance(key, str) or not SHA256.fullmatch(key):
        raise LookupError('未找到论文')
    with closing(_read_db()) as db:
        row = db.execute(
            'SELECT title, path, original_name FROM papers WHERE sha256=?',
            (key,),
        ).fetchone()
    if not row:
        raise LookupError('未找到论文')
    return dict(row)


def _collect_reading_report(key):
    mod = _get_reading_data_module()
    report = mod.collect(sys.modules[__name__], key)
    if not isinstance(report, dict):
        raise RuntimeError('阅读成果数据格式异常')
    sections = report.get('sections')
    if not isinstance(sections, dict):
        raise RuntimeError('阅读成果区块数据格式异常')
    return report


def _section_has_content(sections_map, section_id):
    blocks = sections_map.get(section_id)
    return isinstance(blocks, list) and len(blocks) > 0


def _non_negative_int(value):
    return value if type(value) is int and value >= 0 else 0


def get_reading_export_state(key):
    _lookup_paper_for_export(key)
    caps = _reading_export_caps()
    report = _collect_reading_report(key)
    sections_map = report['sections']
    available = {
        sec: _section_has_content(sections_map, sec)
        for sec in caps['sections']
    }
    raw_counts = report.get('counts')
    if not isinstance(raw_counts, dict):
        raw_counts = {}
    counts = {
        'annotations': _non_negative_int(raw_counts.get('annotations', 0)),
        'bilingual': _non_negative_int(raw_counts.get('bilingual', 0)),
    }
    return {
        'available': available,
        'counts': counts,
        'formats': list(caps['formats']),
        'destinations': list(caps['destinations']),
        'links': bool(caps['links']),
    }


def _validate_reading_export_payload(payload, caps):
    if not isinstance(payload, dict):
        raise ValueError('导出参数必须为 JSON 对象')
    if not set(payload).issubset(READING_EXPORT_FIELDS):
        raise ValueError('导出参数包含不支持的字段')
    for required in ('sections', 'format', 'destination'):
        if required not in payload:
            raise ValueError('导出参数缺少必要字段')

    raw_sections = payload['sections']
    if type(raw_sections) is not list or not raw_sections:
        raise ValueError('请至少选择一个导出区块')
    if len(raw_sections) > len(READING_EXPORT_ALL_SECTIONS):
        raise ValueError('导出区块参数无效')
    seen = set()
    for sec in raw_sections:
        if type(sec) is not str:
            raise ValueError('导出区块标识必须为字符串')
        if sec in seen:
            raise ValueError('导出区块不能重复')
        if sec not in READING_EXPORT_ALL_SECTIONS:
            raise ValueError('包含不支持的导出区块')
        if sec not in caps['sections']:
            raise ValueError('当前版本暂不支持导出所选区块')
        seen.add(sec)

    fmt = payload['format']
    if type(fmt) is not str or fmt not in READING_EXPORT_FORMATS:
        raise ValueError('不支持的导出格式')
    if fmt not in caps['formats']:
        raise ValueError('当前版本暂不支持该导出格式')

    destination = payload['destination']
    if type(destination) is not str or destination not in READING_EXPORT_DESTINATIONS:
        raise ValueError('不支持的导出目标')
    if destination not in caps['destinations']:
        raise ValueError('当前版本暂不支持保存到论文目录')

    if 'policy' in payload:
        policy = payload['policy']
        if type(policy) is not str or policy not in READING_EXPORT_POLICIES:
            raise ValueError('不支持的文件重名处理方式')
    elif destination == 'archive':
        raise ValueError('缺少文件重名处理方式')
    else:
        policy = 'version'

    return seen, fmt, destination, policy


def export_reading_result(key, payload):
    if not isinstance(key, str) or not SHA256.fullmatch(key):
        raise LookupError('未找到论文')
    caps = _reading_export_caps()
    selected, fmt, destination, policy = _validate_reading_export_payload(payload, caps)
    paper = _lookup_paper_for_export(key)

    if destination == 'archive':
        # Validate archive root and symlink/junction safety before rendering.
        reading_files.resolve_archive_dir(lib.home, paper['path'], create=False)

    # Always re-collect fresh data to prevent empty downloads or stale archives.
    report = _collect_reading_report(key)
    sections_map = report['sections']
    ordered_sections = [
        sec for sec in caps['sections']
        if sec in selected and _section_has_content(sections_map, sec)
    ]
    if not ordered_sections:
        raise ValueError('所选区块当前暂无可导出内容，请刷新后重新选择')

    base_url = f'http://{HOST}/reader/{key}' if caps['links'] else ''
    fmt_mod = _get_reading_format_module()
    data = fmt_mod.render(report, ordered_sections, fmt, base_url)
    if isinstance(data, bytearray):
        data = bytes(data)
    if not isinstance(data, bytes) or not data or (fmt == 'md' and not data.strip()):
        raise ValueError('当前没有可导出的内容')

    report_title = report.get('title') if isinstance(report.get('title'), str) else ''
    title = (
        report_title.strip()
        or (paper.get('title') or '').strip()
        or Path(paper.get('original_name') or '').stem
        or '论文'
    )

    if destination == 'download':
        filename = reading_files.build_filename(title, fmt)
        return dict(
            destination='download',
            format=fmt,
            filename=filename,
            content_type=READING_EXPORT_CONTENT_TYPES[fmt],
            data=data,
        )

    saved_filename = reading_files.save_archive(
        lib.home, paper['path'], title, fmt, data, policy
    )
    return dict(
        destination='archive',
        filename=saved_filename,
        folder=reading_files.ARCHIVE_FOLDER,
    )


def _get_reading_batch_module():
    mod = reading_batch
    if mod is None:
        mod = sys.modules.get('reading_batch')
    if mod is None:
        try:
            import reading_batch as mod
        except ImportError as exc:
            raise RuntimeError('批量阅读成果导出模块未就绪') from exc
    if not callable(getattr(mod, 'export_batch', None)):
        raise RuntimeError('批量阅读成果导出模块接口无效')
    return mod


def export_reading_batch(payload):
    mod = _get_reading_batch_module()
    return mod.export_batch(sys.modules[__name__], payload)


def get_watch_state():
    return lib.get_watch_status()


def update_watch_config(payload):
    if not isinstance(payload, dict):
        raise ValueError('自动导入设置必须为 JSON 对象')
    if not set(payload).issubset(WATCH_CONFIG_FIELDS) or 'enabled' not in payload:
        raise ValueError('自动导入设置参数无效')
    enabled = payload['enabled']
    if type(enabled) is not bool:
        raise ValueError('启用开关必须为布尔值')
    raw_path = payload.get('path', '')
    if raw_path is None:
        raw_path = ''
    if not isinstance(raw_path, str):
        raise ValueError('目录路径必须为文本')
    status = lib.configure_watch(enabled, raw_path)
    if enabled:
        wake.set()
    return status


def run_watch_scan_once():
    try:
        return lib.watch_scan()
    except Exception as exc:
        return {'enabled': False, 'queued': 0, 'skipped': 0, 'pending': 0, 'error': str(exc)}


def _resolve_glossary_path():
    try:
        mod = sys.modules.get('translation')
        if mod is None:
            import translation as mod
        return getattr(mod, 'GLOSSARY', None)
    except Exception:
        return None


def _init_backup_manager(root):
    global _backup_mgr
    target_root = Path(root).resolve()
    with _backup_mgr_lock:
        _backup_mgr = backup_local.BackupManager(
            target_root,
            glossary_getter=_resolve_glossary_path,
        )
        return _backup_mgr


def _get_backup_manager():
    global _backup_mgr
    cur_lib = globals().get('lib')
    with _backup_mgr_lock:
        if cur_lib is not None:
            target_root = Path(cur_lib.root).resolve()
            if _backup_mgr is None or _backup_mgr.root != target_root:
                _backup_mgr = backup_local.BackupManager(
                    target_root,
                    glossary_getter=_resolve_glossary_path,
                )
        elif _backup_mgr is None:
            _backup_mgr = backup_local.BackupManager(
                Path(ROOT).resolve(),
                glossary_getter=_resolve_glossary_path,
            )
        return _backup_mgr


def get_backup_state():
    return _get_backup_manager().get_status()


def get_backup_summary():
    try:
        return _get_backup_manager().get_summary()
    except Exception as exc:
        return {
            'schedule': 'off',
            'schedule_label': '关闭',
            'state': 'error',
            'state_label': '备份状态异常',
            'running': False,
            'phase_message': '',
            'last_success_at': '',
            'last_error': str(exc),
            'next_due_at': '',
            'backup_count': 0,
            'total_backup_bytes': 0,
        }


def handle_backup_action(payload):
    if not isinstance(payload, dict):
        raise ValueError('备份请求参数必须为 JSON 对象')
    action = payload.get('action')
    if type(action) is not str or action not in BACKUP_ACTIONS:
        raise ValueError('不支持的备份操作')
    mgr = _get_backup_manager()
    if action == 'now':
        if set(payload) != {'action'}:
            raise ValueError('备份目录固定为本机「本地备份」，不支持指定外部路径或多余参数')
        return mgr.start_backup(trigger='manual', background=True)
    if action == 'settings':
        if set(payload) != {'action', 'schedule'}:
            raise ValueError('备份设置仅支持 schedule 参数，不允许指定外部路径或多余参数')
        status = mgr.update_settings(payload['schedule'])
        if status.get('schedule') != 'off':
            wake.set()
        return status
    if set(payload) != {'action'}:
        raise ValueError('打开备份目录仅支持固定「本地备份」目录，不允许指定外部路径或多余参数')
    return mgr.open_backup_dir()


def run_backup_check_once(startup=False):
    try:
        return _get_backup_manager().check_due(startup=startup)
    except Exception:
        return False


def _init_restore_manager(root):
    global _restore_mgr
    target_root = Path(root).resolve()
    with _restore_mgr_lock:
        _restore_mgr = restore_local.RestoreManager(target_root)
        return _restore_mgr


def _get_restore_manager():
    global _restore_mgr
    cur_lib = globals().get('lib')
    with _restore_mgr_lock:
        if cur_lib is not None:
            target_root = Path(cur_lib.root).resolve()
            if _restore_mgr is None or _restore_mgr.root != target_root:
                _restore_mgr = restore_local.RestoreManager(target_root)
        elif _restore_mgr is None:
            _restore_mgr = restore_local.RestoreManager(Path(ROOT).resolve())
        return _restore_mgr


def get_restore_state():
    return _get_restore_manager().get_status()


def handle_restore_action(payload):
    if not isinstance(payload, dict):
        raise ValueError('恢复请求参数必须为 JSON 对象')
    action = payload.get('action')
    if type(action) is not str or action not in RESTORE_ACTIONS:
        raise ValueError('不支持的校验或恢复操作')
    mgr = _get_restore_manager()
    if action == 'verify':
        if set(payload) != {'action', 'filename'}:
            raise ValueError('备份校验仅支持 filename 参数，不允许指定外部路径或多余参数')
        return mgr.start_verify(payload['filename'], background=True)
    if action == 'restore':
        keys = set(payload)
        if keys not in ({'action', 'filename'}, {'action', 'filename', 'confirm'}):
            raise ValueError('备份恢复仅支持 filename 参数，不允许指定外部路径或多余参数')
        if 'confirm' in payload and payload['confirm'] is not True:
            raise ValueError('请先确认恢复到全新副本目录后再继续')
        return mgr.start_restore(payload['filename'], background=True)
    keys = set(payload)
    if keys not in ({'action'}, {'action', 'dir_name'}):
        raise ValueError('打开恢复目录不允许指定外部路径或多余参数')
    return mgr.open_restore_dir(payload.get('dir_name'))


def _init_cloud_manager(root):
    global _cloud_mgr
    target_root = Path(root).resolve()
    with _cloud_mgr_lock:
        _cloud_mgr = cloud_dav.CloudDavManager(target_root)
        return _cloud_mgr


def _get_cloud_manager():
    global _cloud_mgr
    cur_lib = globals().get('lib')
    with _cloud_mgr_lock:
        if cur_lib is not None:
            target_root = Path(cur_lib.root).resolve()
            if _cloud_mgr is None or _cloud_mgr.root != target_root:
                _cloud_mgr = cloud_dav.CloudDavManager(target_root)
        elif _cloud_mgr is None:
            _cloud_mgr = cloud_dav.CloudDavManager(Path(ROOT).resolve())
        return _cloud_mgr


def get_cloud_state():
    return _get_cloud_manager().get_status()


def handle_cloud_action(payload):
    if not isinstance(payload, dict):
        raise ValueError('坚果云请求参数必须为 JSON 对象')
    action = payload.get('action')
    if type(action) is not str or action not in CLOUD_ACTIONS:
        raise ValueError('不支持的坚果云操作')
    mgr = _get_cloud_manager()
    if action == 'test':
        if set(payload) != {'action', 'username', 'password'}:
            raise ValueError('连接测试仅支持 username 与 password 参数，不允许指定目标地址或多余参数')
        return mgr.start_test(payload['username'], payload['password'], background=True)
    if action == 'list':
        if set(payload) != {'action', 'username', 'password'}:
            raise ValueError('获取云端列表仅支持 username 与 password 参数，不允许指定目标地址或多余参数')
        return mgr.start_list(payload['username'], payload['password'], background=True)
    if action == 'download':
        if set(payload) != {'action', 'filename', 'username', 'password', 'confirm'}:
            raise ValueError('云端下载仅支持 filename、username、password、confirm 参数，不允许指定目标地址或多余参数')
        if payload['confirm'] is not True:
            raise ValueError('请先明确确认下载该云端备份到本地备份目录后再继续')
        return mgr.start_download(
            payload['filename'],
            payload['username'],
            payload['password'],
            confirm=True,
            background=True,
        )
    if set(payload) != {'action', 'filename', 'username', 'password', 'confirm'}:
        raise ValueError('云端上传仅支持 filename、username、password、confirm 参数，不允许指定目标地址或多余参数')
    if payload['confirm'] is not True:
        raise ValueError('请先明确确认备份包包含原文与私人笔记且未加密后再上传')
    return mgr.start_upload(
        payload['filename'],
        payload['username'],
        payload['password'],
        confirm=True,
        background=True,
    )


def _ascii_pdf_fallback(filename, key=''):
    stem = Path(str(filename or '')).stem
    ascii_stem = re.sub(r'[^A-Za-z0-9._ -]+', ' ', stem)
    ascii_stem = re.sub(r'\s+', ' ', ascii_stem).strip(' .-_')[:70].rstrip(' .-_')
    if not ascii_stem or re.match(r'^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)', ascii_stem, re.IGNORECASE):
        short = re.sub(r'[^0-9a-f]', '', str(key or '').lower())[:8]
        ascii_stem = f'paper-{short}' if short else 'paper'
    return ascii_stem + '.pdf'


class Handler(BaseHTTPRequestHandler):
    def stream_pdf(self, path, download_filename=None, key=''):
        # PDF.js can fetch the cross-reference table and individual pages directly.
        with path.open('rb') as f:
            size = os.fstat(f.fileno()).st_size
            if download_filename is not None:
                fallback = _ascii_pdf_fallback(download_filename, key)
                self.send_response(200)
                self.send_header('Content-Type', 'application/pdf')
                self.send_header(
                    'Content-Disposition',
                    f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(download_filename, safe='')}",
                )
                self.send_header('Cache-Control', 'private, no-store')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('X-Frame-Options', 'DENY')
                self.send_header('Content-Length', str(size))
                self.end_headers()
                remaining = size
                try:
                    while remaining > 0:
                        chunk = f.read(min(remaining, 256 * 1024))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass
                return
            start, end = 0, size - 1
            match = re.fullmatch(r'bytes=(\d{0,18})-(\d{0,18})', self.headers.get('Range', ''))
            partial = match and any(match.groups())
            if partial:
                left, right = match.groups()
                if left:
                    start = int(left)
                    if right:
                        end = min(end, int(right))
                else:
                    start = max(0, size - int(right))
                if start > end:
                    self.send_response(416)
                    self.send_header('Content-Range', f'bytes */{size}')
                    self.end_headers()
                    return
            self.send_response(206 if partial else 200)
            if partial:
                self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
            self.send_header('Accept-Ranges', 'bytes')
            self.send_header('Content-Type', 'application/pdf')
            self.send_header('Cache-Control', 'private, no-store')
            remaining = end - start + 1
            self.send_header('Content-Length', str(remaining))
            self.end_headers()
            f.seek(start)
            try:
                while remaining:
                    chunk = f.read(min(remaining, 256 * 1024))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

    def reply(self, data, kind='application/json', status=200):
        if not isinstance(data, bytes):
            data = json.dumps(data).encode()
        try:
            self.send_response(status)
            self.send_header('Content-Type', kind)
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('X-Frame-Options', 'DENY')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def translation_cancelled(self):
        if stop.is_set():
            return True
        try:
            conn = self.connection
            return bool(select.select([conn], [], [], 0)[0]) and not conn.recv(1, socket.MSG_PEEK)
        except (OSError, ValueError):
            return True

    def check_write_auth(self):
        return (self.headers.get('Host') == HOST
                and self.headers.get('X-Key') == TOKEN
                and self.headers.get('Origin') == URL)

    def read_json_body(self, max_size):
        raw_size = self.headers.get('Content-Length')
        if not raw_size or not raw_size.isdigit():
            raise ValueError('参数长度异常')
        size = int(raw_size)
        if not 0 < size <= max_size:
            raise ValueError('参数长度异常')
        try:
            payload = json.loads(self.rfile.read(size))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError('请求体不是有效的 JSON')
        if not isinstance(payload, dict):
            raise ValueError('请求体必须为 JSON 对象')
        return payload

    def handle_write_error(self, exc):
        if isinstance(exc, backup_local.BackupBusyError):
            self.reply(
                dict(
                    error=str(exc),
                    current=exc.current,
                    backup=exc.current,
                    started=False,
                    already_running=True,
                ),
                status=409,
            )
        elif isinstance(exc, backup_local.BackupError):
            self.reply(str(exc), status=exc.status)
        elif isinstance(exc, restore_local.RestoreBusyError):
            self.reply(
                dict(
                    error=str(exc),
                    current=exc.current,
                    restore=exc.current,
                    started=False,
                    already_running=True,
                ),
                status=409,
            )
        elif isinstance(exc, restore_local.RestoreError):
            self.reply(str(exc), status=exc.status)
        elif isinstance(exc, cloud_dav.CloudDavBusyError):
            self.reply(
                dict(
                    error=str(exc),
                    current=exc.current,
                    cloud=exc.current,
                    started=False,
                    already_running=True,
                ),
                status=409,
            )
        elif isinstance(exc, cloud_dav.CloudDavError):
            self.reply(str(exc), status=exc.status)
        elif isinstance(exc, paper_qa.PaperQAError):
            self.reply(dict(error=str(exc), code=exc.code), status=exc.status)
        elif isinstance(exc, (ConflictError, bilingual.GlossaryConflictError)):
            self.reply(dict(error=str(exc), current=exc.current), status=409)
        elif isinstance(exc, LookupError):
            self.reply(str(exc), status=404)
        elif isinstance(exc, ValueError):
            self.reply(str(exc), status=400)
        elif isinstance(exc, TimeoutError):
            self.reply(str(exc), status=504)
        elif isinstance(exc, RuntimeError):
            self.reply(str(exc), status=503)
        elif isinstance(exc, sqlite3.Error):
            self.reply('本地数据库暂时繁忙，请稍后重试', status=500)
        else:
            self.reply(str(exc), status=400)

    def _safe_export_message(self, exc, fallback):
        msg = str(exc).strip()
        if not msg or _PATH_LEAK.search(msg):
            return fallback
        return msg

    def handle_reading_export_error(self, exc):
        if isinstance(exc, reading_files.ReadingFileError):
            self.reply(self._safe_export_message(exc, '保存阅读成果失败，请稍后重试'), status=exc.status)
        elif isinstance(exc, LookupError):
            self.reply(self._safe_export_message(exc, '未找到论文'), status=404)
        elif isinstance(exc, ValueError):
            self.reply(self._safe_export_message(exc, '导出参数无效'), status=400)
        elif isinstance(exc, TimeoutError):
            self.reply(self._safe_export_message(exc, '阅读成果导出超时，请稍后重试'), status=504)
        elif isinstance(exc, RuntimeError):
            self.reply(self._safe_export_message(exc, '阅读成果导出服务暂不可用，请稍后重试'), status=503)
        elif isinstance(exc, sqlite3.Error):
            self.reply('本地数据库暂时繁忙，请稍后重试', status=500)
        elif isinstance(exc, OSError):
            self.reply('本地文件读写失败，请检查文件权限或占用情况后重试', status=500)
        else:
            self.reply('导出阅读成果失败，请稍后重试', status=500)

    def do_GET(self):
        if self.headers.get('Host') != HOST:
            return self.send_error(403)
        parsed = urlsplit(self.path)
        route_path = parsed.path
        if route_path == '/watch':
            try:
                return self.reply(get_watch_state())
            except Exception as e:
                return self.handle_write_error(e)
        if route_path == '/backup':
            origin = self.headers.get('Origin')
            xkey = self.headers.get('X-Key')
            if (origin is not None and origin != URL) or (xkey is not None and xkey != TOKEN):
                return self.send_error(403)
            try:
                return self.reply(get_backup_state())
            except Exception as e:
                return self.handle_write_error(e)
        if route_path == '/restore':
            origin = self.headers.get('Origin')
            xkey = self.headers.get('X-Key')
            if (origin is not None and origin != URL) or (xkey is not None and xkey != TOKEN):
                return self.send_error(403)
            try:
                return self.reply(get_restore_state())
            except Exception as e:
                return self.handle_write_error(e)
        if route_path == '/cloud':
            origin = self.headers.get('Origin')
            xkey = self.headers.get('X-Key')
            if (origin is not None and origin != URL) or xkey != TOKEN:
                return self.send_error(403)
            if parsed.query:
                return self.reply('不支持多余查询参数', status=400)
            try:
                return self.reply(get_cloud_state())
            except Exception as e:
                return self.handle_write_error(e)
        if route_path == '/reading-search':
            try:
                params = parse_qs(parsed.query, keep_blank_values=True)
                q_vals = params.get('q')
                if q_vals is not None and len(q_vals) > 1:
                    raise ValueError('搜索参数无效')
                raw_q = q_vals[0] if q_vals else ''
                return self.reply(search_reading_results(raw_q))
            except Exception as e:
                return self.handle_write_error(e)
        if route_path.startswith('/metadata-fill/'):
            key = route_path[len('/metadata-fill/'):]
            if not SHA256.fullmatch(key):
                return self.reply('未找到论文', status=404)
            try:
                return self.reply(preview_metadata_fill(key))
            except Exception as e:
                return self.handle_write_error(e)
        if route_path.startswith('/topic-suggestions/'):
            key = route_path[len('/topic-suggestions/'):]
            if not SHA256.fullmatch(key):
                return self.reply('未找到论文', status=404)
            try:
                return self.reply(suggest_topics(key))
            except Exception as e:
                return self.handle_write_error(e)
        if route_path.startswith('/reading-export/'):
            key = route_path[len('/reading-export/'):]
            if not SHA256.fullmatch(key):
                return self.reply('未找到论文', status=404)
            try:
                return self.reply(get_reading_export_state(key))
            except Exception as e:
                return self.handle_reading_export_error(e)
        if route_path == '/glossary':
            try:
                return self.reply(bilingual.list_glossary())
            except Exception as e:
                return self.handle_write_error(e)
        if re.fullmatch('/imported-summary/[0-9a-f]{64}', route_path):
            try:
                return self.reply(imported_summary(route_path.rsplit('/', 1)[1]))
            except Exception as e:
                return self.handle_write_error(e)
        if re.fullmatch('/animation/[0-9a-f]{64}', route_path):
            try:
                return self.reply(get_animation_state(route_path[11:]))
            except Exception as e:
                return self.handle_write_error(e)
        if re.fullmatch('/summary/[0-9a-f]{64}', route_path):
            try:
                return self.reply(get_summary_state(route_path[9:]))
            except Exception as e:
                return self.handle_write_error(e)
        if re.fullmatch('/summary/[0-9a-f]{64}/progress', route_path):
            try:
                job_id = (parse_qs(parsed.query).get('job_id') or [''])[0]
                if not JOB_ID.fullmatch(job_id):
                    raise ValueError('任务标识格式无效')
                info = summary.get_job_progress(job_id, route_path[9:-9])
                return self.reply(info or dict(job_id=job_id, running=False, stage='unknown', progress=0, message=''))
            except Exception as e:
                return self.handle_write_error(e)
        if re.fullmatch('/summary/[0-9a-f]{64}/export', route_path):
            try:
                filename, data = export_summary_md(route_path[9:-7])
                self.send_response(200)
                self.send_header('Content-Type', 'text/markdown; charset=utf-8')
                self.send_header('Content-Disposition', f"attachment; filename=\"summary.md\"; filename*=UTF-8''{quote(filename)}")
                self.send_header('Cache-Control', 'no-store')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('X-Frame-Options', 'DENY')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return
            except Exception as e:
                return self.handle_write_error(e)
        if re.fullmatch('/bilingual/[0-9a-f]{64}', route_path):
            try:
                mode = (parse_qs(parsed.query).get('mode') or ['context'])[0]
                return self.reply(get_bilingual_state(route_path[11:], mode))
            except Exception as e:
                return self.handle_write_error(e)
        if re.fullmatch('/bilingual/[0-9a-f]{64}/export', route_path):
            try:
                mode = (parse_qs(parsed.query).get('mode') or ['context'])[0]
                filename, data = export_bilingual_md(route_path[11:-7], mode)
                self.send_response(200)
                self.send_header('Content-Type', 'text/markdown; charset=utf-8')
                self.send_header('Content-Disposition', f"attachment; filename=\"bilingual.md\"; filename*=UTF-8''{quote(filename)}")
                self.send_header('Cache-Control', 'no-store')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('X-Frame-Options', 'DENY')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return
            except Exception as e:
                return self.handle_write_error(e)
        if self.path == '/':
            return self.reply(Path(__file__).with_name('index.html').read_bytes().replace(b'__TOKEN__', TOKEN.encode()), 'text/html; charset=utf-8')
        if re.fullmatch('/reader/[0-9a-f]{64}', self.path):
            return self.reply((READER / 'reader.html').read_bytes().replace(b'__TOKEN__', TOKEN.encode()), 'text/html; charset=utf-8')
        if self.path.startswith('/assets/'):
            asset = (READER / unquote(self.path[8:])).resolve()
            if asset.is_relative_to(READER) and asset.suffix in TYPES and asset.is_file():
                return self.reply(asset.read_bytes(), TYPES[asset.suffix])
            return self.send_error(404)
        if re.fullmatch('/document/[0-9a-f]{64}', self.path):
            key = self.path[10:]
            with closing(sqlite3.connect(lib.local / 'library.db')) as db:
                db.row_factory = sqlite3.Row
                row = db.execute("""SELECT title,author,coalesce(journal,'') AS journal,year,doi,pages,original_name,outline
                                    FROM papers WHERE sha256=?""", (key,)).fetchone()
                pos = db.execute("""SELECT page,offset,updated_at
                                    FROM reading_positions WHERE sha256=?""", (key,)).fetchone() if row else None
            if row:
                return self.reply(dict(row) | {'outline': json.loads(row['outline']),
                                               'position': dict(pos) if pos else None})
            return self.send_error(404)
        if re.fullmatch('/position/[0-9a-f]{64}', self.path):
            try:
                return self.reply(get_position(self.path[10:]))
            except LookupError:
                return self.send_error(404)
            except sqlite3.Error:
                return self.reply('本地数据库暂时繁忙，请稍后重试', status=500)
        if re.fullmatch('/annotations/[0-9a-f]{64}', self.path):
            try:
                return self.reply(get_reader_bundle(self.path[13:]))
            except LookupError:
                return self.send_error(404)
            except sqlite3.Error:
                return self.reply('本地数据库暂时繁忙，请稍后重试', status=500)
        if re.fullmatch('/notes/[0-9a-f]{64}', self.path):
            try:
                return self.reply(get_paper_note(self.path[7:]))
            except LookupError:
                return self.send_error(404)
            except sqlite3.Error:
                return self.reply('本地数据库暂时繁忙，请稍后重试', status=500)
        if self.path == '/research':
            return self.reply(Path(__file__).with_name('research.html').read_bytes().replace(b'__TOKEN__',TOKEN.encode()),'text/html; charset=utf-8')
        if self.path == '/research-data':
            return self.reply(research_maps())
        if self.path == '/state':
            rows, results_ver = _catalog_with_version()
            return self.reply(dict(rows=rows, waiting=len(list((lib.home / DIRS[0]).glob('*.pdf'))),
                                   duplicates=len(list((lib.home / DIRS[3]).glob('*.pdf'))),
                                   error=lib.error, results_version=results_ver,
                                   watch=lib.get_watch_summary(),
                                   backup=get_backup_summary()))
        if re.fullmatch('/cover/[0-9a-f]{64}', self.path):
            cover = lib.covers / (self.path[7:] + '.jpg')
            if cover.is_file():
                return self.reply(cover.read_bytes(), 'image/jpeg')
        if self.path.startswith('/outline/'):
            with closing(sqlite3.connect(lib.local / 'library.db')) as db:
                row = db.execute('SELECT outline FROM papers WHERE sha256=?', (self.path[9:],)).fetchone()
            if row:
                return self.reply(json.loads(row[0]))
        if re.fullmatch('/pdf/[0-9a-f]{64}/download', route_path):
            key = route_path[5:-9]
            try:
                meta, pdf_path = _resolve_trusted_paper_pdf(key)
                filename = build_paper_pdf_filename(meta, key)
                return self.stream_pdf(pdf_path, download_filename=filename, key=key)
            except Exception as e:
                return self.handle_write_error(e)
        if self.path.startswith('/pdf/'):
            with sqlite3.connect(lib.local / 'library.db') as db:
                row = db.execute('SELECT path FROM papers WHERE sha256=?', (self.path[5:],)).fetchone()
            db.close()
            if row:
                p = (lib.home / row[0]).resolve()
                if p.is_relative_to(lib.home.resolve()) and p.is_file() and p.suffix == '.pdf':
                    return self.stream_pdf(p)
        self.send_error(404)

    def do_POST(self):
        if not self.check_write_auth():
            return self.send_error(403)
        try:
            if self.path == '/research-data':
                return self.reply(research_maps(self.read_json_body(32*1024*1024)))
            if self.path.startswith('/preference/'):
                size = int(self.headers['Content-Length'])
                if not 0 < size <= 16384:
                    raise ValueError('参数长度异常')
                save_preference(self.path[12:], json.loads(self.rfile.read(size)))
            elif self.path.startswith('/position/'):
                payload = self.read_json_body(4096)
                result = save_position(self.path[10:], payload)
                return self.reply(result if result is not None else True)
            elif re.fullmatch('/imported-summary/[0-9a-f]{64}', self.path):
                payload = self.read_json_body(1024 * 1024)
                return self.reply(imported_summary(self.path.rsplit('/', 1)[1], payload))
            elif self.path == '/summary-file':
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= summary_files.MAX_FILE:
                    raise ValueError('请选择不超过 10 MB 的非空文档')
                content = summary_files.extract(self.rfile.read(size), self.headers.get('X-Format', ''))
                return self.reply(dict(content=_validate_text(content, '总结', MAX_NOTE_CHARS, allow_empty=False)))
            elif self.path.startswith('/notes/'):
                key = self.path[7:]
                if '/' in key:
                    return self.send_error(404)
                payload = self.read_json_body(MAX_NOTE_BODY)
                return self.reply(save_paper_note(key, payload))
            elif self.path.startswith('/annotations/'):
                parts = self.path[13:].split('/')
                if len(parts) == 1:
                    payload = self.read_json_body(MAX_ANNO_BODY)
                    return self.reply(create_annotation(parts[0], payload), status=201)
                if len(parts) == 2:
                    payload = self.read_json_body(MAX_ANNO_UPDATE_BODY)
                    return self.reply(update_annotation(parts[0], parts[1], payload))
                if len(parts) == 3 and parts[2] == 'delete':
                    payload = self.read_json_body(1024)
                    return self.reply(delete_annotation(parts[0], parts[1], payload))
                return self.send_error(404)
            elif self.path == '/glossary/add':
                payload = self.read_json_body(MAX_GLOSSARY_BODY)
                return self.reply(bilingual.add_glossary_term(payload), status=201)
            elif self.path == '/glossary/update':
                payload = self.read_json_body(MAX_GLOSSARY_BODY)
                return self.reply(bilingual.update_glossary_term(payload))
            elif self.path == '/glossary/delete':
                payload = self.read_json_body(MAX_GLOSSARY_BODY)
                return self.reply(bilingual.delete_glossary_term(payload))
            elif re.fullmatch('/bilingual/[0-9a-f]{64}/translate', self.path):
                key = self.path[11:-10]
                payload = self.read_json_body(MAX_BILINGUAL_BODY)
                return self.reply(translate_bilingual_paragraph(key, payload, self.translation_cancelled))
            elif re.fullmatch('/bilingual/[0-9a-f]{64}/clear', self.path):
                key = self.path[11:-6]
                payload = self.read_json_body(1024)
                return self.reply(clear_bilingual_cache(key, payload))
            elif re.fullmatch('/animation/[0-9a-f]{64}/generate', self.path):
                key = self.path[11:-9]
                return self.reply(generate_animation_for_paper(key, self.translation_cancelled))
            elif re.fullmatch('/animation/[0-9a-f]{64}/delete', self.path):
                key = self.path[11:-7]
                return self.reply(delete_animation_for_paper(key))
            elif re.fullmatch('/animation/[0-9a-f]{64}', self.path):
                key = self.path[11:]
                payload = self.read_json_body(32768)
                return self.reply(save_animation_for_paper(key, payload))
            elif re.fullmatch('/summary/[0-9a-f]{64}/generate', self.path):
                key = self.path[9:-9]
                payload = self.read_json_body(MAX_SUMMARY_BODY)
                return self.reply(generate_summary_for_paper(key, payload, self.translation_cancelled))
            elif re.fullmatch('/summary/[0-9a-f]{64}/cancel', self.path):
                key = self.path[9:-7]
                payload = self.read_json_body(1024)
                return self.reply(cancel_summary_job(key, payload))
            elif self.path == '/research-suggest':
                data = self.read_json_body(65536)
                keys, folders = data.get('keys'), data.get('folders',[])
                if (not isinstance(keys,list) or len(keys) not in (1,2)
                        or any(not isinstance(k,str) or not SHA256.fullmatch(k) for k in keys)
                        or len(set(keys))!=len(keys) or not isinstance(folders,list) or len(folders)>60
                        or any(not isinstance(t,str) or len(t)>100 for t in folders)):
                    raise ValueError('论文范围或目录无效')
                selected = []
                for key in keys:
                    meta, path = _resolve_trusted_paper_pdf(key)
                    selected.append((key,meta.get('title') or '未命名论文',path))
                examples=data.get('examples',[])
                if (not isinstance(examples,list) or len(examples)>6
                        or any(not isinstance(ex,list) or len(ex)!=2 or ex[0] not in folders
                               or not isinstance(ex[1],str) or len(ex[1])>100 for ex in examples)):
                    raise ValueError('目录示例无效')
                result = (paper_qa.suggest_folder(selected[0],folders,self.translation_cancelled,examples) if len(selected)==1
                          else paper_qa.suggest_relation(selected,self.translation_cancelled))
                return self.reply(dict(suggestion=result))
            elif self.path == '/group-qa':
                payload = self.read_json_body(paper_qa.MAX_QA_BODY)
                if not isinstance(payload, dict):
                    raise ValueError('请求格式无效')
                mode = payload.pop('mode','qa')
                if mode not in ('qa','review','gaps'):
                    raise ValueError('该操作不可用')
                keys = payload.pop('keys', None)
                if (not isinstance(keys,list) or not 2 <= len(keys) <= 5
                        or any(not isinstance(k,str) or not SHA256.fullmatch(k) for k in keys)
                        or len(set(keys)) != len(keys)):
                    raise ValueError('请选择 2 至 5 篇不同论文')
                question, history = paper_qa.validate_qa_payload(payload)
                selected = []
                for key in keys:
                    meta, path = _resolve_trusted_paper_pdf(key)
                    selected.append((key,meta.get('title') or '未命名论文',path))
                return self.reply(paper_qa.answer_group(selected, question, history, self.translation_cancelled, mode))
            elif self.path.startswith('/paper-qa/'):
                key = self.path[len('/paper-qa/'):]
                if not SHA256.fullmatch(key):
                    return self.reply('未找到论文', status=404)
                payload = self.read_json_body(paper_qa.MAX_QA_BODY)
                return self.reply(answer_paper_qa(key, payload, self.translation_cancelled))
            elif self.path == '/reading-batch':
                try:
                    payload = self.read_json_body(MAX_READING_BATCH_BODY)
                    result = export_reading_batch(payload)
                    stream = result['stream']
                    try:
                        filename = result['filename']
                        fallback_name = result.get('fallback_filename') or 'reading-batch.zip'
                        size = result['size']
                        self.send_response(200)
                        self.send_header('Content-Type', result['content_type'])
                        self.send_header(
                            'Content-Disposition',
                            f"attachment; filename=\"{fallback_name}\"; filename*=UTF-8''{quote(filename)}",
                        )
                        self.send_header('X-Batch-Exported', str(result['exported']))
                        self.send_header('X-Batch-Skipped', str(result['skipped']))
                        if result.get('mode'):
                            self.send_header('X-Batch-Mode', str(result['mode']))
                        self.send_header('Cache-Control', 'no-store')
                        self.send_header('X-Content-Type-Options', 'nosniff')
                        self.send_header('X-Frame-Options', 'DENY')
                        self.send_header('Content-Length', str(size))
                        self.end_headers()
                        remaining = size
                        while remaining > 0:
                            chunk = stream.read(min(remaining, 256 * 1024))
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            remaining -= len(chunk)
                        return
                    finally:
                        try:
                            stream.close()
                        except OSError:
                            pass
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    return
                except Exception as e:
                    return self.handle_reading_export_error(e)
            elif self.path.startswith('/metadata-fill/'):
                key = self.path[len('/metadata-fill/'):]
                if not SHA256.fullmatch(key):
                    return self.reply('未找到论文', status=404)
                payload = self.read_json_body(MAX_METADATA_FILL_BODY)
                return self.reply(apply_metadata_fill(key, payload))
            elif self.path.startswith('/reading-export/'):
                key = self.path[len('/reading-export/'):]
                if not SHA256.fullmatch(key):
                    return self.reply('未找到论文', status=404)
                try:
                    payload = self.read_json_body(MAX_READING_EXPORT_BODY)
                    result = export_reading_result(key, payload)
                    if result['destination'] == 'download':
                        filename = result['filename']
                        data = result['data']
                        ext = result['format']
                        self.send_response(200)
                        self.send_header('Content-Type', result['content_type'])
                        self.send_header(
                            'Content-Disposition',
                            f"attachment; filename=\"reading-export.{ext}\"; filename*=UTF-8''{quote(filename)}",
                        )
                        self.send_header('Cache-Control', 'no-store')
                        self.send_header('X-Content-Type-Options', 'nosniff')
                        self.send_header('X-Frame-Options', 'DENY')
                        self.send_header('Content-Length', str(len(data)))
                        self.end_headers()
                        self.wfile.write(data)
                        return
                    return self.reply(dict(filename=result['filename'], folder=result['folder']))
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    return
                except Exception as e:
                    return self.handle_reading_export_error(e)
            elif self.path == '/translate':
                try:
                    payload = self.read_json_body(MAX_TRANSLATE_BODY)
                    return self.reply(translate_text(payload, self.translation_cancelled))
                except ValueError as e:
                    return self.reply(str(e).strip() or '翻译参数无效', status=400)
                except TimeoutError as e:
                    return self.reply(str(e).strip() or '本机翻译超时，请缩短选中段落后重试', status=504)
                except RuntimeError as e:
                    return self.reply(str(e).strip() or '本机离线翻译服务暂不可用，请稍后重试', status=503)
                except Exception:
                    return self.reply('本机离线翻译出错，请稍后重试', status=500)
            elif self.path == '/watch':
                payload = self.read_json_body(MAX_WATCH_BODY)
                return self.reply(update_watch_config(payload))
            elif self.path == '/backup':
                payload = self.read_json_body(MAX_BACKUP_BODY)
                return self.reply(handle_backup_action(payload))
            elif self.path == '/restore':
                payload = self.read_json_body(MAX_RESTORE_BODY)
                return self.reply(handle_restore_action(payload))
            elif self.path == '/cloud':
                payload = self.read_json_body(MAX_CLOUD_BODY)
                return self.reply(handle_cloud_action(payload))
            elif self.path == '/import':
                size = int(self.headers['Content-Length'])
                name = unquote(self.headers['X-Name'])
                if not name.lower().endswith('.pdf') or not 0 < size <= 512*1024**2:
                    raise ValueError('请选择不超过 512 MB 的非空 PDF')
                stem = safe(Path(name).stem) or '论文'
                box = lib.home / DIRS[0]
                tmp = box / (secrets.token_hex(16) + '.part')
                try:
                    with tmp.open('xb') as out:
                        while size:
                            data = self.rfile.read(min(size, 1024**2))
                            if not data:
                                raise ValueError('传输中断')
                            out.write(data)
                            size -= len(data)
                    with tmp.open('rb') as f:
                        if b'%PDF-' not in f.read(1024):
                            raise ValueError('文件不是有效的 PDF')
                    with guard, lib.box_lock:
                        dest = box / (stem + '.pdf')
                        if dest.exists() or dest.is_reserved():
                            dest = box / (secrets.token_hex(5) + '-' + stem + '.pdf')
                        tmp.rename(dest)
                finally:
                    tmp.unlink(missing_ok=True)
                wake.set()
            elif self.path == '/scan':
                wake.set()
            elif self.path == '/stop':
                self.reply(True)
                stop.set()
                wake.set()
                return
            elif self.path.startswith('/folder/'):
                os.startfile(lib.home / DIRS[int(self.path[8:])])
            else:
                return self.send_error(404)
            self.reply(True)
        except Exception as e:
            self.handle_write_error(e)


def run(root=ROOT, launch=True):
    global lib
    local = root / '本机数据'
    with (local / 'scan.lock').open('a+b') as lock:
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            if launch:
                webbrowser.open(URL)
            return
        lib = Library(root)
        lib.error = ''
        backup_mgr = _init_backup_manager(lib.root)
        restore_mgr = _init_restore_manager(lib.root)
        cloud_mgr = _init_cloud_manager(lib.root)
        try:
            with ThreadingHTTPServer(('127.0.0.1',int(HOST.split(':')[1])), Handler) as server:
                Thread(target=server.serve_forever, daemon=True).start()
                backup_mgr.check_due(startup=True)
                if launch:
                    webbrowser.open(URL)
                last = 0
                while not stop.is_set():
                    wake.clear()
                    try:
                        backup_mgr.check_due(startup=False)
                        if time.monotonic()-last >= 2:
                            lib.error = ''
                            run_watch_scan_once()
                            lib.scan()
                            last = time.monotonic()
                    except Exception as e:
                        lib.error = str(e)
                    wake.wait(3)
                server.shutdown()
        finally:
            cloud_mgr.shutdown(timeout=120.0)
            restore_mgr.shutdown(timeout=120.0)
            backup_mgr.shutdown(timeout=120.0)
            lib.db.close()


if __name__ == '__main__':
    import traceback, ctypes
    try:
        (ROOT / '本机数据').mkdir(exist_ok=True)
        sys.stderr = sys.stdout = (ROOT / '本机数据' / '运行日志.txt').open('a', encoding='utf8')
        Handler.log_message = lambda *args: None
        run()
    except Exception as e:
        traceback.print_exc()
        ctypes.windll.user32.MessageBoxW(0, str(e), '论文库启动失败', 16)
