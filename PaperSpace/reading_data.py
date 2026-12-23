"""Collect structured, read-only reading outputs for a single paper in PaperSpace.

This module never writes to disk or SQLite and never loads or starts any local
translation/LLM model. It reuses existing helpers in ``web``, ``summary``, and
``bilingual`` and degrades gracefully when models, abstracts, text layers, or
optional caches are absent.
"""
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3

try:
    import pymupdf as pdf
except ImportError:  # pragma: no cover - optional only when PyMuPDF is unavailable
    pdf = None

SECTION_ORDER = (
    'meta',
    'abstract',
    'imported',
    'ai',
    'outline',
    'notes',
    'annotations',
    'bilingual',
)

_VALID_KINDS = frozenset({'p', 'h', 'quote', 'md', 'item'})

ANNO_COLOR_NAMES = {
    'yellow': '黄色',
    'green': '绿色',
    'blue': '蓝色',
    'pink': '粉色',
    'purple': '紫色',
}

_DEFAULT_TRIM_WS = (
    ' \t\n\r\x0b\x0c\x1c\x1d\x1e\x1f\x85\u00a0\u1680'
    '\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a'
    '\u2028\u2029\u202f\u205f\u3000'
)

_DEFAULT_CONTEXT_MODEL = 'Qwen3-4B-Instruct-2507-Q4_K_M.gguf'
_DEFAULT_FAST_MODEL = 'translate-en_zh-1_9.argosmodel'

_DOI_PREFIX_RE = re.compile(r'^(?:https?://(?:dx\.)?doi\.org/|doi\s*:\s*)', re.IGNORECASE)
_DOI_BODY_RE = re.compile(r'\b10\.\d{4,9}/[-._;()/:A-Z0-9]+', re.IGNORECASE)

_JOURNAL_META_KEYS = (
    'journal',
    'venue',
    'publication',
    'container_title',
    'journal_title',
    'booktitle',
    'source_title',
    'published_in',
    '期刊',
)

_JOURNAL_HINT_RE = re.compile(
    r'(?:'
    r'\b(?:journal|transactions|proceedings|letters|review|reviews|communications|'
    r'annals|archives|bulletin|magazine|symposium|conference|workshop|advances\s+in|'
    r'reports|nature|science|physical\s+review|applied\s+physics|acs\s+\w+|ieee\s+\w+|'
    r'acm\s+\w+|arxiv)\b|'
    r'[\u4e00-\u9fff]{2,20}(?:学报|期刊|杂志|通讯|快报|评论)|'
    r'《[^》]{2,40}》'
    r')',
    re.IGNORECASE,
)

_JOURNAL_REJECT_RE = re.compile(
    r'(?:@|https?://|\bdoi\s*:|copyright|all\s+rights\s+reserved|'
    r'^\s*page\s+\d+|^\s*\d+\s*$|^\s*abstract\b|^\s*摘要)',
    re.IGNORECASE,
)

_JOURNAL_TAIL_RE = re.compile(
    r'(?:[,;|\-–—·•\s]+(?:'
    r'(?:vol\.?|volume|no\.?|issue|pp?\.?)\s*\d.*|'
    r'第\s*\d+\s*[卷期].*|'
    r'(?:19|20)\d{2}\s*年.*|'
    r'(?:19|20)\d{2}\b(?:\s*[,;|\-–—·•()]*\s*(?:vol\.?|no\.?|pp?\.?|\d+).*|$)|'
    r'issn\b.*|'
    r'e-?issn\b.*|'
    r'doi\s*:.*'
    r'))$',
    re.IGNORECASE,
)

_JOURNAL_PREFIX_RE = re.compile(
    r'^(?:published\s+in|appears\s+in|accepted\s+(?:at|in|by)|in\s+proceedings\s+of|journal\s*[:：]|期刊\s*[:：])\s*',
    re.IGNORECASE,
)

# Strict Abstract / 摘要 patterns (avoid matching ordinary sentences containing "abstract")
_ABSTRACT_HEADING_RE = re.compile(
    r'^(?:'
    r'(?:\d+\.?\s+)?(?:a\s*b\s*s\s*t\s*r\s*a\s*c\s*t|摘\s*要|内\s*容\s*摘\s*要|中\s*文\s*摘\s*要|英\s*文\s*摘\s*要)|'
    r'[【\[]\s*(?:abstract|摘\s*要|内容摘要|中文摘要|英文摘要)\s*[】\]]'
    r')\s*[:：.—\-–]?$',
    re.IGNORECASE,
)

_ABSTRACT_INLINE_RE = re.compile(
    r'^(?:'
    r'(?:ABSTRACT|Abstract|A\s*B\s*S\s*T\s*R\s*A\s*C\s*T|a\s*b\s*s\s*t\s*r\s*a\s*c\s*t)\s*[:：.—\-–]+\s*|'
    r'(?:ABSTRACT|A\s+B\s+S\s+T\s+R\s+A\s+C\s+T)\s+(?=[A-Z\u4e00-\u9fff])|'
    r'(?:摘\s*要|内\s*容\s*摘\s*要|中\s*文\s*摘\s*要|英\s*文\s*摘\s*要)\s*(?:[:：—\-–]+\s*|\s+)|'
    r'[【\[]\s*(?:ABSTRACT|Abstract|abstract|摘\s*要|内容摘要|中文摘要|英文摘要)\s*[】\]]\s*[:：—\-–]?\s*'
    r')(.+)$',
    re.DOTALL,
)

_ABSTRACT_LOOSE_INLINE_RE = re.compile(
    r'^Abstract\s+([A-Z][^\n]{50,})$',
    re.DOTALL,
)

_ABSTRACT_STOP_RE = re.compile(
    r'^(?:'
    r'(?:key\s*words?|index\s+terms?|ccs\s+concepts?|pacs|msc|jel|abbreviations|highlights|'
    r'graphical\s+abstract|significance\s+statement|author\s+summary)\b|'
    r'(?:关键词|关键字|【关键词】|\[关键词\]|中图分类号|文献标志码|文献标识码|文章编号|收稿日期|基金项目|作者简介)|'
    r'(?:\d+(?:\.\d+)*|[IVX]+)\.?\s+(?:introduction|background|overview|motivation|related\s+work|'
    r'preliminaries|methods?|methodology|materials?|experimental|results?|discussion|conclusions?|'
    r'引言|绪论|研究背景|相关工作|方法|实验|结果|讨论|结论)\b|'
    r'(?:[一二三四五六七八九十]+[、.．\s]+)?(?:引言|绪论|前言|研究背景|相关工作|研究方法|材料与方法|实验|结果|讨论|结论|致谢|参考文献)\s*[:：]?$|'
    r'(?:introduction|background|related\s+work|methods?|methodology|materials?\s+and\s+methods?|'
    r'experimental|results?|discussion|conclusions?|references|bibliography|acknowledgments?|acknowledgements?)\s*[:：]?$|'
    r'(?:fig(?:ure)?|table|tab|algorithm|scheme)\.?\s*\d+\b|(?:图|表|算法)\s*\d+|'
    r'(?:©|copyright\b|received\b|accepted\b|published\s+online\b|correspond(?:ence|ing\s+author)\b|\*\s*correspond|e-?mail\s*:)|'
    r'(?:a\s*b\s*s\s*t\s*r\s*a\s*c\s*t|摘\s*要|英\s*文\s*摘\s*要|中\s*文\s*摘\s*要)\s*[:：.—\-–]?(?:\s|$)'
    r')',
    re.IGNORECASE,
)

_ABSTRACT_EXPLICIT_END_RE = re.compile(
    r'^(?:'
    r'(?:key\s*words?|index\s+terms?|ccs\s+concepts?|pacs|msc|jel)\b|'
    r'(?:关键词|关键字|【关键词】|\[关键词\]|中图分类号|文献标志码|文献标识码|文章编号)|'
    r'(?:\d+(?:\.\d+)*|[IVX]+)\.?\s+(?:introduction|background|overview|motivation|引言|绪论|前言)\b|'
    r'(?:[一二三四五六七八九十]+[、.．\s]+)?(?:引言|绪论|前言)(?:\s*[:：]|$)|'
    r'(?:introduction|background)(?:\s*[:：]|$)'
    r')',
    re.IGNORECASE,
)

_ABSTRACT_TRAILING_STOP_RE = re.compile(
    r'(?:\s+|^)(?:'
    r'(?:key\s*words?|index\s+terms?|ccs\s+concepts?)\s*[:：—\-–]|'
    r'(?:关键词|关键字|【关键词】|\[关键词\]|中图分类号|文献标志码|文献标识码|文章编号)\s*[:：—\-–]?'
    r').*$',
    re.IGNORECASE | re.DOTALL,
)

_STRUCTURED_ABS_LABEL_RE = re.compile(
    r'^(?:'
    r'(?:background|context|objective|objectives|purpose|aim|aims|methods?|methodology|'
    r'materials?\s+and\s+methods?|results?|findings?|conclusions?|discussion|significance|limitations?)\s*[:：]|'
    r'(?:背景|目的|研究目的|方法|研究方法|结果|主要结果|结论|意义)\s*[:：]'
    r')',
    re.IGNORECASE,
)

_BODY_START_RE = re.compile(
    r'^(?:in\s+this\s+section\b|the\s+(?:rest|remainder)\s+of\s+this\s+paper\b|'
    r'section\s+\d+\b|in\s+section\s+\d+\b|本文其余部分|第\s*[二三四234]\s*节)',
    re.IGNORECASE,
)

_SENTENCE_END_RE = re.compile(r'(?:[.!?]["”’)\]]*|[。！？]["”’）】]*)$')

_MAX_ABSTRACT_CHARS = 2600
_MAX_ABSTRACT_PARAS = 4


def _block(kind, text, page=None, url=None):
    if kind not in _VALID_KINDS:
        raise ValueError(f'Unsupported block kind: {kind}')
    item = {'kind': kind, 'text': str(text)}
    if type(page) is int and page > 0:
        item['page'] = page
    if isinstance(url, str) and url.strip():
        item['url'] = url.strip()
    return item


def _clean_inline(value):
    return ' '.join(str(value or '').split())


def _clean_md(value, trim_ws):
    if not isinstance(value, str):
        return ''
    text = value.replace('\r\n', '\n').replace('\r', '\n').replace('\x00', '')
    return text.strip(trim_ws)


def _norm_compare(text):
    s = re.sub(r'(?<=[A-Za-z])[-\u00ad]\s+(?=[a-z])', '', str(text or ''))
    s = re.sub(r'\s+', ' ', s).strip().casefold()
    return s


def _open_read_db(app):
    reader = getattr(app, '_read_db', None)
    if callable(reader):
        return reader()
    db = sqlite3.connect(app.lib.local / 'library.db', timeout=10)
    db.row_factory = sqlite3.Row
    return db


def _load_paper_record(app, key):
    sha_re = getattr(app, 'SHA256', re.compile(r'[0-9a-f]{64}'))
    if not isinstance(key, str) or not sha_re.fullmatch(key):
        raise LookupError('未找到论文')
    with closing(_open_read_db(app)) as db:
        paper = db.execute('SELECT * FROM papers WHERE sha256=?', (key,)).fetchone()
        if not paper:
            raise LookupError('未找到论文')
        pref = db.execute(
            'SELECT favorite, reading, topics FROM preferences WHERE sha256=?',
            (key,),
        ).fetchone()
        pos = db.execute(
            'SELECT page, offset, updated_at FROM reading_positions WHERE sha256=?',
            (key,),
        ).fetchone()
        override = None
        try:
            override = db.execute(
                'SELECT author, journal, year, doi FROM metadata_overrides WHERE sha256=?',
                (key,),
            ).fetchone()
        except sqlite3.OperationalError:
            override = None
    row = dict(paper)
    if override:
        for field in ('author', 'journal', 'year', 'doi'):
            if not _clean_inline(row.get(field)) and _clean_inline(override[field]):
                row[field] = _clean_inline(override[field])
    topics = []
    if pref and pref['topics']:
        try:
            raw_topics = json.loads(pref['topics'])
            if isinstance(raw_topics, list):
                topics = [t.strip() for t in raw_topics if isinstance(t, str) and t.strip()]
        except (TypeError, ValueError):
            topics = []
    row['favorite'] = bool(pref['favorite']) if pref else False
    row['reading'] = (pref['reading'] if pref and pref['reading'] else '未读')
    row['topics'] = topics
    row['position'] = dict(pos) if pos else None
    return row


def _safe_resolve_pdf(app, key):
    resolver = getattr(app, '_resolve_paper_pdf', None)
    if callable(resolver):
        try:
            _, pdf_path = resolver(key)
            return Path(pdf_path)
        except (LookupError, OSError, ValueError):
            return None
    return None


def _read_metadata_json(app, pdf_path, paper_rel_path):
    try:
        home_root = app.lib.home.resolve()
        folder = None
        if pdf_path is not None:
            resolved_pdf = pdf_path.resolve()
            if resolved_pdf.is_relative_to(home_root):
                folder = resolved_pdf.parent
        elif paper_rel_path:
            candidate = (app.lib.home / paper_rel_path).resolve()
            if candidate.is_relative_to(home_root):
                folder = candidate.parent
        if folder is None:
            return {}
        meta_path = folder / 'metadata.json'
        if not meta_path.exists() or meta_path.is_symlink() or not meta_path.is_file():
            return {}
        resolved_meta = meta_path.resolve()
        if not resolved_meta.is_relative_to(home_root):
            return {}
        data = json.loads(resolved_meta.read_text(encoding='utf-8-sig'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _inspect_pdf_header_info(pdf_path):
    if pdf is None or pdf_path is None:
        return {}
    try:
        with pdf.open(pdf_path, filetype='pdf') as doc:
            if not doc.is_pdf or doc.needs_pass or not len(doc):
                return {}
            total_pages = len(doc)
            raw_meta = doc.metadata or {}
            toc = doc.get_toc() or []
            margin_lines = []
            repeated_counts = {}
            sample_pages = min(total_pages, 5)
            flags = pdf.TEXTFLAGS_DICT & ~pdf.TEXT_PRESERVE_IMAGES
            for pno in range(sample_pages):
                page = doc[pno]
                h = max(float(page.rect.height), 1.0)
                info = page.get_text('dict', flags=flags)
                for blk in info.get('blocks', []):
                    if blk.get('type') != 0:
                        continue
                    bbox = blk.get('bbox') or (0, 0, 0, 0)
                    y0, y1 = bbox[1] / h, bbox[3] / h
                    if not (y1 <= 0.14 or y0 >= 0.89):
                        continue
                    parts = []
                    for line in blk.get('lines', []):
                        ltxt = _clean_inline(''.join(s.get('text', '') for s in line.get('spans', [])))
                        if ltxt:
                            parts.append(ltxt)
                    text = _clean_inline(' '.join(parts))
                    if not text or len(text) > 160:
                        continue
                    sig = re.sub(r'\d+', '#', text.casefold())
                    repeated_counts[sig] = repeated_counts.get(sig, 0) + 1
                    margin_lines.append((pno + 1, y0, y1, text, sig))
            return {
                'total_pages': total_pages,
                'metadata': raw_meta,
                'toc': toc,
                'margin_lines': margin_lines,
                'repeated_counts': repeated_counts,
            }
    except Exception:
        return {}


def _clean_journal_candidate(raw, title):
    text = _clean_inline(raw)
    if not text:
        return ''
    text = _JOURNAL_PREFIX_RE.sub('', text).strip(' \t.,;:|—–-')
    if not text or len(text) > 150:
        return ''
    if _JOURNAL_REJECT_RE.search(text):
        return ''
    if not _JOURNAL_HINT_RE.search(text):
        return ''
    # Preserve arXiv identifier verbatim; otherwise trim trailing year/vol/pp/ISSN/DOI metadata.
    if not re.search(r'\barxiv\s*:', text, re.IGNORECASE):
        cleaned = _JOURNAL_TAIL_RE.sub('', text).strip(' \t.,;:|—–-')
        if cleaned and _JOURNAL_HINT_RE.search(cleaned):
            text = cleaned
    if len(text) < 3 or len(text) > 120:
        return ''
    if title and _norm_compare(text) == _norm_compare(title):
        return ''
    return text


def _extract_journal(paper, meta_json, pdf_info, title):
    for key in _JOURNAL_META_KEYS:
        val = paper.get(key)
        if isinstance(val, str) and _clean_inline(val):
            return _clean_inline(val)
    for key in _JOURNAL_META_KEYS:
        val = meta_json.get(key)
        if isinstance(val, str) and _clean_inline(val):
            return _clean_inline(val)

    pdf_meta = pdf_info.get('metadata') or {}
    for field in ('subject', 'keywords'):
        cand = _clean_journal_candidate(pdf_meta.get(field), title)
        if cand:
            return cand

    margin_lines = pdf_info.get('margin_lines') or []
    repeated_counts = pdf_info.get('repeated_counts') or {}
    # Prefer repeated running headers/footers, then page-1 top/bottom margin journal lines.
    ranked = []
    for pno, y0, _y1, text, sig in margin_lines:
        cand = _clean_journal_candidate(text, title)
        if not cand:
            continue
        rep = repeated_counts.get(sig, 1)
        is_top = 1 if y0 <= 0.14 else 0
        ranked.append((rep >= 2, rep, pno == 1, is_top, -len(cand), cand))
    if ranked:
        ranked.sort(reverse=True)
        return ranked[0][-1]
    return ''


def _extract_author(paper, meta_json, pdf_info):
    author = _clean_inline(paper.get('author'))
    if author:
        return author
    raw_meta_author = meta_json.get('author')
    if isinstance(raw_meta_author, str) and _clean_inline(raw_meta_author):
        return _clean_inline(raw_meta_author)
    raw_authors = meta_json.get('authors')
    if isinstance(raw_authors, list):
        names = [_clean_inline(a) for a in raw_authors if isinstance(a, str) and _clean_inline(a)]
        if names:
            return ', '.join(names)
    pdf_meta = pdf_info.get('metadata') or {}
    pdf_author = _clean_inline(pdf_meta.get('author'))
    if pdf_author:
        return pdf_author
    return ''


def _normalize_doi(raw_doi):
    text = _clean_inline(raw_doi)
    if not text:
        return '', ''
    stripped = _DOI_PREFIX_RE.sub('', text).strip()
    m = _DOI_BODY_RE.search(stripped)
    if not m:
        return '', ''
    doi = m.group(0).rstrip('.,;')
    while doi.count(')') > doi.count('(') and doi.endswith(')'):
        doi = doi[:-1]
    if not doi:
        return '', ''
    return doi, f'https://doi.org/{doi}'


def _collect_meta(paper, meta_json, pdf_info, title):
    blocks = []
    author = _extract_author(paper, meta_json, pdf_info)
    if author:
        blocks.append(_block('item', f'作者：{author}'))

    year = _clean_inline(paper.get('year') or meta_json.get('year'))
    if year:
        blocks.append(_block('item', f'年份：{year}'))

    journal = _extract_journal(paper, meta_json, pdf_info, title)
    if journal:
        blocks.append(_block('item', f'期刊：{journal}'))

    doi, doi_url = _normalize_doi(paper.get('doi') or meta_json.get('doi'))
    if doi:
        blocks.append(_block('item', f'DOI：{doi}', url=doi_url))

    pages = paper.get('pages')
    if type(pages) is not int or pages <= 0:
        pages = pdf_info.get('total_pages') if type(pdf_info.get('total_pages')) is int else 0
    if pages and pages > 0:
        blocks.append(_block('item', f'页数：{pages} 页'))

    topics = paper.get('topics') or []
    if topics:
        blocks.append(_block('item', f'研究方向：{"、".join(topics)}'))

    reading = _clean_inline(paper.get('reading')) or '未读'
    blocks.append(_block('item', f'阅读状态：{reading}'))

    if paper.get('favorite'):
        blocks.append(_block('item', '收藏状态：已收藏'))

    pos = paper.get('position')
    if isinstance(pos, dict) and type(pos.get('page')) is int and pos['page'] > 0:
        pos_page = pos['page']
        if pages and pages > 0:
            blocks.append(_block('item', f'上次阅读进度：第 {pos_page} / {pages} 页', page=pos_page))
        else:
            blocks.append(_block('item', f'上次阅读进度：第 {pos_page} 页', page=pos_page))

    orig_name = _clean_inline(paper.get('original_name'))
    if orig_name:
        blocks.append(_block('item', f'原始文件：{orig_name}'))

    imported_at = _clean_inline(paper.get('imported_at'))
    if imported_at:
        blocks.append(_block('item', '导入时间：'+imported_at.replace('T',' ')))

    return blocks


def _translation_cache_keys(app):
    """Resolve active model IDs and glossary version without ever loading any model."""
    model_ctx = _DEFAULT_CONTEXT_MODEL
    model_fast = _DEFAULT_FAST_MODEL
    g_ver = 'empty'
    loader = getattr(app, '_load_translation_module', None)
    if callable(loader):
        try:
            mod = loader()
            if callable(getattr(mod, 'model_id', None)):
                model_ctx = mod.model_id('context') or model_ctx
                model_fast = mod.model_id('fast') or model_fast
            if callable(getattr(mod, 'glossary_version', None)):
                g_ver = mod.glossary_version() or 'empty'
            return model_ctx, model_fast, g_ver
        except Exception:
            pass
    info_fn = getattr(app, '_summary_model_info', None)
    if callable(info_fn):
        try:
            m_name, _, _ = info_fn()
            if m_name:
                model_ctx = m_name
        except Exception:
            pass
    return model_ctx, model_fast, g_ver


def _collect_bilingual(app, key, pdf_path, trim_ws):
    """Collect ONLY paragraphs that already have valid cached translations (context first, fast fallback)."""
    if pdf_path is None:
        return [], 0, []
    bilingual_mod = getattr(app, 'bilingual', None)
    if bilingual_mod is None or not callable(getattr(bilingual_mod, 'extract_document_paragraphs', None)):
        return [], 0, []
    try:
        doc_data = bilingual_mod.extract_document_paragraphs(pdf_path, key)
    except Exception:
        return [], 0, []

    paragraphs = doc_data.get('paragraphs') or []
    if not paragraphs:
        return [], 0, []

    model_ctx, model_fast, g_ver = _translation_cache_keys(app)
    try:
        with closing(_open_read_db(app)) as db:
            ctx_map = bilingual_mod.get_cached_translations(db, key, 'context', model_ctx, g_ver)
            fast_map = bilingual_mod.get_cached_translations(db, key, 'fast', model_fast, g_ver)
    except Exception:
        return [], 0, []

    blocks = []
    translated_entries = []
    for p in paragraphs:
        if not p.get('translatable'):
            continue
        cache_key = (p['id'], p['text_hash'])
        chosen_mode = None
        chosen = ctx_map.get(cache_key)
        if chosen and _clean_md(chosen.get('text', ''), trim_ws):
            chosen_mode = 'context'
        else:
            chosen = fast_map.get(cache_key)
            if chosen and _clean_md(chosen.get('text', ''), trim_ws):
                chosen_mode = 'fast'
        if not chosen_mode:
            continue

        src_text = _clean_inline(p.get('text'))
        tr_text = _clean_md(chosen.get('text', ''), trim_ws)
        if not src_text or not tr_text:
            continue

        page = p.get('page') if type(p.get('page')) is int and p.get('page') > 0 else None
        mode_label = '语境翻译' if chosen_mode == 'context' else '快速直译'
        col_tag = {'left': '左栏', 'right': '右栏'}.get(p.get('column'), '')
        para_no = (p.get('index') + 1) if type(p.get('index')) is int else len(translated_entries) + 1
        meta_tag = f'{col_tag}，{mode_label}' if col_tag else mode_label

        blocks.append(_block('h', f'段落 {para_no}（{meta_tag}）', page=page))
        blocks.append(_block('quote', src_text))
        blocks.append(_block('p', f'译文：{tr_text}'))

        translated_entries.append({
            'page': page,
            'source': src_text,
            'translation': tr_text,
            'mode': chosen_mode,
        })

    return blocks, len(translated_entries), translated_entries


def _strip_abstract_prefix(text):
    s = _clean_inline(text)
    if not s:
        return ''
    m = _ABSTRACT_INLINE_RE.match(s)
    if m:
        return _clean_inline(m.group(1))
    m2 = _ABSTRACT_LOOSE_INLINE_RE.match(s)
    if m2:
        return _clean_inline(m2.group(1))
    return s


def _trim_trailing_abstract_stop(text):
    m = _ABSTRACT_TRAILING_STOP_RE.search(text)
    if not m:
        return text, False
    return text[:m.start()].strip(), True


def _is_meaningful_abstract_text(text):
    s = _clean_inline(text)
    if not s:
        return False
    cjk = re.findall(r'[\u4e00-\u9fff]', s)
    words = re.findall(r'[A-Za-z]{2,}', s)
    return len(cjk) >= 10 or len(words) >= 6


def _match_abstract_translation(para_page, para_text, translated_entries):
    if not translated_entries:
        return ''
    target_norm = _norm_compare(para_text)
    if not target_norm:
        return ''
    # 1. Exact normalized match on same page (with or without Abstract prefix)
    for entry in translated_entries:
        if para_page is not None and entry['page'] is not None and entry['page'] != para_page:
            continue
        src_norm = _norm_compare(entry['source'])
        src_stripped = _norm_compare(_strip_abstract_prefix(entry['source']))
        if target_norm == src_norm or target_norm == src_stripped:
            return entry['translation']
    # 2. High-overlap containment on same page (handles minor boundary trimming like trailing Keywords)
    for entry in translated_entries:
        if para_page is not None and entry['page'] is not None and entry['page'] != para_page:
            continue
        src_stripped = _norm_compare(_strip_abstract_prefix(entry['source']))
        if not src_stripped:
            continue
        shorter, longer = (target_norm, src_stripped) if len(target_norm) <= len(src_stripped) else (src_stripped, target_norm)
        if len(shorter) >= 40 and shorter in longer and (len(shorter) / max(1, len(longer))) >= 0.80:
            return entry['translation']
    return ''


def _collect_abstract(doc_data, title, translated_entries):
    if not doc_data or not doc_data.get('has_text'):
        return []
    paragraphs = doc_data.get('paragraphs') or []
    if not paragraphs:
        return []

    title_norm = _norm_compare(title)
    start_idx = None
    start_page = None
    inline_text = ''

    # Search only the front pages (pages 1-3) for an explicit Abstract / 摘要 marker.
    for idx, p in enumerate(paragraphs):
        page = p.get('page') or 1
        if page > 3:
            break
        raw = _clean_inline(p.get('text'))
        if not raw:
            continue
        if title_norm and _norm_compare(raw) == title_norm:
            continue
        if _ABSTRACT_HEADING_RE.fullmatch(raw):
            start_idx = idx + 1
            start_page = page
            break
        m_inline = _ABSTRACT_INLINE_RE.match(raw)
        if m_inline:
            candidate = _clean_inline(m_inline.group(1))
            if candidate:
                start_idx = idx + 1
                start_page = page
                inline_text = candidate
                break
        m_loose = _ABSTRACT_LOOSE_INLINE_RE.match(raw)
        if m_loose and page <= 2:
            candidate = _clean_inline(m_loose.group(1))
            if candidate and _SENTENCE_END_RE.search(candidate) and _is_meaningful_abstract_text(candidate):
                start_idx = idx + 1
                start_page = page
                inline_text = candidate
                break

    if start_idx is None:
        return []

    collected = []
    total_chars = 0
    hit_inline_stop = False

    if inline_text:
        trimmed, hit_inline_stop = _trim_trailing_abstract_stop(inline_text)
        if trimmed:
            collected.append((start_page, trimmed))
            total_chars += len(trimmed)

    if not hit_inline_stop:
        # Look ahead briefly to see if an explicit boundary (Keywords / Introduction) closes the abstract.
        explicit_boundary_offset = None
        for offset in range(1, _MAX_ABSTRACT_PARAS + 2):
            pos = start_idx + offset - 1
            if pos >= len(paragraphs):
                break
            cand_p = paragraphs[pos]
            if (cand_p.get('page') or 1) > start_page + 1:
                break
            cand_txt = _clean_inline(cand_p.get('text'))
            if _ABSTRACT_EXPLICIT_END_RE.match(cand_txt):
                explicit_boundary_offset = offset - 1
                break
            if cand_p.get('is_heading') or _ABSTRACT_STOP_RE.match(cand_txt):
                break

        for idx in range(start_idx, len(paragraphs)):
            if len(collected) >= _MAX_ABSTRACT_PARAS or total_chars >= _MAX_ABSTRACT_CHARS:
                break
            p = paragraphs[idx]
            page = p.get('page') or start_page
            if page > start_page + 1:
                break
            raw = _clean_inline(p.get('text'))
            if not raw:
                continue
            if p.get('is_heading') or _ABSTRACT_STOP_RE.match(raw):
                break

            if collected:
                prev_page, prev_text = collected[-1]
                prev_finished = bool(_SENTENCE_END_RE.search(prev_text))
                is_structured = bool(_STRUCTURED_ABS_LABEL_RE.match(raw))
                if _BODY_START_RE.match(raw):
                    break
                # Stop across page boundary once the previous abstract paragraph already completed a sentence.
                if page > prev_page and prev_finished and not is_structured:
                    break
                # Without a nearby explicit Keywords/Introduction boundary, avoid swallowing unheaded body prose.
                if prev_finished and not is_structured:
                    rel_idx = idx - start_idx
                    within_tight_boundary = (
                        explicit_boundary_offset is not None
                        and rel_idx < explicit_boundary_offset
                        and len(collected) < 2
                        and page == start_page
                        and total_chars + len(raw) <= 2200
                    )
                    if not within_tight_boundary:
                        break

            trimmed, stopped = _trim_trailing_abstract_stop(raw)
            if trimmed:
                if total_chars + len(trimmed) > _MAX_ABSTRACT_CHARS and collected:
                    break
                collected.append((page, trimmed))
                total_chars += len(trimmed)
            if stopped:
                break

    combined_text = ' '.join(t for _, t in collected)
    if not _is_meaningful_abstract_text(combined_text):
        return []

    blocks = []
    matched_translations = []
    for page, para_text in collected:
        pno = page if type(page) is int and page > 0 else None
        blocks.append(_block('p', para_text, page=pno))
        tr = _match_abstract_translation(pno, para_text, translated_entries)
        if tr:
            matched_translations.append((pno, tr))

    if matched_translations:
        blocks.append(_block('h', '摘要译文'))
        for pno, tr in matched_translations:
            blocks.append(_block('p', tr, page=pno))
    elif len(collected) > 1:
        # Handle the case where summary split an abstract paragraph that bilingual cached as one unit.
        whole_tr = _match_abstract_translation(
            start_page if type(start_page) is int and start_page > 0 else None,
            combined_text,
            translated_entries,
        )
        if whole_tr:
            blocks.append(_block('h', '摘要译文'))
            blocks.append(_block('p', whole_tr, page=start_page if type(start_page) is int and start_page > 0 else None))

    return blocks


def _collect_imported(app, key, trim_ws):
    fn = getattr(app, 'imported_summary', None)
    if not callable(fn):
        return []
    try:
        res = fn(key)
    except LookupError:
        raise
    except Exception:
        return []
    content = _clean_md(res.get('content', '') if isinstance(res, dict) else '', trim_ws)
    if not content:
        return []
    return [_block('md', content)]


def _normalize_ai_section_items(raw_sec):
    """Normalize any AI summary section shape into a list of (text, evidences) pairs."""
    items = []
    if isinstance(raw_sec, str):
        txt = _clean_inline(raw_sec)
        if txt:
            items.append((txt, []))
        return items
    if isinstance(raw_sec, list):
        for entry in raw_sec:
            if isinstance(entry, dict):
                txt = _clean_inline(entry.get('text'))
                evs = entry.get('evidences') if isinstance(entry.get('evidences'), list) else []
                if txt or evs:
                    items.append((txt, evs))
            elif isinstance(entry, str) and _clean_inline(entry):
                items.append((_clean_inline(entry), []))
        return items
    if isinstance(raw_sec, dict):
        raw_items = raw_sec.get('items')
        top_evs = raw_sec.get('evidences') if isinstance(raw_sec.get('evidences'), list) else []
        if isinstance(raw_items, list) and raw_items:
            seen_ev_sigs = set()
            for entry in raw_items:
                if isinstance(entry, dict):
                    txt = _clean_inline(entry.get('text'))
                    evs = entry.get('evidences') if isinstance(entry.get('evidences'), list) else []
                    if txt or evs:
                        items.append((txt, list(evs)))
                        for e in evs:
                            if isinstance(e, dict):
                                seen_ev_sigs.add((e.get('page'), _clean_inline(e.get('full_excerpt') or e.get('excerpt'))))
                elif isinstance(entry, str) and _clean_inline(entry):
                    items.append((_clean_inline(entry), []))
            # Preserve any top-level overview evidences not already attached to individual items.
            extra_evs = [
                e for e in top_evs
                if isinstance(e, dict)
                and (e.get('page'), _clean_inline(e.get('full_excerpt') or e.get('excerpt'))) not in seen_ev_sigs
            ]
            if extra_evs and items:
                items[-1][1].extend(extra_evs)
            elif extra_evs:
                txt = _clean_inline(raw_sec.get('text'))
                items.append((txt, extra_evs))
            return items
        txt = _clean_inline(raw_sec.get('text'))
        if txt or top_evs:
            items.append((txt, top_evs))
    return items


def _emit_ai_evidences(blocks, evidences):
    seen = set()
    for e in (evidences or []):
        if not isinstance(e, dict):
            continue
        page = e.get('page') if type(e.get('page')) is int and e.get('page') > 0 else None
        full_ex = _clean_inline(e.get('full_excerpt') or e.get('excerpt'))
        if not full_ex and page is None:
            continue
        sig = (page, full_ex)
        if sig in seen:
            continue
        seen.add(sig)
        if full_ex:
            blocks.append(_block('quote', full_ex, page=page))
        else:
            blocks.append(_block('quote', f'依据页码：第 {page} 页', page=page))


def _format_coverage_text(cov):
    if not isinstance(cov, dict) or not cov:
        return ''
    parts = []
    scope_note = _clean_inline(cov.get('scope_note'))
    if scope_note:
        parts.append(scope_note)
    else:
        analyzed = cov.get('analyzed_pages')
        total = cov.get('total_pages')
        main_pages = cov.get('main_body_pages')
        if isinstance(analyzed, list) and analyzed:
            if type(main_pages) is int and main_pages > 0:
                parts.append(f'已分析正文 {main_pages} 页中的 {len(analyzed)} 页')
            elif type(total) is int and total > 0:
                parts.append(f'已分析全书 {total} 页中的 {len(analyzed)} 页')
            else:
                parts.append(f'已分析 {len(analyzed)} 页')
        excluded = cov.get('excluded_reference_pages')
        if isinstance(excluded, list) and excluded:
            parts.append(f'已排除参考文献页（第 {", ".join(str(p) for p in excluded)} 页）')
        scanned = cov.get('scanned_pages')
        if isinstance(scanned, list) and scanned:
            parts.append(f'跳过无文本页 {len(scanned)} 页')

    analyzed = cov.get('analyzed_pages')
    if isinstance(analyzed, list) and analyzed:
        valid_pages = [p for p in analyzed if type(p) is int and p > 0]
        if valid_pages and cov.get('strategy') != 'full_body':
            pages_str = ', '.join(str(p) for p in valid_pages)
            if pages_str not in ' '.join(parts):
                parts.append(f'覆盖页码：第 {pages_str} 页')
    return '；'.join(p for p in parts if p)


def _collect_ai(app, key):
    summary_mod = getattr(app, 'summary', None)
    if summary_mod is None or not callable(getattr(summary_mod, 'get_cached_summary', None)):
        return []
    summary_ver = getattr(summary_mod, 'SUMMARY_VERSION', 'v2')
    info_fn = getattr(app, '_summary_model_info', None)
    if callable(info_fn):
        try:
            model_name, _, _ = info_fn()
        except Exception:
            model_name = _DEFAULT_CONTEXT_MODEL
    else:
        model_name = _DEFAULT_CONTEXT_MODEL

    try:
        with closing(_open_read_db(app)) as db:
            cached = summary_mod.get_cached_summary(db, key, model_name, summary_ver)
    except Exception:
        return []

    if not cached or not isinstance(cached.get('summary'), dict):
        return []

    s = cached['summary']
    ov_items = _normalize_ai_section_items(s.get('overview'))
    prob_items = _normalize_ai_section_items(s.get('problem'))
    meth_items = _normalize_ai_section_items(s.get('method'))
    res_raw = s.get('results_conclusions')
    if res_raw is None:
        res_raw = s.get('results') or s.get('conclusions')
    res_items = _normalize_ai_section_items(res_raw)

    lim_raw = s.get('limitations')
    lim_items = _normalize_ai_section_items(lim_raw)
    lim_note = ''
    if isinstance(lim_raw, dict):
        lim_note = _clean_inline(lim_raw.get('note'))
        if not lim_items and (lim_raw.get('not_stated') is True or not lim_note):
            lim_note = lim_note or '原文未说明（所分析范围内未检测到明确局限性陈述）'

    if not (ov_items or prob_items or meth_items or res_items or lim_items):
        return []

    blocks = []

    cov_text = _format_coverage_text(cached.get('coverage'))
    if cov_text:
        blocks.append(_block('h', '覆盖范围'))
        blocks.append(_block('p', cov_text))

    def emit_section(heading, sec_items, fallback_note=''):
        if not sec_items and not fallback_note:
            return
        blocks.append(_block('h', heading))
        if not sec_items:
            blocks.append(_block('p', fallback_note))
            return
        for text, evs in sec_items:
            if text:
                blocks.append(_block('item', text))
            _emit_ai_evidences(blocks, evs)

    emit_section('简明概述', ov_items)
    emit_section('研究问题', prob_items)
    emit_section('方法', meth_items)
    emit_section('关键结果和结论', res_items)
    emit_section(
        '局限性',
        lim_items,
        fallback_note=lim_note or '原文未说明（所分析范围内未检测到明确局限性陈述）',
    )

    return blocks


def _normalize_toc_entries(toc_raw, total_pages=0):
    items = []
    seen = set()
    for entry in (toc_raw or []):
        if not isinstance(entry, (list, tuple)) or len(entry) < 3:
            continue
        lvl, name, pno = entry[0], entry[1], entry[2]
        title = _clean_inline(name)
        if not title or type(pno) is not int or pno < 1:
            continue
        if total_pages and pno > total_pages:
            continue
        level = max(1, min(6, lvl)) if type(lvl) is int else 1
        sig = (level, title.casefold(), pno)
        if sig in seen:
            continue
        seen.add(sig)
        items.append({'title': title[:160], 'level': level, 'page': pno})
    return items


def _normalize_outline_dicts(raw_list, total_pages=0):
    items = []
    seen = set()
    for entry in (raw_list or []):
        if not isinstance(entry, dict):
            continue
        title = _clean_inline(entry.get('title'))
        pno = entry.get('page')
        if not title or type(pno) is not int or pno < 1:
            continue
        if total_pages and pno > total_pages:
            continue
        lvl = entry.get('level')
        level = max(1, min(6, lvl)) if type(lvl) is int else 1
        sig = (level, title.casefold(), pno)
        if sig in seen:
            continue
        seen.add(sig)
        items.append({'title': title[:160], 'level': level, 'page': pno})
    return items


def _read_cached_ai_outline(app, key):
    summary_mod = getattr(app, 'summary', None)
    summary_ver = getattr(summary_mod, 'SUMMARY_VERSION', 'v2') if summary_mod is not None else 'v2'
    info_fn = getattr(app, '_summary_model_info', None)
    model_name = _DEFAULT_CONTEXT_MODEL
    if callable(info_fn):
        try:
            model_name, _, _ = info_fn()
        except Exception:
            pass
    try:
        with closing(_open_read_db(app)) as db:
            row = db.execute(
                """SELECT outline_json FROM paper_summaries
                   WHERE sha256=? AND model_id=? AND summary_version=?""",
                (key, model_name, summary_ver),
            ).fetchone()
        if not row or not row['outline_json']:
            return []
        data = json.loads(row['outline_json'])
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _collect_outline(app, key, paper, pdf_info, doc_data):
    total_pages = 0
    if doc_data and type(doc_data.get('total_pages')) is int:
        total_pages = doc_data['total_pages']
    elif type(pdf_info.get('total_pages')) is int:
        total_pages = pdf_info['total_pages']
    elif type(paper.get('pages')) is int and paper['pages'] > 0:
        total_pages = paper['pages']

    # 1. Priority: embedded PDF bookmarks (live TOC first, then DB papers.outline)
    items = _normalize_toc_entries(pdf_info.get('toc'), total_pages)
    if not items and paper.get('outline'):
        try:
            db_toc = json.loads(paper['outline'])
        except (TypeError, ValueError):
            db_toc = []
        items = _normalize_toc_entries(db_toc, total_pages)

    # 2. Fallback: existing automatic structure from summary.extract_document_structure
    if not items and doc_data:
        items = _normalize_outline_dicts(doc_data.get('outline'), total_pages)

    # 3. Last-resort fallback (e.g. PDF missing on disk): cached outline in paper_summaries
    if not items:
        items = _normalize_outline_dicts(_read_cached_ai_outline(app, key), total_pages)

    blocks = []
    for item in items:
        level = item['level']
        prefix = ('—' * (level - 1) + ' ') if level > 1 else ''
        blocks.append(_block('item', f'{prefix}{item["title"]}', page=item['page']))
    return blocks


def _is_default_notes_stub(text, title, db_title):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) != 1:
        return False
    only = lines[0]
    if not only.startswith('#'):
        return False
    heading = _clean_inline(only.lstrip('#'))
    candidates = {_norm_compare(t) for t in (title, db_title) if _clean_inline(t)}
    return bool(heading) and _norm_compare(heading) in candidates


def _collect_notes_and_annotations(app, key, title, db_title, trim_ws):
    bundle_fn = getattr(app, 'get_reader_bundle', None)
    if callable(bundle_fn):
        bundle = bundle_fn(key)
    else:
        bundle = {'annotations': [], 'note': {'content': '', 'from_notes_md': False}}

    # Paper-wide notes (raw Markdown, skip empty and untouched initial notes.md stub)
    note_obj = bundle.get('note') if isinstance(bundle, dict) else None
    note_raw = note_obj.get('content', '') if isinstance(note_obj, dict) else ''
    note_text = _clean_md(note_raw, trim_ws)
    from_notes_md = bool(note_obj.get('from_notes_md')) if isinstance(note_obj, dict) else False
    if note_text and not (from_notes_md and _is_default_notes_stub(note_text, title, db_title)):
        notes_blocks = [_block('md', note_text)]
    else:
        notes_blocks = []

    # Highlights and annotations sorted by page, vertical anchor, creation time, id
    raw_annos = bundle.get('annotations') if isinstance(bundle, dict) else []
    valid_annos = [a for a in (raw_annos or []) if isinstance(a, dict)]
    valid_annos.sort(
        key=lambda a: (
            a.get('page') if type(a.get('page')) is int else 0,
            float(a.get('anchor_y') or 0.0),
            str(a.get('created_at') or ''),
            str(a.get('id') or ''),
        )
    )

    anno_blocks = []
    anno_count = 0
    for ann in valid_annos:
        quote_text = _clean_inline(ann.get('quote'))
        note_comment = _clean_md(ann.get('note', ''), trim_ws)
        if not quote_text and not note_comment:
            continue
        anno_count += 1
        page = ann.get('page') if type(ann.get('page')) is int and ann.get('page') > 0 else None
        raw_color = str(ann.get('color') or 'yellow').strip().lower()
        color_cn = ANNO_COLOR_NAMES.get(raw_color, raw_color or '黄色')

        anno_blocks.append(_block('h', f'{anno_count}. {color_cn}高亮', page=page))
        if quote_text:
            anno_blocks.append(_block('quote', quote_text))
        if note_comment:
            anno_blocks.append(_block('p', f'批注：{note_comment}'))

    return notes_blocks, anno_blocks, anno_count


def collect(app, key):
    """Collect all reading artifacts for ``key`` in unified report format."""
    trim_ws = getattr(app, '_TRIM_WS', _DEFAULT_TRIM_WS)
    paper = _load_paper_record(app, key)

    db_title = _clean_inline(paper.get('title'))
    orig_stem = _clean_inline(Path(paper['original_name']).stem) if paper.get('original_name') else ''
    title = db_title or orig_stem or '未命名论文'

    pdf_path = _safe_resolve_pdf(app, key)
    meta_json = _read_metadata_json(app, pdf_path, paper.get('path'))
    pdf_info = _inspect_pdf_header_info(pdf_path)

    doc_data = None
    summary_mod = getattr(app, 'summary', None)
    if pdf_path is not None and summary_mod is not None and callable(getattr(summary_mod, 'extract_document_structure', None)):
        try:
            doc_data = summary_mod.extract_document_structure(pdf_path, key, title)
        except Exception:
            doc_data = None

    meta_blocks = _collect_meta(paper, meta_json, pdf_info, title)
    bilingual_blocks, bilingual_count, translated_entries = _collect_bilingual(app, key, pdf_path, trim_ws)
    abstract_blocks = _collect_abstract(doc_data, title, translated_entries)
    imported_blocks = _collect_imported(app, key, trim_ws)
    ai_blocks = _collect_ai(app, key)
    outline_blocks = _collect_outline(app, key, paper, pdf_info, doc_data)
    notes_blocks, anno_blocks, anno_count = _collect_notes_and_annotations(
        app, key, title, db_title, trim_ws
    )

    sections = {
        'meta': meta_blocks,
        'abstract': abstract_blocks,
        'imported': imported_blocks,
        'ai': ai_blocks,
        'outline': outline_blocks,
        'notes': notes_blocks,
        'annotations': anno_blocks,
        'bilingual': bilingual_blocks,
    }

    return {
        'title': title,
        'sections': sections,
        'counts': {
            'annotations': anno_count,
            'bilingual': bilingual_count,
        },
    }
