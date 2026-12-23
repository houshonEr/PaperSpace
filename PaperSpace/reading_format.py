"""PaperSpace reading export formatter (Markdown & native DOCX).

Standard-library-only renderer for PaperSpace single-paper reading reports.
Public entry point:
    render(report, sections, fmt, base_url="") -> bytes
"""

from __future__ import annotations

import datetime
import html
import io
import re
import urllib.parse
import zipfile
from typing import Any
from xml.sax.saxutils import escape as _xml_escape
from xml.sax.saxutils import quoteattr as _xml_quoteattr

SECTION_ORDER: tuple[str, ...] = (
    "meta",
    "abstract",
    "imported",
    "ai",
    "outline",
    "notes",
    "annotations",
    "bilingual",
)

SECTION_TITLES: dict[str, str] = {
    "meta": "论文信息",
    "abstract": "论文摘要",
    "imported": "导入总结",
    "ai": "本机 AI 总结",
    "outline": "章节大纲",
    "notes": "整篇笔记",
    "annotations": "高亮与批注",
    "bilingual": "双语译文",
}

_DEFAULT_TITLE = "未命名论文"

# XML 1.0 forbids C0 controls other than \t (0x09), \n (0x0A), \r (0x0D),
# DEL (0x7F), UTF-16 surrogates, and U+FFFE/U+FFFF.
_INVALID_XML_CHARS_RE = re.compile(
    r"[\x00-\x08\x0e-\x1f\x7f\ud800-\udfff\ufffe\uffff]"
)
_LINE_BREAK_CTRL_RE = re.compile(r"[\x0b\x0c]")

_TRUSTED_DOI_HOSTS = frozenset({"doi.org", "dx.doi.org", "www.doi.org"})
_TRUSTED_READER_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_DANGEROUS_SCHEMES = frozenset({"javascript", "vbscript", "data", "file"})

_DOI_PREFIX_RE = re.compile(r"^(\s*DOI\s*[:：]\s*)(.+)$", re.IGNORECASE)
_HTML_TAG_START_RE = re.compile(r"<(?=[a-zA-Z/!?])")
_REF_DEF_RE = re.compile(
    r"^[ ]{0,3}\[([^\]]+)\]:[ \t]*<?([^\s>]+)>?(?:[ \t]+(?:\"[^\"]*\"|'[^']*'|\([^)]*\)))?[ \t]*$"
)
_FENCE_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_ATX_HEADING_RE = re.compile(r"^[ ]{0,3}(#{1,6})(?:[ \t]+(.*?))?[ \t]*#*[ \t]*$")
_HR_RE = re.compile(r"^[ ]{0,3}(?:(\*[ \t]*){3,}|(-[ \t]*){3,}|(_[ \t]*){3,})$")
_UL_RE = re.compile(r"^([ \t]*)[-*+][ \t]+(.*)$")
_OL_RE = re.compile(r"^([ \t]*)\d+[.)][ \t]+(.*)$")
_BQ_RE = re.compile(r"^[ ]{0,3}>[ ]?(.*)$")
_TABLE_SEP_RE = re.compile(r"^[ \t]*\|?(?:[ \t]*:?-{3,}:?[ \t]*\|)+[ \t]*:?-{3,}:?[ \t]*\|?[ \t]*$")
_TABLE_SINGLE_COL_SEP_RE = re.compile(r"^[ \t]*\|[ \t]*:?-{3,}:?[ \t]*\|[ \t]*$")


# ---------------------------------------------------------------------------
# Text & URL sanitization helpers
# ---------------------------------------------------------------------------


def _sanitize_text(value: Any) -> str:
    """Normalize line endings and strip characters forbidden in XML 1.0."""
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    if not text:
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _LINE_BREAK_CTRL_RE.sub("\n", text)
    text = _INVALID_XML_CHARS_RE.sub("", text)
    return text


def _sanitize_single_line(value: Any) -> str:
    """Sanitize text and collapse all whitespace/newlines into single spaces."""
    text = _sanitize_text(value)
    return re.sub(r"\s+", " ", text).strip()


def _normalize_page(value: Any) -> int | None:
    """Return a positive page number or None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        s = value.strip()
        if s.isdigit():
            n = int(s)
            return n if n > 0 else None
    return None


def _has_control_or_space(url: str) -> bool:
    return any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url)


def _is_trusted_doi_url(url: str) -> bool:
    if not url:
        return False
    u = _sanitize_text(url).strip()
    if not u or _has_control_or_space(u):
        return False
    try:
        parsed = urllib.parse.urlsplit(u)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("https", "http"):
        return False
    host = (parsed.hostname or "").lower()
    if host not in _TRUSTED_DOI_HOSTS:
        return False
    if not parsed.path or not parsed.path.strip("/"):
        return False
    return True


def _is_trusted_reader_url(url: str) -> bool:
    if not url:
        return False
    u = _sanitize_text(url).strip()
    if not u or _has_control_or_space(u):
        return False
    try:
        parsed = urllib.parse.urlsplit(u)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    if host not in _TRUSTED_READER_HOSTS:
        return False
    if not parsed.path.startswith("/reader/") or len(parsed.path) <= len("/reader/"):
        return False
    return True


def _is_trusted_url(url: str) -> bool:
    return _is_trusted_doi_url(url) or _is_trusted_reader_url(url)


def _normalize_base_url(base_url: Any) -> str:
    """Validate and normalize reader base_url; return '' when empty or untrusted."""
    if not base_url:
        return ""
    u = _sanitize_text(base_url).strip()
    if not u:
        return ""
    # Strip any existing fragment before validating and appending #page=N.
    if "#" in u:
        u = u.split("#", 1)[0]
    u = u.rstrip("/")
    if not _is_trusted_reader_url(u):
        return ""
    return u


def _page_link_url(norm_base_url: str, page: int | None) -> str:
    if not norm_base_url or page is None:
        return ""
    return f"{norm_base_url}#page={page}"


def _url_scheme(url: str) -> str:
    cleaned = html.unescape(_sanitize_text(url)).strip()
    if not cleaned:
        return ""
    # Strip ASCII control/whitespace that browsers/renderers ignore in schemes
    compact = re.sub(r"[\s\x00-\x1f]+", "", cleaned)
    colon = compact.find(":")
    if colon <= 0:
        return ""
    scheme = compact[:colon].lower()
    if re.fullmatch(r"[a-z][a-z0-9+.-]*", scheme):
        return scheme
    return ""


def _split_doi_text(text: str, trusted_url: str) -> tuple[str, str]:
    """Split 'DOI: 10.xxxx/...' into (prefix, link_label) when applicable."""
    if not text:
        return ("", trusted_url)
    m = _DOI_PREFIX_RE.match(text)
    if m and _is_trusted_doi_url(trusted_url):
        return (m.group(1), m.group(2).strip())
    return ("", text)


def _block_has_content(block: Any) -> bool:
    if not isinstance(block, dict):
        return False
    text = _sanitize_text(block.get("text", ""))
    if text.strip():
        return True
    url = _sanitize_text(block.get("url", "")).strip()
    if url and _is_trusted_url(url):
        return True
    if _normalize_page(block.get("page")) is not None:
        return True
    return False


def _iter_selected_sections(
    report: dict[str, Any], sections: Any
) -> list[tuple[str, str, list[dict[str, Any]]]]:
    """Return ordered list of (sec_id, heading_title, non_empty_blocks)."""
    raw_sections = report.get("sections") if isinstance(report, dict) else None
    if not isinstance(raw_sections, dict):
        raw_sections = {}

    sec_ids = SECTION_ORDER if sections is None else sections
    result: list[tuple[str, str, list[dict[str, Any]]]] = []
    seen: set[str] = set()
    for sec_id in sec_ids:
        if not isinstance(sec_id, str) or sec_id in seen:
            continue
        seen.add(sec_id)
        if sec_id not in SECTION_TITLES:
            continue
        blocks = raw_sections.get(sec_id)
        if not isinstance(blocks, list):
            continue
        valid_blocks = [b for b in blocks if _block_has_content(b)]
        if not valid_blocks:
            continue
        result.append((sec_id, SECTION_TITLES[sec_id], valid_blocks))
    return result


# ---------------------------------------------------------------------------
# Markdown sanitization & rendering (fmt == "md")
# ---------------------------------------------------------------------------


def _neutralize_html_outside_code(line: str) -> str:
    """Escape raw HTML tags/comments while leaving inline code spans untouched."""
    return _HTML_TAG_START_RE.sub("&lt;", line)


def _find_closing_paren(s: str, start: int) -> int:
    """Find matching ')' for a markdown link/image destination starting after '('."""
    i = start
    n = len(s)
    depth = 1
    in_angle = False
    quote: str | None = None
    while i < n:
        ch = s[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if quote:
            if ch == quote:
                quote = None
            i += 1
            continue
        if in_angle:
            if ch == ">":
                in_angle = False
            i += 1
            continue
        if ch == "<" and i == start:
            in_angle = True
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch
            i += 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _extract_md_link_dest(raw_inner: str) -> str:
    """Extract URL destination from the inside of '(...)' in a Markdown link."""
    s = raw_inner.strip()
    if not s:
        return ""
    if s.startswith("<"):
        end = s.find(">")
        if end != -1:
            return s[1:end].strip()
    parts = s.split(None, 1)
    return parts[0] if parts else ""


def _image_placeholder(alt: str) -> str:
    clean_alt = _sanitize_single_line(alt)
    return f"[图片: {clean_alt}]" if clean_alt else "[图片]"


def _sanitize_md_inline_segment(
    segment: str,
    refs: dict[str, str],
    image_ref_ids: set[str],
) -> str:
    """Sanitize a non-code inline Markdown segment:
    - Neutralize all Markdown images (inline and reference-style)
    - Neutralize dangerous URI schemes in links (javascript:, data:, vbscript:, file:)
    - Escape raw HTML tags/comments/autolinks
    """
    out: list[str] = []
    i = 0
    n = len(segment)
    while i < n:
        ch = segment[i]

        # Preserve escaped characters as-is (except \< followed by tag handled harmlessly)
        if ch == "\\" and i + 1 < n:
            out.append(segment[i : i + 2])
            i += 2
            continue

        # Inline code span: preserve verbatim
        if ch == "`":
            j = i
            while j < n and segment[j] == "`":
                j += 1
            ticks = segment[i:j]
            end = segment.find(ticks, j)
            if end != -1:
                out.append(segment[i : end + len(ticks)])
                i = end + len(ticks)
                continue
            out.append(ticks)
            i = j
            continue

        # Markdown image: ![alt](url) or ![alt][ref] or ![alt][]
        if ch == "!" and i + 1 < n and segment[i + 1] == "[":
            close_bracket = _find_matching_bracket(segment, i + 1)
            if close_bracket != -1:
                alt_raw = segment[i + 2 : close_bracket]
                after = close_bracket + 1
                if after < n and segment[after] == "(":
                    close_paren = _find_closing_paren(segment, after + 1)
                    if close_paren != -1:
                        out.append(_image_placeholder(_neutralize_html_outside_code(alt_raw)))
                        i = close_paren + 1
                        continue
                if after < n and segment[after] == "[":
                    close_ref = segment.find("]", after + 1)
                    if close_ref != -1:
                        ref_key = (segment[after + 1 : close_ref] or alt_raw).strip().lower()
                        if ref_key:
                            image_ref_ids.add(ref_key)
                        out.append(_image_placeholder(_neutralize_html_outside_code(alt_raw)))
                        i = close_ref + 1
                        continue
                # Shortcut reference image ![alt]
                ref_key = alt_raw.strip().lower()
                if ref_key and ref_key in refs:
                    image_ref_ids.add(ref_key)
                    out.append(_image_placeholder(_neutralize_html_outside_code(alt_raw)))
                    i = after
                    continue

        # Markdown link: [label](url) or [label][ref]
        if ch == "[":
            close_bracket = _find_matching_bracket(segment, i)
            if close_bracket != -1:
                label_raw = segment[i + 1 : close_bracket]
                after = close_bracket + 1
                if after < n and segment[after] == "(":
                    close_paren = _find_closing_paren(segment, after + 1)
                    if close_paren != -1:
                        dest = _extract_md_link_dest(segment[after + 1 : close_paren])
                        sanitized_label = _sanitize_md_inline_segment(
                            label_raw, refs, image_ref_ids
                        )
                        scheme = _url_scheme(dest)
                        if scheme in _DANGEROUS_SCHEMES:
                            out.append(sanitized_label)
                        else:
                            # Escape any '<' in destination just in case
                            safe_dest = _HTML_TAG_START_RE.sub(
                                "&lt;", segment[after + 1 : close_paren]
                            )
                            out.append(f"[{sanitized_label}]({safe_dest})")
                        i = close_paren + 1
                        continue
                if after < n and segment[after] == "[":
                    close_ref = segment.find("]", after + 1)
                    if close_ref != -1:
                        ref_label = segment[after + 1 : close_ref]
                        ref_key = (ref_label or label_raw).strip().lower()
                        dest = refs.get(ref_key, "")
                        sanitized_label = _sanitize_md_inline_segment(
                            label_raw, refs, image_ref_ids
                        )
                        if dest and _url_scheme(dest) in _DANGEROUS_SCHEMES:
                            out.append(sanitized_label)
                        else:
                            out.append(f"[{sanitized_label}][{ref_label}]")
                        i = close_ref + 1
                        continue

        # Raw HTML tag/comment/autolink start
        if ch == "<" and i + 1 < n and re.match(r"[a-zA-Z/!?]", segment[i + 1]):
            out.append("&lt;")
            i += 1
            continue

        out.append(ch)
        i += 1

    return "".join(out)


def _find_matching_bracket(s: str, open_idx: int) -> int:
    """Find matching ']' for '[' at open_idx, respecting escapes, code spans, and nested []."""
    i = open_idx + 1
    n = len(s)
    depth = 1
    while i < n:
        ch = s[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "`":
            j = i
            while j < n and s[j] == "`":
                j += 1
            ticks = s[i:j]
            end = s.find(ticks, j)
            if end != -1:
                i = end + len(ticks)
                continue
            i = j
            continue
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _collect_md_refs(lines: list[str]) -> dict[str, str]:
    """Collect reference link/image definitions outside fenced code blocks."""
    refs: dict[str, str] = {}
    in_fence: str | None = None
    for line in lines:
        fm = _FENCE_RE.match(line)
        if fm:
            marker = fm.group(1)
            if in_fence is None:
                in_fence = marker[0] * len(marker)
            elif line.lstrip().startswith(in_fence[0] * len(in_fence)) and not line.strip()[len(in_fence) :].strip(in_fence[0]):
                in_fence = None
            continue
        if in_fence is not None:
            continue
        rm = _REF_DEF_RE.match(line)
        if rm:
            key = rm.group(1).strip().lower()
            if key and key not in refs:
                refs[key] = rm.group(2).strip()
    return refs


def _is_fence_close(line: str, fence_char: str, fence_len: int) -> bool:
    stripped = line.strip()
    return (
        len(stripped) >= fence_len
        and all(c == fence_char for c in stripped)
        and (len(line) - len(line.lstrip(" "))) <= 3
    )


def _sanitize_md_for_markdown(
    raw_md: str, *, heading_min_level: int = 3, heading_shift: int = 1
) -> str:
    """Sanitize a user Markdown fragment for safe Markdown output.

    Preserves headings, emphasis, lists, quotes, tables, inline/fenced code,
    and normal links, while preventing raw HTML execution, remote image loads,
    and dangerous link schemes.
    """
    text = _sanitize_text(raw_md).strip("\n")
    if not text.strip():
        return ""
    lines = text.split("\n")
    refs = _collect_md_refs(lines)
    image_ref_ids: set[str] = set()

    # First pass: sanitize content lines outside fenced code blocks
    processed: list[tuple[bool, str, str | None]] = []  # (is_ref_def, line, ref_key)
    in_fence: tuple[str, int] | None = None
    for line in lines:
        if in_fence is not None:
            processed.append((False, line, None))
            if _is_fence_close(line, in_fence[0], in_fence[1]):
                in_fence = None
            continue

        fm = _FENCE_RE.match(line)
        if fm:
            marker = fm.group(1)
            in_fence = (marker[0], len(marker))
            # Neutralize any HTML in fence info string just in case
            safe_info = _HTML_TAG_START_RE.sub("&lt;", fm.group(2))
            lead = line[: line.find(marker)]
            processed.append((False, f"{lead}{marker}{safe_info}", None))
            continue

        rm = _REF_DEF_RE.match(line)
        if rm:
            key = rm.group(1).strip().lower()
            dest = rm.group(2).strip()
            if _url_scheme(dest) in _DANGEROUS_SCHEMES:
                # Drop dangerous reference definition
                continue
            processed.append((True, _HTML_TAG_START_RE.sub("&lt;", line), key))
            continue

        # Keep embedded Markdown headings under their report section.
        line = re.sub(
            r"^(#{1,6})(?=[ \t])",
            lambda m: "#" * min(6, max(heading_min_level, len(m[1]) + heading_shift)),
            line,
        )
        sanitized = _sanitize_md_inline_segment(line, refs, image_ref_ids)
        processed.append((False, sanitized, None))

    # Second pass: drop reference definitions that belonged to neutralized images
    out_lines: list[str] = []
    for is_ref, line, key in processed:
        if is_ref and key in image_ref_ids:
            continue
        out_lines.append(line)

    return "\n".join(out_lines).strip("\n")


def _escape_md_plain_text(text: str) -> str:
    """Sanitize plain (non-md) block text for safe Markdown output."""
    s = _sanitize_text(text)
    # Neutralize raw HTML tags/comments
    s = _HTML_TAG_START_RE.sub("&lt;", s)
    # Neutralize any accidental Markdown image syntax in plain text
    s = re.sub(r"!\[([^\]]*)\]\([^)]*\)", lambda m: _image_placeholder(m.group(1)), s)
    return s


def _escape_md_link_label(label: str) -> str:
    s = _escape_md_plain_text(label)
    return s.replace("[", "\\[").replace("]", "\\]")


def _format_md_page_suffix(page: int | None, norm_base_url: str) -> str:
    if page is None:
        return ""
    url = _page_link_url(norm_base_url, page)
    if url:
        return f"（[第 {page} 页]({url})）"
    return f"（第 {page} 页）"


def _format_md_text_with_url(text: str, raw_url: Any) -> str:
    url = _sanitize_text(raw_url).strip()
    if url and _is_trusted_url(url):
        prefix, label = _split_doi_text(text, url)
        safe_prefix = _escape_md_plain_text(prefix)
        safe_label = _escape_md_link_label(label)
        return f"{safe_prefix}[{safe_label}]({url})"
    return _escape_md_plain_text(text)


def _render_markdown(
    title: str,
    selected: list[tuple[str, str, list[dict[str, Any]]]],
    norm_base_url: str,
) -> bytes:
    parts: list[str] = []
    safe_title = _escape_md_plain_text(title)
    parts.append(f"# {safe_title}")

    for _sec_id, sec_title, blocks in selected:
        parts.append("")
        parts.append(f"## {sec_title}")

        prev_kind: str | None = None
        for block in blocks:
            kind = block.get("kind")
            if not isinstance(kind, str):
                kind = "p"
            kind = kind.strip().lower()
            if kind not in ("p", "h", "quote", "md", "item"):
                kind = "p"

            raw_text = _sanitize_text(block.get("text", ""))
            page = _normalize_page(block.get("page"))
            raw_url = block.get("url")
            page_suffix = _format_md_page_suffix(page, norm_base_url)

            if kind == "h":
                heading_text = _sanitize_single_line(raw_text)
                body = _format_md_text_with_url(heading_text, raw_url)
                if page_suffix:
                    body = f"{body} {page_suffix}" if body else page_suffix
                if body:
                    parts.append("")
                    parts.append(f"### {body}")
                prev_kind = "h"

            elif kind == "item":
                if prev_kind != "item":
                    parts.append("")
                item_text = raw_text.strip()
                if "\n" in item_text:
                    lines = item_text.split("\n")
                    first = _format_md_text_with_url(lines[0], raw_url)
                    rest = [_escape_md_plain_text(ln) for ln in lines[1:]]
                    if page_suffix:
                        rest[-1] = f"{rest[-1]} {page_suffix}".strip()
                    parts.append(f"- {first}")
                    for rline in rest:
                        parts.append(f"  {rline}" if rline else "")
                else:
                    body = _format_md_text_with_url(item_text, raw_url)
                    if page_suffix:
                        body = f"{body} {page_suffix}" if body else page_suffix
                    parts.append(f"- {body}")
                prev_kind = "item"

            elif kind == "quote":
                parts.append("")
                q_text = raw_text.strip("\n")
                if not q_text.strip() and raw_url:
                    q_lines = [_format_md_text_with_url("", raw_url)]
                else:
                    raw_lines = q_text.split("\n")
                    trusted_u = _sanitize_text(raw_url).strip()
                    if trusted_u and _is_trusted_url(trusted_u):
                        if len(raw_lines) == 1:
                            q_lines = [_format_md_text_with_url(raw_lines[0], trusted_u)]
                        else:
                            q_lines = [_escape_md_plain_text(ln) for ln in raw_lines]
                            q_lines.append(f"[{trusted_u}]({trusted_u})")
                    else:
                        q_lines = [_escape_md_plain_text(ln) for ln in raw_lines]
                if page_suffix:
                    if q_lines and q_lines[-1].strip():
                        q_lines[-1] = f"{q_lines[-1]} {page_suffix}"
                    else:
                        q_lines.append(page_suffix)
                for ql in q_lines:
                    parts.append(f"> {ql}" if ql.strip() else ">")
                prev_kind = "quote"

            elif kind == "md":
                parts.append("")
                cleaned_md = _sanitize_md_for_markdown(raw_text)
                if cleaned_md:
                    parts.append(cleaned_md)
                if raw_url and _is_trusted_url(_sanitize_text(raw_url).strip()):
                    u = _sanitize_text(raw_url).strip()
                    if u not in cleaned_md:
                        parts.append("")
                        parts.append(f"[{u}]({u})")
                if page_suffix:
                    parts.append("")
                    parts.append(page_suffix)
                prev_kind = "md"

            else:  # "p"
                parts.append("")
                p_text = raw_text.strip("\n")
                if not p_text.strip():
                    body = _format_md_text_with_url("", raw_url)
                    if page_suffix:
                        body = f"{body} {page_suffix}" if body else page_suffix
                    if body:
                        parts.append(body)
                else:
                    paras = re.split(r"\n{2,}", p_text)
                    trusted_u = _sanitize_text(raw_url).strip()
                    has_trusted_u = bool(trusted_u and _is_trusted_url(trusted_u))
                    for idx, para in enumerate(paras):
                        if idx > 0:
                            parts.append("")
                        if idx == 0 and len(paras) == 1 and "\n" not in para:
                            rendered = _format_md_text_with_url(para, raw_url)
                        else:
                            rendered = _escape_md_plain_text(para)
                            if idx == len(paras) - 1 and has_trusted_u and trusted_u not in p_text:
                                rendered = f"{rendered} [{trusted_u}]({trusted_u})"
                        if idx == len(paras) - 1 and page_suffix:
                            rendered = f"{rendered} {page_suffix}".strip()
                        parts.append(rendered)
                prev_kind = "p"

    doc = "\n".join(parts).rstrip("\n") + "\n"
    return doc.encode("utf-8")


# ---------------------------------------------------------------------------
# Inline Markdown parser for DOCX
# ---------------------------------------------------------------------------


class _InlineToken:
    __slots__ = ("text", "bold", "italic", "strike", "code", "url")

    def __init__(
        self,
        text: str,
        *,
        bold: bool = False,
        italic: bool = False,
        strike: bool = False,
        code: bool = False,
        url: str = "",
    ) -> None:
        self.text = text
        self.bold = bold
        self.italic = italic
        self.strike = strike
        self.code = code
        self.url = url


def _is_word_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def _parse_inline_md(
    text: str,
    refs: dict[str, str],
    *,
    bold: bool = False,
    italic: bool = False,
    strike: bool = False,
    depth: int = 0,
) -> list[_InlineToken]:
    """Parse inline Markdown into formatted runs for DOCX.

    - Supports **bold**, __bold__, *italic*, _italic_, ***bold+italic***,
      ~~strike~~, `code`, escaped characters, images (neutralized to text),
      and links (only trusted DOI/reader URLs become hyperlinks).
    - Linear/bounded recursion; never loses content.
    """
    tokens: list[_InlineToken] = []
    if not text:
        return tokens
    if depth > 6:
        tokens.append(_InlineToken(text, bold=bold, italic=italic, strike=strike))
        return tokens

    buf: list[str] = []

    def flush() -> None:
        if buf:
            tokens.append(
                _InlineToken("".join(buf), bold=bold, italic=italic, strike=strike)
            )
            buf.clear()

    i = 0
    n = len(text)
    while i < n:
        ch = text[i]

        # Backslash escape
        if ch == "\\" and i + 1 < n and text[i + 1] in "\\`*_{}[]()#+-.!~|<>":
            buf.append(text[i + 1])
            i += 2
            continue

        # Inline code span
        if ch == "`":
            j = i
            while j < n and text[j] == "`":
                j += 1
            ticks = text[i:j]
            end = text.find(ticks, j)
            if end != -1:
                flush()
                code_content = text[j:end]
                if len(code_content) >= 2 and code_content.startswith(" ") and code_content.endswith(" ") and code_content.strip():
                    code_content = code_content[1:-1]
                tokens.append(
                    _InlineToken(
                        code_content,
                        bold=bold,
                        italic=italic,
                        strike=strike,
                        code=True,
                    )
                )
                i = end + len(ticks)
                continue
            buf.append(ticks)
            i = j
            continue

        # Image: ![alt](url) or ![alt][ref] -> plain text placeholder, NEVER loaded
        if ch == "!" and i + 1 < n and text[i + 1] == "[":
            close_b = _find_matching_bracket(text, i + 1)
            if close_b != -1:
                alt_raw = text[i + 2 : close_b]
                after = close_b + 1
                if after < n and text[after] == "(":
                    close_p = _find_closing_paren(text, after + 1)
                    if close_p != -1:
                        buf.append(_image_placeholder(alt_raw))
                        i = close_p + 1
                        continue
                if after < n and text[after] == "[":
                    close_r = text.find("]", after + 1)
                    if close_r != -1:
                        buf.append(_image_placeholder(alt_raw))
                        i = close_r + 1
                        continue
                if alt_raw.strip().lower() in refs:
                    buf.append(_image_placeholder(alt_raw))
                    i = after
                    continue

        # Link: [label](url) or [label][ref]
        if ch == "[":
            close_b = _find_matching_bracket(text, i)
            if close_b != -1:
                label_raw = text[i + 1 : close_b]
                after = close_b + 1
                dest: str | None = None
                next_i = -1
                if after < n and text[after] == "(":
                    close_p = _find_closing_paren(text, after + 1)
                    if close_p != -1:
                        dest = _extract_md_link_dest(text[after + 1 : close_p])
                        next_i = close_p + 1
                elif after < n and text[after] == "[":
                    close_r = text.find("]", after + 1)
                    if close_r != -1:
                        ref_key = (text[after + 1 : close_r] or label_raw).strip().lower()
                        if ref_key in refs:
                            dest = refs[ref_key]
                            next_i = close_r + 1
                if dest is not None and next_i != -1:
                    flush()
                    inner_tokens = _parse_inline_md(
                        label_raw,
                        refs,
                        bold=bold,
                        italic=italic,
                        strike=strike,
                        depth=depth + 1,
                    )
                    if _is_trusted_url(dest):
                        # Trusted DOI or reader link -> real hyperlink
                        if inner_tokens:
                            for tok in inner_tokens:
                                tokens.append(
                                    _InlineToken(
                                        tok.text,
                                        bold=tok.bold,
                                        italic=tok.italic,
                                        strike=tok.strike,
                                        code=tok.code,
                                        url=dest,
                                    )
                                )
                        else:
                            tokens.append(
                                _InlineToken(
                                    dest,
                                    bold=bold,
                                    italic=italic,
                                    strike=strike,
                                    url=dest,
                                )
                            )
                    else:
                        # Untrusted external or dangerous link -> plain text only, NO hyperlink
                        if inner_tokens:
                            tokens.extend(inner_tokens)
                        elif dest and _url_scheme(dest) not in _DANGEROUS_SCHEMES:
                            tokens.append(
                                _InlineToken(
                                    dest, bold=bold, italic=italic, strike=strike
                                )
                            )
                    i = next_i
                    continue

        # Bold+Italic ***...*** or ___...___
        if text.startswith("***", i) or (
            text.startswith("___", i)
            and (i == 0 or not _is_word_char(text[i - 1]))
        ):
            delim = text[i : i + 3]
            end = text.find(delim, i + 3)
            if (
                end != -1
                and end > i + 3
                and not text[i + 3].isspace()
                and not text[end - 1].isspace()
                and (
                    delim == "***"
                    or end + 3 >= n
                    or not _is_word_char(text[end + 3])
                )
            ):
                flush()
                tokens.extend(
                    _parse_inline_md(
                        text[i + 3 : end],
                        refs,
                        bold=True,
                        italic=True,
                        strike=strike,
                        depth=depth + 1,
                    )
                )
                i = end + 3
                continue

        # Bold **...** or __...__
        if text.startswith("**", i) or (
            text.startswith("__", i)
            and (i == 0 or not _is_word_char(text[i - 1]))
        ):
            delim = text[i : i + 2]
            end = text.find(delim, i + 2)
            if (
                end != -1
                and end > i + 2
                and not text[i + 2].isspace()
                and not text[end - 1].isspace()
                and (
                    delim == "**"
                    or end + 2 >= n
                    or not _is_word_char(text[end + 2])
                )
            ):
                flush()
                tokens.extend(
                    _parse_inline_md(
                        text[i + 2 : end],
                        refs,
                        bold=True,
                        italic=italic,
                        strike=strike,
                        depth=depth + 1,
                    )
                )
                i = end + 2
                continue

        # Strikethrough ~~...~~
        if text.startswith("~~", i):
            end = text.find("~~", i + 2)
            if (
                end != -1
                and end > i + 2
                and not text[i + 2].isspace()
                and not text[end - 1].isspace()
            ):
                flush()
                tokens.extend(
                    _parse_inline_md(
                        text[i + 2 : end],
                        refs,
                        bold=bold,
                        italic=italic,
                        strike=True,
                        depth=depth + 1,
                    )
                )
                i = end + 2
                continue

        # Italic *...* or _..._
        if ch in ("*", "_") and not (i + 1 < n and text[i + 1] == ch):
            if ch == "_" and i > 0 and _is_word_char(text[i - 1]):
                buf.append(ch)
                i += 1
                continue
            end = text.find(ch, i + 1)
            if (
                end != -1
                and end > i + 1
                and not text[i + 1].isspace()
                and not text[end - 1].isspace()
                and (ch == "*" or end + 1 >= n or not _is_word_char(text[end + 1]))
            ):
                flush()
                tokens.extend(
                    _parse_inline_md(
                        text[i + 1 : end],
                        refs,
                        bold=bold,
                        italic=True,
                        strike=strike,
                        depth=depth + 1,
                    )
                )
                i = end + 1
                continue

        buf.append(ch)
        i += 1

    flush()
    return tokens


# ---------------------------------------------------------------------------
# Native OOXML DOCX Builder (std-lib only)
# ---------------------------------------------------------------------------


_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"

# Page geometry: US Letter portrait (8.5 x 11 in) with ~2 cm (1134 twips) margins.
# Printable width = 12240 - 2 * 1134 = 9972 twips.
_PAGE_WIDTH_TWIPS = 12240
_PAGE_HEIGHT_TWIPS = 15840
_MARGIN_TWIPS = 1134
_CONTENT_WIDTH_TWIPS = _PAGE_WIDTH_TWIPS - 2 * _MARGIN_TWIPS


def _xml_text_run(
    text: str,
    *,
    bold: bool = False,
    italic: bool = False,
    strike: bool = False,
    code: bool = False,
    rstyle: str = "",
    color: str = "",
    size_hp: int | None = None,
) -> str:
    """Build a <w:r> element preserving spaces, tabs, and soft line breaks."""
    rpr_parts: list[str] = []
    if rstyle:
        rpr_parts.append(f'<w:rStyle w:val="{rstyle}"/>')
    if code:
        rpr_parts.append(
            '<w:rFonts w:ascii="Consolas" w:hAnsi="Consolas" w:eastAsia="微软雅黑" w:cs="Consolas"/>'
        )
    if bold:
        rpr_parts.append("<w:b/><w:bCs/>")
    if italic:
        rpr_parts.append("<w:i/><w:iCs/>")
    if strike:
        rpr_parts.append("<w:strike/>")
    if color:
        rpr_parts.append(f'<w:color w:val="{color}"/>')
    if size_hp is not None:
        rpr_parts.append(f'<w:sz w:val="{size_hp}"/><w:szCs w:val="{size_hp}"/>')
    elif code:
        rpr_parts.append('<w:sz w:val="19"/><w:szCs w:val="19"/>')
    if code:
        rpr_parts.append('<w:shd w:val="clear" w:color="auto" w:fill="F0F2F5"/>')

    rpr = f"<w:rPr>{''.join(rpr_parts)}</w:rPr>" if rpr_parts else ""

    # Emit lines and tabs cleanly inside the run
    content_parts: list[str] = []
    lines = text.split("\n")
    for li, line in enumerate(lines):
        if li > 0:
            content_parts.append("<w:br/>")
        segs = line.split("\t")
        for si, seg in enumerate(segs):
            if si > 0:
                content_parts.append("<w:tab/>")
            if seg:
                content_parts.append(
                    f'<w:t xml:space="preserve">{_xml_escape(seg)}</w:t>'
                )

    if not content_parts:
        return ""
    return f"<w:r>{rpr}{''.join(content_parts)}</w:r>"


class _DocxBuilder:
    """Minimal, standards-compliant OOXML WordprocessingML generator."""

    def __init__(self, title: str, *, include_heading4: bool = False) -> None:
        self.title = title
        self._include_heading4 = include_heading4
        self._body_elements: list[str] = []
        self._last_elem_is_table = False
        self._hyperlinks: dict[str, str] = {}  # url -> rId
        self._next_rid = 4  # rId1=styles, rId2=numbering, rId3=settings
        self._ordered_num_ids: list[int] = []  # allocated numIds >= 2 for ordered lists
        self._next_num_id = 2

    def new_ordered_list_id(self) -> int:
        nid = self._next_num_id
        self._next_num_id += 1
        self._ordered_num_ids.append(nid)
        return nid

    def _register_hyperlink(self, url: str) -> str:
        """Register a trusted hyperlink URL and return its relationship ID."""
        if not _is_trusted_url(url):
            raise ValueError(f"Refusing untrusted hyperlink target: {url!r}")
        rid = self._hyperlinks.get(url)
        if rid is None:
            rid = f"rId{self._next_rid}"
            self._next_rid += 1
            self._hyperlinks[url] = rid
        return rid

    def make_hyperlink_xml(
        self,
        label: str,
        url: str,
        *,
        bold: bool = False,
        italic: bool = False,
        strike: bool = False,
        code: bool = False,
        size_hp: int | None = None,
    ) -> str:
        if not label:
            return ""
        if not _is_trusted_url(url):
            return _xml_text_run(
                label,
                bold=bold,
                italic=italic,
                strike=strike,
                code=code,
                size_hp=size_hp,
            )
        rid = self._register_hyperlink(url)
        run = _xml_text_run(
            label,
            bold=bold,
            italic=italic,
            strike=strike,
            code=code,
            rstyle="Hyperlink",
            size_hp=size_hp,
        )
        return f'<w:hyperlink r:id="{rid}" w:history="1">{run}</w:hyperlink>'

    def make_page_runs_xml(self, page: int | None, norm_base_url: str) -> str:
        if page is None:
            return ""
        url = _page_link_url(norm_base_url, page)
        label = f"第 {page} 页"
        if url:
            return (
                _xml_text_run(" （", color="595959", size_hp=20)
                + self.make_hyperlink_xml(label, url, size_hp=20)
                + _xml_text_run("）", color="595959", size_hp=20)
            )
        return _xml_text_run(f" （{label}）", color="595959", size_hp=20)

    def make_inline_runs_xml(self, tokens: list[_InlineToken]) -> str:
        parts: list[str] = []
        for tok in tokens:
            if not tok.text:
                continue
            if tok.url and _is_trusted_url(tok.url):
                parts.append(
                    self.make_hyperlink_xml(
                        tok.text,
                        tok.url,
                        bold=tok.bold,
                        italic=tok.italic,
                        strike=tok.strike,
                        code=tok.code,
                    )
                )
            else:
                parts.append(
                    _xml_text_run(
                        tok.text,
                        bold=tok.bold,
                        italic=tok.italic,
                        strike=tok.strike,
                        code=tok.code,
                    )
                )
        return "".join(parts)

    def add_paragraph(
        self,
        runs_xml: str,
        *,
        style: str = "Normal",
        num_id: int | None = None,
        ilvl: int = 0,
        keep_next: bool = False,
        p_bdr_bottom: bool = False,
        spacing_before: int | None = None,
        spacing_after: int | None = None,
    ) -> None:
        ppr: list[str] = []
        if style and style != "Normal":
            ppr.append(f'<w:pStyle w:val="{style}"/>')
        if keep_next:
            ppr.append("<w:keepNext/><w:keepLines/>")
        if num_id is not None:
            lvl = max(0, min(ilvl, 4))
            ppr.append(
                f'<w:numPr><w:ilvl w:val="{lvl}"/><w:numId w:val="{num_id}"/></w:numPr>'
            )
        if p_bdr_bottom:
            ppr.append(
                '<w:pBdr><w:bottom w:val="single" w:sz="6" w:space="1" w:color="D0D7DE"/></w:pBdr>'
            )
        if spacing_before is not None or spacing_after is not None:
            attrs: list[str] = []
            if spacing_before is not None:
                attrs.append(f'w:before="{spacing_before}"')
            if spacing_after is not None:
                attrs.append(f'w:after="{spacing_after}"')
            ppr.append(f"<w:spacing {' '.join(attrs)}/>")

        ppr_xml = f"<w:pPr>{''.join(ppr)}</w:pPr>" if ppr else ""
        self._body_elements.append(f"<w:p>{ppr_xml}{runs_xml}</w:p>")
        self._last_elem_is_table = False

    def add_hr(self) -> None:
        self.add_paragraph(
            "",
            style="Normal",
            p_bdr_bottom=True,
            spacing_before=60,
            spacing_after=120,
        )

    def add_table(self, headers: list[str], rows: list[list[str]], refs: dict[str, str]) -> None:
        col_count = max(len(headers), *(len(r) for r in rows)) if rows else len(headers)
        if col_count <= 0:
            return
        col_w = max(800, _CONTENT_WIDTH_TWIPS // col_count)

        def build_row(cells: list[str], is_header: bool) -> str:
            trpr = "<w:trPr><w:cantSplit/>" + ("<w:tblHeader/>" if is_header else "") + "</w:trPr>"
            tcs: list[str] = []
            for idx in range(col_count):
                cell_text = cells[idx] if idx < len(cells) else ""
                tokens = _parse_inline_md(cell_text.strip(), refs, bold=is_header)
                runs = self.make_inline_runs_xml(tokens)
                shd = '<w:shd w:val="clear" w:color="auto" w:fill="F0F4F8"/>' if is_header else ""
                tcpr = (
                    f"<w:tcPr>"
                    f'<w:tcW w:w="{col_w}" w:type="dxa"/>'
                    f"{shd}"
                    f'<w:tcMar><w:top w:w="60" w:type="dxa"/><w:left w:w="100" w:type="dxa"/>'
                    f'<w:bottom w:w="60" w:type="dxa"/><w:right w:w="100" w:type="dxa"/></w:tcMar>'
                    f'<w:vAlign w:val="center"/>'
                    f"</w:tcPr>"
                )
                p = f'<w:p><w:pPr><w:spacing w:before="0" w:after="0" w:line="260" w:lineRule="auto"/></w:pPr>{runs}</w:p>'
                tcs.append(f"<w:tc>{tcpr}{p}</w:tc>")
            return f"<w:tr>{trpr}{''.join(tcs)}</w:tr>"

        tbl_grid = "<w:tblGrid>" + "".join(f'<w:gridCol w:w="{col_w}"/>' for _ in range(col_count)) + "</w:tblGrid>"
        tbl_pr = (
            "<w:tblPr>"
            f'<w:tblW w:w="{_CONTENT_WIDTH_TWIPS}" w:type="dxa"/>'
            "<w:tblBorders>"
            '<w:top w:val="single" w:sz="4" w:space="0" w:color="D0D7DE"/>'
            '<w:left w:val="single" w:sz="4" w:space="0" w:color="D0D7DE"/>'
            '<w:bottom w:val="single" w:sz="4" w:space="0" w:color="D0D7DE"/>'
            '<w:right w:val="single" w:sz="4" w:space="0" w:color="D0D7DE"/>'
            '<w:insideH w:val="single" w:sz="4" w:space="0" w:color="D0D7DE"/>'
            '<w:insideV w:val="single" w:sz="4" w:space="0" w:color="D0D7DE"/>'
            "</w:tblBorders>"
            '<w:tblLayout w:type="fixed"/>'
            "</w:tblPr>"
        )
        tr_xml = [build_row(headers, True)]
        for r in rows:
            tr_xml.append(build_row(r, False))

        self._body_elements.append(f"<w:tbl>{tbl_pr}{tbl_grid}{''.join(tr_xml)}</w:tbl>")
        self._last_elem_is_table = True

    def _build_content_types_xml(self) -> str:
        return (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            '<Override PartName="/word/styles.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
            '<Override PartName="/word/numbering.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.numbering+xml"/>'
            '<Override PartName="/word/settings.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.settings+xml"/>'
            '<Override PartName="/docProps/core.xml" '
            'ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
            '<Override PartName="/docProps/app.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>'
            "</Types>"
        )

    def _build_root_rels_xml(self) -> str:
        return (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="word/document.xml"/>'
            '<Relationship Id="rId2" '
            'Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" '
            'Target="docProps/core.xml"/>'
            '<Relationship Id="rId3" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" '
            'Target="docProps/app.xml"/>'
            "</Relationships>"
        )

    def _build_doc_rels_xml(self) -> str:
        rels = [
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
            'Target="styles.xml"/>',
            '<Relationship Id="rId2" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/numbering" '
            'Target="numbering.xml"/>',
            '<Relationship Id="rId3" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/settings" '
            'Target="settings.xml"/>',
        ]
        for url, rid in self._hyperlinks.items():
            rels.append(
                f'<Relationship Id="{rid}" '
                f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" '
                f"Target={_xml_quoteattr(url)} "
                f'TargetMode="External"/>'
            )
        return (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f"{''.join(rels)}"
            "</Relationships>"
        )

    def _build_styles_xml(self) -> str:
        fonts_base = '<w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:eastAsia="微软雅黑" w:cs="Calibri"/>'
        fonts_code = '<w:rFonts w:ascii="Consolas" w:hAnsi="Consolas" w:eastAsia="微软雅黑" w:cs="Consolas"/>'
        heading4_xml = (
            '<w:style w:type="paragraph" w:styleId="Heading4">'
            '<w:name w:val="heading 4"/>'
            '<w:basedOn w:val="Normal"/>'
            '<w:next w:val="Normal"/>'
            "<w:qFormat/>"
            "<w:pPr>"
            "<w:keepNext/><w:keepLines/>"
            '<w:spacing w:before="100" w:after="40" w:line="300" w:lineRule="auto"/>'
            '<w:outlineLvl w:val="3"/>'
            "</w:pPr>"
            "<w:rPr>"
            f"{fonts_base}"
            "<w:b/><w:bCs/>"
            '<w:color w:val="444444"/>'
            '<w:sz w:val="22"/><w:szCs w:val="22"/>'
            "</w:rPr>"
            "</w:style>"
            if self._include_heading4
            else ""
        )
        return (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:styles xmlns:w="{_W_NS}">'
            "<w:docDefaults>"
            "<w:rPrDefault><w:rPr>"
            f"{fonts_base}"
            '<w:color w:val="222222"/>'
            '<w:sz w:val="22"/><w:szCs w:val="22"/>'
            '<w:lang w:val="en-US" w:eastAsia="zh-CN" w:bidi="ar-SA"/>'
            "</w:rPr></w:rPrDefault>"
            "<w:pPrDefault><w:pPr>"
            '<w:spacing w:before="0" w:after="120" w:line="320" w:lineRule="auto"/>'
            "</w:pPr></w:pPrDefault>"
            "</w:docDefaults>"
            # Normal (body 11pt, Calibri + 微软雅黑)
            '<w:style w:type="paragraph" w:default="1" w:styleId="Normal">'
            '<w:name w:val="Normal"/>'
            "<w:qFormat/>"
            "<w:pPr>"
            '<w:spacing w:before="0" w:after="120" w:line="320" w:lineRule="auto"/>'
            "</w:pPr>"
            "<w:rPr>"
            f"{fonts_base}"
            '<w:color w:val="222222"/>'
            '<w:sz w:val="22"/><w:szCs w:val="22"/>'
            "</w:rPr>"
            "</w:style>"
            # Title (pure black #000000, NO border)
            '<w:style w:type="paragraph" w:styleId="Title">'
            '<w:name w:val="Title"/>'
            '<w:basedOn w:val="Normal"/>'
            '<w:next w:val="Normal"/>'
            "<w:qFormat/>"
            "<w:pPr>"
            "<w:keepNext/><w:keepLines/>"
            '<w:spacing w:before="0" w:after="220" w:line="300" w:lineRule="auto"/>'
            "</w:pPr>"
            "<w:rPr>"
            f"{fonts_base}"
            "<w:b/><w:bCs/>"
            '<w:color w:val="000000"/>'
            '<w:sz w:val="40"/><w:szCs w:val="40"/>'
            "</w:rPr>"
            "</w:style>"
            # Heading1 (section titles, native outlineLvl=0, keepNext)
            '<w:style w:type="paragraph" w:styleId="Heading1">'
            '<w:name w:val="heading 1"/>'
            '<w:basedOn w:val="Normal"/>'
            '<w:next w:val="Normal"/>'
            "<w:qFormat/>"
            "<w:pPr>"
            "<w:keepNext/><w:keepLines/>"
            '<w:spacing w:before="280" w:after="120" w:line="300" w:lineRule="auto"/>'
            '<w:outlineLvl w:val="0"/>'
            "</w:pPr>"
            "<w:rPr>"
            f"{fonts_base}"
            "<w:b/><w:bCs/>"
            '<w:color w:val="000000"/>'
            '<w:sz w:val="28"/><w:szCs w:val="28"/>'
            "</w:rPr>"
            "</w:style>"
            # Heading2 (subheadings, native outlineLvl=1, keepNext)
            '<w:style w:type="paragraph" w:styleId="Heading2">'
            '<w:name w:val="heading 2"/>'
            '<w:basedOn w:val="Normal"/>'
            '<w:next w:val="Normal"/>'
            "<w:qFormat/>"
            "<w:pPr>"
            "<w:keepNext/><w:keepLines/>"
            '<w:spacing w:before="200" w:after="80" w:line="300" w:lineRule="auto"/>'
            '<w:outlineLvl w:val="1"/>'
            "</w:pPr>"
            "<w:rPr>"
            f"{fonts_base}"
            "<w:b/><w:bCs/>"
            '<w:color w:val="000000"/>'
            '<w:sz w:val="24"/><w:szCs w:val="24"/>'
            "</w:rPr>"
            "</w:style>"
            # Heading3 (deeper headings inside md, native outlineLvl=2, keepNext)
            '<w:style w:type="paragraph" w:styleId="Heading3">'
            '<w:name w:val="heading 3"/>'
            '<w:basedOn w:val="Normal"/>'
            '<w:next w:val="Normal"/>'
            "<w:qFormat/>"
            "<w:pPr>"
            "<w:keepNext/><w:keepLines/>"
            '<w:spacing w:before="140" w:after="60" w:line="300" w:lineRule="auto"/>'
            '<w:outlineLvl w:val="2"/>'
            "</w:pPr>"
            "<w:rPr>"
            f"{fonts_base}"
            "<w:b/><w:bCs/>"
            '<w:color w:val="333333"/>'
            '<w:sz w:val="22"/><w:szCs w:val="22"/>'
            "</w:rPr>"
            "</w:style>"
            f"{heading4_xml}"
            # Quote
            '<w:style w:type="paragraph" w:styleId="Quote">'
            '<w:name w:val="Quote"/>'
            '<w:basedOn w:val="Normal"/>'
            '<w:next w:val="Normal"/>'
            "<w:qFormat/>"
            "<w:pPr>"
            '<w:spacing w:before="80" w:after="120" w:line="300" w:lineRule="auto"/>'
            '<w:ind w:left="360" w:right="160"/>'
            "</w:pPr>"
            "<w:rPr>"
            f"{fonts_base}"
            '<w:color w:val="333333"/>'
            '<w:sz w:val="22"/><w:szCs w:val="22"/>'
            "</w:rPr>"
            "</w:style>"
            # ListParagraph
            '<w:style w:type="paragraph" w:styleId="ListParagraph">'
            '<w:name w:val="List Paragraph"/>'
            '<w:basedOn w:val="Normal"/>'
            "<w:pPr>"
            '<w:spacing w:before="20" w:after="60" w:line="300" w:lineRule="auto"/>'
            "</w:pPr>"
            "</w:style>"
            # CodeBlock
            '<w:style w:type="paragraph" w:styleId="CodeBlock">'
            '<w:name w:val="Code Block"/>'
            '<w:basedOn w:val="Normal"/>'
            '<w:next w:val="Normal"/>'
            "<w:pPr>"
            "<w:pBdr>"
            '<w:top w:val="single" w:sz="4" w:space="4" w:color="E1E4E8"/>'
            '<w:left w:val="single" w:sz="4" w:space="8" w:color="E1E4E8"/>'
            '<w:bottom w:val="single" w:sz="4" w:space="4" w:color="E1E4E8"/>'
            '<w:right w:val="single" w:sz="4" w:space="8" w:color="E1E4E8"/>'
            "</w:pBdr>"
            '<w:shd w:val="clear" w:color="auto" w:fill="F6F8FA"/>'
            '<w:spacing w:before="80" w:after="120" w:line="260" w:lineRule="auto"/>'
            '<w:ind w:left="160" w:right="160"/>'
            "</w:pPr>"
            "<w:rPr>"
            f"{fonts_code}"
            '<w:color w:val="000000"/>'
            '<w:sz w:val="19"/><w:szCs w:val="19"/>'
            "</w:rPr>"
            "</w:style>"
            # Hyperlink character style
            '<w:style w:type="character" w:styleId="Hyperlink">'
            '<w:name w:val="Hyperlink"/>'
            "<w:rPr>"
            '<w:color w:val="0563C1"/>'
            '<w:u w:val="single"/>'
            "</w:rPr>"
            "</w:style>"
            "</w:styles>"
        )

    def _build_numbering_xml(self) -> str:
        bullets = ("•", "◦", "▪", "•", "◦")
        bullet_lvls: list[str] = []
        decimal_lvls: list[str] = []
        for lvl in range(5):
            left = 420 + lvl * 360
            bullet_lvls.append(
                f'<w:lvl w:ilvl="{lvl}">'
                '<w:start w:val="1"/>'
                '<w:numFmt w:val="bullet"/>'
                f'<w:lvlText w:val="{bullets[lvl]}"/>'
                '<w:lvlJc w:val="left"/>'
                f'<w:pPr><w:ind w:left="{left}" w:hanging="260"/></w:pPr>'
                '<w:rPr><w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:eastAsia="微软雅黑" w:cs="Calibri"/></w:rPr>'
                "</w:lvl>"
            )
            decimal_lvls.append(
                f'<w:lvl w:ilvl="{lvl}">'
                '<w:start w:val="1"/>'
                '<w:numFmt w:val="decimal"/>'
                f'<w:lvlText w:val="%{lvl + 1}."/>'
                '<w:lvlJc w:val="left"/>'
                f'<w:pPr><w:ind w:left="{left}" w:hanging="300"/></w:pPr>'
                '<w:rPr><w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:eastAsia="微软雅黑" w:cs="Calibri"/></w:rPr>'
                "</w:lvl>"
            )

        nums = [
            '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>',
        ]
        for nid in self._ordered_num_ids:
            nums.append(
                f'<w:num w:numId="{nid}">'
                '<w:abstractNumId w:val="1"/>'
                '<w:lvlOverride w:ilvl="0"><w:startOverride w:val="1"/></w:lvlOverride>'
                "</w:num>"
            )

        return (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:numbering xmlns:w="{_W_NS}">'
            '<w:abstractNum w:abstractNumId="0">'
            '<w:multiLevelType w:val="hybridMultilevel"/>'
            f"{''.join(bullet_lvls)}"
            "</w:abstractNum>"
            '<w:abstractNum w:abstractNumId="1">'
            '<w:multiLevelType w:val="hybridMultilevel"/>'
            f"{''.join(decimal_lvls)}"
            "</w:abstractNum>"
            f"{''.join(nums)}"
            "</w:numbering>"
        )

    def _build_settings_xml(self) -> str:
        return (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:settings xmlns:w="{_W_NS}">'
            '<w:zoom w:percent="100"/>'
            '<w:defaultTabStop w:val="720"/>'
            '<w:characterSpacingControl w:val="doNotCompress"/>'
            "<w:compat>"
            '<w:compatSetting w:name="compatibilityMode" '
            'w:uri="http://schemas.microsoft.com/office/word" w:val="15"/>'
            "</w:compat>"
            "</w:settings>"
        )

    def _build_core_xml(self) -> str:
        now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<cp:coreProperties '
            'xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:dcterms="http://purl.org/dc/terms/" '
            'xmlns:dcmitype="http://purl.org/dc/dcmitype/" '
            'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
            f"<dc:title>{_xml_escape(self.title)}</dc:title>"
            "<dc:creator>PaperSpace</dc:creator>"
            "<cp:lastModifiedBy>PaperSpace</cp:lastModifiedBy>"
            f'<dcterms:created xsi:type="dcterms:W3CDTF">{now}</dcterms:created>'
            f'<dcterms:modified xsi:type="dcterms:W3CDTF">{now}</dcterms:modified>'
            "</cp:coreProperties>"
        )

    def _build_app_xml(self) -> str:
        return (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" '
            'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">'
            "<Application>PaperSpace</Application>"
            "</Properties>"
        )

    def _build_document_xml(self) -> str:
        elems = list(self._body_elements)
        # Word requires a paragraph after a trailing table before <w:sectPr>;
        # keep it tiny (1pt, zero spacing) so it never causes a blank page.
        if self._last_elem_is_table:
            elems.append(
                "<w:p><w:pPr>"
                '<w:spacing w:before="0" w:after="0" w:line="20" w:lineRule="exact"/>'
                '<w:rPr><w:sz w:val="2"/><w:szCs w:val="2"/></w:rPr>'
                "</w:pPr></w:p>"
            )
        sect_pr = (
            "<w:sectPr>"
            f'<w:pgSz w:w="{_PAGE_WIDTH_TWIPS}" w:h="{_PAGE_HEIGHT_TWIPS}" w:orient="portrait"/>'
            f'<w:pgMar w:top="{_MARGIN_TWIPS}" w:right="{_MARGIN_TWIPS}" '
            f'w:bottom="{_MARGIN_TWIPS}" w:left="{_MARGIN_TWIPS}" '
            'w:header="720" w:footer="720" w:gutter="0"/>'
            "</w:sectPr>"
        )
        return (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:document xmlns:w="{_W_NS}" xmlns:r="{_R_NS}">'
            f"<w:body>{''.join(elems)}{sect_pr}</w:body>"
            "</w:document>"
        )

    def to_bytes(self) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", self._build_content_types_xml().encode("utf-8"))
            zf.writestr("_rels/.rels", self._build_root_rels_xml().encode("utf-8"))
            zf.writestr("word/document.xml", self._build_document_xml().encode("utf-8"))
            zf.writestr("word/_rels/document.xml.rels", self._build_doc_rels_xml().encode("utf-8"))
            zf.writestr("word/styles.xml", self._build_styles_xml().encode("utf-8"))
            zf.writestr("word/numbering.xml", self._build_numbering_xml().encode("utf-8"))
            zf.writestr("word/settings.xml", self._build_settings_xml().encode("utf-8"))
            zf.writestr("docProps/core.xml", self._build_core_xml().encode("utf-8"))
            zf.writestr("docProps/app.xml", self._build_app_xml().encode("utf-8"))
        return buf.getvalue()


# ---------------------------------------------------------------------------
# Markdown -> DOCX block converter for kind == "md"
# ---------------------------------------------------------------------------


def _split_md_table_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    cells: list[str] = []
    cur: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        if s[i] == "\\" and i + 1 < n and s[i + 1] == "|":
            cur.append("|")
            i += 2
            continue
        if s[i] == "|":
            cells.append("".join(cur).strip())
            cur.clear()
            i += 1
            continue
        cur.append(s[i])
        i += 1
    cells.append("".join(cur).strip())
    return cells


def _is_table_sep_line(line: str) -> bool:
    return bool(_TABLE_SEP_RE.match(line) or _TABLE_SINGLE_COL_SEP_RE.match(line))


def _indent_level(leading_ws: str) -> int:
    spaces = len(leading_ws.replace("\t", "    "))
    return min(spaces // 2, 4)


def _format_task_prefix(text: str) -> str:
    if text.startswith("[ ] "):
        return "☐ " + text[4:]
    if text.startswith(("[x] ", "[X] ")):
        return "☑ " + text[4:]
    return text


def _render_md_to_docx(
    builder: _DocxBuilder, raw_md: str, *, heading_offset: int = 0
) -> None:
    """Convert a user Markdown fragment into native Word blocks."""
    text = _sanitize_text(raw_md).strip("\n")
    if not text.strip():
        return
    lines = text.split("\n")
    refs = _collect_md_refs(lines)

    i = 0
    n = len(lines)
    current_ol_id: int | None = None

    while i < n:
        line = lines[i]
        stripped = line.strip()

        # Skip blank lines (and break ordered list continuity)
        if not stripped:
            current_ol_id = None
            i += 1
            continue

        # Skip pure reference link/image definitions
        if _REF_DEF_RE.match(line):
            i += 1
            continue

        # Fenced code block
        fm = _FENCE_RE.match(line)
        if fm:
            current_ol_id = None
            fence_char = fm.group(1)[0]
            fence_len = len(fm.group(1))
            code_lines: list[str] = []
            i += 1
            while i < n and not _is_fence_close(lines[i], fence_char, fence_len):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1  # consume closing fence
            code_text = "\n".join(code_lines)
            if code_text:
                builder.add_paragraph(_xml_text_run(code_text), style="CodeBlock")
            continue

        # ATX heading (#..######) -> Heading2/Heading3 (or shifted for merged reports)
        hm = _ATX_HEADING_RE.match(line)
        if hm:
            current_ol_id = None
            level = len(hm.group(1))
            h_text = (hm.group(2) or "").strip()
            if h_text:
                if heading_offset >= 1:
                    style = "Heading3" if level <= 2 else "Heading4"
                else:
                    style = "Heading2" if level <= 2 else "Heading3"
                tokens = _parse_inline_md(h_text, refs)
                builder.add_paragraph(builder.make_inline_runs_xml(tokens), style=style)
            i += 1
            continue

        # Horizontal rule
        if _HR_RE.match(line):
            current_ol_id = None
            builder.add_hr()
            i += 1
            continue

        # Table: header line with '|' followed by separator line
        if "|" in line and i + 1 < n and _is_table_sep_line(lines[i + 1]):
            current_ol_id = None
            headers = _split_md_table_row(line)
            i += 2
            rows: list[list[str]] = []
            while i < n and lines[i].strip() and "|" in lines[i]:
                if _FENCE_RE.match(lines[i]) or _ATX_HEADING_RE.match(lines[i]):
                    break
                rows.append(_split_md_table_row(lines[i]))
                i += 1
            builder.add_table(headers, rows, refs)
            continue

        # Blockquote (> ...)
        bm = _BQ_RE.match(line)
        if bm:
            current_ol_id = None
            bq_lines: list[str] = []
            while i < n:
                m2 = _BQ_RE.match(lines[i])
                if not m2:
                    break
                bq_lines.append(m2.group(1))
                i += 1
            # Split blockquote into sub-paragraphs on empty quoted lines
            para_buf: list[str] = []
            for bl in bq_lines:
                if not bl.strip():
                    if para_buf:
                        tokens = _parse_inline_md("\n".join(para_buf), refs)
                        builder.add_paragraph(
                            builder.make_inline_runs_xml(tokens), style="Quote"
                        )
                        para_buf.clear()
                else:
                    para_buf.append(bl)
            if para_buf:
                tokens = _parse_inline_md("\n".join(para_buf), refs)
                builder.add_paragraph(
                    builder.make_inline_runs_xml(tokens), style="Quote"
                )
            continue

        # Unordered list item
        um = _UL_RE.match(line)
        if um:
            ilvl = _indent_level(um.group(1))
            if ilvl == 0:
                current_ol_id = None
            item_text = _format_task_prefix(um.group(2).strip())
            tokens = _parse_inline_md(item_text, refs)
            builder.add_paragraph(
                builder.make_inline_runs_xml(tokens),
                style="ListParagraph",
                num_id=1,
                ilvl=ilvl,
            )
            i += 1
            continue

        # Ordered list item
        om = _OL_RE.match(line)
        if om:
            if current_ol_id is None:
                current_ol_id = builder.new_ordered_list_id()
            ilvl = _indent_level(om.group(1))
            item_text = _format_task_prefix(om.group(2).strip())
            tokens = _parse_inline_md(item_text, refs)
            builder.add_paragraph(
                builder.make_inline_runs_xml(tokens),
                style="ListParagraph",
                num_id=current_ol_id,
                ilvl=ilvl,
            )
            i += 1
            continue

        # Normal paragraph: gather consecutive plain lines
        current_ol_id = None
        para_lines: list[str] = [line]
        i += 1
        while i < n:
            nxt = lines[i]
            if not nxt.strip():
                break
            if (
                _FENCE_RE.match(nxt)
                or _ATX_HEADING_RE.match(nxt)
                or _HR_RE.match(nxt)
                or _BQ_RE.match(nxt)
                or _UL_RE.match(nxt)
                or _OL_RE.match(nxt)
                or _REF_DEF_RE.match(nxt)
                or ("|" in nxt and i + 1 < n and _is_table_sep_line(lines[i + 1]))
            ):
                break
            para_lines.append(nxt)
            i += 1

        # Build runs with soft line breaks between lines
        para_runs: list[str] = []
        for idx, pl in enumerate(para_lines):
            if idx > 0:
                para_runs.append("<w:r><w:br/></w:r>")
            tokens = _parse_inline_md(pl, refs)
            para_runs.append(builder.make_inline_runs_xml(tokens))
        if any(para_runs):
            builder.add_paragraph("".join(para_runs), style="Normal")


def _make_plain_runs_with_url(
    builder: _DocxBuilder, text: str, raw_url: Any
) -> str:
    url = _sanitize_text(raw_url).strip()
    if url and _is_trusted_url(url):
        prefix, label = _split_doi_text(text, url)
        parts: list[str] = []
        if prefix:
            parts.append(_xml_text_run(prefix))
        parts.append(builder.make_hyperlink_xml(label, url))
        return "".join(parts)
    return _xml_text_run(text)


def _render_docx(
    title: str,
    selected: list[tuple[str, str, list[dict[str, Any]]]],
    norm_base_url: str,
) -> bytes:
    builder = _DocxBuilder(title)

    # Document Title (Word Title style: pure black #000000, no border)
    builder.add_paragraph(_xml_text_run(title), style="Title")

    for _sec_id, sec_title, blocks in selected:
        # Native Heading1
        builder.add_paragraph(_xml_text_run(sec_title), style="Heading1")

        for block in blocks:
            kind = block.get("kind")
            if not isinstance(kind, str):
                kind = "p"
            kind = kind.strip().lower()
            if kind not in ("p", "h", "quote", "md", "item"):
                kind = "p"

            raw_text = _sanitize_text(block.get("text", ""))
            page = _normalize_page(block.get("page"))
            raw_url = block.get("url")
            page_runs = builder.make_page_runs_xml(page, norm_base_url)

            if kind == "h":
                h_text = _sanitize_single_line(raw_text)
                runs = _make_plain_runs_with_url(builder, h_text, raw_url) + page_runs
                if runs:
                    builder.add_paragraph(runs, style="Heading2")

            elif kind == "item":
                item_text = raw_text.strip()
                runs = _make_plain_runs_with_url(builder, item_text, raw_url) + page_runs
                if runs:
                    builder.add_paragraph(
                        runs, style="ListParagraph", num_id=1, ilvl=0
                    )

            elif kind == "quote":
                q_text = raw_text.strip("\n")
                if not q_text.strip():
                    runs = _make_plain_runs_with_url(builder, "", raw_url) + page_runs
                    if runs:
                        builder.add_paragraph(runs, style="Quote")
                else:
                    paras = re.split(r"\n{2,}", q_text)
                    trusted_u = _sanitize_text(raw_url).strip()
                    has_trusted_u = bool(trusted_u and _is_trusted_url(trusted_u))
                    for idx, para in enumerate(paras):
                        if idx == 0 and len(paras) == 1:
                            runs = _make_plain_runs_with_url(builder, para, raw_url)
                        else:
                            runs = _xml_text_run(para)
                            if idx == len(paras) - 1 and has_trusted_u:
                                runs += _xml_text_run(" ") + builder.make_hyperlink_xml(trusted_u, trusted_u)
                        if idx == len(paras) - 1 and page_runs:
                            runs += page_runs
                        if runs:
                            builder.add_paragraph(runs, style="Quote")

            elif kind == "md":
                _render_md_to_docx(builder, raw_text)
                extra_parts: list[str] = []
                url_str = _sanitize_text(raw_url).strip()
                if url_str and _is_trusted_url(url_str) and url_str not in raw_text:
                    extra_parts.append(builder.make_hyperlink_xml(url_str, url_str))
                if page_runs:
                    extra_parts.append(page_runs)
                if extra_parts:
                    builder.add_paragraph("".join(extra_parts), style="Normal")

            else:  # "p"
                p_text = raw_text.strip("\n")
                if not p_text.strip():
                    runs = _make_plain_runs_with_url(builder, "", raw_url) + page_runs
                    if runs:
                        builder.add_paragraph(runs, style="Normal")
                else:
                    paras = re.split(r"\n{2,}", p_text)
                    trusted_u = _sanitize_text(raw_url).strip()
                    has_trusted_u = bool(trusted_u and _is_trusted_url(trusted_u))
                    for idx, para in enumerate(paras):
                        if idx == 0 and len(paras) == 1:
                            runs = _make_plain_runs_with_url(builder, para, raw_url)
                        else:
                            runs = _xml_text_run(para)
                            if idx == len(paras) - 1 and has_trusted_u:
                                runs += _xml_text_run(" ") + builder.make_hyperlink_xml(trusted_u, trusted_u)
                        if idx == len(paras) - 1 and page_runs:
                            runs += page_runs
                        if runs:
                            builder.add_paragraph(runs, style="Normal")

    return builder.to_bytes()


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def render(
    report: dict[str, Any] | None,
    sections: list[str] | tuple[str, ...] | None,
    fmt: str,
    base_url: str = "",
) -> bytes:
    """Render a PaperSpace reading report to UTF-8 Markdown or DOCX bytes.

    Args:
        report: Dict returned by reading_data.collect(app, key):
            {"title": str, "sections": {id: [block, ...]}, "counts": {...}}
        sections: Ordered iterable of section IDs to include.
        fmt: Output format, "md" or "docx".
        base_url: Reader base URL ("http://127.0.0.1:<port>/reader/<sha>") or "".

    Returns:
        UTF-8 encoded bytes (for "md") or .docx ZIP bytes (for "docx").
    """
    if not isinstance(fmt, str):
        raise ValueError(f"Unsupported format: {fmt!r}")
    norm_fmt = fmt.strip().lower()
    if norm_fmt == "markdown":
        norm_fmt = "md"
    if norm_fmt not in ("md", "docx"):
        raise ValueError(f"Unsupported format: {fmt!r}")

    safe_report = report if isinstance(report, dict) else {}
    title = _sanitize_single_line(safe_report.get("title", "")) or _DEFAULT_TITLE
    selected = _iter_selected_sections(safe_report, sections)
    norm_base_url = _normalize_base_url(base_url)

    if norm_fmt == "md":
        return _render_markdown(title, selected, norm_base_url)
    return _render_docx(title, selected, norm_base_url)


# ---------------------------------------------------------------------------
# Merged Multi-Paper Report Rendering (Markdown & native DOCX)
# ---------------------------------------------------------------------------

_SECTION_HEADING_ALIASES: dict[str, tuple[str, ...]] = {
    "meta": ("论文信息", "文献信息"),
    "abstract": ("论文摘要", "摘要"),
    "imported": ("导入总结",),
    "ai": ("本机 AI 总结", "AI 总结"),
    "outline": ("章节大纲",),
    "notes": ("整篇笔记", "笔记"),
    "annotations": ("高亮与批注", "批注与高亮"),
    "bilingual": ("双语译文",),
}


def _norm_heading_key(text: Any) -> str:
    s = _sanitize_single_line(text)
    s = re.sub(r"^[#*\s`]+|[#*\s`]+$", "", s)
    return re.sub(r"\s+", " ", s).strip().casefold()


def _redundant_heading_keys(paper_title: str, sec_id: str, sec_title: str) -> set[str]:
    keys = {_norm_heading_key(paper_title), _norm_heading_key(sec_title)}
    for alias in _SECTION_HEADING_ALIASES.get(sec_id, ()):
        keys.add(_norm_heading_key(alias))
    keys.discard("")
    return keys


def _strip_redundant_leading_headings(raw_md: str, redundant_keys: set[str]) -> str:
    """Strip up to 2 leading ATX headings that duplicate paper/section titles,
    provided meaningful content remains afterward."""
    text = _sanitize_text(raw_md).strip("\n")
    if not text.strip() or not redundant_keys:
        return text
    lines = text.split("\n")
    idx = 0
    n = len(lines)
    removed = 0
    while idx < n and removed < 2:
        while idx < n and not lines[idx].strip():
            idx += 1
        if idx >= n:
            break
        hm = _ATX_HEADING_RE.match(lines[idx])
        if not hm:
            break
        h_text = (hm.group(2) or "").strip()
        if _norm_heading_key(h_text) in redundant_keys:
            idx += 1
            removed += 1
        else:
            break
    if removed == 0:
        return text
    rest = "\n".join(lines[idx:]).strip("\n")
    return rest if rest.strip() else text


def _format_sec_names(sec_ids: list[str] | tuple[str, ...] | None) -> str:
    if not sec_ids:
        return "无"
    return "、".join(SECTION_TITLES.get(sec, sec) for sec in sec_ids)


def _prepare_merged_entries(
    entries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    prepared: list[dict[str, Any]] = []
    for raw in entries:
        if not isinstance(raw, dict):
            continue
        report = raw.get("report") if isinstance(raw.get("report"), dict) else {}
        sections = raw.get("sections")
        selected = _iter_selected_sections(report, sections)
        if not selected:
            continue
        paper_title = (
            _sanitize_single_line(raw.get("title", ""))
            or _sanitize_single_line(report.get("title", ""))
            or _DEFAULT_TITLE
        )
        seq = raw.get("seq")
        if type(seq) is not int or seq < 1:
            seq = len(prepared) + 1
        present_ids = [sec_id for sec_id, _t, _b in selected]
        missing_raw = raw.get("missing")
        missing_ids = (
            [s for s in missing_raw if isinstance(s, str) and s in SECTION_TITLES]
            if isinstance(missing_raw, (list, tuple))
            else []
        )
        prepared.append(
            {
                "seq": seq,
                "title": paper_title,
                "selected": selected,
                "present": present_ids,
                "missing": missing_ids,
                "norm_base_url": _normalize_base_url(raw.get("base_url", "")),
            }
        )
    return prepared


def _render_merged_markdown(
    report_title: str,
    prepared: list[dict[str, Any]],
    skipped: list[dict[str, Any]],
    requested_sections: list[str] | tuple[str, ...] | None,
    exported_at: str,
) -> bytes:
    parts: list[str] = []
    safe_report_title = _escape_md_plain_text(report_title)
    parts.append(f"# {safe_report_title}")
    parts.append("")
    if exported_at:
        parts.append(f"- 导出时间：{_escape_md_plain_text(exported_at)}")
    if requested_sections:
        parts.append(f"- 勾选章节：{_format_sec_names(requested_sections)}")
    total_count = len(prepared) + len(skipped)
    parts.append(
        f"- 合并汇总：共请求 {total_count} 篇｜已纳入 {len(prepared)} 篇｜已跳过 {len(skipped)} 篇"
    )

    parts.append("")
    parts.append("## 篇目概览")
    parts.append("")
    parts.append(f"### 纳入篇目（{len(prepared)} 篇）")
    parts.append("")
    for item in prepared:
        safe_t = _escape_md_plain_text(item["title"])
        sec_info = f"已含：{_format_sec_names(item['present'])}"
        if item["missing"]:
            sec_info += f"；缺失：{_format_sec_names(item['missing'])}"
        parts.append(f"- **{item['seq']:02d}. {safe_t}**（{sec_info}）")

    parts.append("")
    parts.append(f"### 已跳过论文（{len(skipped)} 篇）")
    parts.append("")
    if not skipped:
        parts.append("无。所选论文均已纳入报告。")
    else:
        for idx, sk in enumerate(skipped, start=1):
            sk_title = _escape_md_plain_text(
                _sanitize_single_line(sk.get("title", "")) or _DEFAULT_TITLE
            )
            sk_reason = _escape_md_plain_text(
                _sanitize_single_line(sk.get("reason", "")) or "所选导出区块均暂无已保存内容"
            )
            sk_missing = sk.get("missing") if isinstance(sk.get("missing"), (list, tuple)) else []
            line = f"{idx}. **{sk_title}** — {sk_reason}"
            if sk_missing:
                line += f"（缺失章节：{_format_sec_names(sk_missing)}）"
            parts.append(line)

    for item in prepared:
        paper_title = item["title"]
        norm_base_url = item["norm_base_url"]
        parts.append("")
        parts.append("---")
        parts.append("")
        parts.append(f"## {item['seq']:02d}. {_escape_md_plain_text(paper_title)}")

        for sec_id, sec_title, blocks in item["selected"]:
            parts.append("")
            parts.append(f"### {sec_title}")
            redundant = _redundant_heading_keys(paper_title, sec_id, sec_title)

            prev_kind: str | None = None
            for block in blocks:
                kind = block.get("kind")
                if not isinstance(kind, str):
                    kind = "p"
                kind = kind.strip().lower()
                if kind not in ("p", "h", "quote", "md", "item"):
                    kind = "p"

                raw_text = _sanitize_text(block.get("text", ""))
                page = _normalize_page(block.get("page"))
                raw_url = block.get("url")
                page_suffix = _format_md_page_suffix(page, norm_base_url)

                if kind == "h":
                    heading_text = _sanitize_single_line(raw_text)
                    if (
                        not page_suffix
                        and not _sanitize_text(raw_url).strip()
                        and _norm_heading_key(heading_text) in redundant
                    ):
                        continue
                    body = _format_md_text_with_url(heading_text, raw_url)
                    if page_suffix:
                        body = f"{body} {page_suffix}" if body else page_suffix
                    if body:
                        parts.append("")
                        parts.append(f"#### {body}")
                    prev_kind = "h"

                elif kind == "item":
                    if prev_kind != "item":
                        parts.append("")
                    item_text = raw_text.strip()
                    if "\n" in item_text:
                        lines = item_text.split("\n")
                        first = _format_md_text_with_url(lines[0], raw_url)
                        rest = [_escape_md_plain_text(ln) for ln in lines[1:]]
                        if page_suffix:
                            rest[-1] = f"{rest[-1]} {page_suffix}".strip()
                        parts.append(f"- {first}")
                        for rline in rest:
                            parts.append(f"  {rline}" if rline else "")
                    else:
                        body = _format_md_text_with_url(item_text, raw_url)
                        if page_suffix:
                            body = f"{body} {page_suffix}" if body else page_suffix
                        parts.append(f"- {body}")
                    prev_kind = "item"

                elif kind == "quote":
                    parts.append("")
                    q_text = raw_text.strip("\n")
                    if not q_text.strip() and raw_url:
                        q_lines = [_format_md_text_with_url("", raw_url)]
                    else:
                        raw_lines = q_text.split("\n")
                        trusted_u = _sanitize_text(raw_url).strip()
                        if trusted_u and _is_trusted_url(trusted_u):
                            if len(raw_lines) == 1:
                                q_lines = [_format_md_text_with_url(raw_lines[0], trusted_u)]
                            else:
                                q_lines = [_escape_md_plain_text(ln) for ln in raw_lines]
                                q_lines.append(f"[{trusted_u}]({trusted_u})")
                        else:
                            q_lines = [_escape_md_plain_text(ln) for ln in raw_lines]
                    if page_suffix:
                        if q_lines and q_lines[-1].strip():
                            q_lines[-1] = f"{q_lines[-1]} {page_suffix}"
                        else:
                            q_lines.append(page_suffix)
                    for ql in q_lines:
                        parts.append(f"> {ql}" if ql.strip() else ">")
                    prev_kind = "quote"

                elif kind == "md":
                    parts.append("")
                    trimmed_md = _strip_redundant_leading_headings(raw_text, redundant)
                    cleaned_md = _sanitize_md_for_markdown(
                        trimmed_md, heading_min_level=4, heading_shift=3
                    )
                    if cleaned_md:
                        parts.append(cleaned_md)
                    if raw_url and _is_trusted_url(_sanitize_text(raw_url).strip()):
                        u = _sanitize_text(raw_url).strip()
                        if u not in cleaned_md:
                            parts.append("")
                            parts.append(f"[{u}]({u})")
                    if page_suffix:
                        parts.append("")
                        parts.append(page_suffix)
                    prev_kind = "md"

                else:  # "p"
                    parts.append("")
                    p_text = raw_text.strip("\n")
                    if not p_text.strip():
                        body = _format_md_text_with_url("", raw_url)
                        if page_suffix:
                            body = f"{body} {page_suffix}" if body else page_suffix
                        if body:
                            parts.append(body)
                    else:
                        paras = re.split(r"\n{2,}", p_text)
                        trusted_u = _sanitize_text(raw_url).strip()
                        has_trusted_u = bool(trusted_u and _is_trusted_url(trusted_u))
                        for idx, para in enumerate(paras):
                            if idx > 0:
                                parts.append("")
                            if idx == 0 and len(paras) == 1 and "\n" not in para:
                                rendered = _format_md_text_with_url(para, raw_url)
                            else:
                                rendered = _escape_md_plain_text(para)
                                if idx == len(paras) - 1 and has_trusted_u and trusted_u not in p_text:
                                    rendered = f"{rendered} [{trusted_u}]({trusted_u})"
                            if idx == len(paras) - 1 and page_suffix:
                                rendered = f"{rendered} {page_suffix}".strip()
                            parts.append(rendered)
                    prev_kind = "p"

    doc = "\n".join(parts).rstrip("\n") + "\n"
    return doc.encode("utf-8")


def _render_merged_docx(
    report_title: str,
    prepared: list[dict[str, Any]],
    skipped: list[dict[str, Any]],
    requested_sections: list[str] | tuple[str, ...] | None,
    exported_at: str,
) -> bytes:
    builder = _DocxBuilder(report_title, include_heading4=True)

    # Document Title (Word Title style)
    builder.add_paragraph(_xml_text_run(report_title), style="Title")

    # Overview section (Heading1 -> outlineLvl=0)
    builder.add_paragraph(_xml_text_run("篇目概览"), style="Heading1")
    if exported_at:
        builder.add_paragraph(
            _xml_text_run(f"导出时间：{exported_at}"),
            style="ListParagraph",
            num_id=1,
            ilvl=0,
        )
    if requested_sections:
        builder.add_paragraph(
            _xml_text_run(f"勾选章节：{_format_sec_names(requested_sections)}"),
            style="ListParagraph",
            num_id=1,
            ilvl=0,
        )
    total_count = len(prepared) + len(skipped)
    builder.add_paragraph(
        _xml_text_run(
            f"合并汇总：共请求 {total_count} 篇｜已纳入 {len(prepared)} 篇｜已跳过 {len(skipped)} 篇"
        ),
        style="ListParagraph",
        num_id=1,
        ilvl=0,
    )

    builder.add_paragraph(
        _xml_text_run(f"纳入篇目（{len(prepared)} 篇）"), style="Heading2"
    )
    for item in prepared:
        sec_info = f"已含：{_format_sec_names(item['present'])}"
        if item["missing"]:
            sec_info += f"；缺失：{_format_sec_names(item['missing'])}"
        runs = (
            _xml_text_run(f"{item['seq']:02d}. {item['title']}", bold=True)
            + _xml_text_run(f"（{sec_info}）", color="595959")
        )
        builder.add_paragraph(runs, style="ListParagraph", num_id=1, ilvl=0)

    builder.add_paragraph(
        _xml_text_run(f"已跳过论文（{len(skipped)} 篇）"), style="Heading2"
    )
    if not skipped:
        builder.add_paragraph(
            _xml_text_run("无。所选论文均已纳入报告。", color="595959"),
            style="Normal",
        )
    else:
        for sk in skipped:
            sk_title = _sanitize_single_line(sk.get("title", "")) or _DEFAULT_TITLE
            sk_reason = (
                _sanitize_single_line(sk.get("reason", ""))
                or "所选导出区块均暂无已保存内容"
            )
            sk_missing = sk.get("missing") if isinstance(sk.get("missing"), (list, tuple)) else []
            tail = f"：{sk_reason}"
            if sk_missing:
                tail += f"（缺失章节：{_format_sec_names(sk_missing)}）"
            runs = _xml_text_run(sk_title, bold=True) + _xml_text_run(tail)
            builder.add_paragraph(runs, style="ListParagraph", num_id=1, ilvl=0)

    # Per-paper sections: Heading1 = paper, Heading2 = section, Heading3/4 = sub-headings
    for item in prepared:
        paper_title = item["title"]
        norm_base_url = item["norm_base_url"]
        builder.add_hr()
        builder.add_paragraph(
            _xml_text_run(f"{item['seq']:02d}. {paper_title}"), style="Heading1"
        )

        for sec_id, sec_title, blocks in item["selected"]:
            builder.add_paragraph(_xml_text_run(sec_title), style="Heading2")
            redundant = _redundant_heading_keys(paper_title, sec_id, sec_title)

            for block in blocks:
                kind = block.get("kind")
                if not isinstance(kind, str):
                    kind = "p"
                kind = kind.strip().lower()
                if kind not in ("p", "h", "quote", "md", "item"):
                    kind = "p"

                raw_text = _sanitize_text(block.get("text", ""))
                page = _normalize_page(block.get("page"))
                raw_url = block.get("url")
                page_runs = builder.make_page_runs_xml(page, norm_base_url)

                if kind == "h":
                    h_text = _sanitize_single_line(raw_text)
                    if (
                        not page_runs
                        and not _sanitize_text(raw_url).strip()
                        and _norm_heading_key(h_text) in redundant
                    ):
                        continue
                    runs = _make_plain_runs_with_url(builder, h_text, raw_url) + page_runs
                    if runs:
                        builder.add_paragraph(runs, style="Heading3")

                elif kind == "item":
                    item_text = raw_text.strip()
                    runs = _make_plain_runs_with_url(builder, item_text, raw_url) + page_runs
                    if runs:
                        builder.add_paragraph(
                            runs, style="ListParagraph", num_id=1, ilvl=0
                        )

                elif kind == "quote":
                    q_text = raw_text.strip("\n")
                    if not q_text.strip():
                        runs = _make_plain_runs_with_url(builder, "", raw_url) + page_runs
                        if runs:
                            builder.add_paragraph(runs, style="Quote")
                    else:
                        paras = re.split(r"\n{2,}", q_text)
                        trusted_u = _sanitize_text(raw_url).strip()
                        has_trusted_u = bool(trusted_u and _is_trusted_url(trusted_u))
                        for idx, para in enumerate(paras):
                            if idx == 0 and len(paras) == 1:
                                runs = _make_plain_runs_with_url(builder, para, raw_url)
                            else:
                                runs = _xml_text_run(para)
                                if idx == len(paras) - 1 and has_trusted_u:
                                    runs += _xml_text_run(" ") + builder.make_hyperlink_xml(trusted_u, trusted_u)
                            if idx == len(paras) - 1 and page_runs:
                                runs += page_runs
                            if runs:
                                builder.add_paragraph(runs, style="Quote")

                elif kind == "md":
                    trimmed_md = _strip_redundant_leading_headings(raw_text, redundant)
                    _render_md_to_docx(builder, trimmed_md, heading_offset=1)
                    extra_parts: list[str] = []
                    url_str = _sanitize_text(raw_url).strip()
                    if url_str and _is_trusted_url(url_str) and url_str not in trimmed_md:
                        extra_parts.append(builder.make_hyperlink_xml(url_str, url_str))
                    if page_runs:
                        extra_parts.append(page_runs)
                    if extra_parts:
                        builder.add_paragraph("".join(extra_parts), style="Normal")

                else:  # "p"
                    p_text = raw_text.strip("\n")
                    if not p_text.strip():
                        runs = _make_plain_runs_with_url(builder, "", raw_url) + page_runs
                        if runs:
                            builder.add_paragraph(runs, style="Normal")
                    else:
                        paras = re.split(r"\n{2,}", p_text)
                        trusted_u = _sanitize_text(raw_url).strip()
                        has_trusted_u = bool(trusted_u and _is_trusted_url(trusted_u))
                        for idx, para in enumerate(paras):
                            if idx == 0 and len(paras) == 1:
                                runs = _make_plain_runs_with_url(builder, para, raw_url)
                            else:
                                runs = _xml_text_run(para)
                                if idx == len(paras) - 1 and has_trusted_u:
                                    runs += _xml_text_run(" ") + builder.make_hyperlink_xml(trusted_u, trusted_u)
                            if idx == len(paras) - 1 and page_runs:
                                runs += page_runs
                            if runs:
                                builder.add_paragraph(runs, style="Normal")

    return builder.to_bytes()


def render_merged(
    entries: list[dict[str, Any]],
    fmt: str,
    *,
    title: str = "合并阅读报告",
    exported_at: str = "",
    requested_sections: list[str] | tuple[str, ...] | None = None,
    skipped: list[dict[str, Any]] | None = None,
) -> bytes:
    """Render multiple PaperSpace paper reports into one unified Markdown or native DOCX.

    Builds a single native OOXML document for DOCX (never concatenating .docx bytes),
    using Heading1 (paper) -> Heading2 (section) -> Heading3/Heading4 (subheadings),
    and preserves distinct per-paper reader page hyperlinks.
    """
    if not isinstance(fmt, str):
        raise ValueError(f"Unsupported format: {fmt!r}")
    norm_fmt = fmt.strip().lower()
    if norm_fmt == "markdown":
        norm_fmt = "md"
    if norm_fmt not in ("md", "docx"):
        raise ValueError(f"Unsupported format: {fmt!r}")

    prepared = _prepare_merged_entries(entries if isinstance(entries, list) else [])
    if not prepared:
        raise ValueError("所选论文均无勾选的可导出内容，未生成下载文件")

    report_title = _sanitize_single_line(title) or "合并阅读报告"
    safe_skipped = [s for s in (skipped or []) if isinstance(s, dict)]
    safe_time = _sanitize_single_line(exported_at)

    if norm_fmt == "md":
        return _render_merged_markdown(
            report_title, prepared, safe_skipped, requested_sections, safe_time
        )
    return _render_merged_docx(
        report_title, prepared, safe_skipped, requested_sections, safe_time
    )
