# 安装提示与验收

由使用者的 Agent 适配本机。本文件不规定操作系统、包管理器或虚拟环境目录，也不会执行安装。依赖及资源见 [README.md](README.md)。

## 安装提示

1. 拿到含所需功能的项目源码和 skill。若要套打，确认 `src/markdown_to_handwrite/` 下有 `overlay.py`、`region_layout.py`、`region_render.py`；若要常规双列或 Word 转稿，再确认依赖目录列出的根目录脚本齐全。仅安装不含这些文件的上游版本不会获得本项目的套打命令。
2. 检查本机 Python、可用包管理器和目标架构。用现有工具创建项目隔离环境，从项目根目录按 `pyproject.toml` 安装本地项目；开发可选可编辑安装。不要改系统 Python。若只装 `requirements.txt`，还需让同一解释器能导入项目的 `src`，命令入口不会自动注册。缺原生轮子、字体或系统工具时，先说明缺项及影响，安装系统级依赖或提权前询问使用者。
3. 选择有许可、覆盖所需字符的字体。在样式 JSON 中配置字体路径；可先禁用 SDT 用字体回退验收。需要一致的 SDT 字形时，再配置合法取得的轨迹资源。不需要 Word 转稿、额外 PDF QA 或在线视觉时，不加装对应可选依赖。

## 验收顺序

以下命令里的 `python` 指 Agent 为项目选定的解释器，不要求系统命令恰好叫这个名字。没有改动系统级环境前，先做最小检查。

```text
python -c "import handright, markdown_it, mdit_py_plugins, numpy, PIL, fitz, reportlab; import markdown_to_handwrite; print(markdown_to_handwrite.__file__)"
python -m markdown_to_handwrite.region_render --help
python -m markdown_to_handwrite.overlay --help
```

- 核对打印的包路径，防止导入同名旧版。`fitz` 由 `PyMuPDF` 提供，不另装同名 `fitz` 包。若用 Word 转稿，再检查 `import docx`。
- 源码带测试时，在项目根目录执行 `python -m unittest discover -s tests -p test_regions.py -v` 和 `python -m unittest discover -s tests -p test_overlay.py -v`。这两组测试生成自己的合成样纸和答案，不上传数据，覆盖离线排版、矢量／栅格边缘校准、真透明合成、旋转裁剪、放不下或越界拒绝、单图返修不改其他图片。
- 正式用前，用目标语言、代表性的公式和实际字体做一次合成小样，目检字形、透明区域和公式。测试环境缺中文字体时，即使测试通过也不能替代这一检查。没有 `pdftoppm` 时，可用已安装的 PyMuPDF 或 `region_render scan` 把输出 PDF 栅格化供检查；`qpdf` 只做额外的结构检查。
- 套打在线识别复用当前 Agent 已配置的视觉模型，发送前获使用者同意；测试只用合成样纸。离线时直接手填 `layout_spec.json`，调用 `preview`、`render` 和 `rerender`，不需要在线服务。字段和命令示例见 [LAYOUT_MODES.md](../skills/handwriting-answer-sheet/LAYOUT_MODES.md)。

记录验证时的操作系统／架构、Python、依赖解析结果、字体来源及测试结果。仅声明实际测过的组合；本目录不是平台支持承诺，也不是锁定环境的快照。
