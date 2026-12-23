import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
import uuid
from datetime import date
import xml.etree.ElementTree as ET

import pymupdf as pdf

ROOT = Path(__file__).resolve().parents[1]
DOI = re.compile(r'\b10\.\d{4,9}/[-._;()/:A-Z0-9]+', re.I)

WATCH_CONFIG_NAME = 'watch_config.json'
WATCH_MAX_PDF_BYTES = 512 * 1024 * 1024
WATCH_MAX_RECENT_EVENTS = 20
WATCH_PART_PREFIX = '.watch-'
WATCH_PART_SUFFIX = '.part'
_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x0400)
_WIN_ABS_DRIVE_RE = re.compile(r'^[A-Za-z]:[\\/]')
_WATCH_BAD_CHARS_RE = re.compile(r'[\x00-\x1f\x7f"<>|?*]')
_WIN_DRIVE_SENSITIVE_SUBDIRS = (
    'Windows',
    'Program Files',
    'Program Files (x86)',
    'ProgramData',
    'System Volume Information',
    '$Recycle.Bin',
    'Recovery',
    'Boot',
    'EFI',
    'PerfLogs',
    'Config.Msi',
    'Windows.old',
    'MSOCache',
    'Documents and Settings',
)
_POSIX_SENSITIVE_PREFIXES = (
    '/etc', '/bin', '/sbin', '/usr', '/var', '/proc', '/sys', '/dev', '/boot', '/root', '/lib', '/lib64',
)

META_FILL_FIELDS = ('author', 'journal', 'year', 'doi')
META_FILL_LABELS = {
    'author': '作者',
    'journal': '期刊',
    'year': '年份',
    'doi': 'DOI',
}

_REF_HEADING_RE = re.compile(
    r'(?i)^(?:(?:\d+(?:\.\d+)*|[IVX]+)\.?\s+)?(?:references|bibliography|works\s+cited|参考文献|主要参考文献)(?:\s*[:：].*)?$'
)
_NEXT_LABEL_SPLIT_RE = re.compile(
    r'(?:\s*[|｜]\s*|\s*[;；]\s*|\s{2,})(?=(?:authors?|author\s+names?|journal(?:\s+(?:title|name))?|publication|published(?:\s+(?:in|date|year|online))?|venue|periodical|source(?:\s+title)?|year|date\s+of\s+publication|doi|issn|e-?issn|作者|全部作者|论文作者|期刊|期刊名称|刊名|来源期刊|发表期刊|出版物|出版年份|出版日期|发表年份|发表日期|发表时间|出版时间|年份)\s*[:：])',
    re.IGNORECASE,
)
_AUTHOR_LINE_RE = re.compile(
    r'^(?:[【\[]\s*)?(?:authors?|author(?:\(s\))?|author\s+names?|作者|全部作者|论文作者|撰稿人)(?:\s*[】\]])?\s*[:：]\s*(.+)$',
    re.IGNORECASE,
)
_AUTHOR_BRACKET_RE = re.compile(
    r'^[【\[]\s*(?:authors?|作者|全部作者|论文作者)\s*[】\]]\s*(.+)$',
    re.IGNORECASE,
)
_JOURNAL_LINE_RE = re.compile(
    r'^(?:[【\[]\s*)?(?:journal(?:\s+(?:title|name))?|publication|published\s+in|venue|periodical|source(?:\s+title)?|期刊|期刊名称|刊名|来源期刊|发表期刊|出版物)(?:\s*[】\]])?\s*[:：]\s*(.+)$',
    re.IGNORECASE,
)
_JOURNAL_BRACKET_RE = re.compile(
    r'^[【\[]\s*(?:journal|期刊|刊名|来源期刊|发表期刊)\s*[】\]]\s*(.+)$',
    re.IGNORECASE,
)
_YEAR_LINE_RE = re.compile(
    r'^(?:[【\[]\s*)?(?:published(?:\s+(?:date|year|online))?|publication\s+(?:date|year)|pub\.?\s*(?:date|year)|year|date\s+of\s+publication|出版年份|出版日期|发表年份|发表日期|发表时间|出版时间|年份)(?:\s*[】\]])?\s*[:：]\s*(.+)$',
    re.IGNORECASE,
)
_YEAR_BRACKET_RE = re.compile(
    r'^[【\[]\s*(?:published|publication\s+year|year|出版年份|发表年份|出版日期|年份)\s*[】\]]\s*(.+)$',
    re.IGNORECASE,
)
_DOI_LABEL_RE = re.compile(
    r'(?:^|[\s|｜;；,，【\[])(?:doi|digital\s+object\s+identifier|数字对象标识符)(?:[\]】])?\s*[:：]\s*(?:https?://(?:dx\.)?doi\.org/)?(10\.\d{4,9}/[-._;()/:A-Z0-9]+)',
    re.IGNORECASE,
)
_DOI_URL_RE = re.compile(
    r'https?://(?:dx\.)?doi\.org/(10\.\d{4,9}/[-._;()/:A-Z0-9]+)',
    re.IGNORECASE,
)
_AUTHOR_JUNK_RE = re.compile(
    r'(?i)^(?:unknown|none|n/?a|null|untitled|admin|administrator|user|default|'
    r'author|authors|microsoft\s+word|adobe|latex|pdflatex|xelatex|acrobat|writer|wps|pdf|anonymous)$'
)
_JOURNAL_JUNK_RE = re.compile(
    r'(?i)^(?:unknown|none|n/?a|null|untitled|draft|pdf|article|paper|manuscript|journal|期刊)$'
)
_JOURNAL_HINT_RE = re.compile(
    r'(?:'
    r'\b(?:journal|transactions|proceedings|letters|review|reviews|communications|'
    r'annals|archives|bulletin|magazine|symposium|conference|workshop|advances\s+in|'
    r'reports|nature|science|physical\s+review|applied\s+physics|acs\s+\w+|ieee\s+\w+|'
    r'acm\s+\w+|acta\s+\w+|arxiv)\b|'
    r'[\u4e00-\u9fff]{2,20}(?:学报|期刊|杂志|通讯|快报|评论)'
    r')',
    re.IGNORECASE,
)
_JOURNAL_TAIL_RE = re.compile(
    r'(?:[,;|\-–—·•\s]+(?:'
    r'(?:vol\.?|volume|no\.?|issue|pp?\.?)\s*\d.*|'
    r'第\s*\d+\s*[卷期].*|'
    r'(?:19|20)\d{2}\s*年.*|'
    r'issn\b.*|e-?issn\b.*|doi\s*[:：].*'
    r')|\s*[,;(（\[]\s*(?:19|20)\d{2}\s*[)）\]]?\s*)$',
    re.IGNORECASE,
)
_URL_OR_EMAIL_RE = re.compile(r'(?i)(?:https?://|www\.|[\w.+-]+@[\w-]+\.[\w.-]+)')


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def clean(value):
    return ' '.join((value or '').split())


def _norm_compare(value):
    return re.sub(r'[\s,;；，·•._\-–—]+', ' ', clean(value)).strip().casefold()


def _trim_next_label(raw):
    text = str(raw or '').strip()
    if not text:
        return ''
    return _NEXT_LABEL_SPLIT_RE.split(text, maxsplit=1)[0].strip()


def _normalize_doi(raw):
    text = clean(raw)
    if not text:
        return ''
    text = re.sub(r'^(?:https?://(?:dx\.)?doi\.org/|doi\s*[:：]\s*)', '', text, flags=re.IGNORECASE).strip()
    match = DOI.search(text)
    if not match:
        return ''
    doi = match[0].rstrip('.,;:')
    while doi.count(')') > doi.count('(') and doi.endswith(')'):
        doi = doi[:-1]
    while doi.count(']') > doi.count('[') and doi.endswith(']'):
        doi = doi[:-1]
    doi = doi.rstrip('.,;:').lower()
    if not doi or len(doi) > 180 or not DOI.fullmatch(doi):
        return ''
    return doi


def _clean_author(raw, title=''):
    text = clean(_trim_next_label(raw)).strip(' \t,;；:|｜—–-·•')
    if not text or len(text) < 2 or len(text) > 240:
        return ''
    if _AUTHOR_JUNK_RE.fullmatch(text):
        return ''
    if re.fullmatch(r'[\d\s.,;:()\-–—/+]+', text):
        return ''
    if _URL_OR_EMAIL_RE.search(text) or DOI.search(text):
        return ''
    if re.search(r'(?i)\.(?:pdf|docx?|tex)$', text):
        return ''
    if title and _norm_compare(text) == _norm_compare(title):
        return ''
    return text


def _clean_journal(raw, title='', require_hint=False):
    text = clean(_trim_next_label(raw))
    if not text:
        return ''
    text = re.sub(r'^(?:published\s+in|appears\s+in|in\s+proceedings\s+of)\s+', '', text, flags=re.IGNORECASE)
    text = text.strip(' \t.,;；:|｜—–-·•')
    if text.startswith('《') and text.endswith('》') and text.count('》') == 1:
        text = text[1:-1].strip()
    if not re.search(r'\barxiv\s*:', text, re.IGNORECASE):
        trimmed = _JOURNAL_TAIL_RE.sub('', text).strip(' \t.,;；:|｜—–-·•')
        if trimmed:
            text = trimmed
    if not text or len(text) < 2 or len(text) > 150:
        return ''
    if _JOURNAL_JUNK_RE.fullmatch(text):
        return ''
    if re.fullmatch(r'[\d\s.,;:()\-–—/+]+', text):
        return ''
    if _URL_OR_EMAIL_RE.search(text) or DOI.search(text):
        return ''
    if re.search(r'(?i)\.(?:pdf|docx?)$', text):
        return ''
    if require_hint:
        if len(text) > 100 or '. ' in text or not _JOURNAL_HINT_RE.search(text):
            return ''
    if title and _norm_compare(text) == _norm_compare(title):
        return ''
    return text


def _extract_valid_years(raw):
    text = DOI.sub('', clean(_trim_next_label(raw)))
    if not text:
        return []
    max_year = date.today().year + 1
    found = []
    seen = set()
    for y in re.findall(r'(?<!\d)(?:19|20)\d{2}(?!\d)', text):
        yi = int(y)
        if 1900 <= yi <= max_year and y not in seen:
            seen.add(y)
            found.append(y)
    return found


def _extract_xmp_metadata(doc):
    out = {'author': [], 'journal': [], 'year': [], 'doi': []}
    try:
        raw_xml = doc.get_xml_metadata()
    except Exception:
        return out
    if not raw_xml or not isinstance(raw_xml, str):
        return out
    try:
        root = ET.fromstring(raw_xml)
    except ET.ParseError:
        return out
    for elem in root.iter():
        tag = elem.tag.rsplit('}', 1)[-1].lower() if isinstance(elem.tag, str) else ''
        if tag == 'creator':
            names = [clean(li.text) for li in elem.iter() if isinstance(li.tag, str) and li.tag.rsplit('}', 1)[-1].lower() == 'li' and clean(li.text)]
            if names:
                out['author'].append(', '.join(names))
            elif clean(elem.text):
                out['author'].append(clean(elem.text))
        elif tag in ('publicationname', 'journaltitle'):
            if clean(elem.text):
                out['journal'].append(clean(elem.text))
        elif tag in ('publicationdate', 'coverdate'):
            if clean(elem.text):
                out['year'].append(clean(elem.text))
        elif tag in ('doi', 'identifier'):
            if clean(elem.text) and DOI.search(elem.text):
                out['doi'].append(clean(elem.text))
    return out


def _header_without_references(page_text):
    kept = []
    for raw_line in (page_text or '').splitlines():
        line = clean(raw_line)
        if not line:
            continue
        if _REF_HEADING_RE.fullmatch(line):
            break
        kept.append(line)
    header = '\n'.join(kept)[:5000]
    lines = [line for line in header.splitlines() if line]
    return header, lines


def _dedupe_values(values, key_fn=_norm_compare):
    out = []
    seen = set()
    for val in values:
        if not val:
            continue
        k = key_fn(val)
        if k and k not in seen:
            seen.add(k)
            out.append(val)
    return out


def _resolve_field_sources(meta_vals, line_vals, key_fn=_norm_compare):
    meta_u = _dedupe_values(meta_vals, key_fn)
    line_u = _dedupe_values(line_vals, key_fn)
    if len(meta_u) > 1 or len(line_u) > 1:
        return '', '', True
    if meta_u and line_u:
        if key_fn(meta_u[0]) == key_fn(line_u[0]):
            return meta_u[0], 'PDF 元数据', False
        return '', '', True
    if meta_u:
        return meta_u[0], 'PDF 元数据', False
    if line_u:
        return line_u[0], '首页标注行', False
    return '', '', False


def _extract_title_from_doc(doc, meta):
    page = doc[0]
    title = clean(meta.get('title'))
    if not title or re.search(r'(?i)^(untitled|microsoft word|未命名)|\.(pdf|docx?)$', title):
        blocks = page.get_text('dict', flags=pdf.TEXTFLAGS_DICT & ~pdf.TEXT_PRESERVE_IMAGES)['blocks']
        choices = []
        for block in blocks:
            if block['bbox'][1] > page.rect.height * .6:
                continue
            spans = [s for line in block.get('lines', []) for s in line['spans'] if s['text'].strip()]
            if spans:
                size = max(s['size'] for s in spans)
                name = clean(' '.join(s['text'] for s in spans if s['size'] >= size * .92))
                if 4 <= len(name) <= 350 and not DOI.search(name):
                    choices.append((size, name))
        title = max(choices, default=(0, ''), key=lambda x: x[0])[1]
    return title


def _extract_fields_from_doc(doc, title=''):
    meta = doc.metadata or {}
    xmp = _extract_xmp_metadata(doc)
    header, lines = _header_without_references(doc[0].get_text())

    # 1. PDF metadata values
    meta_authors = []
    a_meta = _clean_author(meta.get('author'), title)
    if a_meta:
        meta_authors.append(a_meta)
    else:
        for xa in xmp['author']:
            ca = _clean_author(xa, title)
            if ca:
                meta_authors.append(ca)

    meta_journals = []
    for raw_j in (meta.get('journal'), *xmp['journal']):
        cj = _clean_journal(raw_j, title)
        if cj:
            meta_journals.append(cj)
    for meta_key in ('subject', 'keywords'):
        raw_val = str(meta.get(meta_key) or '')
        if not raw_val.strip():
            continue
        found_labeled_j = False
        for seg in re.split(r'[\r\n|｜;；]+', raw_val):
            seg_c = clean(seg)
            m = _JOURNAL_LINE_RE.match(seg_c) or _JOURNAL_BRACKET_RE.match(seg_c)
            if m:
                cj = _clean_journal(m.group(1), title)
                if cj:
                    meta_journals.append(cj)
                    found_labeled_j = True
        if not found_labeled_j and meta_key == 'subject':
            cj = _clean_journal(raw_val, title, require_hint=True)
            if cj:
                meta_journals.append(cj)

    meta_years = []
    for xy in xmp['year']:
        meta_years.extend(_extract_valid_years(xy))
    for meta_key in ('subject', 'keywords'):
        raw_val = str(meta.get(meta_key) or '')
        for seg in re.split(r'[\r\n|｜;；]+', raw_val):
            seg_c = clean(seg)
            m = _YEAR_LINE_RE.match(seg_c) or _YEAR_BRACKET_RE.match(seg_c)
            if m:
                meta_years.extend(_extract_valid_years(m.group(1)))

    meta_dois = []
    for raw_d in (meta.get('doi'), meta.get('subject'), meta.get('keywords'), *xmp['doi']):
        if not raw_d:
            continue
        for hit in DOI.findall(str(raw_d)):
            nd = _normalize_doi(hit)
            if nd:
                meta_dois.append(nd)

    # 2. Page 1 explicit Chinese/English labeled lines (references already excluded)
    line_authors = []
    line_journals = []
    line_years = []
    line_dois = []

    for line in lines:
        for dm in _DOI_LABEL_RE.finditer(line):
            nd = _normalize_doi(dm.group(1))
            if nd:
                line_dois.append(nd)
        for um in _DOI_URL_RE.finditer(line):
            nd = _normalize_doi(um.group(1))
            if nd:
                line_dois.append(nd)

        am = _AUTHOR_LINE_RE.match(line) or _AUTHOR_BRACKET_RE.match(line)
        if am:
            ca = _clean_author(am.group(1), title)
            if ca:
                line_authors.append(ca)

        jm = _JOURNAL_LINE_RE.match(line) or _JOURNAL_BRACKET_RE.match(line)
        if jm:
            cj = _clean_journal(jm.group(1), title)
            if cj:
                line_journals.append(cj)

        ym = _YEAR_LINE_RE.match(line) or _YEAR_BRACKET_RE.match(line)
        if ym:
            line_years.extend(_extract_valid_years(ym.group(1)))

    # 3. Resolve each field strictly without guessing or adopting conflicts
    author_val, author_src, author_conflict = _resolve_field_sources(meta_authors, line_authors)
    journal_val, journal_src, journal_conflict = _resolve_field_sources(meta_journals, line_journals)
    year_val, year_src, year_conflict = _resolve_field_sources(meta_years, line_years, key_fn=str)
    if not year_val and not year_conflict:
        max_year = date.today().year + 1
        header_years = sorted({
            y for y in re.findall(r'(?<!\w)(?:19|20)\d{2}(?!\w)', DOI.sub('', header[:1800]))
            if 1900 <= int(y) <= max_year
        })
        if len(header_years) == 1:
            year_val, year_src = header_years[0], '首页文本'

    doi_val, doi_src, doi_conflict = _resolve_field_sources(meta_dois, line_dois, key_fn=str)
    if not doi_val and not doi_conflict:
        text_dois = _dedupe_values([_normalize_doi(hit) for hit in DOI.findall(header)], key_fn=str)
        if len(text_dois) == 1:
            doi_val, doi_src = text_dois[0], '首页文本'
        elif len(text_dois) > 1:
            doi_conflict = True

    return {
        'author': {'value': author_val, 'source': author_src, 'conflict': author_conflict},
        'journal': {'value': journal_val, 'source': journal_src, 'conflict': journal_conflict},
        'year': {'value': year_val, 'source': year_src, 'conflict': year_conflict},
        'doi': {'value': doi_val, 'source': doi_src, 'conflict': doi_conflict},
    }


def extract_metadata_candidates(path, existing=None):
    existing = existing if isinstance(existing, dict) else {}
    current = {f: clean(existing.get(f)) for f in META_FILL_FIELDS}
    existing_title = clean(existing.get('title'))
    with pdf.open(path, filetype='pdf') as doc:
        if not doc.is_pdf or doc.needs_pass or not len(doc):
            raise ValueError('非 PDF、加密或无页面')
        meta = doc.metadata or {}
        title = existing_title or _extract_title_from_doc(doc, meta)
        fields = _extract_fields_from_doc(doc, title)

    candidates = {}
    conflicts = []
    missing_fields = []
    for field in META_FILL_FIELDS:
        if current[field]:
            continue
        missing_fields.append(field)
        info = fields[field]
        if info['value']:
            candidates[field] = {
                'field': field,
                'label': META_FILL_LABELS[field],
                'value': info['value'],
                'source': info['source'],
            }
        elif info['conflict']:
            conflicts.append(field)

    return {
        'existing': current,
        'missing_fields': missing_fields,
        'candidates': candidates,
        'conflicts': conflicts,
    }


def extract(path):
    with pdf.open(path, filetype='pdf') as doc:
        if not doc.is_pdf or doc.needs_pass or not len(doc):
            raise ValueError('非 PDF、加密或无页面')
        meta = doc.metadata or {}
        title = _extract_title_from_doc(doc, meta)
        fields = _extract_fields_from_doc(doc, title)
        return dict(
            title=title,
            author=fields['author']['value'],
            journal=fields['journal']['value'],
            doi=fields['doi']['value'],
            year=fields['year']['value'],
            pages=len(doc),
            outline=doc.get_toc(),
            source='pdf',
        )


def safe(text):
    return re.sub(r'[\x00-\x1f<>:"/\\|?*]', '_', text).strip(' .')[:70].rstrip(' .')


PAPER_NAME_MAX_LEN = 85
PAPER_AUTHOR_MAX_LEN = 16
PAPER_SHORT_HASH_LEN = 8
_WINDOWS_ILLEGAL_RE = re.compile(r'[\x00-\x1f\x7f-\x9f<>:"/\\|?*]+')
_WINDOWS_RESERVED_RE = re.compile(r'^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)', re.IGNORECASE)
_NAME_AUTHOR_SPLIT_RE = re.compile(r'\s*(?:[;；、，,]|\band\b|&)\s*', re.IGNORECASE)
_NAME_AUTHOR_JUNK_RE = re.compile(
    r'(?i)^(?:unknown|none|n/?a|null|untitled|admin|administrator|user|default|'
    r'author|authors|anonymous|作者未知|未知|暂无|匿名|佚名)$'
)


def _is_windows_reserved(name):
    if not name:
        return False
    base = name.rstrip(' .')
    if _WINDOWS_RESERVED_RE.match(base):
        return True
    try:
        return Path(base).is_reserved()
    except (ValueError, OSError):
        return False


def _clean_name_segment(raw):
    text = str(raw or '')
    text = _WINDOWS_ILLEGAL_RE.sub(' ', text)
    text = re.sub(r'\.{2,}', ' ', text)
    text = ' '.join(text.split())
    return text.strip(' .-_')


def _truncate_name_part(text, max_len):
    if max_len <= 0:
        return ''
    if len(text) <= max_len:
        return text.strip(' .-_')
    cut = text[:max_len]
    if max_len >= 8 and len(text) > max_len and text[max_len].isascii() and text[max_len].isalnum():
        space_idx = cut.rfind(' ')
        if space_idx >= max_len // 2:
            cut = cut[:space_idx]
    return cut.rstrip(' .-_')


def _normalize_name_year(raw):
    text = clean(raw)
    if not text:
        return ''
    max_year = date.today().year + 1
    if re.fullmatch(r'(?:19|20)\d{2}', text) and 1900 <= int(text) <= max_year:
        return text
    return ''


def _normalize_name_author(raw, max_len=PAPER_AUTHOR_MAX_LEN):
    text = clean(raw)
    if not text:
        return ''
    if _AUTHOR_JUNK_RE.fullmatch(text) or _NAME_AUTHOR_JUNK_RE.fullmatch(text):
        return ''
    first = ''
    for seg in _NAME_AUTHOR_SPLIT_RE.split(text):
        cleaned = _clean_name_segment(seg)
        if not cleaned:
            continue
        if _AUTHOR_JUNK_RE.fullmatch(cleaned) or _NAME_AUTHOR_JUNK_RE.fullmatch(cleaned):
            continue
        first = cleaned
        break
    if not first:
        return ''
    return _truncate_name_part(first, max_len)


def build_paper_stem(meta=None, sha256='', *, max_len=PAPER_NAME_MAX_LEN):
    info = meta if isinstance(meta, dict) else {}
    key = str(sha256 or info.get('sha256') or '').strip().lower()
    short_hash = re.sub(r'[^0-9a-f]', '', key)[:PAPER_SHORT_HASH_LEN]
    year = _normalize_name_year(info.get('year'))
    author = _normalize_name_author(info.get('author'))
    raw_title = info.get('title')
    if not clean(raw_title) and info.get('original_name'):
        raw_title = Path(str(info.get('original_name'))).stem
    title = _clean_name_segment(raw_title)

    sep = ' - '
    if title:
        def _title_budget(cur_author):
            others = [p for p in (year, cur_author, short_hash) if p]
            return max_len - (sum(len(p) for p in others) + len(sep) * len(others))

        budget = _title_budget(author)
        min_title_budget = min(len(title), 36)
        if author and budget < min_title_budget:
            new_author_limit = len(author) - (min_title_budget - budget)
            author = _truncate_name_part(author, new_author_limit) if new_author_limit >= 4 else ''
            budget = _title_budget(author)
        title = _truncate_name_part(title, budget) if budget > 0 else ''

    parts = [p for p in (year, author, title, short_hash) if p]
    stem = sep.join(parts)
    stem = _WINDOWS_ILLEGAL_RE.sub(' ', stem)
    stem = re.sub(r'\.{2,}', ' ', stem)
    stem = ' '.join(stem.split()).strip(' .')
    if len(stem) > max_len:
        stem = stem[:max_len].rstrip(' .-_')
    if not stem or stem in ('.', '..'):
        stem = short_hash or '论文'
    if _is_windows_reserved(stem):
        stem = ('_' + stem)[:max_len].rstrip(' .')
    return stem


def build_paper_pdf_filename(meta=None, sha256='', *, max_len=PAPER_NAME_MAX_LEN):
    return build_paper_stem(meta, sha256, max_len=max_len) + '.pdf'


def stamp(path):
    info = path.stat()
    return info.st_size, info.st_mtime_ns, info.st_ino


def _now_iso():
    return time.strftime('%Y-%m-%dT%H:%M:%S')


def _is_same_or_subpath(child, parent):
    try:
        c = os.path.normcase(os.path.normpath(str(child)))
        p = os.path.normcase(os.path.normpath(str(parent)))
        return os.path.commonpath([c, p]) == p
    except ValueError:
        return False


def _same_norm_path(left, right):
    return os.path.normcase(os.path.normpath(str(left))) == os.path.normcase(os.path.normpath(str(right)))


def _windows_drive_type(drive_root):
    if os.name != 'nt':
        return 3
    try:
        import ctypes
        from ctypes import wintypes
        fn = ctypes.windll.kernel32.GetDriveTypeW
        fn.argtypes = [wintypes.LPCWSTR]
        fn.restype = wintypes.UINT
        return int(fn(drive_root))
    except Exception:
        return 3


def get_system_downloads_dir():
    if os.name == 'nt':
        try:
            import ctypes
            from ctypes import wintypes

            class _GUID(ctypes.Structure):
                _fields_ = [
                    ('Data1', wintypes.DWORD),
                    ('Data2', wintypes.WORD),
                    ('Data3', wintypes.WORD),
                    ('Data4', ctypes.c_ubyte * 8),
                ]

            folder_id = _GUID(
                0x374DE290, 0x123F, 0x4565,
                (ctypes.c_ubyte * 8)(0x91, 0x64, 0x39, 0xC4, 0x92, 0x5E, 0x46, 0x7B),
            )
            sh_fn = ctypes.windll.shell32.SHGetKnownFolderPath
            sh_fn.argtypes = [ctypes.POINTER(_GUID), wintypes.DWORD, wintypes.HANDLE, ctypes.POINTER(ctypes.c_void_p)]
            sh_fn.restype = ctypes.c_long
            free_fn = ctypes.windll.ole32.CoTaskMemFree
            free_fn.argtypes = [ctypes.c_void_p]
            free_fn.restype = None

            ptr = ctypes.c_void_p()
            hr = sh_fn(ctypes.byref(folder_id), 0, None, ctypes.byref(ptr))
            try:
                if hr == 0 and ptr.value:
                    val = ctypes.wstring_at(ptr.value)
                    if val:
                        return Path(val)
            finally:
                if ptr.value:
                    free_fn(ptr)
        except Exception:
            pass
    return Path.home() / 'Downloads'


def is_reparse_or_symlink(path):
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


def has_reparse_ancestor(path):
    target = Path(os.path.normpath(str(path)))
    parts = target.parts
    if len(parts) <= 1:
        return False
    cur = Path(parts[0])
    for part in parts[1:]:
        cur = cur / part
        try:
            if os.path.islink(cur):
                return True
            if hasattr(os.path, 'isjunction') and os.path.isjunction(cur):
                return True
            st = os.lstat(cur)
        except FileNotFoundError:
            continue
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or (getattr(st, 'st_file_attributes', 0) & _FILE_ATTRIBUTE_REPARSE_POINT):
            return True
    return False


def _is_sensitive_directory(candidate):
    target = Path(os.path.normpath(str(candidate)))
    if len(target.parts) <= 1:
        return True
    if os.name == 'nt':
        drive = target.drive
        prefix_blocked = []
        for env_key in ('SystemRoot', 'WINDIR', 'ProgramFiles', 'ProgramFiles(x86)', 'ProgramW6432', 'ProgramData'):
            raw = os.environ.get(env_key, '').strip()
            if raw:
                prefix_blocked.append(Path(os.path.normpath(raw)))
        if drive:
            drv_root = Path(drive + '\\')
            for sub in _WIN_DRIVE_SENSITIVE_SUBDIRS:
                prefix_blocked.append(drv_root / sub)
        try:
            home = Path.home()
        except Exception:
            home = None
        if home:
            for rel in (
                ('AppData', 'Roaming'),
                ('AppData', 'LocalLow'),
                ('AppData', 'Local', 'Microsoft'),
                ('AppData', 'Local', 'Packages'),
                ('AppData', 'Local', 'Programs'),
                ('.ssh',),
                ('.gnupg',),
                ('.aws',),
                ('.kube',),
                ('.azure',),
            ):
                prefix_blocked.append(home.joinpath(*rel))
        for blocked in prefix_blocked:
            if _is_same_or_subpath(target, blocked):
                return True
        exact_blocked = []
        if drive:
            exact_blocked.append(Path(drive + '\\') / 'Users')
        if home:
            if len(home.parts) > 1:
                exact_blocked.append(home.parent)
            exact_blocked.append(home / 'AppData')
            exact_blocked.append(home / 'AppData' / 'Local')
        try:
            tmp_dir = Path(tempfile.gettempdir())
            exact_blocked.append(tmp_dir)
            exact_blocked.append(Path(os.path.realpath(tmp_dir)))
        except Exception:
            pass
        for blocked in exact_blocked:
            if _same_norm_path(target, blocked):
                return True
        return False

    for blocked in _POSIX_SENSITIVE_PREFIXES:
        if _is_same_or_subpath(target, Path(blocked)):
            return True
    return False


def validate_watch_directory(raw_path, project_roots=None, *, require_exists=True):
    if not isinstance(raw_path, str):
        raise ValueError('目录路径必须为文本')
    text = raw_path.strip()
    if not text:
        raise ValueError('请填写本机绝对目录路径')
    if len(text) > 512:
        raise ValueError('目录路径过长（最多 512 个字符）')
    if _WATCH_BAD_CHARS_RE.search(text):
        raise ValueError('目录路径包含非法字符或引号')
    if text.startswith(('\\\\', '//')):
        raise ValueError('不支持网络路径（UNC）或设备路径')

    raw_parts = [seg for seg in re.split(r'[\\/]+', text) if seg]
    if '..' in raw_parts:
        raise ValueError('目录路径不能包含上级目录跳转（..）')

    if os.name == 'nt':
        if not _WIN_ABS_DRIVE_RE.match(text):
            raise ValueError('请填写完整的本机绝对路径（例如 C:\\Users\\你的用户名\\Downloads）')
        if ':' in text[2:]:
            raise ValueError('目录路径包含非法冒号字符')
        norm = os.path.normpath(text)
        drive_root = norm[:2] + '\\'
        drive_type = _windows_drive_type(drive_root)
        if drive_type == 4:
            raise ValueError('不支持网络映射盘或网络路径')
        if require_exists and drive_type in (0, 1):
            raise ValueError('指定的本机磁盘不存在或不可用')
    else:
        if not text.startswith('/'):
            raise ValueError('请填写完整的本机绝对路径')
        norm = os.path.normpath(text)

    norm_path = Path(norm)
    if len(norm_path.parts) <= 1 or _same_norm_path(norm_path, norm_path.anchor):
        raise ValueError('不允许监听磁盘根目录')

    if has_reparse_ancestor(norm_path):
        raise ValueError('不支持符号链接、目录联接或重解析点目录')

    if require_exists:
        try:
            st = os.lstat(norm_path)
        except FileNotFoundError:
            raise ValueError('目录不存在，请检查路径是否正确')
        except PermissionError:
            raise ValueError('没有权限访问该目录')
        except OSError:
            raise ValueError('无法访问该目录，请检查路径或磁盘状态')
        if stat.S_ISLNK(st.st_mode) or (getattr(st, 'st_file_attributes', 0) & _FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError('不支持符号链接、目录联接或重解析点目录')
        if not stat.S_ISDIR(st.st_mode):
            raise ValueError('指定路径不是文件夹')

    resolved = Path(os.path.realpath(norm_path))
    if str(resolved).startswith(('\\\\', '//')):
        raise ValueError('不支持网络路径（UNC）或网络映射盘')
    if len(resolved.parts) <= 1 or _same_norm_path(resolved, resolved.anchor):
        raise ValueError('不允许监听磁盘根目录')
    if has_reparse_ancestor(resolved):
        raise ValueError('不支持符号链接、目录联接或重解析点目录')

    roots = list(project_roots) if project_roots is not None else [ROOT, Path(__file__).resolve().parent]
    expanded_roots = []
    for item in roots:
        if not item:
            continue
        p = Path(item)
        expanded_roots.append(p)
        try:
            expanded_roots.append(Path(os.path.realpath(p)))
        except OSError:
            pass

    for candidate in (norm_path, resolved):
        if _is_sensitive_directory(candidate):
            raise ValueError('不允许监听系统敏感目录')
        for proot in expanded_roots:
            if _is_same_or_subpath(candidate, proot):
                raise ValueError('不允许监听 PaperSpace 项目目录、论文库或本机数据及其子目录')

    if require_exists:
        try:
            with os.scandir(resolved) as it:
                next(it, None)
        except PermissionError:
            raise ValueError('没有权限读取该目录')
        except OSError:
            raise ValueError('无法读取该目录，请检查目录状态')
        return resolved
    return resolved if resolved.exists() else norm_path


def _default_watch_config():
    return {
        'version': 1,
        'enabled': False,
        'path': '',
        'updated_at': '',
        'baseline_at': '',
        'records': {},
        'last_scan_at': '',
        'last_result': None,
        'recent_events': [],
        'last_error': '',
    }


def _normalize_watch_config(raw):
    cfg = _default_watch_config()
    if not isinstance(raw, dict):
        return cfg
    cfg['enabled'] = bool(raw.get('enabled', False))
    cfg['path'] = raw.get('path') if isinstance(raw.get('path'), str) else ''
    cfg['updated_at'] = raw.get('updated_at') if isinstance(raw.get('updated_at'), str) else ''
    cfg['baseline_at'] = raw.get('baseline_at') if isinstance(raw.get('baseline_at'), str) else ''
    cfg['last_scan_at'] = raw.get('last_scan_at') if isinstance(raw.get('last_scan_at'), str) else ''
    cfg['last_error'] = raw.get('last_error') if isinstance(raw.get('last_error'), str) else ''
    raw_last = raw.get('last_result')
    if isinstance(raw_last, dict):
        cfg['last_result'] = {
            'at': str(raw_last.get('at') or ''),
            'action': str(raw_last.get('action') or ''),
            'name': str(raw_last.get('name') or ''),
            'message': str(raw_last.get('message') or ''),
        }
    raw_events = raw.get('recent_events')
    if isinstance(raw_events, list):
        events = []
        for item in raw_events[:WATCH_MAX_RECENT_EVENTS]:
            if isinstance(item, dict):
                events.append({
                    'at': str(item.get('at') or ''),
                    'action': str(item.get('action') or ''),
                    'name': str(item.get('name') or ''),
                    'message': str(item.get('message') or ''),
                })
        cfg['recent_events'] = events
    raw_records = raw.get('records')
    if isinstance(raw_records, dict):
        cleaned = {}
        for k, v in raw_records.items():
            if not isinstance(k, str) or not k or not isinstance(v, dict):
                continue
            size = v.get('size')
            mtime_ns = v.get('mtime_ns')
            ino = v.get('ino', 0)
            if type(size) is not int or type(mtime_ns) is not int or type(ino) is not int:
                continue
            cleaned[os.path.normcase(k)] = {
                'name': str(v.get('name') or k),
                'size': size,
                'mtime_ns': mtime_ns,
                'ino': ino,
                'sha256': str(v.get('sha256') or ''),
                'status': str(v.get('status') or 'baseline'),
                'recorded_at': str(v.get('recorded_at') or ''),
            }
        cfg['records'] = cleaned
    return cfg


class Library:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.home = self.root / '论文库'
        self.local = self.root / '本机数据'
        self.error = ''
        self.box_lock = threading.Lock()
        self.watch_lock = threading.RLock()
        for folder in ['待导入', '已归档', '待确认', '重复文件', '回收站']:
            (self.home / folder).mkdir(parents=True, exist_ok=True)
        self.local.mkdir(exist_ok=True)
        self.db = sqlite3.connect(self.local / 'library.db')
        self.db.execute("""CREATE TABLE IF NOT EXISTS papers(
            sha256 TEXT PRIMARY KEY, title TEXT, author TEXT, year TEXT, doi TEXT,
            pages INTEGER, path TEXT UNIQUE, status TEXT, reason TEXT, original_name TEXT)""")
        self.db.execute('CREATE INDEX IF NOT EXISTS doi_idx ON papers(doi)')
        columns = {r[1] for r in self.db.execute('PRAGMA table_info(papers)')}
        for name in ('outline', 'imported_at', 'journal'):
            if name not in columns:
                self.db.execute(f'ALTER TABLE papers ADD COLUMN {name} TEXT')
        # Keep manually applied metadata supplements separate from catalog rebuilds and metadata.json.
        self.db.execute("""CREATE TABLE IF NOT EXISTS metadata_overrides(
            sha256 TEXT PRIMARY KEY,
            author TEXT NOT NULL DEFAULT '',
            journal TEXT NOT NULL DEFAULT '',
            year TEXT NOT NULL DEFAULT '',
            doi TEXT NOT NULL DEFAULT '',
            sources_json TEXT NOT NULL DEFAULT '{}',
            updated_at TEXT NOT NULL DEFAULT '')""")
        # The catalog is rebuilt on startup. Keep user edits in a separate table.
        self.db.execute("""CREATE TABLE IF NOT EXISTS preferences(
            sha256 TEXT PRIMARY KEY, favorite INTEGER DEFAULT 0,
            reading TEXT DEFAULT '未读', topics TEXT DEFAULT '[]')""")
        # Keep reading positions separate from catalog and manual reading status.
        self.db.execute("""CREATE TABLE IF NOT EXISTS reading_positions(
            sha256 TEXT PRIMARY KEY, page INTEGER NOT NULL,
            offset REAL NOT NULL DEFAULT 0, updated_at TEXT NOT NULL)""")
        # Keep reader highlights/annotations and freeform notes separate from catalog rebuilds.
        self.db.execute("""CREATE TABLE IF NOT EXISTS annotations(
            id TEXT PRIMARY KEY, sha256 TEXT NOT NULL, page INTEGER NOT NULL,
            color TEXT NOT NULL, quote TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '', rects TEXT NOT NULL,
            anchor_y REAL NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            version INTEGER NOT NULL DEFAULT 1)""")
        self.db.execute("""CREATE INDEX IF NOT EXISTS annotations_sha_page_idx
            ON annotations(sha256, page, anchor_y, created_at)""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS paper_notes(
            sha256 TEXT PRIMARY KEY, content TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1)""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS imported_summaries(
            sha256 TEXT PRIMARY KEY, content TEXT NOT NULL,
            updated_at TEXT NOT NULL, version INTEGER NOT NULL)""")
        # Keep paragraph translation cache separate from catalog rebuilds.
        self.db.execute("""CREATE TABLE IF NOT EXISTS paragraph_translations(
            sha256 TEXT NOT NULL,
            para_id TEXT NOT NULL,
            page INTEGER NOT NULL,
            para_index INTEGER NOT NULL,
            mode TEXT NOT NULL,
            model_id TEXT NOT NULL,
            glossary_ver TEXT NOT NULL,
            source_hash TEXT NOT NULL,
            source_text TEXT NOT NULL,
            translated_text TEXT NOT NULL,
            provider TEXT NOT NULL DEFAULT '',
            terms_json TEXT NOT NULL DEFAULT '[]',
            updated_at TEXT NOT NULL,
            PRIMARY KEY (sha256, para_id, mode, model_id, glossary_ver, source_hash))""")
        self.db.execute("""CREATE INDEX IF NOT EXISTS paragraph_translations_lookup_idx
            ON paragraph_translations(sha256, mode, model_id, glossary_ver, page, para_index)""")
        # Keep AI paper summaries separate from catalog rebuilds.
        self.db.execute("""CREATE TABLE IF NOT EXISTS paper_summaries(
            sha256 TEXT NOT NULL,
            model_id TEXT NOT NULL,
            summary_version TEXT NOT NULL,
            summary_json TEXT NOT NULL,
            coverage_json TEXT NOT NULL DEFAULT '{}',
            outline_json TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (sha256, model_id, summary_version))""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS paper_animations(
            sha256 TEXT PRIMARY KEY,
            animation_json TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'ai',
            updated_at TEXT NOT NULL)""")
        self.covers = self.local / '缩略图'
        self.covers.mkdir(exist_ok=True)
        self.seen = {}
        self.watch_config_path = self.local / WATCH_CONFIG_NAME
        self._watch_pending = {}
        self._watch_last_scan_at = ''
        self._watch_runtime_error = ''
        self._watch_config = self.load_watch_config()
        self.cleanup_watch_parts()
        self.rebuild()

    def _load_override(self, key):
        row = self.db.execute(
            'SELECT author, journal, year, doi FROM metadata_overrides WHERE sha256=?',
            (key,),
        ).fetchone()
        if not row:
            return {}
        return dict(
            author=clean(row[0]),
            journal=clean(row[1]),
            year=clean(row[2]),
            doi=clean(row[3]),
        )

    def index(self, m, folder):
        key = m['sha256']
        override = self._load_override(key)
        author = clean(m.get('author')) or override.get('author', '')
        journal = clean(m.get('journal')) or override.get('journal', '')
        year = clean(m.get('year')) or override.get('year', '')
        doi = clean(m.get('doi')) or override.get('doi', '')
        self.db.execute('''INSERT OR REPLACE INTO papers
                        (sha256,title,author,journal,year,doi,pages,path,status,reason,original_name,outline,imported_at)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                        (key, m['title'], author, journal, year, doi,
                         m['pages'], (folder / 'original.pdf').relative_to(self.home).as_posix(),
                         m['status'], m['reason'], m['original_name'],
                         json.dumps(m.get('outline', [])), m.get('imported_at', '')))
        if not re.fullmatch('[0-9a-f]{64}', key) or not m['pages']:
            return
        cover = self.covers / (key + '.jpg')
        if not cover.exists():
            try:
                with pdf.open(folder / 'original.pdf') as doc:
                    page = doc[0]
                    scale = 240 / max(page.rect.width, page.rect.height, 1)
                    data = page.get_pixmap(matrix=pdf.Matrix(scale, scale)).tobytes('jpeg')
                tmp = cover.with_suffix('.tmp')
                tmp.write_bytes(data)
                tmp.replace(cover)
            except Exception as exc:
                print('缩略图生成失败', exc, flush=True)

    def rebuild(self):
        with self.db:
            self.db.execute('DELETE FROM papers')
            for area in ('已归档', '待确认'):
                for p in (self.home / area).rglob('metadata.json'):
                    try:
                        if (p.parent / 'original.pdf').is_file():
                            self.index(json.loads(p.read_text(encoding='utf-8-sig')), p.parent)
                    except (ValueError, KeyError, OSError, TypeError) as e:
                        print('索引异常', p, e, flush=True)

    def _allocate_folder(self, base, folder_name, key, uid):
        base_resolved = base.resolve()
        for attempt in range(8):
            if attempt == 0:
                name = folder_name
            else:
                tag = uid[:8] if attempt == 1 else uuid.uuid4().hex[:8]
                suffix = '-' + tag
                head = folder_name[:PAPER_NAME_MAX_LEN - len(suffix)].rstrip(' .-_')
                if not head or _is_windows_reserved(head):
                    head = key[:PAPER_SHORT_HASH_LEN] or 'paper'
                name = head + suffix
            name = name.strip(' .')
            if not name or name in ('.', '..') or '/' in name or '\\' in name or _is_windows_reserved(name):
                continue
            dest = base / name
            if dest.parent.resolve() != base_resolved:
                raise ValueError('无效的归档目录名')
            if not dest.exists():
                return dest
        raise FileExistsError('无法分配唯一归档目录名')

    def ingest(self, path, before):
        uid = uuid.uuid4().hex
        stage = self.local / ('import-' + uid)
        stage.mkdir()
        try:
            copy = stage / 'original.pdf'
            shutil.copyfile(path, copy)
            key = digest(copy)
            if stamp(path) != before or digest(path) != key:
                return
            row = self.db.execute('SELECT path FROM papers WHERE sha256=?', (key,)).fetchone()
            if row and (self.home / row[0]).is_file() and digest(self.home / row[0]) == key:
                dest = self.home / '重复文件' / (uid[:10] + '-' + safe(path.stem) + '.pdf')
                copy.rename(dest)
                label = '重复'
            else:
                reason = ''
                try:
                    m = extract(copy)
                    if not m['title']:
                        reason = '未识别标题'
                    if m['doi'] and self.db.execute('SELECT 1 FROM papers WHERE doi=? AND sha256<>?',
                                                    (m['doi'], key)).fetchone():
                        reason = 'DOI 相同，文件不同'
                except Exception as e:
                    m = dict(title='', author='', journal='', year='', doi='', pages=0, outline=[], source='filename')
                    reason = '无法解析，请检查文件或密码 ' + str(e)[:160]
                m.update(sha256=key, original_name=path.name, title=m['title'] or path.stem,
                         status='pending' if reason else 'unread', reason=reason,
                         imported_at=time.strftime('%Y-%m-%dT%H:%M:%S'))
                year_dir = _normalize_name_year(m.get('year'))
                base = self.home / '待确认' if reason else self.home / '已归档' / (year_dir or '年份未知')
                base.mkdir(parents=True, exist_ok=True)
                folder_name = build_paper_stem(m, key)
                dest = self._allocate_folder(base, folder_name, key, uid)
                (stage / 'metadata.json').write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding='utf8')
                (stage / 'notes.md').write_text('# ' + m['title'] + '\n\n', encoding='utf8')
                stage.rename(dest)
                with self.db:
                    self.index(m, dest)
                label = '待确认' if reason else '已入库'
            print(label, path.name, '→', dest.relative_to(self.home), flush=True)
            if stamp(path) == before and digest(path) == key and stamp(path) == before:
                path.unlink()
        finally:
            if stage.exists():
                shutil.rmtree(stage)

    def scan(self):
        current = {}
        for p in (self.home / '待导入').iterdir():
            if p.suffix.lower() != '.pdf' or p.is_symlink() or not p.is_file():
                continue
            try:
                state = stamp(p)
                if state[0] and self.seen.get(p) == state:
                    self.ingest(p, state)
                else:
                    current[p] = state
            except Exception as e:
                self.error = str(e)
                print('稍后重试', p.name, e, flush=True)
        self.seen = current

    def watch_project_roots(self):
        return [self.root, self.home, self.local, ROOT, Path(__file__).resolve().parent]

    def validate_watch_path(self, raw_path, *, require_exists=True):
        return validate_watch_directory(
            raw_path,
            project_roots=self.watch_project_roots(),
            require_exists=require_exists,
        )

    def cleanup_watch_parts(self):
        inbox = self.home / '待导入'
        try:
            for entry in os.scandir(inbox):
                if entry.name.startswith(WATCH_PART_PREFIX) and entry.name.endswith(WATCH_PART_SUFFIX):
                    try:
                        if not entry.is_symlink() and entry.is_file(follow_symlinks=False):
                            os.unlink(entry.path)
                    except OSError:
                        pass
        except OSError:
            pass
        try:
            prefix = '.' + WATCH_CONFIG_NAME + '.'
            for entry in os.scandir(self.local):
                if entry.name.startswith(prefix) and entry.name.endswith('.tmp'):
                    try:
                        if not entry.is_symlink() and entry.is_file(follow_symlinks=False):
                            os.unlink(entry.path)
                    except OSError:
                        pass
        except OSError:
            pass

    def load_watch_config(self):
        with self.watch_lock:
            if not self.watch_config_path.exists():
                self._watch_runtime_error = ''
                return _default_watch_config()
            try:
                if is_reparse_or_symlink(self.watch_config_path):
                    raise ValueError('配置文件不能是符号链接或重解析点')
                raw = json.loads(self.watch_config_path.read_text(encoding='utf-8-sig'))
                if not isinstance(raw, dict):
                    raise ValueError('配置文件格式异常')
                cfg = _normalize_watch_config(raw)
                self._watch_runtime_error = cfg.get('last_error', '')
                return cfg
            except Exception:
                self._watch_runtime_error = '自动导入配置文件损坏，已暂时停用，请重新保存设置'
                return _default_watch_config()

    def _save_watch_config_unlocked(self, cfg):
        # Never evict a baseline entry: eviction would import pre-existing files.
        events = cfg.get('recent_events')
        if isinstance(events, list) and len(events) > WATCH_MAX_RECENT_EVENTS:
            cfg['recent_events'] = events[:WATCH_MAX_RECENT_EVENTS]
        tmp = self.local / f'.{WATCH_CONFIG_NAME}.{uuid.uuid4().hex[:10]}.tmp'
        try:
            tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding='utf-8')
            os.replace(tmp, self.watch_config_path)
        finally:
            tmp.unlink(missing_ok=True)

    def _append_watch_event_unlocked(self, cfg, action, message, name='', at=''):
        stamp_at = at or _now_iso()
        event = {'at': stamp_at, 'action': action, 'name': name, 'message': message}
        cfg['last_result'] = event
        events = cfg.setdefault('recent_events', [])
        events.insert(0, event)
        if len(events) > WATCH_MAX_RECENT_EVENTS:
            del events[WATCH_MAX_RECENT_EVENTS:]

    def capture_watch_baseline(self, watch_dir):
        now = _now_iso()
        records = {}
        with os.scandir(watch_dir) as it:
            for entry in it:
                if not entry.name.lower().endswith('.pdf'):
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
                records[os.path.normcase(entry.name)] = {
                    'name': entry.name,
                    'size': int(st.st_size),
                    'mtime_ns': int(st.st_mtime_ns),
                    'ino': int(st.st_ino),
                    'sha256': '',
                    'status': 'baseline',
                    'recorded_at': now,
                }
        return records

    def configure_watch(self, enabled, path):
        if type(enabled) is not bool:
            raise ValueError('启用开关必须为布尔值')
        if not isinstance(path, str):
            raise ValueError('目录路径必须为文本')
        raw_path = path.strip()
        with self.watch_lock:
            cfg = self._watch_config
            now = _now_iso()
            if enabled:
                watch_dir = self.validate_watch_path(raw_path, require_exists=True)
                norm_new = str(watch_dir)
                was_same = bool(cfg.get('enabled')) and bool(cfg.get('path')) and _same_norm_path(cfg['path'], norm_new)
                if was_same:
                    cfg['path'] = norm_new
                    cfg['updated_at'] = now
                    cfg['last_error'] = ''
                    self._watch_runtime_error = ''
                else:
                    baseline = self.capture_watch_baseline(watch_dir)
                    cfg['enabled'] = True
                    cfg['path'] = norm_new
                    cfg['updated_at'] = now
                    cfg['baseline_at'] = now
                    cfg['records'] = baseline
                    cfg['last_error'] = ''
                    self._watch_runtime_error = ''
                    self._watch_pending.clear()
                    msg = f'已启用监听，已将现有 {len(baseline)} 篇 PDF 记为基线（不导入），此后新增稳定 PDF 将自动导入'
                    self._append_watch_event_unlocked(cfg, 'baseline', msg, at=now)
            else:
                if raw_path:
                    if cfg.get('path') and _same_norm_path(raw_path, cfg['path']):
                        keep_path = cfg['path']
                    else:
                        keep_path = str(self.validate_watch_path(raw_path, require_exists=False))
                else:
                    keep_path = ''
                cfg['enabled'] = False
                cfg['path'] = keep_path
                cfg['updated_at'] = now
                cfg['baseline_at'] = ''
                cfg['records'] = {}
                cfg['last_error'] = ''
                self._watch_runtime_error = ''
                self._watch_pending.clear()
                self._append_watch_event_unlocked(cfg, 'disabled', '已停用下载目录自动导入', at=now)
            self._save_watch_config_unlocked(cfg)
            return self.get_watch_status()

    def _watch_state_fields_unlocked(self):
        cfg = self._watch_config
        enabled = bool(cfg.get('enabled'))
        error = self._watch_runtime_error or cfg.get('last_error', '')
        pending_count = len(self._watch_pending)
        if not enabled:
            state = 'disabled'
            state_label = '已停用'
        elif error:
            state = 'error'
            state_label = '目录或文件异常（自动重试中）'
        elif pending_count > 0:
            state = 'waiting'
            state_label = f'等待 {pending_count} 个文件稳定'
        else:
            state = 'watching'
            state_label = '运行中（仅程序运行时扫描）'
        records = cfg.get('records') or {}
        baseline_count = sum(1 for r in records.values() if r.get('status') == 'baseline')
        return {
            'enabled': enabled,
            'path': cfg.get('path', ''),
            'state': state,
            'state_label': state_label,
            'baseline_count': baseline_count,
            'tracked_count': len(records),
            'pending_count': pending_count,
            'updated_at': cfg.get('updated_at', ''),
            'baseline_at': cfg.get('baseline_at', ''),
            'last_scan_at': self._watch_last_scan_at or cfg.get('last_scan_at', ''),
            'last_result': dict(cfg['last_result']) if isinstance(cfg.get('last_result'), dict) else None,
            'recent_events': [dict(e) for e in (cfg.get('recent_events') or [])[:10]],
            'error': error,
            'max_file_mb': WATCH_MAX_PDF_BYTES // (1024 * 1024),
        }

    def get_watch_summary(self):
        with self.watch_lock:
            return self._watch_state_fields_unlocked()

    def get_watch_status(self):
        default_dir = get_system_downloads_dir()
        default_str = str(default_dir)
        default_usable = False
        try:
            default_str = str(self.validate_watch_path(default_str, require_exists=True))
            default_usable = True
        except ValueError:
            default_usable = False
        with self.watch_lock:
            data = self._watch_state_fields_unlocked()
            data['default_downloads_dir'] = default_str
            data['default_downloads_usable'] = default_usable
            return data

    def _paper_exists_by_sha(self, sha256):
        row = self.db.execute('SELECT path FROM papers WHERE sha256=?', (sha256,)).fetchone()
        if not row:
            return False
        existing = self.home / row[0]
        try:
            return existing.is_file() and digest(existing) == sha256
        except OSError:
            return False

    def _pending_inbox_has_sha(self, sha256):
        inbox = self.home / '待导入'
        try:
            with os.scandir(inbox) as it:
                for entry in it:
                    if not entry.name.lower().endswith('.pdf'):
                        continue
                    try:
                        if entry.is_symlink():
                            continue
                        st = os.lstat(entry.path)
                        if not stat.S_ISREG(st.st_mode):
                            continue
                        if digest(Path(entry.path)) == sha256:
                            return True
                    except OSError:
                        continue
        except OSError:
            return False
        return False

    def _stage_watch_pdf(self, src_path, expected_sig):
        src = Path(src_path)
        try:
            st = os.lstat(src)
        except FileNotFoundError:
            return {'status': 'changed', 'reason': '源文件已移除'}
        except OSError:
            return {'status': 'retry', 'reason': '文件暂不可访问，稍后重试'}
        if stat.S_ISLNK(st.st_mode) or (getattr(st, 'st_file_attributes', 0) & _FILE_ATTRIBUTE_REPARSE_POINT):
            return {'status': 'skip_link', 'reason': '已忽略链接或重解析点'}
        if not stat.S_ISREG(st.st_mode):
            return {'status': 'skip_link', 'reason': '不是常规文件'}
        if (int(st.st_size), int(st.st_mtime_ns), int(st.st_ino)) != expected_sig:
            return {'status': 'changed', 'reason': '文件仍在写入，等待稳定'}
        if st.st_size <= 0:
            return {'status': 'changed', 'reason': '空文件，等待稳定'}
        if st.st_size > WATCH_MAX_PDF_BYTES:
            return {'status': 'too_large', 'reason': f'超过 {WATCH_MAX_PDF_BYTES // (1024 * 1024)} MB 大小限制'}

        box = self.home / '待导入'
        box.mkdir(parents=True, exist_ok=True)
        tmp = box / f'{WATCH_PART_PREFIX}{uuid.uuid4().hex[:16]}{WATCH_PART_SUFFIX}'
        hasher = hashlib.sha256()
        total = 0
        head = b''
        try:
            try:
                src_fh = src.open('rb')
            except PermissionError:
                return {'status': 'retry', 'reason': '文件正在被占用，稍后自动重试'}
            except FileNotFoundError:
                return {'status': 'changed', 'reason': '源文件已移除'}
            except OSError:
                return {'status': 'retry', 'reason': '文件读取受阻，稍后自动重试'}

            with src_fh:
                fst = os.fstat(src_fh.fileno())
                if (int(fst.st_size), int(fst.st_mtime_ns), int(fst.st_ino)) != expected_sig:
                    return {'status': 'changed', 'reason': '文件仍在写入，等待稳定'}
                with tmp.open('xb') as out:
                    while True:
                        chunk = src_fh.read(256 * 1024)
                        if not chunk:
                            break
                        if len(head) < 1024:
                            head += chunk[:1024 - len(head)]
                            if len(head) >= 5 and b'%PDF-' not in head and len(head) >= 1024:
                                return {'status': 'invalid', 'reason': '文件内容不是有效的 PDF'}
                        total += len(chunk)
                        if total > WATCH_MAX_PDF_BYTES:
                            return {'status': 'too_large', 'reason': f'超过 {WATCH_MAX_PDF_BYTES // (1024 * 1024)} MB 大小限制'}
                        hasher.update(chunk)
                        out.write(chunk)

            if b'%PDF-' not in head:
                return {'status': 'invalid', 'reason': '文件内容不是有效的 PDF'}

            try:
                st_after = os.lstat(src)
            except OSError:
                return {'status': 'changed', 'reason': '复制后源文件状态变化，稍后重试'}
            if stat.S_ISLNK(st_after.st_mode) or (getattr(st_after, 'st_file_attributes', 0) & _FILE_ATTRIBUTE_REPARSE_POINT):
                return {'status': 'skip_link', 'reason': '已忽略链接或重解析点'}
            if (int(st_after.st_size), int(st_after.st_mtime_ns), int(st_after.st_ino)) != expected_sig or total != expected_sig[0]:
                return {'status': 'changed', 'reason': '文件在复制期间发生变化，稍后重试'}

            # A stalled download can have a valid header and a stable size.
            # An invalid signature is reconsidered whenever the source changes.
            with tmp.open('rb') as staged:
                staged.seek(max(0, total - 4096))
                if b'%%EOF' not in staged.read():
                    return {'status':'invalid','reason':'PDF 尚不完整，文件更新后重试'}
            try:
                with pdf.open(tmp, filetype='pdf') as doc:
                    if not doc.is_pdf or doc.needs_pass or not len(doc):
                        return {'status':'invalid','reason':'PDF 加密或无可读页面'}
                    doc.load_page(0)
            except Exception:
                return {'status':'invalid','reason':'PDF 无法读取，文件更新后重试'}
            sha = hasher.hexdigest()
            if self._paper_exists_by_sha(sha):
                return {'status': 'skipped_exists', 'sha256': sha, 'reason': '论文库已存在相同文件，已跳过'}
            if self._pending_inbox_has_sha(sha):
                return {'status': 'defer', 'sha256': sha, 'reason': '相同文件已在待导入队列中，稍后确认'}

            stem = safe(src.stem) or '论文'
            with self.box_lock:
                dest = box / (stem + '.pdf')
                if dest.exists() or dest.is_reserved():
                    dest = box / f'{uuid.uuid4().hex[:10]}-{stem}.pdf'
                os.replace(tmp, dest)
            return {'status': 'queued', 'sha256': sha, 'dest_name': dest.name, 'reason': '已送入待导入队列'}
        except PermissionError:
            return {'status': 'retry', 'reason': '文件正在被占用，稍后自动重试'}
        except OSError as exc:
            return {'status': 'retry', 'reason': f'临时复制受阻，稍后自动重试：{exc}'}
        finally:
            tmp.unlink(missing_ok=True)

    def watch_scan(self):
        with self.watch_lock:
            cfg = self._watch_config
            if not cfg.get('enabled') or not cfg.get('path'):
                self._watch_pending.clear()
                return {'enabled': False, 'queued': 0, 'skipped': 0, 'pending': 0, 'error': ''}

            now = _now_iso()
            self._watch_last_scan_at = now
            try:
                watch_dir = self.validate_watch_path(cfg['path'], require_exists=True)
            except ValueError as exc:
                self._watch_pending.clear()
                err_msg = f'监听目录暂不可用（恢复后将自动重试）：{exc}'
                self._watch_runtime_error = err_msg
                if cfg.get('last_error') != err_msg:
                    cfg['last_error'] = err_msg
                    cfg['last_scan_at'] = now
                    self._save_watch_config_unlocked(cfg)
                return {'enabled': True, 'queued': 0, 'skipped': 0, 'pending': 0, 'error': err_msg}

            try:
                with os.scandir(watch_dir) as it:
                    entries = sorted(it, key=lambda e: os.path.normcase(e.name))
            except OSError as exc:
                self._watch_pending.clear()
                err_msg = f'监听目录读取失败（恢复后将自动重试）：{exc}'
                self._watch_runtime_error = err_msg
                if cfg.get('last_error') != err_msg:
                    cfg['last_error'] = err_msg
                    cfg['last_scan_at'] = now
                    self._save_watch_config_unlocked(cfg)
                return {'enabled': True, 'queued': 0, 'skipped': 0, 'pending': 0, 'error': err_msg}

            records = cfg.setdefault('records', {})
            next_pending = {}
            queued = 0
            skipped = 0
            dirty = False
            transient_error = ''

            for entry in entries:
                if not entry.name.lower().endswith('.pdf'):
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

                norm_name = os.path.normcase(entry.name)
                sig = (int(st.st_size), int(st.st_mtime_ns), int(st.st_ino))
                rec = records.get(norm_name)
                if rec and (rec.get('size'), rec.get('mtime_ns'), rec.get('ino')) == sig:
                    continue

                if st.st_size == 0:
                    next_pending[norm_name] = sig
                    continue

                if self._watch_pending.get(norm_name) != sig:
                    next_pending[norm_name] = sig
                    continue

                if st.st_size > WATCH_MAX_PDF_BYTES:
                    records[norm_name] = {
                        'name': entry.name,
                        'size': sig[0],
                        'mtime_ns': sig[1],
                        'ino': sig[2],
                        'sha256': '',
                        'status': 'skipped_too_large',
                        'recorded_at': now,
                    }
                    self._append_watch_event_unlocked(
                        cfg,
                        'skipped_too_large',
                        f'已跳过（超过 {WATCH_MAX_PDF_BYTES // (1024 * 1024)} MB）：{entry.name}',
                        name=entry.name,
                        at=now,
                    )
                    skipped += 1
                    dirty = True
                    continue

                res = self._stage_watch_pdf(Path(entry.path), sig)
                status = res['status']
                if status == 'queued':
                    records[norm_name] = {
                        'name': entry.name,
                        'size': sig[0],
                        'mtime_ns': sig[1],
                        'ino': sig[2],
                        'sha256': res.get('sha256', ''),
                        'status': 'queued',
                        'recorded_at': now,
                    }
                    self._append_watch_event_unlocked(
                        cfg,
                        'queued',
                        f'已送入待导入：{entry.name}',
                        name=entry.name,
                        at=now,
                    )
                    queued += 1
                    dirty = True
                elif status == 'skipped_exists':
                    records[norm_name] = {
                        'name': entry.name,
                        'size': sig[0],
                        'mtime_ns': sig[1],
                        'ino': sig[2],
                        'sha256': res.get('sha256', ''),
                        'status': 'skipped_exists',
                        'recorded_at': now,
                    }
                    self._append_watch_event_unlocked(
                        cfg,
                        'skipped_exists',
                        f'已跳过（论文库已存在）：{entry.name}',
                        name=entry.name,
                        at=now,
                    )
                    skipped += 1
                    dirty = True
                elif status in ('invalid', 'too_large'):
                    records[norm_name] = {
                        'name': entry.name,
                        'size': sig[0],
                        'mtime_ns': sig[1],
                        'ino': sig[2],
                        'sha256': '',
                        'status': 'skipped_' + status,
                        'recorded_at': now,
                    }
                    self._append_watch_event_unlocked(
                        cfg,
                        'skipped_' + status,
                        f'已跳过（{res["reason"]}）：{entry.name}',
                        name=entry.name,
                        at=now,
                    )
                    skipped += 1
                    dirty = True
                elif status in ('retry', 'defer'):
                    next_pending[norm_name] = sig
                    if status == 'retry' and not transient_error:
                        transient_error = f'{entry.name}：{res["reason"]}'
                elif status == 'changed':
                    pass

            self._watch_pending = next_pending
            self._watch_runtime_error = transient_error
            if cfg.get('last_error', '') != transient_error:
                cfg['last_error'] = transient_error
                dirty = True
            if dirty:
                cfg['last_scan_at'] = now
                self._save_watch_config_unlocked(cfg)
            return {
                'enabled': True,
                'queued': queued,
                'skipped': skipped,
                'pending': len(next_pending),
                'error': transient_error,
            }


    def get_paper_animation(self, sha256):
        db = sqlite3.connect(self.local / 'library.db', timeout=10)
        try:
            row = db.execute(
                'SELECT animation_json, source, updated_at FROM paper_animations WHERE sha256=?',
                (sha256,),
            ).fetchone()
        finally:
            db.close()
        if not row:
            return None
        try:
            data = json.loads(row[0])
        except Exception:
            return None
        return dict(animation=data, source=row[1] or 'ai', updated_at=row[2] or '')

    def save_paper_animation(self, sha256, animation_data, source='ai'):
        now = time.strftime('%Y-%m-%dT%H:%M:%S')
        raw = json.dumps(animation_data, ensure_ascii=False, separators=(',', ':'))
        db = sqlite3.connect(self.local / 'library.db', timeout=10)
        try:
            with db:
                db.execute(
                    """INSERT INTO paper_animations(sha256, animation_json, source, updated_at)
                       VALUES(?, ?, ?, ?)
                       ON CONFLICT(sha256) DO UPDATE SET
                       animation_json=excluded.animation_json,
                       source=excluded.source,
                       updated_at=excluded.updated_at""",
                    (sha256, raw, source, now),
                )
        finally:
            db.close()
        return dict(animation=animation_data, source=source, updated_at=now)

    def delete_paper_animation(self, sha256):
        db = sqlite3.connect(self.local / 'library.db', timeout=10)
        try:
            with db:
                db.execute('DELETE FROM paper_animations WHERE sha256=?', (sha256,))
        finally:
            db.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--once', action='store_true')
    parser.add_argument('--list', action='store_true')
    args = parser.parse_args()
    import msvcrt
    local = ROOT / '本机数据'
    local.mkdir(exist_ok=True)
    with (local / 'scan.lock').open('a+b') as lock:
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            print('已有程序运行，请先关闭原窗口。')
            return
        lib = Library(ROOT)
        try:
            if not args.list:
                print('正在监控', lib.home / '待导入', '  按 Ctrl+C 停止', flush=True)
                lib.watch_scan()
                lib.scan()
                while True:
                    time.sleep(3)
                    lib.watch_scan()
                    lib.scan()
                    if args.once:
                        break
            for row in lib.db.execute('SELECT status,year,title,reason FROM papers ORDER BY year DESC'):
                print(*row)
        except KeyboardInterrupt:
            print('已停止')
        finally:
            lib.db.close()


if __name__ == '__main__':
    main()

