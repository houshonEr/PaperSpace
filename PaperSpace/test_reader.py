"""Local-only Edge tests. Use --real to also test a temporary copy of a paper."""
from pathlib import Path
import tempfile, threading, sys, subprocess, shutil
import web
from library import Library, ROOT, pdf

def test():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        lib = Library(root)
        inbox = lib.home / '待导入'
        with pdf.open() as doc:
            for i in range(6):
                page = doc.new_page()
                page.insert_text((80,96),f'PaperSpace reader test {i+1}',fontsize=18)
                page.insert_text((80,150),'中文阅读器测试',fontname='china-s',fontsize=16)
            doc.set_metadata({'title':'Unicode test'})
            doc.save(inbox/'no-toc.pdf')
            doc.set_toc([[1,'Introduction',1],[1,'Results',4],[2,'Example',5]])
            doc.set_metadata({'title':'Reader test'})
            doc.save(inbox/'normal.pdf')
        (inbox/'broken.pdf').write_bytes(b'%PDF-1.7 broken file')
        if '--real' in sys.argv:
            source = next((ROOT/'论文库'/'已归档').rglob('original.pdf'))
            shutil.copyfile(source,inbox/'real.pdf')
        lib.scan()
        lib.scan()
        lib.db.close()
        web.HOST = '127.0.0.1:18767'
        web.URL = 'http://' + web.HOST
        web.Handler.log_message = lambda *args: None
        thread = threading.Thread(target=web.run,args=(root,False),daemon=True)
        thread.start()
        try:
            subprocess.run(['node',str(Path(__file__).with_suffix('.cjs')),web.URL],check=True)
        finally:
            web.stop.set()
            web.wake.set()
            thread.join(5)

if __name__=='__main__':
    test()
