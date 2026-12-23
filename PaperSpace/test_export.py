"""Verify single-paper exports against a temporary library, never the live DB."""
from pathlib import Path
from urllib.request import urlopen, Request
from urllib.error import HTTPError
from concurrent.futures import ThreadPoolExecutor
from xml.etree import ElementTree as ET
import io, json, os, subprocess, tempfile, threading, time, zipfile, hashlib

import web, summary, translation, bilingual
from library import Library, pdf

HERE=Path(__file__).resolve().parent
PORT=18780
web.HOST=f'127.0.0.1:{PORT}'
web.URL='http://'+web.HOST
web.Handler.log_message=lambda *args:None
STAGE=web.READING_EXPORT_STAGE
def fixtures(folder):
    lib=Library(folder)
    with pdf.open() as doc:
        doc.set_metadata({'title':'铜合金退火实验','author':'Demo A & B'})
        for j,title in enumerate(['Background','Methods','Results']):
            p=doc.new_page()
            p.insert_text((60,75),'Heat treatment in copper alloys',fontsize=19)
            if j==0:
                p.insert_text((60,111),'Abstract',fontsize=15)
                p.insert_text((60,145),'We examine annealing effects on yield strength in copper samples.')
                p.insert_text((60,190),'1 Introduction',fontsize=16)
                p.insert_text((60,220),'Copper has a variety of industrial applications.')
                p.insert_text((60,285),'2026   DOI: 10.1234/DEMO.541')
            if j==1:
                p.insert_text((60,145),'The alloy was annealed at 450 K for two hours before testing.')
            if j==2:
                p.insert_text((60,145),'The measured yield strength decreased after annealing.')
        doc.set_toc([[1,name,n+1] for n,name in enumerate(['Background','Methods','Results'])])
        doc.save(lib.home/'待导入'/'Demo.pdf')
    with pdf.open() as doc:
        doc.new_page()
        doc.set_metadata({'title':'Empty Sample'})
        doc.save(lib.home/'待导入'/'Empty.pdf')
    lib.scan()
    lib.scan()
    keys=dict(lib.db.execute('SELECT title, sha256 FROM papers'))
    lib.db.close()
    return keys['铜合金退火实验'],keys['Empty Sample']

def seed(key):
    web.save_preference(key,{'topics':['材料科学']})
    web.save_paper_note(key,{'content':'**待验证**\n\n- 增加退火时间梯度\n- 检查拉伸试验条件','version':0})
    web.imported_summary(key,{'content':'## 一句话读懂\n热处理改变了铜合金的力学表现。\n\n## 研究方法\n比较退火前后的屈服强度。','version':0})
    for n,c,q,t in [(3,'blue','The measured yield strength decreased after annealing.','比较强度变化'),(2,'yellow','The alloy was annealed at 450 K for two hours before testing.','核对温度和时长')]:
        web.create_annotation(key,dict(page=n,color=c,quote=q,note=t,rects=[dict(x=.13,y=.11,w=.25,h=.018)]))
    # Simulated caches, no model inference.
    state=web.get_bilingual_state(key)
    para=next(p for p in state['paragraphs'] if '450 K' in p['text'])
    ev=dict(page=3,excerpt='The measured yield strength decreased after annealing.')
    with web._write_db() as db:
        bilingual.save_cached_translation(db,key,para,'context',state['model_id'],state['glossary_version'],{'text':'试验前将合金在 450 K 下退火两小时。'})
        summary.save_cached_summary(db,key,web._summary_model_info()[0],summary.SUMMARY_VERSION,
            {'overview':{'items':[{'text':'试样退火后屈服强度降低。','evidences':[ev]}]},
             'method':{'items':[{'text':'对比试样热处理前后的测试结果。','evidences':[]}]},
             'limitations':{'not_stated':True,'note':'原文未说明'}},
            {'scope_note':'示例范围为正文三页'},[])

def req(key,payload=None,expected=200,auth=True):
    args={'headers':{'Origin':web.URL,'X-Key':web.TOKEN if auth else 'denied','Content-Type':'application/json'}}
    if payload is not None:args['data']=json.dumps(payload).encode()
    try:
        with urlopen(Request(web.URL+'/reading-export/'+key,**args),timeout=12) as res:
            assert res.status==expected,(res.status,expected)
            return res.read(),res.headers
    except HTTPError as e:
        err=e.read().decode('utf8')
        assert e.code in ([expected] if isinstance(expected,int) else expected),(e.code,expected,err)
        return err,None

def xmlcheck(data):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        assert z.testzip() is None
        for name in z.namelist():
            if name.endswith(('.rels','.xml')):ET.fromstring(z.read(name))
        text=''.join(ET.fromstring(z.read('word/document.xml')).itertext())
        rels=z.read('word/_rels/document.xml.rels').decode()
        assert '10.1234' in rels
        if STAGE==4:assert '#page=2' in rels and '#page=3' in rels
        return text

def test(root,key,empty):
    data=json.loads(req(key)[0])
    print(data)
    opts=data['available']
    basic=['meta','imported','notes','annotations']
    extra=['abstract','ai','outline','bilingual']
    assert all(opts.get(k) for k in basic)
    if STAGE>1:assert all(opts.get(k) for k in extra)
    assert not json.loads(req(empty)[0])['available']['notes']
    selected=[k for k in opts if opts[k]]
    body={'format':'md','sections':selected,'destination':'download','policy':'version'}
    req(key,body,403,False)
    for bad in [dict(format='pdf'),dict(destination='../'),dict(sections=[]),dict(sections=['notes','notes']),dict(sections=['other']), dict(path='a'),dict(policy='force')]:
        req(key,body|bad,[400,403])
    req(empty,body|dict(sections=['notes']),[400,409])
    req('f'*64,body,[400,404])
    if STAGE<4:req(key,body|dict(destination='archive'),[400,403])
    if STAGE<3:req(key,body|dict(format='docx'),[400,403])
    subset=req(key,body|dict(sections=['notes']))[0].decode('utf8')
    assert '待验证' in subset and '一句话读懂' not in subset and '核对温度' not in subset
    path=web._resolve_paper_pdf(key)[1]
    original=path.read_bytes()
    dest=path.parent/'阅读成果'
    for fmt in data['formats']:
        blob,hdr=req(key,body|dict(format=fmt))
        assert 'filename*=' in hdr.get('Content-Disposition','')
        text=xmlcheck(blob) if fmt=='docx' else blob.decode('utf8')
        if os.environ.get('PAPERSPACE_QA'):
            (Path(os.environ['PAPERSPACE_QA'])/f'example-{STAGE}.{fmt}').write_bytes(blob)
        for marker in ['铜合金退火实验','材料科学','一句话读懂','待验证','核对温度','比较强度变化','蓝','黄']+(['We examine','降低','示例范围','Methods','试验前将合金','原文未说明'] if STAGE>1 else []):
            assert marker in text,(marker,text[:1500])
        assert text.index('核对温度')<text.index('比较强度变化')
        if fmt=='md' and STAGE==4:
            assert web.URL+'/reader/'+key+'#page=2' in text
    assert not dest.exists()
    if STAGE==4:
        archive=body|dict(destination='archive')
        def write(_):
            name=json.loads(req(key,archive)[0])['filename']
            assert Path(name).name==name and (dest/name).exists()
            return name
        first=write(0)
        (dest/first).write_bytes(b'keep')
        with ThreadPoolExecutor(3) as pool:
            names=list(pool.map(write,range(3)))
        assert len(set(names))==3 and (dest/first).read_bytes()==b'keep'
        assert json.loads(req(key,archive|dict(policy='overwrite'))[0])['filename']==first
        assert '待验证' in (dest/first).read_text('utf8')
        assert not (dest/'original.pdf').exists()
        assert json.loads(req(key,archive|dict(format='docx'))[0])['filename'].endswith('.docx')
    assert path.read_bytes()==original
    print('API scope, authentication, selected sections, file integrity and version gating OK')
    subprocess.run(['node',str(HERE/'test_export.cjs'),web.URL,key,empty,str(STAGE)],timeout=100,check=True)
    assert path.read_bytes()==original

if __name__=='__main__':
    with tempfile.TemporaryDirectory() as temp:
        root=Path(temp)
        key,empty=fixtures(root)
        thread=threading.Thread(target=web.run,args=(root,False),daemon=True)
        thread.start()
        try:
            time.sleep(.7)
            assert thread.is_alive()
            seed(key)
            test(root,key,empty)
        finally:
            web.stop.set()
            web.wake.set()
            thread.join(8)

