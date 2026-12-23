"""Bilingual paragraph extraction, cached translation, Markdown export, and glossary management."""
from collections import OrderedDict
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time

import pymupdf as pdf
import translation

_PARA_CACHE_MAX = 16
_para_cache = OrderedDict()
_para_cache_lock = threading.Lock()
_glossary_lock = threading.Lock()

MAX_TERM_LEN = 120
MAX_CONTEXT_SIDE = 340
CONTEXT_CHUNK_LIMIT = 1200
FAST_CHUNK_LIMIT = 1600

_PAGE_NUM_RE = re.compile(
    r'^(?:[-–—·•\s]*\d{1,4}[-–—·•\s]*|page\s+\d+(?:\s*(?:of|/)\s*\d+)?|\d{1,4}\s*/\s*\d{1,4})$',
    re.IGNORECASE,
)
_EQ_NUM_RE = re.compile(r'^(?:\(\s*\d+(?:\.\d+)?[a-z]?\s*\)|\[\s*\d+\s*\])$', re.IGNORECASE)
_HEADING_PREFIX_RE = re.compile(
    r'^(?:abstract|introduction|background|related\s+work|methods?|methodology|materials?\s+and\s+methods?|'
    r'experimental|experiments?|results?|discussion|conclusions?|summary|references|bibliography|'
    r'acknowledgments?|acknowledgements?|appendix|\d+(?:\.\d+)*\.?\s+[A-Z]|[IVX]+\.\s+[A-Z])',
    re.IGNORECASE,
)
_LIST_OR_CAPTION_RE = re.compile(
    r'^(?:(?:fig(?:ure)?|table|tab|eq(?:uation)?|algorithm|scheme)\.?\s*\d+|[\u2022\u25aa\u25cf\-*]\s+|\(\w\)\s+|\d+\.\s+)',
    re.IGNORECASE,
)
_MATH_CHARS_RE = re.compile(r'[=<>±×÷∑∫∂∇√≤≥≈≠∞∈∉∀∃→←↔⇒⇔αβγδεζηθικλμνξπρστυφχψωΓΔΘΛΞΠΣΦΨΩ^_{}|~]')
_SENTENCE_END_RE = re.compile(r'[.!?]["”’)\]]*$')
_ABBREV_END_RE = re.compile(
    r'\b(?:et\s+al|fig|figs|eq|eqs|tab|tabs|sec|secs|ref|refs|dr|prof|e\.g|i\.e|vs|no|vol|pp|approx|[a-z])\.$',
    re.IGNORECASE,
)


class GlossaryConflictError(Exception):
    def __init__(self, message, current=None):
        super().__init__(message)
        self.current = current


def _clamp01(v):
    return max(0.0, min(1.0, float(v)))


def _round6(v):
    return round(float(v), 6)


def _norm_rect(bbox, width, height):
    x0 = _clamp01(bbox[0] / width)
    y0 = _clamp01(bbox[1] / height)
    x1 = _clamp01(bbox[2] / width)
    y1 = _clamp01(bbox[3] / height)
    w = max(0.0005, x1 - x0)
    h = max(0.0005, y1 - y0)
    w = min(w, 1.0 - x0)
    h = min(h, 1.0 - y0)
    return dict(x=_round6(x0), y=_round6(y0), w=_round6(w), h=_round6(h))


def _ends_sentence(text):
    s = (text or '').strip()
    if not s:
        return False
    if not _SENTENCE_END_RE.search(s):
        return False
    if s.endswith('.') and _ABBREV_END_RE.search(s):
        return False
    return True


def _join_line_spans(spans):
    parts = []
    prev_x1 = None
    prev_size = 10.0
    prev_text = ''
    for sp in spans:
        txt = sp.get('text', '')
        if not txt:
            continue
        bbox = sp.get('bbox') or (0, 0, 0, 0)
        size = float(sp.get('size') or 10.0)
        if parts:
            gap = (bbox[0] - prev_x1) if prev_x1 is not None else 0.0
            has_space = prev_text.endswith((' ', '\t')) or txt.startswith((' ', '\t'))
            is_punct = txt.lstrip()[:1] in ',.;:!?)]}%'
            prev_open = prev_text.rstrip()[-1:] in '([{"“‘-/'
            if not has_space and not is_punct and not prev_open:
                if gap > max(1.0, min(size, prev_size) * 0.16):
                    parts.append(' ')
        parts.append(txt)
        prev_x1 = bbox[2]
        prev_size = size
        prev_text = txt
    raw = ''.join(parts)
    return re.sub(r'[ \t\u00a0]+', ' ', raw).strip()


def _join_lines_text(lines_texts):
    out = ''
    for raw in lines_texts:
        line = raw.strip()
        if not line:
            continue
        if not out:
            out = line
            continue
        # Join PDF line-break hyphenated words without injecting a stray space.
        if re.search(r'[A-Za-z][-\u00ad]$', out) and re.match(r'^[a-z]', line):
            out = out[:-1] + line
        else:
            out = out + ' ' + line
    out = out.replace('\u00ad', '')
    return re.sub(r'[ \t]+', ' ', out).strip()


def _is_noise_or_formula(text):
    s = (text or '').strip()
    if not s:
        return True
    if _EQ_NUM_RE.fullmatch(s):
        return True
    words = re.findall(r'[A-Za-z]{2,}', s)
    long_words = re.findall(r'[A-Za-z]{3,}', s)
    non_space = re.sub(r'\s+', '', s)
    if not non_space:
        return True
    # Pure numbers, tick marks, or single-letter math variables without real words.
    if not words:
        return True
    # Very short 2-char token like "x1" or "mm" alone without context.
    if len(non_space) <= 2 and not re.search(r'[A-Za-z]{2}', non_space):
        return True
    # Standalone formula detection: high math/operator density with few real English words.
    math_hits = len(_MATH_CHARS_RE.findall(non_space))
    digit_hits = sum(ch.isdigit() for ch in non_space)
    if math_hits >= 2 and len(long_words) < 4:
        if (math_hits + digit_hits) / max(1, len(non_space)) >= 0.30:
            return True
    if math_hits >= 4 and (math_hits / max(1, len(non_space))) >= 0.25 and len(long_words) < 6:
        return True
    return False


def _header_footer_sig(text):
    cleaned = re.sub(r'\d+', '#', (text or '').strip().lower())
    return re.sub(r'\s+', ' ', cleaned)


def _merge_column_blocks(blocks):
    if not blocks:
        return []
    merged = [blocks[0]]
    for blk in blocks[1:]:
        prev = merged[-1]
        gap_y = blk['y0'] - prev['y1']
        avg_lh = max(prev['line_h'], blk['line_h'], 0.012)
        size_diff = abs(prev['font_size'] - blk['font_size'])
        max_size = max(prev['font_size'], blk['font_size'], 1.0)
        same_size = size_diff <= max_size * 0.12
        x_compat = abs(blk['x0'] - prev['x0']) <= 0.075 or (
            blk['x0'] >= prev['x0'] - 0.03 and blk['x1'] <= prev['x1'] + 0.04
        )
        can_merge = (
            prev['column'] == blk['column']
            and not prev.get('is_heading')
            and not blk.get('is_heading')
            and same_size
            and x_compat
            and -avg_lh * 0.2 <= gap_y <= avg_lh * 0.65
            and not _ends_sentence(prev['text'])
            and not _LIST_OR_CAPTION_RE.match(blk['text'])
            and not _HEADING_PREFIX_RE.match(blk['text'])
        )
        if can_merge:
            prev['text'] = _join_lines_text([prev['text'], blk['text']])
            prev['x0'] = min(prev['x0'], blk['x0'])
            prev['y0'] = min(prev['y0'], blk['y0'])
            prev['x1'] = max(prev['x1'], blk['x1'])
            prev['y1'] = max(prev['y1'], blk['y1'])
            prev['rects'].extend(blk['rects'])
            prev['line_h'] = (prev['line_h'] + blk['line_h']) / 2.0
        else:
            merged.append(blk)
    return merged


def _order_page_blocks(blocks):
    if not blocks:
        return []
    # Classify blocks relative to page center (0.5).
    for b in blocks:
        w = b['x1'] - b['x0']
        if b['x1'] <= 0.525 and w < 0.50:
            b['column'] = 'left'
        elif b['x0'] >= 0.475 and w < 0.50:
            b['column'] = 'right'
        else:
            b['column'] = 'full'

    lefts = [b for b in blocks if b['column'] == 'left']
    rights = [b for b in blocks if b['column'] == 'right']
    is_two_col = False
    if lefts and rights:
        # Check whether left and right columns actually share vertical space.
        left_min, left_max = min(b['y0'] for b in lefts), max(b['y1'] for b in lefts)
        right_min, right_max = min(b['y0'] for b in rights), max(b['y1'] for b in rights)
        overlap = min(left_max, right_max) - max(left_min, right_min)
        if overlap > 0.03:
            is_two_col = True

    if not is_two_col:
        for b in blocks:
            b['column'] = 'full'
        blocks.sort(key=lambda b: (b['y0'], b['x0']))
        return _merge_column_blocks(blocks)

    # Two-column layout: split into horizontal bands separated by full-width spanning blocks.
    fulls = sorted([b for b in blocks if b['column'] == 'full'], key=lambda b: (b['y0'], b['x0']))
    ordered = []
    band_top = -0.1
    for fb in fulls:
        band_bottom = fb['y0']
        band_left = sorted(
            [b for b in lefts if band_top <= (b['y0'] + b['y1']) / 2 < band_bottom],
            key=lambda b: (b['y0'], b['x0']),
        )
        band_right = sorted(
            [b for b in rights if band_top <= (b['y0'] + b['y1']) / 2 < band_bottom],
            key=lambda b: (b['y0'], b['x0']),
        )
        ordered.extend(_merge_column_blocks(band_left))
        ordered.extend(_merge_column_blocks(band_right))
        ordered.append(fb)
        band_top = fb['y1']

    # Remaining left and right blocks below the last full-width block.
    tail_left = sorted(
        [b for b in lefts if (b['y0'] + b['y1']) / 2 >= band_top],
        key=lambda b: (b['y0'], b['x0']),
    )
    tail_right = sorted(
        [b for b in rights if (b['y0'] + b['y1']) / 2 >= band_top],
        key=lambda b: (b['y0'], b['x0']),
    )
    ordered.extend(_merge_column_blocks(tail_left))
    ordered.extend(_merge_column_blocks(tail_right))
    return ordered


def extract_document_paragraphs(pdf_path, sha256):
    """Extract normalized, reading-order paragraphs from a local PDF with caching."""
    path = Path(pdf_path)
    st = path.stat()
    cache_key = (sha256, st.st_mtime_ns, st.st_size)
    with _para_cache_lock:
        cached = _para_cache.get(cache_key)
        if cached is not None:
            _para_cache.move_to_end(cache_key)
            return cached

    flags = pdf.TEXTFLAGS_DICT & ~pdf.TEXT_PRESERVE_IMAGES
    raw_pages = []
    header_counts = {}
    footer_counts = {}
    size_weights = {}

    with pdf.open(path, filetype='pdf') as doc:
        total_pages = len(doc)
        for pno in range(total_pages):
            page = doc[pno]
            w = max(float(page.rect.width), 1.0)
            h = max(float(page.rect.height), 1.0)
            info = page.get_text('dict', flags=flags)
            page_blocks = []
            for blk in info.get('blocks', []):
                if blk.get('type') != 0:
                    continue
                line_texts = []
                line_rects = []
                sizes = []
                line_heights = []
                bold_chars = 0
                total_chars = 0
                for line in blk.get('lines', []):
                    spans = [s for s in line.get('spans', []) if s.get('text')]
                    if not spans:
                        continue
                    ltxt = _join_line_spans(spans)
                    if not ltxt:
                        continue
                    line_texts.append(ltxt)
                    lb = line.get('bbox') or blk.get('bbox')
                    nrect = _norm_rect(lb, w, h)
                    line_rects.append(nrect)
                    line_heights.append(nrect['h'])
                    for sp in spans:
                        t = sp.get('text', '').strip()
                        if not t:
                            continue
                        sz = round(float(sp.get('size') or 10.0), 1)
                        n = len(t)
                        sizes.append((sz, n))
                        size_weights[sz] = size_weights.get(sz, 0) + n
                        total_chars += n
                        if (sp.get('flags', 0) & 16) or 'bold' in (sp.get('font') or '').lower():
                            bold_chars += n
                text = _join_lines_text(line_texts)
                if not text:
                    continue
                x0 = min(r['x'] for r in line_rects)
                y0 = min(r['y'] for r in line_rects)
                x1 = max(r['x'] + r['w'] for r in line_rects)
                y1 = max(r['y'] + r['h'] for r in line_rects)
                weighted_size = (
                    sum(sz * n for sz, n in sizes) / max(1, sum(n for _, n in sizes))
                    if sizes else 10.0
                )
                entry = dict(
                    page=pno + 1,
                    text=text,
                    x0=x0, y0=y0, x1=x1, y1=y1,
                    rects=line_rects[:60],
                    font_size=weighted_size,
                    line_h=sum(line_heights) / max(1, len(line_heights)),
                    is_bold=(bold_chars / max(1, total_chars)) >= 0.7,
                    line_count=len(line_texts),
                )
                page_blocks.append(entry)
                if y1 <= 0.085 and len(text) <= 140:
                    sig = _header_footer_sig(text)
                    header_counts[sig] = header_counts.get(sig, 0) + 1
                elif y0 >= 0.915 and len(text) <= 140:
                    sig = _header_footer_sig(text)
                    footer_counts[sig] = footer_counts.get(sig, 0) + 1
            raw_pages.append(page_blocks)

    body_size = max(size_weights.items(), key=lambda kv: kv[1])[0] if size_weights else 10.0
    repeat_threshold = max(2, int(total_pages * 0.4)) if total_pages >= 3 else 999999
    repeated_headers = {s for s, c in header_counts.items() if c >= repeat_threshold}
    repeated_footers = {s for s, c in footer_counts.items() if c >= repeat_threshold}

    paragraphs = []
    scanned_pages = []
    global_idx = 0

    for pno, page_blocks in enumerate(raw_pages, start=1):
        filtered = []
        for b in page_blocks:
            text = b['text']
            # Skip standalone page numbers in top/bottom margins.
            if (b['y1'] <= 0.075 or b['y0'] >= 0.925) and _PAGE_NUM_RE.fullmatch(text):
                continue
            # Skip repeated running headers / footers across multi-page documents.
            if b['y1'] <= 0.085 and len(text) <= 140 and _header_footer_sig(text) in repeated_headers:
                continue
            if b['y0'] >= 0.915 and len(text) <= 140 and _header_footer_sig(text) in repeated_footers:
                continue
            # Skip obvious standalone formulas / noise.
            if _is_noise_or_formula(text):
                continue
            is_heading = (
                (b['font_size'] >= body_size * 1.15 and len(text) <= 220)
                or (b['is_bold'] and b['line_count'] <= 2 and len(text) <= 140 and not _ends_sentence(text))
                or (bool(_HEADING_PREFIX_RE.match(text)) and len(text) <= 110 and not _ends_sentence(text))
            )
            b['is_heading'] = is_heading
            filtered.append(b)

        ordered = _order_page_blocks(filtered)
        if not ordered:
            scanned_pages.append(pno)
        for idx, b in enumerate(ordered):
            x0, y0 = _clamp01(b['x0']), _clamp01(b['y0'])
            x1, y1 = _clamp01(b['x1']), _clamp01(b['y1'])
            w = max(0.001, min(x1 - x0, 1.0 - x0))
            h = max(0.001, min(y1 - y0, 1.0 - y0))
            bbox = dict(x=_round6(x0), y=_round6(y0), w=_round6(w), h=_round6(h))
            text = b['text']
            text_hash = hashlib.sha256(text.encode('utf-8')).hexdigest()[:16]
            paragraphs.append(dict(
                id=f'p{pno}_{idx + 1}',
                page=pno,
                index=idx,
                global_index=global_idx,
                column=b['column'],
                kind='heading' if b.get('is_heading') else 'body',
                text=text,
                text_hash=text_hash,
                bbox=bbox,
                rects=b['rects'] or [bbox],
                translatable=bool(re.search(r'[A-Za-z]', text)),
            ))
            global_idx += 1

    result = dict(
        total_pages=total_pages,
        has_text=any(p['translatable'] for p in paragraphs),
        scanned_pages=scanned_pages,
        paragraphs=paragraphs,
    )
    with _para_cache_lock:
        _para_cache[cache_key] = result
        while len(_para_cache) > _PARA_CACHE_MAX:
            _para_cache.popitem(last=False)
    return result


def _trim_tail_context(text, limit=MAX_CONTEXT_SIDE):
    s = translation._normalize(text or '').strip()
    if not s:
        return ''
    if len(s) <= limit:
        return s
    cut = s[-limit:]
    sp = cut.find(' ')
    if 0 < sp < len(cut) - 10:
        cut = cut[sp + 1:].strip()
    return cut[:limit]


def _trim_head_context(text, limit=MAX_CONTEXT_SIDE):
    s = translation._normalize(text or '').strip()
    if not s:
        return ''
    if len(s) <= limit:
        return s
    cut = s[:limit]
    sp = cut.rfind(' ')
    if sp > 10:
        cut = cut[:sp].strip()
    return cut[:limit]


def _split_long_text(text, max_chars):
    """Split long paragraphs at sentence boundaries so long text is never silently truncated."""
    cleaned = translation._normalize(text or '').strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_chars:
        return [cleaned]

    sentences = list(translation._sentences(cleaned))
    if not sentences:
        sentences = [cleaned]

    chunks = []
    current = ''
    for sent in sentences:
        if len(sent) > max_chars:
            if current:
                chunks.append(current)
                current = ''
            rem = sent
            while len(rem) > max_chars:
                window = rem[:max_chars]
                cut = max(window.rfind('; '), window.rfind(', '), window.rfind(' '))
                if cut < max_chars // 3:
                    cut = max_chars
                else:
                    cut += 1
                part = rem[:cut].strip()
                if part:
                    chunks.append(part)
                rem = rem[cut:].strip()
            if rem:
                current = rem
            continue
        if not current:
            current = sent
        elif len(current) + 1 + len(sent) <= max_chars:
            current = current + ' ' + sent
        else:
            chunks.append(current)
            current = sent
    if current:
        chunks.append(current)
    return chunks


def _split_in_half(chunk):
    sentences = list(translation._sentences(chunk))
    if len(sentences) >= 2:
        mid = len(sentences) // 2
        left = ' '.join(sentences[:mid]).strip()
        right = ' '.join(sentences[mid:]).strip()
        if left and right:
            return left, right
    mid = len(chunk) // 2
    cut = chunk.find(' ', mid)
    if cut < 0 or cut > len(chunk) - 20:
        cut = chunk.rfind(' ', 0, mid)
    if cut <= 10:
        cut = mid
    return chunk[:cut].strip(), chunk[cut:].strip()


def translate_paragraph_with_context(mod, paragraphs, target_para, mode, cancelled=lambda: False):
    """Translate a paragraph using shared local engine, glossary terms, and adjacent paragraph context."""
    text = target_para['text']
    if not re.search(r'[A-Za-z]', text):
        raise ValueError('该段落不包含英文内容，无法翻译。')

    idx = target_para['global_index']
    before_para = ''
    after_para = ''
    if idx > 0:
        prev_p = paragraphs[idx - 1]
        if prev_p['page'] >= target_para['page'] - 1:
            before_para = _trim_tail_context(prev_p['text'])
    if idx + 1 < len(paragraphs):
        next_p = paragraphs[idx + 1]
        if next_p['page'] <= target_para['page'] + 1:
            after_para = _trim_head_context(next_p['text'])

    max_chars = CONTEXT_CHUNK_LIMIT if mode == 'context' else FAST_CHUNK_LIMIT
    chunks = _split_long_text(text, max_chars)
    all_terms = {}
    if callable(getattr(mod, 'lookup_terms', None)):
        for item in mod.lookup_terms(text, limit=12):
            src = item.get('source', '').strip()
            tgt = item.get('target', '').strip()
            if src and tgt:
                all_terms.setdefault(src.casefold(), dict(source=src, target=tgt))

    def run_context_chunk(chunk_text, c_before, c_after, depth=0):
        chunk_terms = mod.lookup_terms(chunk_text, limit=12) if callable(getattr(mod, 'lookup_terms', None)) else []
        try:
            return mod.translate_context(chunk_text, c_before, c_after, chunk_terms, cancelled)
        except RuntimeError as exc:
            if '不完整' in str(exc) and len(chunk_text) > 260 and depth < 3:
                left, right = _split_in_half(chunk_text)
                if left and right:
                    l_out = run_context_chunk(left, c_before, _trim_head_context(right), depth + 1)
                    r_out = run_context_chunk(right, _trim_tail_context(left), c_after, depth + 1)
                    return (l_out.strip() + r_out.strip()).strip()
            raise

    parts = []
    for i, chunk in enumerate(chunks):
        if cancelled():
            raise TimeoutError('翻译已取消')
        if mode == 'context':
            c_before = before_para if i == 0 else _trim_tail_context(chunks[i - 1])
            c_after = after_para if i == len(chunks) - 1 else _trim_head_context(chunks[i + 1])
            out = run_context_chunk(chunk, c_before, c_after)
        else:
            out = mod.translate(chunk)
        if not isinstance(out, str) or not out.strip():
            raise RuntimeError('本机离线翻译未返回有效译文，请重试')
        parts.append(out.strip())

    translated = ''.join(parts) if len(parts) > 1 else parts[0]
    provider = '本机语境翻译' if mode == 'context' else '本机离线翻译'
    return dict(
        text=translated,
        provider=provider,
        terms=list(all_terms.values())[:12],
    )


def get_cached_translations(db, sha256, mode, model_name, g_ver):
    rows = db.execute(
        """SELECT para_id, source_hash, translated_text, provider, terms_json, updated_at
           FROM paragraph_translations
           WHERE sha256=? AND mode=? AND model_id=? AND glossary_ver=?""",
        (sha256, mode, model_name, g_ver),
    ).fetchall()
    cached = {}
    for r in rows:
        try:
            terms = json.loads(r['terms_json'] or '[]')
        except json.JSONDecodeError:
            terms = []
        cached[(r['para_id'], r['source_hash'])] = dict(
            text=r['translated_text'],
            provider=r['provider'] or ('本机语境翻译' if mode == 'context' else '本机离线翻译'),
            terms=terms,
            updated_at=r['updated_at'],
            cached=True,
        )
    return cached


def save_cached_translation(db, sha256, para, mode, model_name, g_ver, result):
    now = time.strftime('%Y-%m-%dT%H:%M:%S')
    terms_json = json.dumps(result.get('terms') or [], ensure_ascii=False)
    db.execute(
        """INSERT INTO paragraph_translations
           (sha256, para_id, page, para_index, mode, model_id, glossary_ver,
            source_hash, source_text, translated_text, provider, terms_json, updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(sha256, para_id, mode, model_id, glossary_ver, source_hash)
           DO UPDATE SET
             source_text=excluded.source_text,
             translated_text=excluded.translated_text,
             provider=excluded.provider,
             terms_json=excluded.terms_json,
             updated_at=excluded.updated_at""",
        (
            sha256, para['id'], para['page'], para['index'], mode, model_name, g_ver,
            para['text_hash'], para['text'], result['text'], result.get('provider', ''),
            terms_json, now,
        ),
    )
    return now


def clear_cached_translations(db, sha256, mode='all'):
    if mode in ('context', 'fast'):
        cur = db.execute(
            'DELETE FROM paragraph_translations WHERE sha256=? AND mode=?',
            (sha256, mode),
        )
    else:
        cur = db.execute(
            'DELETE FROM paragraph_translations WHERE sha256=?',
            (sha256,),
        )
    return cur.rowcount


def export_bilingual_markdown(paper_meta, doc_data, cached_map, mode):
    title = (paper_meta.get('title') or paper_meta.get('original_name') or '未命名论文').strip()
    author = (paper_meta.get('author') or '').strip()
    year = (paper_meta.get('year') or '').strip()
    mode_label = '语境翻译' if mode == 'context' else '快速直译'
    paras = doc_data['paragraphs']
    translatable = [p for p in paras if p['translatable']]
    translated_count = sum(1 for p in translatable if (p['id'], p['text_hash']) in cached_map)

    lines = [f'# {title}（双语对照）', '']
    meta_parts = []
    if author:
        meta_parts.append(f'作者：{author}')
    if year:
        meta_parts.append(f'年份：{year}')
    meta_parts.append(f'翻译模式：{mode_label}')
    meta_parts.append(f'已译段落：{translated_count} / {len(translatable)}')
    meta_parts.append(f'导出时间：{time.strftime("%Y-%m-%d %H:%M:%S")}')
    lines.append('> ' + ' · '.join(meta_parts))
    lines.append('')

    if not doc_data['has_text']:
        lines.append('（该 PDF 未检测到可提取文本，可能是纯图片扫描件。）')
        return '\n'.join(lines) + '\n'

    current_page = None
    for p in paras:
        if p['page'] != current_page:
            current_page = p['page']
            lines.append(f'## 第 {current_page} 页')
            lines.append('')
        cached = cached_map.get((p['id'], p['text_hash']))
        col_tag = {'left': '左栏', 'right': '右栏'}.get(p['column'], '')
        label = f'### 段落 {p["index"] + 1}' + (f'（{col_tag}）' if col_tag else '')
        lines.append(label)
        lines.append('')
        lines.append(p['text'])
        lines.append('')
        if cached and cached.get('text'):
            lines.append('**译文：**')
            lines.append('')
            lines.append(cached['text'])
        else:
            lines.append('*（尚未翻译）*')
        lines.append('')
    return '\n'.join(lines).rstrip() + '\n'


# ---------------- Glossary Management (4.4) ----------------

def _glossary_path():
    return Path(translation.GLOSSARY)


def _read_glossary_locked():
    path = _glossary_path()
    if not path.exists():
        return 'empty', [], []
    raw_bytes = path.read_bytes()
    file_ver = hashlib.sha256(raw_bytes).hexdigest()[:24]
    text = raw_bytes.decode('utf-8-sig')
    raw_lines = text.splitlines()
    entries = []
    seen = set()
    for idx, line in enumerate(raw_lines):
        stripped = line.strip()
        if not stripped or stripped.startswith('#'):
            continue
        src, sep, tgt = line.partition('=')
        if not sep:
            continue
        src_s, tgt_s = src.strip(), tgt.strip()
        if not src_s or not tgt_s:
            continue
        key = src_s.casefold()
        if key in seen:
            continue
        seen.add(key)
        entries.append(dict(source=src_s, target=tgt_s, line_no=idx))
    return file_ver, raw_lines, entries


def _write_glossary_atomic_locked(lines):
    path = _glossary_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    content = ('\n'.join(lines) + '\n') if lines else ''
    data = content.encode('utf-8')
    tmp = path.with_name(f'.{path.name}.{secrets.token_hex(6)}.tmp')
    try:
        with tmp.open('wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _validate_term_field(value, label, disallow_eq=False):
    if not isinstance(value, str):
        raise ValueError(f'{label}必须为文本')
    if '\x00' in value or '\r' in value or '\n' in value:
        raise ValueError(f'{label}不能包含换行或非法空字符')
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f'{label}不能为空')
    if len(cleaned) > MAX_TERM_LEN:
        raise ValueError(f'{label}长度不能超过 {MAX_TERM_LEN} 个字符')
    if disallow_eq:
        if '=' in cleaned:
            raise ValueError(f'{label}不能包含等号（=）')
        if cleaned.startswith('#'):
            raise ValueError(f'{label}不能以 # 开头')
    return cleaned


def _glossary_payload(file_ver, entries):
    return dict(
        version=file_ver,
        glossary_version=translation.glossary_version(),
        entries=[dict(source=e['source'], target=e['target']) for e in entries],
        path=_glossary_path().name,
    )


def list_glossary():
    with _glossary_lock:
        file_ver, _, entries = _read_glossary_locked()
        return _glossary_payload(file_ver, entries)


def add_glossary_term(payload):
    if not isinstance(payload, dict) or not set(payload).issubset({'source', 'target', 'version'}):
        raise ValueError('术语参数无效')
    source = _validate_term_field(payload.get('source'), '英文术语', disallow_eq=True)
    target = _validate_term_field(payload.get('target'), '中文译法', disallow_eq=False)
    expected_ver = payload.get('version')
    if not isinstance(expected_ver, str) or not expected_ver:
        raise ValueError('缺少术语表版本号')
    with _glossary_lock:
        file_ver, raw_lines, entries = _read_glossary_locked()
        if expected_ver != file_ver:
            raise GlossaryConflictError(
                '术语表已在其他窗口更新，请先刷新后再保存，避免覆盖',
                current=_glossary_payload(file_ver, entries),
            )
        key = source.casefold()
        if any(e['source'].casefold() == key for e in entries):
            raise ValueError(f'术语「{source}」已存在，请直接编辑原条目')
        new_lines = list(raw_lines)
        new_lines.append(f'{source}={target}')
        _write_glossary_atomic_locked(new_lines)
        new_ver, _, new_entries = _read_glossary_locked()
        return _glossary_payload(new_ver, new_entries)


def update_glossary_term(payload):
    if not isinstance(payload, dict) or not set(payload).issubset({'orig_source', 'source', 'target', 'version'}):
        raise ValueError('术语更新参数无效')
    orig_source = _validate_term_field(payload.get('orig_source'), '原英文术语', disallow_eq=True)
    source = _validate_term_field(payload.get('source'), '英文术语', disallow_eq=True)
    target = _validate_term_field(payload.get('target'), '中文译法', disallow_eq=False)
    expected_ver = payload.get('version')
    if not isinstance(expected_ver, str) or not expected_ver:
        raise ValueError('缺少术语表版本号')
    with _glossary_lock:
        file_ver, raw_lines, entries = _read_glossary_locked()
        if expected_ver != file_ver:
            raise GlossaryConflictError(
                '术语表已在其他窗口更新，请先刷新后再保存，避免覆盖',
                current=_glossary_payload(file_ver, entries),
            )
        orig_key = orig_source.casefold()
        new_key = source.casefold()
        target_entry = next((e for e in entries if e['source'].casefold() == orig_key), None)
        if not target_entry:
            raise LookupError(f'未找到术语「{orig_source}」，请刷新术语表')
        if new_key != orig_key and any(e['source'].casefold() == new_key for e in entries):
            raise ValueError(f'术语「{source}」已存在，不能重复添加')
        new_lines = list(raw_lines)
        new_lines[target_entry['line_no']] = f'{source}={target}'
        # Also remove any duplicate legacy lines matching orig_key after the first one.
        cleaned_lines = []
        for idx, line in enumerate(new_lines):
            if idx != target_entry['line_no']:
                st = line.strip()
                if st and not st.startswith('#') and '=' in line:
                    k = line.partition('=')[0].strip().casefold()
                    if k == orig_key:
                        continue
            cleaned_lines.append(line)
        _write_glossary_atomic_locked(cleaned_lines)
        new_ver, _, new_entries = _read_glossary_locked()
        return _glossary_payload(new_ver, new_entries)


def delete_glossary_term(payload):
    if not isinstance(payload, dict) or not set(payload).issubset({'source', 'version'}):
        raise ValueError('术语删除参数无效')
    source = _validate_term_field(payload.get('source'), '英文术语', disallow_eq=True)
    expected_ver = payload.get('version')
    if not isinstance(expected_ver, str) or not expected_ver:
        raise ValueError('缺少术语表版本号')
    with _glossary_lock:
        file_ver, raw_lines, entries = _read_glossary_locked()
        if expected_ver != file_ver:
            raise GlossaryConflictError(
                '术语表已在其他窗口更新，请先刷新后再删除',
                current=_glossary_payload(file_ver, entries),
            )
        del_key = source.casefold()
        if not any(e['source'].casefold() == del_key for e in entries):
            raise LookupError(f'未找到术语「{source}」，请刷新术语表')
        kept_lines = []
        for line in raw_lines:
            st = line.strip()
            if st and not st.startswith('#') and '=' in line:
                k = line.partition('=')[0].strip().casefold()
                if k == del_key:
                    continue
            kept_lines.append(line)
        _write_glossary_atomic_locked(kept_lines)
        new_ver, _, new_entries = _read_glossary_locked()
        return _glossary_payload(new_ver, new_entries)
