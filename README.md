# chinese-paper-review（试卷互动讲评课件 Skill）

把老师上传的试卷（PDF/扫描图）和参考答案，打包成可直接投到教室白板的**离线互动讲评课件**（单个 HTML 文件）。

适用于“试卷讲评课件”“试卷转课件”“评讲课件”“把试卷做成 HTML/PPT”等场景；语文为主，数学、英语等学科同样适用。

## 课件能力

- 原卷截图嵌入，点空格原位揭示答案，再点出解析
- 阅读题左原文右题目，依据句自动高亮并滚动定位
- 习作：审题立意 / 结构导图 / 素材库 / 开头结尾 / 范文（好词好句标注）/ 病文升格 / 评价量表
- 数学公式：KaTeX 离线渲染（`$...$` 行内、`$$...$$` 独占行）
- 白板笔批注、随机点名、倒计时、字号调节（A−/A+）
- 课堂可编辑并“下载完整课件”；单文件离线，可拷进 U 盘直接双击打开

## 安装

把本目录放到 WorkBuddy 的 skills 目录下：

```bash
git clone <本仓库地址> ~/.workbuddy/skills/chinese-paper-review
```

依赖（Python 3）：

```bash
pip install pillow pymupdf
```

## 使用

把试卷 PDF 和参考答案 PDF 给 AI，说“按 chinese-paper-review 流程做成讲评课件”即可；AI 按 `SKILL.md` 的流程完成读卷、写 `paper.json`、自检、打包。

命令行走 `scripts/build.py`：

```bash
python scripts/build.py preview 试卷.pdf 答案.pdf -o _preview   # 逐页网格图，读坐标
python scripts/build.py locate  试卷.pdf "一、" "二、"           # PDF 文字层比例坐标
python scripts/build.py check   paper.json -o _check             # 生成自检图 + 自检报告.html
python scripts/build.py build   paper.json -o 课件.html          # 打包成单个 HTML
```

## 目录结构

```
SKILL.md                  Skill 主说明（流程与准确性铁律）
assets/template.html      课件外观与交互模板
assets/katex/             KaTeX 0.16.22（离线公式渲染，MIT）
references/schema.md      paper.json 字段规范
references/example*.json  样例（常规 / 扫描件 / 数学）
scripts/build.py          打包与自检工具
```

## 许可

本项目以 [MIT License](./LICENSE) 开源。

## 第三方组件

- [KaTeX](https://katex.org/) 0.16.22 — MIT License，见 `assets/katex/LICENSE`
