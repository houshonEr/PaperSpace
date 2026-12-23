"""Optional, user-initiated downloads. Does not read the library."""
from pathlib import Path
from urllib.request import Request,urlopen
import hashlib,os

BASE=Path(__file__).resolve().parent/'PaperSpace'/'翻译模型'
MODELS=[
('https://argos-net.com/v1/translate-en_zh-1_9.argosmodel','433e7c4f034d87fbe2353161e05f18646d7999452f801a4e1f0378522b9850ab'),
('https://huggingface.co/unsloth/Qwen3-4B-Instruct-2507-GGUF/resolve/main/Qwen3-4B-Instruct-2507-Q4_K_M.gguf','3605803b982cb64aead44f6c1b2ae36e3acdb41d8e46c8a94c6533bc4c67e597')]
def verify(path,expected):
    if not path.is_file():return False
    with path.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()==expected
def fetch(url,expected):
    BASE.mkdir(exist_ok=True)
    dest=BASE/url.split('/')[-1]
    if verify(dest,expected):
        print(dest.name,'已校验，跳过下载。');return
    part=dest.with_suffix(dest.suffix+'.part')
    off=part.stat().st_size if part.exists() else 0
    if not verify(part,expected):
        req=Request(url,headers={'User-Agent':'PaperSpace/10.10 (Windows; model downloader)'})
        if off:req.add_header('Range','bytes=%d-'%off)
        with urlopen(req,timeout=90) as response:
            if response.status!=206:off=0
            elif not response.headers.get('Content-Range','').startswith('bytes %d-'%off):
                raise ValueError('服务器未正确响应断点请求')
            size=off+int(response.headers.get('Content-Length',0))
            with part.open('ab' if off else 'wb') as f:
                while data:=response.read(1024*1024):
                    f.write(data)
                    print('\r%s  %.1f MB / %.1f MB'%(dest.name,f.tell()/1e6,size/1e6),end='',flush=True)
        if not verify(part,expected):
            part.rename(part.with_suffix('.invalid-'+os.urandom(4).hex()))
            raise ValueError('文件校验失败，未安装。请重新下载。')
    if dest.exists():
        dest.rename(dest.with_suffix(dest.suffix+'.bak-'+os.urandom(4).hex()))
    part.rename(dest)
    print('\n安装完成。')
if __name__=='__main__':
    print('请先退出论文库。模型由第三方提供，下载前请阅读 PaperSpace/翻译模型/模型说明.md。')
    choice=input('1 快速直译（71 MB）  2 本地 AI（2.5 GB）  3 全部  其他键退出\n请选择：').strip()
    if choice in ('1','2','3'):
        for i,model in enumerate(MODELS,1):
            if choice not in (str(i),'3'):continue
            try:fetch(*model)
            except Exception as e:print('\n下载失败，可重试或按说明手动安装。',str(e)[:160])
        input('按回车关闭，重新打开论文库后生效。')