"""Start the local library with the GUI interpreter and project packages."""
import runpy
import site
import sys
from pathlib import Path

app = Path(__file__).resolve().parent
sys.path.insert(0, str(app))
site.addsitedir(str(app / ".venv" / "Lib" / "site-packages"))
try:
    runpy.run_path(str(app / "web.py"), run_name="__main__")
except Exception as exc:
    import ctypes
    ctypes.windll.user32.MessageBoxW(0, str(exc), "论文库启动失败", 16)
