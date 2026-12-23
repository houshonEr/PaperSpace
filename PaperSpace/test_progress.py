"""Independent end-to-end acceptance for 3.2, always on a scratch database."""
from pathlib import Path
import json
import urllib.request
import urllib.error
import subprocess
import sys
import tempfile
import threading
import time

HERE = Path(__file__).resolve().parent
if len(sys.argv) > 1:
    sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
import web
from library import Library, pdf

def check_position_api():
    """Check validation and index rebuilding independently of the reader."""
    def post(key, value, expected=200, token=web.TOKEN):
        req = urllib.request.Request(web.URL+'/position/'+key,
            data=json.dumps(value).encode(), headers={'X-Key':token,'Origin':web.URL})
        try:
            with urllib.request.urlopen(req,timeout=5) as resp:
                assert resp.status == expected
        except urllib.error.HTTPError as exc:
            assert exc.code == expected, (exc.code,expected)
    with urllib.request.urlopen(web.URL+'/state',timeout=5) as resp:
        key = json.load(resp)['rows'][0]['sha256']
    post(key,{'page':1},403,'invalid')
    post('f'*64,{'page':1},404)
    for bad in (0,-1,7,True,1.25,'1'):
        post(key,{'page':bad},400)
    for bad in (-0.1,1.2,False,'0.2',float('nan')):
        post(key,{'page':2,'offset':bad},400)
    post(key,{'page':5,'offset':0.38})
    assert web.get_position(key)['page']==5
    post(key,{'reset':True})
    assert web.get_position(key) is None
    print('Position API and reset OK')

def fixtures(root):
    lib = Library(root)
    for title in ('Alpha', 'Beta'):
        with pdf.open() as doc:
            for n in range(1, 7):
                page = doc.new_page()
                page.insert_text((55, 96), f'{title} reader sample {n}')
                page.insert_text((55, 242), '中文全文搜索', fontname='china-s', fontsize=17)
                if n in (2, 5):
                    page.insert_text((55, 410), 'Selective NeedLe token')
                page.insert_text((55, 680), f'Bottom {n}')
            doc.set_metadata({'title': title})
            doc.set_toc([[1,'Opening',1],[1,'Details',4],[2,'Results',5]])
            doc.save(lib.home/'待导入'/(title+'.pdf'))
    lib.scan()
    lib.scan()
    lib.db.close()

def serve(root, phase):
    web.stop.clear()
    web.wake.clear()
    web.HOST = '127.0.0.1:18768'
    web.URL = 'http://' + web.HOST
    web.Handler.log_message = lambda *args: None
    t = threading.Thread(target=web.run, args=(root, False), daemon=True)
    t.start()
    try:
        time.sleep(.5)
        if phase=='initial':
            check_position_api()
        subprocess.run(['node',str(HERE/'test_progress.cjs'), web.URL,phase], check=True, timeout=105)
    finally:
        web.stop.set()
        web.wake.set()
        t.join(6)
        assert not t.is_alive()

if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        fixtures(root)
        serve(root, 'initial')
        serve(root, 'restart')
        print('3.2 acceptance passed')
