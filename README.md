# PaperSpace

> 一款运行在本机的中文 PDF 论文管理、阅读、翻译与研究脉络整理工具。  
> **开箱即用 · 完全离线运行 · 数据完全留在本地**

![Version](https://img.shields.io/badge/version-10.12-5a6cf0)
![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11%20x64-0ea5e9)
![Runtime](https://img.shields.io/badge/runtime-Built--in%20Python%203.11-16a34a)
![Offline](https://img.shields.io/badge/AI%20%26%20Translate-100%25%20Local%20Offline-7c3aed)

---

## 核心功能

- **论文记忆小动画**：在论文详情页顶部常驻 3–5 步交互式 SVG 动态机理/流程图，支持本机 AI 自动提炼生成（无大模型时也可快速提炼）、播放/暂停、放大预览与可视化编辑，久后一眼回想论文干了什么。
- **双主题配色与深浅模式**：内置 **薰衣草蓝紫**（Catppuccin Latte / Mocha）与 **松木羊皮纸**（Rosé Pine Dawn / Moon）两套高颜值主题，顶部一键切换，支持浅色 / 深色并在首页、阅读器与研究脉络间自动同步。
- **论文库管理**：拖拽批量导入 PDF、自动监控下载目录归档、按研究方向/阅读状态/收藏与阅读成果多维筛选，支持文献题录补全与跨文献全文检索。
- **内置 PDF 阅读器**：章节大纲与缩略图导航、自动记忆阅读位置、暗色模式、多色高亮、批注与整篇笔记。
- **本地离线翻译与术语表**：支持 **Argos 快速直译** 与 **Qwen3-4B 语境翻译**，提供划词翻译、双语对照与全文翻译，支持自定义英汉术语表。
- **本机 AI 研读助手**：支持单篇 AI 总结、论文问答（附原文页码依据）、多篇论文对比、联合问答、综述初稿与研究方向分析，也可导入外部 AI 生成的总结。
- **研究脉络与关系图**：按课题组织目录、拖拽建立论点上下游关系、AI 辅助论文分类与论文连线审核、课题全图可视化，支持导出 Markdown 与 SVG。
- **多格式导出与引用**：支持导出阅读成果为 Markdown / Word（DOCX），支持 BibTeX、RIS、Word 书目 XML 等参考文献格式导出。

> 详细操作步骤请阅读 **[PaperSpace 10.10 完整使用指南（使用指南.md）](使用指南.md)**。

---

## Windows 64 位快速开始

1. **下载免安装程序包**  
   打开右侧 **[Releases → PaperSpace 10.12](https://github.com/houshonEr/PaperSpace/releases/tag/v10.12)**，下载附件 **`PaperSpace-10.12-Windows-x64.zip`**。  
   > 请勿下载 `Source code` 或使用 `Code → Download ZIP`，源码包不含内置 Python 运行环境。
2. **解压并启动**  
   右键全部解压到可写目录（例如 `D:\Apps\PaperSpace`），保留完整文件夹结构，双击 **`打开论文库.vbs`** 即可启动（无需单独安装 Python；若系统禁用 VBScript，可双击 **`备用启动.cmd`**）。
3. **开始使用**  
   浏览器会自动打开本机页面 `http://127.0.0.1:18763/`，直接将 PDF 拖入首页即可导入。若端口已被旧副本占用，请先在旧页面右上角点击「退出程序」。
4. **按需安装翻译与本地 AI 模型（可选）**  
   退出程序后，双击 **`安装翻译和AI模型.cmd`** 按提示选择下载：
   - 选项 `1`：快速直译模型（Argos 英译中，约 71 MB）
   - 选项 `2`：本地 AI 模型（Qwen3-4B-Instruct-2507 Q4_K_M，约 2.5 GB）
   - 选项 `3`：全部安装  
   下载工具会自动访问 Argos / Hugging Face 并校验 SHA-256，也可参考 [模型说明](PaperSpace/翻译模型/模型说明.md) 手动放置模型文件。

---

## 存储空间与运行内存要求

### 硬盘空间（不含导入的 PDF 论文）

| 使用方式 | 下载大小 | 解压 / 安装后占用 | 建议预留空间 |
| :--- | :---: | :---: | :---: |
| **仅基础程序**（PDF 管理、阅读、批注等） | 约 142 MB | 约 314 MB | **500 MB** 以上 |
| **+ 快速直译模型**（Argos 英译中） | + 71 MB | 约 385 MB | **600 MB** 以上 |
| **+ 本地 AI 模型**（`Qwen3-4B-Q4_K_M`） | + 2.5 GB | 约 2.9 GB（全套） | **3.5–4 GB** 以上 |

> 导入的 PDF 论文会保存在本地目录中，请另按论文总大小预留硬盘空间。

### 运行内存（RAM）与系统环境

- **系统环境**：建议使用 Windows 10 / 11 64 位与 Edge 浏览器。旧款 CPU 或缺少 Visual C++ 运行库的机器可能无法加载本地 AI 组件。本分发包未做代码签名。
- **仅阅读管理 / 快速直译**：**8 GB 内存**（甚至 4 GB）即可流畅运行，程序本体与快速直译仅占几百 MB。
- **启用本地 AI（语境翻译、AI 总结、分类建议等）**：本机 CPU 加载 `Qwen3-4B-Instruct-2507-Q4_K_M.gguf`（模型约 2.5 GB + 推理上下文约 1–2 GB，总计需约 **3.5–4.5 GB 可用内存**，首次触发 AI 时载入，退出程序时释放）：
  - **8 GB 内存电脑**：可运行，但后台同时开启大量网页或软件时会偏紧；
  - **16 GB 及以上内存**：推荐配置，日常使用流畅。

---

## 数据安全、迁移与升级

- **独立数据目录**：每份解压目录使用独立的 `论文库`、`本机数据` 与术语表，首次启动为空库。本代码仓库仅用于程序源码与发行包分发，**请勿将个人论文或数据库提交到仓库**。
- **跨电脑迁移**：先在首页点击「退出程序」并完整备份原目录，再将 `论文库`、`本机数据` 以及 `PaperSpace/翻译模型` 下的模型和 `英汉术语表.txt` 复制到新副本中。
- **注意事项**：浏览器中的待审 AI 建议草稿不会随文件迁移；请勿同时启动两个副本；升级前请保留旧程序与备份（此发行版不含开发机版本管理或历史快照）。

---

## 文档导航

- [完整使用指南（使用指南.md）](使用指南.md) — 从导入论文、阅读批注、AI 总结到研究脉络与导出的完整教程
- [本地翻译与 AI 模型说明](PaperSpace/翻译模型/模型说明.md) — 模型来源、SHA-256 校验值与手动安装方法
- [发布包下载页（Releases）](https://github.com/houshonEr/PaperSpace/releases) — 获取 Windows 免安装版压缩包与校验文件

---

## 从源码构建

需要 Windows x64 与 CPython 3.11 全新虚拟环境。安装 `PaperSpace/requirements.txt` 与 `runtime-lock.txt` 中的匹配依赖（`llama-cpp-python` 使用 `requirements.txt` 中的预编译 wheel），下载 [CPython 3.11.9 Windows x64 embeddable ZIP](https://www.python.org/ftp/python/3.11.9/python-3.11.9-embed-amd64.zip) 后，在仓库根目录运行：

```powershell
python -m pip install -r PaperSpace/requirements.txt -c runtime-lock.txt
python build_windows.py python-3.11.9-embed-amd64.zip PaperSpace-10.12-Windows-x64.zip
```

构建器按 `distribution.json` 清单复制程序并验证运行环境文件。开发测试仅使用临时库；界面回归脚本依赖开发机的 Playwright 和 Edge 路径。

---

## 第三方软件与许可

随包保留 Python、PDF.js 和各 Python 依赖提供的许可及声明，依赖版本见 `runtime-lock.txt`。PyMuPDF 包含 AGPL-3.0 / Artifex 商业双许可说明，详见 [PyMuPDF 源码](https://github.com/pymupdf/PyMuPDF)、[MuPDF 源码](https://mupdf.com/) 及 `runtime/packages` 下的许可文件。翻译与 AI 模型由第三方单独提供。对外再分发前请核对各依赖的许可要求。
