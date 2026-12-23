"""Read summary text in memory. Never launch Office or open embedded links."""
from io import BytesIO, StringIO
import re
from struct import unpack_from
from xml.etree import ElementTree
from zipfile import ZipFile

MAX_FILE = 10 * 1024 * 1024


def _plain(data):
    if data.startswith((b'\xff\xfe', b'\xfe\xff')):
        return data.decode('utf-16')
    try:
        return data.decode('utf-8-sig')
    except UnicodeDecodeError:
        return data.decode('gb18030')


def _docx(data):
    with ZipFile(BytesIO(data)) as archive:
        part = archive.getinfo('word/document.xml')
        if part.file_size > 8 * 1024 * 1024:
            raise ValueError('Word 正文过大，请直接粘贴总结')
        xml = archive.read(part)
    # Accept ordinary UTF-8 / UTF-16 WordprocessingML, not custom DTDs.
    text = xml.decode('utf-16' if xml.startswith((b'\xff\xfe', b'\xfe\xff')) else 'utf-8-sig')
    if '<!DOCTYPE' in text or '\0' in text:
        raise ValueError('无法读取此 Word 文档，请粘贴纯文本')
    parts = []
    for _, node in ElementTree.iterparse(StringIO(text)):
        name = node.tag.rsplit('}', 1)[-1]
        if name == 't':
            parts.append(node.text or '')
        elif name in ('p', 'br', 'cr'):
            parts.append('\n')
        elif name == 'tab':
            parts.append('\t')
        node.clear()
    return ''.join(parts)


def _doc(data):
    """Read the main story via the Word 97–2003 FIB and CLX piece table."""
    import olefile
    with olefile.OleFileIO(BytesIO(data)) as ole:
        doc = ole.openstream('WordDocument').read()
        flags = unpack_from('<H', doc, 10)[0]
        if doc[:2] != b'\xec\xa5' or flags & 0x100:
            raise ValueError('不支持加密或更早版本的 Word 文档，请另存为 DOCX')
        table = ole.openstream('1Table' if flags & 0x200 else '0Table').read()
    count = unpack_from('<I', doc, 76)[0]
    start, size = unpack_from('<II', doc, 418)
    clx = table[start:start + size]
    pos = 0
    while clx[pos] == 1:
        pos += 3 + unpack_from('<H', clx, pos + 1)[0]
    length = unpack_from('<I', clx, pos + 1)[0]
    pieces, remainder = divmod(length - 4, 12)
    pos += 5
    if (clx[pos-5] != 2 or remainder or not 0 < pieces <= 100000 or
            pos + length > len(clx) or count > 500000):
        raise ValueError('无法读取旧版 Word，请另存为 DOCX')
    ends = unpack_from(f'<{pieces + 1}I', clx, pos)
    pos += 4 * (pieces + 1)
    result = []
    if ends[0] != 0 or ends[-1] < count:
        raise ValueError('Word 文件不完整')
    for i in range(pieces):
        if ends[i] >= count:
            break
        n = min(ends[i+1], count) - ends[i]
        fc = unpack_from('<I', clx, pos + 8*i + 2)[0]
        compressed = bool(fc & 0x40000000)
        offset = (fc & 0x3fffffff) // (2 if compressed else 1)
        size = n if compressed else 2*n
        if n < 0 or offset + size > len(doc):
            raise ValueError('Word 文件不完整')
        result.append(doc[offset:offset + size].decode('cp1252' if compressed else 'utf-16-le'))
    # Keep displayed field results, not field instructions.
    text = re.sub(r'\x13[^\x13-\x15]*[\x14\x15]', '', ''.join(result))
    return text.replace('\x07', '\t').replace('\x0b', '\n').replace('\x0c', '\n').replace('\x15', '')


def extract(data, fmt):
    parser = {'md': _plain, 'txt': _plain, 'docx': _docx, 'doc': _doc}.get(fmt)
    if not parser:
        raise ValueError('请选择 TXT、MD、DOCX 或 DOC 文件')
    try:
        text = parser(data)
    except Exception as exc:
        raise ValueError('无法读取文件，请检查格式与加密状态，或直接粘贴正文') from exc
    if re.search(r'[\x00-\x08\x0e-\x1f]', text):
        raise ValueError('无法识别正文，请另存为 DOCX 或 UTF-8 文本')
    return text.replace('\r\n', '\n').replace('\r', '\n').strip()

