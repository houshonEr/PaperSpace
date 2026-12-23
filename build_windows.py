"""Build from a clean, dedicated 3.11 x64 venv and a verified Python embeddable archive."""
from pathlib import Path
import base64,hashlib,importlib.metadata,json,shutil,sys,zipfile
from tempfile import TemporaryDirectory

def digest(data):
    return hashlib.sha256(data).hexdigest()
def build():
    assert sys.version_info[:2]==(3,11) and sys.platform=='win32'
    root=Path(__file__).resolve().parent
    archive=Path(sys.argv[1])
    if digest(archive.read_bytes())!='009d6bf7e3b2ddca3d784fa09f90fe54336d5b60f0e0f305c37f400bf83cfd3b':
        raise ValueError('Python ZIP checksum mismatch')
    output=Path(sys.argv[2]).resolve()
    with TemporaryDirectory(dir=output.parent) as t:
        folder=Path(t)/'PaperSpace-10.10'
        files=json.loads((root/'distribution.json').read_text('utf8'))
        for name in files+['distribution.json']:
            src=root/name
            if not src.is_file() or src.resolve()!=src or not src.is_relative_to(root):
                raise ValueError(name)
            dest=folder/name
            dest.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(src,dest)
        runtime=folder/'runtime'
        with zipfile.ZipFile(archive) as z:z.extractall(runtime)
        (runtime/'python311._pth').write_text('python311.zip\n.\npackages\n../PaperSpace\n','ascii')
        for entry in (root/'runtime-lock.txt').read_text('utf8').splitlines():
            name,version=entry.split('==')
            dist=importlib.metadata.distribution(name)
            assert dist.version==version
            for f in dist.files:
                if '..' in f.parts or '__pycache__' in f.parts or f.is_absolute():continue
                if f.suffix.lower() in {'.exe','.pyc','.pth','.pyo'} or f.name in {'RECORD','INSTALLER','REQUESTED','direct_url.json'}:continue
                if not f.hash or f.hash.mode!='sha256':raise ValueError(str(f))
                data=f.locate().read_bytes()
                if base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip('=')!=f.hash.value:
                    raise ValueError('modified dependency: '+str(f))
                dst=runtime/'packages'/Path(f)
                dst.parent.mkdir(parents=True,exist_ok=True)
                dst.write_bytes(data)
        with zipfile.ZipFile(output,'x',zipfile.ZIP_DEFLATED,compresslevel=5) as z:
            for f in sorted(folder.rglob('*')):
                if f.is_file():z.write(f,f.relative_to(t))
        print(output.name,output.stat().st_size,digest(output.read_bytes()),flush=True)
if __name__=='__main__':build()