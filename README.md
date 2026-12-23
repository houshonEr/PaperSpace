# PaperSpace 10.10

一款在本机管理、阅读和整理 PDF 的中文工具。支持划词翻译、批注、AI 分类建议、研究脉络、关系图和参考文献导出。

## Windows 64 位快速开始

1. 用有仓库访问权限的 GitHub 账号打开 Releases，选择 10.10 下的 **PaperSpace-10.10-Windows-x64.zip**。不要选 Source code 或 Code → Download ZIP，后两者不含运行环境。
2. 右键全部解压到可写目录，例如 D:\Apps。保留整个文件夹，双击 **打开论文库.vbs**。如系统禁用 VBScript，双击 **备用启动.cmd**。无需单独安装 Python。
3. 浏览器会打开本机页面 http://127.0.0.1:18763/ 。把 PDF 拖进首页。若端口已占用，请先在旧程序首页点「退出程序」。
4. 需要翻译和 AI 时，退出程序后双击 **安装翻译和AI模型.cmd**，选择单项或全部。下载工具访问 Argos 和 Hugging Face，校验 SHA-256。也可以按[模型说明](PaperSpace/翻译模型/模型说明.md)手动放入文件。模型默认不随程序分发。
5. [查看操作指南](使用指南.md)。建议使用 Windows 10/11 x64 和 Edge。AI 需要足够内存，旧 CPU 或缺少 Visual C++ 运行库的机器可能无法加载本地组件。此分发包未做代码签名。

## 数据与升级

每份解压目录使用独立的「论文库」「本机数据」和术语表。新电脑首次运行是空库，无需同步个人数据。代码仓库不用于同步论文。请勿在源码仓库内整理私人论文或提交数据。需要迁移请先退出，完整备份原目录，再把这两个数据目录及 PaperSpace/翻译模型 下的模型和术语表复制到新的空白副本。浏览器中的待审草稿不会迁移。不要同时启动两个副本。回退请保留旧程序和升级前的备份。此发行版不含作者的版本管理或历史快照。

## 从源码构建

Windows x64，CPython 3.11，使用全新虚拟环境。安装 PaperSpace/requirements.txt 中指定的依赖和 runtime-lock.txt 中的匹配版本，llama-cpp-python 使用 requirements.txt 的预编译 wheel。下载 [CPython 3.11.9 Windows x64 embeddable ZIP](https://www.python.org/ftp/python/3.11.9/python-3.11.9-embed-amd64.zip) 后，在仓库根目录运行：

```powershell
python -m pip install -r PaperSpace/requirements.txt -c runtime-lock.txt
python build_windows.py python-3.11.9-embed-amd64.zip PaperSpace-10.10-Windows-x64.zip
```

构建器按 distribution.json 清单复制程序，并验证运行环境文件。开发测试仅使用临时库。界面回归脚本依赖开发机的 Playwright 和 Edge 路径。

## 第三方软件

随包保留 Python、PDF.js 和 Python 依赖提供的许可及声明。依赖版本见 runtime-lock.txt。PyMuPDF 包含 AGPL-3.0 / Artifex 商业双许可说明，详见 [PyMuPDF 源码](https://github.com/pymupdf/PyMuPDF)、[MuPDF 源码](https://mupdf.com/) 和 runtime/packages 下相应依赖的许可文件。模型单独获取。对外再分发前请核对各依赖的许可要求。
