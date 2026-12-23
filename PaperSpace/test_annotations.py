"""3.3/3.4 acceptance with a temporary library and a real service restart."""
from pathlib import Path
import hashlib
import json
import subprocess
import tempfile
import threading
import time
import urllib.request
import urllib.error

from test_progress import fixtures, web

HERE = Path(__file__).resolve().parent


def serve(root, phase):
    web.stop.clear()
    web.wake.clear()
    web.HOST = '127.0.0.1:18769'
    web.URL = 'http://' + web.HOST
    web.Handler.log_message = lambda *args: None
    thread = threading.Thread(target=web.run, args=(root, False), daemon=True)
    thread.start()
    try:
        time.sleep(.5)
        assert thread.is_alive()
        if phase == 'initial':
            check_api()
        subprocess.run(['node', str(HERE/'test_annotations.cjs'), web.URL, phase],
                       check=True, timeout=100)
    finally:
        web.stop.set()
        web.wake.set()
        thread.join(6)
        assert not thread.is_alive()


def snapshot(root):
    return {p: hashlib.sha256(p.read_bytes()).digest()
            for p in root.rglob('*') if p.name in ('original.pdf', 'notes.md')}


def check_api():
    with urllib.request.urlopen(web.URL + '/state', timeout=5) as resp:
        key = next(r['sha256'] for r in json.load(resp)['rows'] if r['title'] == 'Alpha')

    # API assertions
    def request(path, payload=None, expected=200, token=web.TOKEN):
        req = urllib.request.Request(web.URL + path,
            data=None if payload is None else json.dumps(payload).encode(),
            headers={'X-Key': token, 'Origin': web.URL})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                assert resp.status == expected, (path, resp.status, expected)
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            assert exc.code == expected, (path, exc.code, expected, exc.read())
    path = '/annotations/' + key
    seed = request(path)['note']
    assert '已有笔记不能覆盖' in seed['content']
    request('/notes/' + key, {'version': 2, 'content': 'stale'}, 409)
    request('/notes/' + key, {'version': 0, 'content': 'x' * 100001}, 400)
    rect = dict(x=.2, y=.3, w=.12, h=.05)
    mark = dict(page=1, color='green', quote='中文', note='a', rects=[rect])
    request(path, mark, 403, token='invalid')
    request('/annotations/' + 'f' * 64, mark, 404)
    for bad in (True, 0, 7, 1.5, '1'):
        request(path, mark | dict(page=bad), 400)
    for bad in ([], [rect] * 201, [dict(rect, x=float('nan'))], [dict(rect, y=True)],
                [dict(rect, w=0)], [dict(rect, x=.99)], [dict(rect, h=-1)]):
        request(path, mark | dict(rects=bad), 400)
    for bad in (dict(color='bad'), dict(quote=' '), dict(note='x' * 10001), dict(quote='x' * 4001)):
        request(path, mark | bad, 400)
    item = request(path, mark, 201)
    one = path + '/' + item['id']
    request(one, dict(version=1, note='edit'))
    request(one, dict(version=1, note='stale'), 409)
    assert request(path)['annotations'][0]['note'] == 'edit'
    request(one, dict(color='blue'), 400)
    request('/notes/' + key, dict(content='missing version'), 400)
    request(one + '/delete', dict(version=1), 409)
    request(one + '/delete', {}, 400)
    request(one + '/delete', dict(version=2))
    assert not request(path)['annotations']
    print('Notes seed, validation, conflict and editing OK')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        fixtures(root)
        for file in root.rglob('notes.md'):
            if 'Alpha' in file.read_text(encoding='utf8'):
                file.write_text('# Alpha\n\n已有笔记不能覆盖\n', encoding='utf8')
        before = snapshot(root)
        assert len(before) == 4
        serve(root, 'initial')
        serve(root, 'restart')
        assert snapshot(root) == before
        print('3.3/3.4 acceptance passed. PDFs and original Markdown unchanged.')
