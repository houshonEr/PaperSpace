"""End-to-end acceptance tests for 4.2 (bilingual reader), 4.3 (full-text translation & cache), and 4.4 (glossary).

Runs strictly on temporary library data, temporary glossary file, and port 18772.
Never modifies real personal data or the original glossary file.
"""
from pathlib import Path
import json
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from unittest.mock import patch

import pymupdf as pdf
from library import Library
import translation
import web

HERE = Path(__file__).resolve().parent
PORT = 18772


def req_json(path, data=None, expected=200, token=None, origin=None, host=None):
    headers = {}
    if host is not None:
        headers['Host'] = host
    body = None
    if data is not None:
        body = json.dumps(data).encode('utf-8')
        headers['Content-Type'] = 'application/json'
        headers['Origin'] = origin if origin is not None else web.URL
        headers['X-Key'] = token if token is not None else web.TOKEN
    req = urllib.request.Request(web.URL + path, data=body, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=160) as resp:
            assert resp.status == expected, (path, resp.status, expected)
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        assert exc.code == expected, (path, exc.code, expected, raw)
        try:
            return json.loads(raw)
        except Exception:
            return raw.decode('utf-8', errors='replace')


def req_bytes(path, expected=200):
    req = urllib.request.Request(web.URL + path)
    with urllib.request.urlopen(req, timeout=30) as resp:
        assert resp.status == expected, (path, resp.status, expected)
        return resp.read(), resp.headers


def build_two_column_pdf(dest):
    with pdf.open() as doc:
        # Page 1: running header, full-width title, two columns, formula, footer page number
        p1 = doc.new_page(width=612, height=792)
        p1.insert_text((220, 32), 'Journal of Testing 2026', fontsize=9)
        p1.insert_textbox(
            pdf.Rect(54, 66, 558, 118),
            'Thermal Transport in Layered Crystals',
            fontsize=18,
            align=1,
        )
        # Left column paragraphs (with hyphenated word & citation + numbers)
        p1.insert_textbox(
            pdf.Rect(54, 140, 290, 280),
            'The lattice constant is 3.5 nm [1, 2] at a tempera-\nture of 300 K in all tested samples.',
            fontsize=11,
        )
        p1.insert_textbox(
            pdf.Rect(54, 300, 290, 420),
            'Left column second paragraph describes phonon transport clearly across grain boundaries.',
            fontsize=11,
        )
        # Standalone equation in left column (should be skipped)
        p1.insert_text((95, 455), 'E = mc^2 + a_0', fontsize=11)
        # Right column paragraphs
        p1.insert_textbox(
            pdf.Rect(322, 140, 558, 280),
            'Right column first paragraph compares experimental conductivity with theoretical predictions [3].',
            fontsize=11,
        )
        p1.insert_textbox(
            pdf.Rect(322, 300, 558, 420),
            'Right column second paragraph confirms that superconducting behavior persists under pressure.',
            fontsize=11,
        )
        p1.insert_text((300, 765), '1', fontsize=9)

        # Page 2: running header, normal paragraph + a very long paragraph (> 2200 chars)
        p2 = doc.new_page(width=612, height=792)
        p2.insert_text((220, 32), 'Journal of Testing 2026', fontsize=9)
        p2.insert_textbox(
            pdf.Rect(54, 80, 558, 170),
            'Page two opening paragraph discusses the band gap evolution in doped silicon at 120 K.',
            fontsize=11,
        )
        long_sentences = [
            f'Sentence {i} reports that the measured lattice constant remains 3.5 nm with uncertainty 0.1 nm in run {i}.'
            for i in range(1, 28)
        ]
        long_para = ' '.join(long_sentences)
        assert len(long_para) > 2200
        p2.insert_textbox(pdf.Rect(54, 190, 558, 700), long_para, fontsize=9)
        p2.insert_text((300, 765), '2', fontsize=9)

        # Page 3: running header & footer to trigger repeated header detection
        p3 = doc.new_page(width=612, height=792)
        p3.insert_text((220, 32), 'Journal of Testing 2026', fontsize=9)
        p3.insert_textbox(
            pdf.Rect(54, 80, 558, 170),
            'Conclusions summarize the phonon dispersion and thermal stability results.',
            fontsize=11,
        )
        p3.insert_text((300, 765), '3', fontsize=9)

        doc.set_metadata({'title': 'Thermal Transport in Layered Crystals', 'author': 'A. Tester', 'subject': '2026'})
        doc.save(dest)


def build_scanned_pdf(dest):
    with pdf.open() as doc:
        p = doc.new_page(width=612, height=792)
        # Draw a rectangle only (no extractable text, simulating scanned image PDF)
        p.draw_rect(pdf.Rect(80, 80, 500, 680), color=(0.2, 0.2, 0.2), width=2)
        doc.set_metadata({'title': 'Scanned Document'})
        doc.save(dest)


def run_api_checks(root, main_sha, scanned_sha, tmp_glossary):
    # 1. Paragraph extraction & two-column reading order (4.2)
    bi = req_json(f'/bilingual/{main_sha}?mode=context')
    assert bi['has_text'] is True
    assert bi['total_pages'] == 3
    p1_paras = [p for p in bi['paragraphs'] if p['page'] == 1]
    p1_texts = [p['text'] for p in p1_paras]
    assert len(p1_paras) == 5, p1_texts
    # Title first (full), then left-1, left-2, then right-1, right-2
    assert p1_paras[0]['column'] == 'full' and 'Thermal Transport' in p1_texts[0]
    assert p1_paras[1]['column'] == 'left' and 'temperature' in p1_texts[1]  # hyphenation merged!
    assert '3.5 nm' in p1_texts[1] and '[1, 2]' in p1_texts[1] and '300 K' in p1_texts[1]
    assert p1_paras[2]['column'] == 'left' and 'Left column second' in p1_texts[2]
    assert p1_paras[3]['column'] == 'right' and 'Right column first' in p1_texts[3] and '[3]' in p1_texts[3]
    assert p1_paras[4]['column'] == 'right' and 'Right column second' in p1_texts[4]
    # Header/footer & formula skipped
    joined_all = '\n'.join(p['text'] for p in bi['paragraphs'])
    assert 'Journal of Testing' not in joined_all
    assert 'E = mc^2' not in joined_all

    # Scanned PDF detection
    sc = req_json(f'/bilingual/{scanned_sha}?mode=context')
    assert sc['has_text'] is False
    assert sc['scanned_pages'] == [1]
    assert sc['paragraphs'] == []
    print('4.2 paragraph extraction, two-column order, hyphen/formula/header filter, scanned PDF OK')

    # 2. Security & validation checks (Host/Origin/X-Key, 400/404)
    req_json(f'/bilingual/{main_sha}/translate', {'para_id': 'p1_1', 'mode': 'context'}, expected=403, token='bad')
    req_json(f'/bilingual/{main_sha}/translate', {'para_id': 'p1_1', 'mode': 'context'}, expected=403, origin='http://evil.local')
    req_json(f'/bilingual/{main_sha}/clear', {'mode': 'all'}, expected=403, token='bad')
    req_json('/glossary/add', {'source': 'foo', 'target': 'bar', 'version': 'v'}, expected=403, token='bad')
    req_json(f'/bilingual/{main_sha}/translate', {'para_id': 'bad', 'mode': 'context'}, expected=400)
    req_json(f'/bilingual/{main_sha}/translate', {'para_id': 'p1_1', 'mode': 'remote'}, expected=400)
    req_json(f'/bilingual/{main_sha}/translate', {'para_id': 'p99_1', 'mode': 'context'}, expected=404)
    req_json('/bilingual/' + '0' * 64 + '?mode=context', expected=404)
    print('Auth and validation checks OK')

    # 3. Mocked long-paragraph non-truncation, cache reuse across rebuild, clear & Markdown export (4.3)
    p2_paras = [p for p in bi['paragraphs'] if p['page'] == 2]
    long_p = max(p2_paras, key=lambda p: len(p['text']))
    assert len(long_p['text']) > 2200, len(long_p['text'])

    mock_calls = []

    def fake_context(text, before, after, terms, cancelled):
        mock_calls.append((text, before, after, terms))
        nums = [n for n in ('1', '14', '27') if f'Sentence {n} ' in text]
        return f'【模拟语境译文:{len(text)}:{",".join(nums)}】'

    with patch.object(translation, 'translate_context', side_effect=fake_context):
        res_long = req_json(f'/bilingual/{main_sha}/translate', {'para_id': long_p['id'], 'mode': 'context'})
        assert res_long['cached'] is False
        assert len(mock_calls) >= 2, 'Long paragraph must be chunked without truncation'
        assert 'Sentence 1 ' in mock_calls[0][0]
        assert 'Sentence 27 ' in mock_calls[-1][0]
        assert '1' in res_long['text'] and '27' in res_long['text'], res_long['text']

        # Cache hit on second call (no new engine invocation)
        before_cnt = len(mock_calls)
        res_cached = req_json(f'/bilingual/{main_sha}/translate', {'para_id': long_p['id'], 'mode': 'context'})
        assert res_cached['cached'] is True
        assert res_cached['text'] == res_long['text']
        assert len(mock_calls) == before_cnt

    # Verify cache survives Library.rebuild()!
    rebuilt = Library(root)
    rebuilt.rebuild()
    rebuilt.db.close()
    bi_after_rebuild = req_json(f'/bilingual/{main_sha}?mode=context')
    long_rebuilt = next(p for p in bi_after_rebuild['paragraphs'] if p['id'] == long_p['id'])
    assert long_rebuilt['translation'] is not None
    assert long_rebuilt['translation']['text'] == res_long['text']

    # Verify Markdown export
    md_bytes, md_headers = req_bytes(f'/bilingual/{main_sha}/export?mode=context')
    md_text = md_bytes.decode('utf-8')
    assert 'text/markdown' in md_headers.get('Content-Type', '')
    assert '# Thermal Transport in Layered Crystals（双语对照）' in md_text
    assert res_long['text'] in md_text

    # Add a note first and verify /clear does NOT touch notes or original PDF
    note0 = req_json(f'/notes/{main_sha}')
    saved_note = req_json(f'/notes/{main_sha}', {'content': '保留我的笔记', 'version': note0['version']})
    assert saved_note['content'] == '保留我的笔记'

    # 4. Glossary management & cache invalidation (4.4)
    g0 = req_json('/glossary')
    assert len(g0['entries']) == 2
    old_file_ver = g0['version']
    old_g_ver = g0['glossary_version']

    # Reject invalid / duplicate inputs
    req_json('/glossary/add', {'source': 'phonon', 'target': '重复', 'version': old_file_ver}, expected=400)
    req_json('/glossary/add', {'source': 'bad=key', 'target': '值', 'version': old_file_ver}, expected=400)
    req_json('/glossary/add', {'source': '#comment', 'target': '值', 'version': old_file_ver}, expected=400)
    req_json('/glossary/add', {'source': '  ', 'target': '值', 'version': old_file_ver}, expected=400)

    # Add new term -> preserves comments, changes glossary_version, invalidates old cache!
    g1 = req_json('/glossary/add', {'source': 'band gap', 'target': '带隙', 'version': old_file_ver}, expected=201)
    assert g1['glossary_version'] != old_g_ver
    assert any(e['source'] == 'band gap' and e['target'] == '带隙' for e in g1['entries'])
    raw_txt = tmp_glossary.read_text(encoding='utf-8')
    assert '# 保留原始注释行' in raw_txt and 'phonon=声子' in raw_txt and 'band gap=带隙' in raw_txt

    # Stale version optimistic lock conflict (409)
    conflict = req_json('/glossary/add', {'source': 'spin', 'target': '自旋', 'version': old_file_ver}, expected=409)
    assert 'current' in conflict and conflict['current']['version'] == g1['version']

    # Verify old cache is NOT reused after glossary change!
    bi_after_glossary = req_json(f'/bilingual/{main_sha}?mode=context')
    long_after_g = next(p for p in bi_after_glossary['paragraphs'] if p['id'] == long_p['id'])
    assert long_after_g['translation'] is None, 'Old cache must not be reused after glossary change'

    # Update & delete term
    g2 = req_json('/glossary/update', {
        'orig_source': 'band gap', 'source': 'band gap', 'target': '能隙', 'version': g1['version']
    })
    assert any(e['source'] == 'band gap' and e['target'] == '能隙' for e in g2['entries'])
    assert '# 保留原始注释行' in tmp_glossary.read_text(encoding='utf-8')

    g3 = req_json('/glossary/delete', {'source': 'band gap', 'version': g2['version']})
    assert not any(e['source'] == 'band gap' for e in g3['entries'])
    assert '# 保留原始注释行' in tmp_glossary.read_text(encoding='utf-8')
    print('4.3 cache/rebuild/chunking/export & 4.4 glossary CRUD/conflict/invalidation OK')

    # 5. Real offline translation checks (both fast and context local models!)
    # Real offline fast translation
    real_fast = req_json(f'/bilingual/{main_sha}/translate', {'para_id': 'p1_2', 'mode': 'fast'})
    assert real_fast['cached'] is False
    assert '晶格常数' in real_fast['text'] and '3.5' in real_fast['text'] and '300' in real_fast['text'], real_fast
    assert any(t['target'] == '晶格常数' for t in real_fast['terms'])
    print('Real offline fast paragraph translation OK:', real_fast['text'])

    # Real offline context translation (Qwen3 local model)
    real_ctx = req_json(f'/bilingual/{main_sha}/translate', {'para_id': 'p1_2', 'mode': 'context'})
    assert real_ctx['cached'] is False
    assert '晶格常数' in real_ctx['text'] and '3.5' in real_ctx['text'] and '300' in real_ctx['text'], real_ctx
    print('Real offline context paragraph translation OK:', real_ctx['text'])

    # Clear translations and verify notes & PDF are untouched
    cleared = req_json(f'/bilingual/{main_sha}/clear', {'mode': 'all'})
    assert cleared['cleared'] >= 2
    bi_cleared = req_json(f'/bilingual/{main_sha}?mode=context')
    assert all(p['translation'] is None for p in bi_cleared['paragraphs'])
    assert req_json(f'/notes/{main_sha}')['content'] == '保留我的笔记'

    # 6. Verify 4.1 /translate API compatibility & reader asset serving
    tr_fast = req_json('/translate', {'text': 'Phonon'})
    assert tr_fast['text'] == '声子', tr_fast
    tr_ctx = req_json('/translate', {
        'mode': 'context', 'text': 'lead',
        'before': 'We study the dynamics of ', 'after': ' atoms in a crystal.',
    })
    assert '铅' in tr_ctx['text'] and len(tr_ctx['text']) <= 10, tr_ctx
    html_bytes, _ = req_bytes(f'/reader/{main_sha}')
    html = html_bytes.decode('utf-8')
    for sel in ('modeOriginalBtn', 'modeBilingualBtn', 'glossaryBtn', 'biFullStartBtn',
                'biFullPauseBtn', 'biFullResumeBtn', 'biFullRetryFailedBtn',
                'biExportMdBtn', 'biClearBtn', 'glossaryModal', 'translateAddTermBtn'):
        assert f'id="{sel}"' in html, f'Missing #{sel} in reader.html'
    js_bytes, js_hdr = req_bytes('/assets/bilingual.mjs')
    css_bytes, css_hdr = req_bytes('/assets/bilingual.css')
    assert b'initBilingual' in js_bytes and 'javascript' in js_hdr.get('Content-Type', '')
    assert b'#bilingualPanel' in css_bytes and 'css' in css_hdr.get('Content-Type', '')
    print('Clear translations, 4.1 /translate compatibility & reader assets OK')


def main(root):
    tmp_glossary = root / 'temp_glossary.txt'
    tmp_glossary.write_text('# 保留原始注释行\nphonon=声子\nlattice constant=晶格常数\n', encoding='utf-8')

    lib = Library(root)
    build_two_column_pdf(lib.home / '待导入' / 'twocol.pdf')
    build_scanned_pdf(lib.home / '待导入' / 'scanned.pdf')
    lib.scan()
    lib.scan()
    rows = lib.db.execute('SELECT sha256, title FROM papers').fetchall()
    lib.db.close()

    by_title = {r[1]: r[0] for r in rows}
    main_sha = by_title['Thermal Transport in Layered Crystals']
    scanned_sha = by_title['Scanned Document']

    web.HOST = f'127.0.0.1:{PORT}'
    web.URL = 'http://' + web.HOST
    web.Handler.log_message = lambda *args: None

    with patch.object(translation, 'GLOSSARY', tmp_glossary):
        thread = threading.Thread(target=web.run, args=(root, False), daemon=True)
        thread.start()
        try:
            time.sleep(0.6)
            assert thread.is_alive()
            run_api_checks(root, main_sha, scanned_sha, tmp_glossary)
            # Run headless Edge browser acceptance test against port 18772
            cjs = HERE / 'test_bilingual.cjs'
            if '--api-only' not in sys.argv and cjs.is_file():
                subprocess.run(
                    ['node', str(cjs), web.URL, main_sha, scanned_sha],
                    check=True,
                    timeout=180,
                )
        finally:
            web.stop.set()
            web.wake.set()
            thread.join(6)
            assert not thread.is_alive()


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as tmp:
        main(Path(tmp))
