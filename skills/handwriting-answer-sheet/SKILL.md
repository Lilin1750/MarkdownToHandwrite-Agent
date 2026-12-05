---
name: handwriting-answer-sheet
description: "Use this skill whenever the user wants a handwritten-looking answer sheet / homework / lab report: converting an answer document (docx/md) into a two-column handwritten-style PDF on plain paper, with LaTeX formulas, code listings, and a specific level of glyph/ink perturbation. Triggers include 手写答案, 仿手写, 手写稿, 两列答案, 作业答案转手写, '把这份答案做成手写', '.docx 转手写 PDF'. Do NOT use for ordinary PDF editing, presentation decks, or documents that must stay typeset and machine-read."
license: MIT
---

# 手写两列答案稿

把答案文档（docx / Markdown）排成"人写的"两列手写答案 PDF：字形扰动与墨迹扰动可调档，
公式按书写规则断行，代码块独占页首整页宽，题目之间有留白且列内不严格对齐。

## 环境准备

先定位包含 `pyproject.toml` 和 `two_column.py` 的检出目录，读其中的 `dependencies/README.md` 与 `dependencies/INSTALL.md`。以下命令均从引擎根目录运行，`python` 指已装项目的隔离环境解释器。普通白纸由引擎生成，无需另装背景素材；字体和 SDT 轨迹按授权及需要自行配置。

## 标准流程

第一步：**先制作并交付 Markdown 答案稿，再确认手写版式和渲染。**

- **题目由用户指定**：用户提供题干、题号或题目所在资料，并指定哪些题要同时写一份有误的初答和一份订正。只对指定题目这样写，不自行挑选。题号、题干或指定范围有实质歧义且无法从资料确定时，先问用户。
- **答案来源按用户指示**：用户提供答案文件时，按题号定位并核对原文、公式、单位和图示，再用自己的语言整理；用户要求自行编写时，根据题干独立求解，不补造缺失条件。原资料提供多种解法时，默认选一种完整、清楚的解法。
- **Markdown 格式**：按指定顺序排题，标题只写题号（如 `## 7-41`、`## 4`），不加题型、题意摘要或解法标题。各题可按需要用简答、分步推导、分情况讨论或证明；公式用行内 `$...$` 或独立的 `$$` 块。
- **指定订正题**：先写有误的初答，不标「错解」「错误证明」等，也不另写错因；空一行后单独写 `订正：`，再空一行写完整的正确答案。每道指定题只写一次 `订正：`，未指定题只写正确答案。独立的标记会让渲染器把后续内容按订正墨色处理，直到下一个题目边界。
- **出稿检查**：核对题号、题序、公式和 `订正：` 所在题目。先给用户 Markdown 文件；若只要求 Markdown，到这里结束。若继续制作手写稿，进入第二步。

Word 答案可先用以下命令提取，再按上述规则整理成最终 Markdown：

```bash
python docx_to_answers.py 答案.docx -o out/ans/答案.md
```

第二步：**用 `ask` 工具让用户确认扰动与版式**（这是流程的一部分，不要跳过、不要自己定）

至少要问：字形扰动档位（low/medium/high）、墨迹扰动档位、题目横向错位 px、正文字号、纸张底色。
行首缩进（`--line-indent`）与题间空行（`--question-gap-lines`）默认就是随机区间，用户没提就别改。
如果答案里出现"订正 / 更正 / 改正"段落，直接用默认 `--correction-color #C62828` 出红字，不必再问。
用户会用自然语言补充（"字再潦草点""代码字号小一点"），翻译成下表参数。

第三步：渲染

```bash
python two_column.py out/ans/答案.md -c out/ans/plain_config.json \
  -o out/ans/答案_手写两列.pdf --dpi 300 \
  --glyph-perturb high --ink-perturb high \
  --question-jitter-x-px 30 --line-indent 0-2 --question-gap-lines 2-4 \
  --png-dir out/ans/pages
```

第四步：视觉校验（必做）

```bash
pdftoppm -jpeg -r 90 out/ans/答案_手写两列.pdf out/ans/preview
```

逐页看图，检查：列内无重叠、跨栏公式两侧不撞、代码页下方双列是否合理、题目之间有明显留白、
行首有漂移但不是每段都一样、订正段落是否为红色且与正文可区分。

## 排版模式判断（每次先判，再动手）

| 用户给的东西 | 用哪个模式 |
|---|---|
| 纯色纸 / 横线纸 / 没提背景；"排成两列手写答案" | **模式 A 常规双列** —— 就是下面这套流程，今天就能跑 |
| 给了背景 PDF，要求把手写答案填入指定区域 | **模式 B 背景套打** —— 先读 `LAYOUT_MODES.md`，用视觉模型定位并校准答题区，逐区生成编号透明 PNG，再合成到原 PDF；不要用模式 A 替代。 |

模式 B 仍先交付 Markdown。默认调用当前 Agent 环境已有的在线视觉模型，发送前征得用户同意；用户选择离线、在线模型不可用或不同意上传时，改用离线手填 `layout_spec.json`，后续流程相同。提供带区域编号的校对图，保留独立 RGBA PNG、`layout_spec.json` 和 `images_manifest.json`，以便按编号单图返修。测量或排版不可靠时，指出具体页码和区域，请用户补充信息；不得把尚未实现的自动化写成已可用。

模式 B 使用 `python -m markdown_to_handwrite.region_render`（安装后 `markdown-to-handwrite-regions`）：`scan` 生成供视觉模型看的页图；Agent 调用已有视觉能力并保存约定的观察 JSON；`measure` 校准和出校对图；`render` 按区生成透明 PNG 并合成；`rerender` 用一段 Markdown 更新指定编号。离线填写布局后直接使用 `preview` 和 `render`。已有 PNG 时仍可直接使用 `markdown_to_handwrite.overlay init|replace`。命令、视觉提示词和字段见 `LAYOUT_MODES.md`。

对外发布只提供依赖与资源目录、版本要求及安装提示，不设操作系统白名单，也不提供统一的一键安装器。由使用者的 Agent 根据本机环境选用包管理器、隔离环境和安装步骤，再验证依赖和渲染是否可用；系统级变更先取得使用者同意。本文件的本机路径和命令仅是当前机器示例。

引擎源码根目录的 `dependencies/README.md` 列出必需依赖、按需工具和资源授权边界；`dependencies/INSTALL.md` 提供安装提示和自检命令。对外复制 skill 时随引擎一并提供，首次使用新环境先按该指引验收。

## 参数总表（默认值即推荐值）

| 参数 | 默认 | 含义 |
|---|---|---|
| `--glyph-perturb low\|medium\|high` | medium | 字形扰动：旋转 0.8/2.2/4.5°，字符位移 1.5/4/8px，弹性形变、基线起伏、字距抖动 |
| `--ink-perturb low\|medium\|high` | medium | 墨迹扰动：笔画宽变化 0.10/0.20/0.35，墨色浓淡 0.06/0.12/0.22，飞白 0.05/0.12/0.25 |
| `--theta-deg` | 档位值 | 单字旋转标准差（度），覆盖档位 |
| `--shift-x-px` / `--shift-y-px` | 档位值 | 单字水平/垂直偏移标准差（px），分别覆盖 |
| `--shift-px` | — | 同时设置 x、y 单字偏移 |
| `--stroke-width-px` | 16 | 基础笔宽（SDT 单位；12 偏细、22 偏粗） |
| `--block-shift-x-px` | 4 | 每个块（段落/公式）整体的水平偏移标准差 |
| `--question-jitter-x-px` | 10 | 每道题整组水平偏移（题内统一）；30px≈2.5mm 已是手写行漂移上限 |
| `--question-jitter-y-px` | 3 | 每道题垂直漂移 |
| `--line-indent` | `0-2` | **每一行**行首随机缩进 0~2 个全角空格（逐行独立，写 `0` 关闭） |
| `--correction-color` | `#C62828` | 订正段落专用墨色；写 `0` 则订正与正文同色 |
| `--question-gap-lines` | `2-4` | **每道题**之间随机空 2~4 行，逐题独立（写 `0` 关闭） |
| `--columns` / `--pad-mm` | 2 / 8 | 列数、列内边距 |
| `--paper` / `--paper-color` | 生成纯色纸 | 传 PDF/图片即占满该页；纯色底用配置 `background.style=plain` |
| `--dpi` | 200 | 300 用于交付打印 |

纯色底配置示例（`plain_config.json`）：

```json
{"page":{"width_mm":210,"height_mm":297,"dpi":300},
 "background":{"style":"plain","paper_color":"#ffffff","draw_margin_line":false},
 "handwriting":{"ink_color":"#1b2330","body_font_pt":16,"math_font_pt":16,"code_font_pt":16},
 "layout":{"show_page_numbers":false,"number_sections":false,"justify_paragraphs":false}}
```

## 引擎内已写死的判断（别再人工决定）

- **代码块**：整页宽单列（图像宽 = 页面宽，日志会打印 `page-wide Npx`），独占页首；
  字号默认等于正文字号，只有放不进一页（`fills > 100%`）才逐档降到 0.45×，日志给出 `@ xpt (fills y%)`
- **代码缩进**：前导空格逐字保留，按 0.5em 的等宽格折算成 x 偏移绘制（引擎的通用折行会 strip 掉行首空格，
  所以不能用空格字符本身当缩进）；`tab` 按 4 空格展开；一行放不下时，续行在深一级（再 +4 格）挂起
- **代码扰动上限**：旋转 ≤1.6°，单字 x/y 位移 ≤1.2/1.6px，字距抖动 0，基线起伏 ≤0.01 —
  代码靠网格对齐，字距抖动会直接吃掉缩进层级与列对齐；墨迹扰动保留（仍像手写）
- 代码块不参与行首随机缩进，也不吃订正红色
- 代码页剩余竖直空间继续按双列排后续内容；代码块前面的内容会先做列平衡，不留半页空白
- **超宽公式**：先按 `=` → `+ - \times \div \cdot` → 左括号的顺序切成多行，再把多行**拼成一个 `$$` 块**
  （行间用顶层 `\\`），仍然只生成一个 fragment；每行仍放不下才退化整页宽跨两列。
  断行位置用「总宽 ÷ 字形权重」估算，不再逐刀试渲染（此前每刀一次约 1s 的公式渲染，是慢的根源）
- **公式不跨栏优先**：只需水平压缩到 `--formula-squeeze`（默认 0.84）以内的公式保持单行留在列内；
  压缩比低于它才断行。跨栏只留给断行后仍放不下的极端情况（如 `\begin{}` 环境）
- **单位拆分**：单行 `$$...$$` 视为一个完整块（旧逻辑只看起始 `$$`，会把后面的段落吞进公式块）
- **题目规则**：`第N题` / `(1)` / `1.` / 标题 都识别为题目边界；题前插入随机 2~4 个空行
  （`--question-gap-lines`，每个边界重抽，不会两条缝一样宽），题内共享一个随机水平偏移
- **行首缩进**：文本块按 `--line-indent` 的宽度减少排版箱宽后再逐行右移，所以每一行都能独立缩进
  0~2 个全角空格；公式/代码/跨栏块不缩进。行宽因此比列宽窄最多 2 个汉字，右边界也会跟着漂
- **订正段落**：块首是 `订正` / `更正` / `改正` / `纠错` / `修正`，或块内带 `【订正】` `[订正]` `（订正）`
  等标记，整块改用 `--correction-color`（默认 `#C62828`）的墨色渲染，正文、公式一起变红；
  代码块不吃订正色。日志打印 `correction blocks: N rendered in #C62828`
- **订正区段**：若某块内容只有 `订正` / `更正` / `改正` / `纠错`（可带冒号句号）本身，它开启一个红色区段，
  后续块全部红字，直到下一个题目边界（`第N题` / `(1)` / `1.` / 标题）为止。docx 里"订正"单独成段的稿子靠这条生效
- **列平衡**：页尾或代码块之前，按题目边界把剩余内容均分到两列
- **标题跟随正文**：`#` 标题不单独落在列尾，剩余空间必须同时放得下标题与其后第一个块，否则整体换列/换页
- **孤立单字**：末行过窄会自动收紧字距重渲
- 同一 `--seed`（默认 2026）同输入结果可复现

## 陷阱

- docx 里的公式多半是**纯文本**（`E=λ/(2πε₀r)`、`x⁻¹⁷`），直接排会按普通字符书写，观感差。
  正确做法：docx_to_answers 出 `答案_raw.md` 留档，另写一份 LaTeX 版 `答案.md` 再排。
  改写时**行内公式用斜杠形式**（`$E=\lambda/(2\pi\varepsilon_0 r)$`），`\frac`/`\dfrac` 只放在 `$$` 行间公式里——
  行内分式会把行高撑成 2~3 倍，还会把一句话拆成四五段。
- 公式字号（`math_font_pt`）默认等于正文字号，但 SDT 的数学笔画视觉上偏大；物理解答题把
  `math_font_pt` 设成正文字号的 0.85~0.9（正文 16 → 数学 14）更接近真实笔迹。
- 题目间距按 `--question-gap-lines 1-2` 出稿常能从 5 页压到 4 页；默认 2-4 更松但容易把最后几行挤到新页。

- 长注释行会在代码块里折行；想更紧凑就调小 `--code-font-pt`（会覆盖自动判断）或缩短注释
- `--snap-rules` 只有纸横线与行高接近时才有效，否则只对齐每块首行
- 图/表格：图片只生成等高占位框，不绘制内容
- 可选 SDT 轨迹缺字或未配置时使用字体回退；公开版不附字体和轨迹。
- 300dpi 每页渲染约 4–8 秒；50 块左右文档约 20–30 秒
