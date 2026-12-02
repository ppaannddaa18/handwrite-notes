# 手写笔记渲染 (`handwrite-notes`)

把 Markdown 笔记渲染成真实横线纸手写页并导出 PNG 与 A4 PDF 的 Antigravity 技能插件。

## 目录结构

- `plugin.json`：插件元数据（`handwrite-notes` v1.0.0）
- `skills/handwrite-notes/SKILL.md`：技能说明、参数与验收规范
- `skills/handwrite-notes/scripts/`：渲染脚本 `handwrite_notes.py`、入口批处理 `run.cmd`、自检与测试文档
- `skills/handwrite-notes/assets/`：基准纸张 `paper.jpg`、轮换纸张池 `papers/`、默认字体 `font.ttf`（方正静蕾简体）与 `font_shenhai.ttf`

## 快速使用（Windows）

```bat
:: 1. 样张：仅渲染第 1 页与预览切片
"skills\handwrite-notes\scripts\run.cmd" --md "路径\笔记.md" --out-dir "路径\交付文件夹" --test

:: 2. 全量：渲染全部页面并导出 PNG 与 A4 PDF
"skills\handwrite-notes\scripts\run.cmd" --md "路径\笔记.md" --out-dir "路径\交付文件夹"
```

更多参数与细节请参考 [skills/handwrite-notes/SKILL.md](skills/handwrite-notes/SKILL.md)。
