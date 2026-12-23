import json, time, tempfile, threading, urllib.error, urllib.request, urllib.parse
from pathlib import Path
from test_library import TestLibrary
import web

def request(path, data=None, headers=None):
    hdrs = {'Origin':web.URL, 'X-Key':web.TOKEN, 'X-Name':urllib.parse.quote('测试论文.pdf')}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(web.URL+path, data=data, headers=hdrs)
    with urllib.request.urlopen(req, timeout=5) as res:
        return res.read()

def request_status(path, data=None, headers=None):
    try:
        return 200, request(path, data=data, headers=headers)
    except urllib.error.HTTPError as err:
        return err.code, err.read()

if __name__ == '__main__':
    web.HOST = '127.0.0.1:18765'
    web.URL = 'http://' + web.HOST
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root/'本机数据').mkdir()
        t = threading.Thread(target=web.run,args=(root,False),daemon=True)
        t.start()
        try:
            for i in range(50):
                if hasattr(web,'lib') and hasattr(web.lib,'error'):
                    break
                time.sleep(.1)
            time.sleep(.3)
            assert web.TOKEN.encode() in request('/')
            data = TestLibrary().sample()
            request('/import',data)
            request('/scan',b'')
            for i in range(20):
                state = json.loads(request('/state'))
                if state['rows']:
                    break
                time.sleep(.5)
            r = state['rows'][0]
            assert r['title']=='研究方法' and r['original_name']=='测试论文.pdf'
            assert request('/pdf/'+r['sha256']) == data
            reader_html = request('/reader/'+r['sha256'])
            assert b'pdfViewer' in reader_html
            assert web.TOKEN.encode() in reader_html
            assert b'findbar' in reader_html and b'findInput' in reader_html and b'restart' in reader_html
            doc_info = json.loads(request('/document/'+r['sha256']))
            assert doc_info['title']==r['title'] and doc_info['position'] is None
            assert json.loads(request('/position/'+r['sha256'])) is None
            assert r['last_page'] is None
            for portion, expected in [('0-9',data[:10]), ('-32',data[-32:]), ('20-',data[20:])]:
                req = urllib.request.Request(web.URL+'/pdf/'+r['sha256'], headers={'Range':'bytes='+portion})
                with urllib.request.urlopen(req, timeout=5) as reply:
                    assert reply.status==206 and reply.read()==expected
            assert request('/cover/'+r['sha256']).startswith(b'\xff\xd8')
            assert json.loads(request('/outline/'+r['sha256'])) == [[1, 'Methods', 1]]
            prefs = dict(favorite=True, reading='在读', topics=['金属', '材料'])
            for k, v in prefs.items():
                request('/preference/'+r['sha256'], json.dumps({k:v}).encode())
            saved = json.loads(request('/position/'+r['sha256'], json.dumps({'page':1,'offset':0.42}).encode()))
            assert saved['page'] == 1 and abs(saved['offset'] - 0.42) < 1e-6
            assert json.loads(request('/position/'+r['sha256']))['page'] == 1
            assert json.loads(request('/document/'+r['sha256']))['position']['page'] == 1
            s_row = json.loads(request('/state'))['rows'][0]
            assert s_row['last_page'] == 1 and abs(s_row['last_offset'] - 0.42) < 1e-6 and s_row['reading'] == '在读'
            assert request_status('/position/'+r['sha256'], json.dumps({'page':1,'offset':0.1}).encode(), {'X-Key':'bad'})[0] == 403
            assert request_status('/position/'+r['sha256'], json.dumps({'page':1,'offset':0.1}).encode(), {'Origin':'http://evil.local'})[0] == 403
            for bad_body in [
                b'{invalid',
                json.dumps({'page':0,'offset':0}).encode(),
                json.dumps({'page':2,'offset':0}).encode(),
                json.dumps({'page':True,'offset':0}).encode(),
                json.dumps({'page':1,'offset':-0.1}).encode(),
                json.dumps({'page':1,'offset':1.2}).encode(),
                json.dumps({'page':1,'offset':True}).encode(),
                json.dumps({'page':1,'offset':0,'extra':1}).encode(),
            ]:
                assert request_status('/position/'+r['sha256'], bad_body)[0] == 400
            missing = '0' * 64
            assert request_status('/position/'+missing)[0] == 404
            assert request_status('/position/'+missing, json.dumps({'page':1,'offset':0}).encode())[0] == 404
            request('/position/'+r['sha256'], json.dumps({'reset':True}).encode())
            assert json.loads(request('/position/'+r['sha256'])) is None
            request('/position/'+r['sha256'], json.dumps({'page':1,'offset':0.65}).encode())
            request('/stop',b'')
            t.join(4)
            assert not t.is_alive()
            web.lib = web.Library(root)
            after = web.catalog()[0]
            assert all(after[k] == v for k,v in prefs.items())
            assert after['last_page'] == 1 and abs(after['last_offset'] - 0.65) < 1e-6
            # Verify multi-page bounds and that reaching the last page does not alter manual reading state.
            multi_data = TestLibrary().sample(title='多页文档', extra='multi', pages=3)
            box_pdf = web.lib.home / '待导入' / 'multi.pdf'
            box_pdf.write_bytes(multi_data)
            web.lib.scan()
            web.lib.scan()
            multi = next(row for row in web.catalog() if row['title'] == '多页文档')
            web.save_position(multi['sha256'], {'page': 3, 'offset': 0.75})
            multi_after = next(row for row in web.catalog() if row['sha256'] == multi['sha256'])
            assert multi_after['last_page'] == 3 and abs(multi_after['last_offset'] - 0.75) < 1e-6
            assert multi_after['reading'] == '未读'
            for invalid in [{'page': 4, 'offset': 0}, {'page': 1, 'offset': float('nan')}]:
                try:
                    web.save_position(multi['sha256'], invalid)
                    raise AssertionError('Expected ValueError')
                except ValueError:
                    pass
            web.save_position(multi['sha256'], {'reset': True})
            assert web.get_position(multi['sha256']) is None
            web.lib.db.close()
            print('Web import, listing, PDF and shutdown OK')
        finally:
            web.stop.set()
            web.wake.set()
            t.join(4)
