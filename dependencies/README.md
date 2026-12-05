# 依赖与资源目录

本目录是供使用者及其 Agent 阅读的索引，不是安装器，也不打包 Python 环境、系统组件或第三方素材。安装与验收见 [INSTALL.md](INSTALL.md)。

## 项目依赖

Python 的声明范围为 **3.10+**；当前套打流程已在 Linux、Python 3.12 上验证。新环境优先选 3.12；能否在其他环境运行，以该环境的安装和冒烟结果为准，不设操作系统白名单。

Python 依赖及版本约束以 [`pyproject.toml`](../pyproject.toml) 为准；[`requirements.txt`](../requirements.txt) 是只安装依赖、不安装项目时的备选。两者都不是传递依赖锁文件。不要另复制一份版本清单。

| 类型 | 依赖 | 用途 |
|---|---|---|
| 项目运行依赖 | `markdown-it-py`、`mdit-py-plugins` | Markdown、表格与 LaTeX 解析 |
| 项目运行依赖 | `Pillow`、`numpy`、`handright` | 字体、透明 PNG、笔迹扰动和字体回退 |
| 项目运行依赖 | `PyMuPDF`、`reportlab` | PDF 读页、矢量几何、套打叠加和常规手写 PDF |
| 构建依赖 | `setuptools`、`wheel` | 由包管理器按构建声明处理，不要求预装到系统 Python |
| 按需 | `python-docx` | 仅在运行仓库根目录的 `docx_to_answers.py` 时需要 |
| 按需 | `Pandoc` | Word 文档转 Markdown 的兜底，不是 Markdown 渲染前置条件 |
| 按需 | Poppler 的 `pdftoppm`、`qpdf` | 目检辅助、PDF 结构检查；套打运行不依赖这两个命令 |
| 按需 | Agent 已配置的在线视觉模型 | 识别答题区；没有专用 SDK 或必填密钥。不同意上传或模型不可用时手填布局 |

本项目的笔迹运行时不需要 PyTorch、CUDA、SDT 训练环境或 GPU。

## 资源与分发

| 资源 | 路径或配置 | 使用与分发注意 |
|---|---|---|
| 引擎与命令入口 | [`src/markdown_to_handwrite/`](../src/markdown_to_handwrite/)、[`pyproject.toml`](../pyproject.toml) | 套打需要含 `overlay.py`、`region_layout.py`、`region_render.py` 的版本。分发代码保留 [`LICENSE`](../LICENSE)。 |
| 工作流脚本 | 项目根目录的 `two_column.py`、`transparent_png.py`、`docx_to_answers.py` | 分别供常规双列、独立透明 PNG、Word 转稿使用，不是安装包的命令入口。发布对应模式时核对脚本确实随源码交付；只做模式 B 不需要这些脚本。 |
| 字体 | 本机字体或项目 `font/`；`handwriting.font_path`、`math_font_path`、`fallback_font_path` 可显式指定 | 需有匹配语言和数学字符的可用字体；例如从 [Noto CJK 官方仓库](https://github.com/notofonts/noto-cjk) 获取中文字体。不要假定仓库中所有字体都能再分发。 |
| SDT 中文轨迹 | [`assets/README.md`](../src/markdown_to_handwrite/assets/README.md)；`handwriting.sdt_trajectory_path` 可指向 ZIP 或 `.npy` 轨迹目录 | 本地轨迹包来自 samplechar 微调的 SDT checkpoint；原项目见 [dailenson/SDT](https://github.com/dailenson/SDT)。当前 ZIP 的 SHA-256：`2dab19786696d02654d990931b8410f7ed64d34cc7252f405b2e50f0f30a3b53`。上游链接不是该派生包的下载地址或授权凭证，派生包授权未核验；未经确认不分发。未安装时可使用字体回退，建议显式设置 `handwriting.sdt_trajectory_enabled: false`，外观会有差异。 |
| 背景纸与样例 | 自备 PDF；仓库 [`examples/`](../examples/) 有 Markdown 和样式示例 | 普通白纸无需外部背景；套打使用用户提供的 PDF 或合成样纸。不随发布包附个人答题纸、答案、校对图或凭证。 |

代码许可不自动覆盖字体、轨迹、样纸和第三方依赖。本公开源码和包不包含这些素材；在本机另装资源前核对来源、许可证和校验和。参见 [ASSET_LICENSES.md](../ASSET_LICENSES.md)。
