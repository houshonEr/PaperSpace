"""Exercise the real web interface using only an isolated test database."""
import subprocess, tempfile, threading, time
from pathlib import Path
import web
from test_library import TestLibrary

def check_outcomes(root):
    """Seed separate papers for each outcome, plus old and unreadable cache rows."""
    from library import Library
    import summary
    lib = Library(root)
    try:
        for title in ('Alpha', 'Beta', 'Gamma', 'Delta', 'Epsilon', 'Zeta'):
            (lib.home/'待导入'/(title+'.pdf')).write_bytes(TestLibrary().sample(title, title, 3))
        lib.scan()
        lib.scan()
        ids = dict(lib.db.execute('SELECT title, sha256 FROM papers'))
        model = web._summary_model_info()[0]
        with lib.db as db:
            for name, ver in [('Beta',summary.SUMMARY_VERSION), ('Epsilon','previous'), ('Zeta',summary.SUMMARY_VERSION)]:
                summary.save_cached_summary(db, ids[name], model, ver,
                    {'overview':[{'text':'AI_ONLY_FIXTURE','evidences':[]}]}, {}, [])
            db.execute("UPDATE paper_summaries SET summary_json='invalid' WHERE sha256=?", (ids['Zeta'],))
            for name,when in [('Alpha','2026-03-05'),('Beta','2026-05-10'),('Gamma','2026-04-07')]:
                db.execute('INSERT INTO reading_positions(sha256,page,offset,updated_at) VALUES (?,1,0,?)',
                           (ids[name],when+'T12:00:00'))
    finally:
        lib.db.close()
    web.stop.clear()
    web.wake.clear()
    t = threading.Thread(target=web.run, args=(root,False),daemon=True)
    t.start()
    try:
        for _ in range(80):
            if getattr(getattr(web,'lib',None),'local',None)==root/'本机数据' and hasattr(web.lib,'error'):
                break
            time.sleep(.1)
        assert web.lib.local == root/'本机数据'
        web.imported_summary(ids['Alpha'], {'version':0,'content':'IMPORT_ONLY_FIXTURE'})
        web.save_preference(ids['Alpha'], {'favorite':True})
        web.save_paper_note(ids['Gamma'], {'version':0,'content':'NOTE_ONLY_FIXTURE'})
        web.save_paper_note(ids['Epsilon'], {'version':0,'content':' \n\t '})
        for num in (1,2):
            web.create_annotation(ids['Delta'],dict(page=num,color='blue',note='COMMENT_ONLY_FIXTURE',
                quote='QUOTE_ONLY_FIXTURE',rects=[dict(x=.15,y=.1,w=.18,h=.05)]))
        subprocess.run(['node',str(Path(__file__).with_suffix('.cjs')),web.URL,'--outcomes'],check=True,timeout=110)
    finally:
        web.stop.set()
        web.wake.set()
        t.join(6)
        assert not t.is_alive()

if __name__ == '__main__':
    web.HOST = '127.0.0.1:18766'
    web.URL = 'http://' + web.HOST
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / '本机数据').mkdir()
        example = root / '中文样本.pdf'
        example.write_bytes(TestLibrary().sample())
        web.Handler.log_message = lambda *args: None
        t = threading.Thread(target=web.run, args=(root,False),daemon=True)
        t.start()
        try:
            for attempt in range(50):
                if hasattr(web,'lib') and hasattr(web.lib,'error'):
                    break
                time.sleep(.1)
            subprocess.run(['node',str(Path(__file__).with_suffix('.cjs')),web.URL,str(example)],check=True)
        finally:
            web.stop.set()
            web.wake.set()
            t.join(6)

    with tempfile.TemporaryDirectory() as tmp:
        check_outcomes(Path(tmp))
