from library import Library, pdf, digest
from pathlib import Path
import tempfile
import unittest


class TestLibrary(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='论文测试')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.lib = Library(self.root)
        self.addCleanup(self.lib.db.close)
        self.box = self.lib.home / '待导入'

    def sample(self, title='研究方法', extra='', pages=1):
        with pdf.open() as doc:
            page = doc.new_page()
            page.insert_text((50, 80), 'A Study of Methods', fontsize=22)
            page.insert_text((50, 150), '2025 DOI: 10.1234/TEST.12 ' + extra)
            for idx in range(2, pages + 1):
                p = doc.new_page()
                p.insert_text((50, 80), f'Page {idx} {extra}')
            doc.set_metadata({'author':'Lee','title':title})
            doc.set_toc([[1,'Methods',1]])
            return doc.tobytes()

    def add(self, data):
        p = self.box / '临时下载.PDF'
        p.write_bytes(data)
        self.lib.scan()
        self.assertTrue(p.exists())
        self.lib.scan()
        self.assertFalse(p.exists())

    def test_archive(self):
        data = self.sample()
        self.add(data)
        row = self.lib.db.execute('SELECT title,author,year,doi,pages,path FROM papers').fetchone()
        self.assertEqual(row[:5], ('研究方法','Lee','2025','10.1234/test.12',1))
        p = self.lib.home / row[-1]
        self.assertEqual(p.read_bytes(), data)
        self.assertIn('Methods', p.with_name('metadata.json').read_text(encoding='utf8'))
        self.lib.db.execute('DELETE FROM papers')
        self.lib.rebuild()
        self.add(data)
        self.assertEqual(next((self.lib.home/'重复文件').glob('*.pdf')).read_bytes(), data)
        self.add(self.sample(extra='new version'))
        self.assertEqual(self.lib.db.execute('SELECT count(*) FROM papers').fetchone()[0],2)
        self.assertIn('DOI', self.lib.db.execute("SELECT reason FROM papers WHERE status='pending'").fetchone()[0])

    def test_bad_file(self):
        self.add(b'broken')
        self.assertEqual(next((self.lib.home/'待确认').rglob('original.pdf')).read_bytes(), b'broken')

    def test_partial(self):
        p = self.box/'a.pdf'
        p.write_bytes(b'partial')
        self.lib.scan()
        p.write_bytes(self.sample(''))
        self.lib.scan()
        self.assertTrue(p.exists())
        self.lib.scan()
        self.assertEqual(self.lib.db.execute('SELECT title FROM papers').fetchone()[0],'A Study of Methods')

    def test_unrelated(self):
        for name in ['a.pdf.crdownload','notes.txt','empty.pdf']:
            (self.box/name).touch()
        self.lib.scan()
        self.lib.scan()
        self.assertEqual(len(list(self.box.iterdir())),3)

    def test_reading_positions_survive_rebuild(self):
        data = self.sample(pages=3)
        self.add(data)
        key = self.lib.db.execute('SELECT sha256 FROM papers').fetchone()[0]
        with self.lib.db:
            self.lib.db.execute("INSERT INTO preferences(sha256, reading) VALUES(?, '在读')", (key,))
            self.lib.db.execute(
                'INSERT INTO reading_positions(sha256, page, offset, updated_at) VALUES(?,?,?,?)',
                (key, 2, 0.45, '2026-01-01T12:00:00')
            )
        self.lib.db.execute('DELETE FROM papers')
        self.lib.rebuild()
        pos = self.lib.db.execute(
            'SELECT page, offset, updated_at FROM reading_positions WHERE sha256=?', (key,)
        ).fetchone()
        self.assertEqual(pos, (2, 0.45, '2026-01-01T12:00:00'))
        pref = self.lib.db.execute('SELECT reading FROM preferences WHERE sha256=?', (key,)).fetchone()
        self.assertEqual(pref, ('在读',))


if __name__ == '__main__':
    unittest.main()

