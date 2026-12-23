"""Exercise offline translation without using the personal library."""
from pathlib import Path
import json
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from unittest.mock import patch

from test_progress import Library, pdf, web
import translation

HERE = Path(__file__).resolve().parent


def post(data, expected=200, token=web.TOKEN, origin=None):
    req = urllib.request.Request(web.URL + '/translate', data=json.dumps(data).encode(),
                                 headers={'Origin': origin or web.URL, 'X-Key': token})
    try:
        with urllib.request.urlopen(req, timeout=40) as resp:
            assert resp.status == expected
            return json.load(resp)
    except urllib.error.HTTPError as e:
        assert e.code == expected, (e.code, expected, e.read())


def checks(root):
    sample = dict(mode='context', text='lead', before='The ', after=' atoms were displaced.')
    for update in (dict(before=2), dict(after='a'*351), dict(mode='remote'), dict(page=3),
                   dict(before='\x00'), dict(text='x'*2001), dict(text='汉字')):
        post(sample | update, 400)
    post(sample, 403, token='invalid')
    with patch.object(translation, 'CONTEXT_MODEL', root/'missing.gguf'):
        post(sample, 503)
    post({'text':'cat'}, 403, token='bad')
    post({'text':'cat'}, 403, origin='https://invalid.example')
    for data in (None, [], {}, {'text':''}, {'text':' '}, {'text':1}, {'text':False},
                 {'text':'x'*2001}, {'text':'x'*20000}, {'text':'test\x00'},
                 {'text':'测试'}, {'text':'test','key':'other'}):
        post(data, 400)
    with patch.object(translation, 'PACKAGE', root/'missing.argosmodel'):
        post({'text':'sample'}, 503)
    result = post({'text':'The temperature was set to 300 K.\n\nThe wave speed increases.'})
    assert '温度' in result['text'] and '300' in result['text'] and '\n\n' in result['text'], result
    assert post({'text':'Phonon'})['text'] == '声子'
    lattice = post({'text':'The lattice constant is 3.5 nm.'})
    assert lattice['terms'][0]['target'] == '晶格常数'
    assert '晶格常数' in lattice['text'] and '3.5' in lattice['text']
    assert post({'text':'tempera-\nture'})['text'] == '温度'
    with patch.object(translation, 'GLOSSARY', root/'terms.txt'):
        translation.GLOSSARY.write_text('Test phrase=新术语\n',encoding='utf-8')
        assert post({'text':'TEST PHRASE'})['text'] == '新术语'
        translation.GLOSSARY.write_text('Test phrase=另一译法\n',encoding='utf-8')
        assert post({'text':'Test phrase'})['text'] == '另一译法'
    print('Translation API, validation, missing model, real offline model and glossary OK')

    for word, before, after, expected in (
        ('lead', 'We study the dynamics of ', ' atoms in a crystal.', '铅'),
        ('lead', 'Defects may ', ' to failure.', '导致'),
        ('stress', 'The tensile ', ' was measured in MPa.', '应力'),
        ('stress', 'The authors ', ' the importance of replication.', '强调'),
        ('cell', 'The membrane protects the ', ' from damage.', '细胞'),
        ('cell', 'We used a primitive ', ' with two atoms.', '晶胞'),
    ):
        out = post(dict(text=word, mode='context', before=before, after=after))
        assert expected in out['text'] and len(out['text']) <= 10, (word, before, out)
        print(word, '=>', out['text'])
    paragraph = post(dict(text='The phonon dispersion relation is shown in Figure 2.',
                          mode='context', before='', after=''))
    assert '声子' in paragraph['text'] and '2' in paragraph['text'], paragraph
    long_result = post(dict(mode='context', before='The activation energy was estimated from a linear fit.',
        text='Our simulations suggest that the diffusion coefficient is strongly temperature dependent. '
             'However, the magnitude of this effect remains uncertain.', after=''))
    assert '扩散' in long_result['text'] and '温度' in long_result['text'] and '不确定' in long_result['text'], long_result
    print('Contextual meaning and academic translation OK')


def main(root):
    lib = Library(root)
    with pdf.open() as doc:
        page = doc.new_page()
        for y, line in enumerate(['The lattice constant is 3.5 nm.', 'Phonon', 'The temperature is 300 K.']):
            page.insert_text((55, 90+65*y), line, fontsize=15)
        page.insert_text((55,300),'Defects in lead crystals may lead to failure.',fontsize=15)
        page.insert_text((55,355),'The authors stress the importance of replication.',fontsize=15)
        page.insert_text((55,395),'The tensile stress was measured in MPa.',fontsize=15)
        page = doc.new_page()
        page.insert_text((55,90),'Separate page not in context.',fontsize=15)
        doc.set_metadata({'title':'Materials study'})
        doc.save(lib.home/'待导入'/'example.pdf')
    lib.scan()
    lib.scan()
    lib.db.close()
    web.HOST = '127.0.0.1:18770'
    web.URL = 'http://' + web.HOST
    web.Handler.log_message = lambda *args: None
    thread = threading.Thread(target=web.run, args=(root,False), daemon=True)
    thread.start()
    try:
        time.sleep(.6)
        assert thread.is_alive()
        checks(root)
        subprocess.run(['node',str(HERE/'test_translation.cjs'),web.URL],check=True,timeout=75)
    finally:
        web.stop.set()
        web.wake.set()
        thread.join(6)
        assert not thread.is_alive()


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as tmp:
        main(Path(tmp))
