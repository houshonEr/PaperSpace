"""Integration checks in a scratch library, without using the user's papers."""
from pathlib import Path
import subprocess
import tempfile
import threading
import time
from zipfile import ZipFile
import web
from test_progress import fixtures
from library import Library


def check(root):
    fixtures(root)
    with ZipFile(root / 'summary.docx', 'w') as out:
        out.writestr('word/document.xml', '''<?xml version="1.0" encoding="UTF-8"?>
          <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
           <w:body><w:p><w:r><w:t>研究方法</w:t></w:r></w:p>
            <w:p><w:r><w:t>对照</w:t></w:r><w:r><w:t>实验</w:t><w:br/><w:t>第三行</w:t></w:r></w:p>
           </w:body></w:document>'''.encode())
    (root / 'summary.txt').write_bytes('中文文本\r\n第二行'.encode('gb18030'))
    web.HOST = '127.0.0.1:18776'
    web.URL = 'http://' + web.HOST
    web.Handler.log_message = lambda *args: None
    t = threading.Thread(target=web.run, args=(root, False), daemon=True)
    t.start()
    try:
        time.sleep(.6)
        assert t.is_alive()
        subprocess.run(['node', str(Path(__file__).with_suffix('.cjs')), web.URL, str(root)],
                       check=True, timeout=90)
    finally:
        web.stop.set()
        web.wake.set()
        t.join(6)
    lib = Library(root)
    try:
        lib.rebuild()
        rows = lib.db.execute('SELECT content FROM imported_summaries').fetchall()
        assert len(rows) == 1 and '对照实验' in rows[0][0]
        assert not lib.db.execute('SELECT * FROM paper_notes').fetchall()
        print('Rebuild persistence and note isolation OK')
    finally:
        lib.db.close()


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as tmp:
        check(Path(tmp))
