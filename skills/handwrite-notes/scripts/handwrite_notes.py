#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""handwrite-notes 流水线：把 Markdown 笔记渲染成「真实纸张手写页」。

一条命令完成全流程：
    md 解析（标题并入段落/分录独立成行）
    → 草稿层精确定位涂改点 → 划改+旁注
    → handright 白底渲染 → 反解墨迹层 → 逐列贴合实测横线曲线
    → 按页高做模糊梯度（两端柔/中部稍清晰）→ 合成到 2× 真实纸张照片
    → 每页随机倾斜/弯曲/裁边（部分页逆时针、部分顺时针）
    → 卡片阴影 → 输出 PNG 页 + 精确 A4 PDF，旧同名文件自动归档

用法（推荐经 run.cmd 调用，会自动准备 venv）：
    run.cmd --md "笔记.md" --out-dir "交付文件夹"            # 全量交付
    run.cmd --md "笔记.md" --out-dir "交付文件夹" --test     # 只出第 1 页样张与预览

输出：<out-dir>\\<前缀>_01.png … + <out-dir>\\<前缀>_手写版.pdf
中间产物：<out-dir>\\_工作\\（flat\\=贴纸后未加阴影的平页，--from-flat 可直接复用只重出阴影与 PDF；
预览\\=样张切片）
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import hashlib
import json
import os
import random
import re
import sys
from datetime import datetime
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8", errors="replace")

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont
from handright import Template

SKILL = Path(__file__).resolve().parent.parent
ASSETS = SKILL / "assets"
DEFAULT_PAPER = ASSETS / "paper.jpg"   # 几何基准纸（横线/字号/行距的唯一来源，不参与轮换）
DEFAULT_FONT = ASSETS / "font.ttf"
PAPERS_DIR = ASSETS / "papers"         # 轮换纸张池（照片丢进这里即自动生效）


def resolve_skill_asset(p: str) -> str:
    """Resolve an asset path relative to CWD/absolute first, falling back to SKILL."""
    path = Path(p)
    if path.exists():
        return p
    if not path.is_absolute():
        candidate = SKILL / path
        if candidate.exists():
            return str(candidate)
    return p

# ==================== 效果常量（默认即已验收的最终效果） ====================
PU = 2                     # 纸张放大倍数
INK = (15, 15, 15)         # 墨色（黑色）
SEED = 20261013            # 全局种子（同种子=完全相同输出）
PAPER_BLUR = 0.6           # 纸张放大后的轻微模糊（横线更柔）
TEXT_BLUR_EDGE = 1.5       # 墨迹模糊：上下两端
TEXT_BLUR_MID = 1.1        # 墨迹模糊：页面中部（稍清晰，似对焦在中部）
NOISE = 1.6                # 整页细噪点（融合质感）
LINE_FOLLOW = 1.0          # 中文：文字跟随横线弧度的比例（1=整行完全顺应横线的起伏波动；<1 贴线更松）
LINE_JITTER = 1.2          # 每行相对横线的随机偏移（像素，2× 坐标）
LEFT_JITTER = 8            # 中文：每行左端水平参差（±px，2× 坐标；0=左边缘完全对齐）
RULE_MIN_CONTRAST = 15     # 横线量测的有效性判据（**仅非白底照片生效**）：列中位数 − 该像素
                           # ≥ 此值才算量到横线。白底基准纸（背景 255）仍走固定阈值 246，
                           # 逐像素不变；池照片背景仅 186~207，固定阈值永远不触发，横线印刷
                           # 末端之后的列会取到噪声，故按对比度判定。实测 15 → 右缘残差 ≤2px
REF_W2, REF_H2 = 2558, 3618  # 基准纸 2× 尺寸：采样列上限、样张预览框都按页宽/页高相对它缩放

# 每页几何抖动（部分纸张才生效；方向正负随机）
TILT_PROB, TILT_RANGE = 0.85, (0.2, 0.8)      # 倾斜（度；=-部分逆时针、部分顺时针）
BEND_PROB, BEND_X, BEND_Y = 0.70, (4, 11), (5, 14)   # 弯曲（像素）
CROP_PROB, CROP_PX = 0.70, (6, 20)            # 裁边（像素，裁后拉伸回原尺寸）

# 版式：字号/行距/抬升/字距按横线间距自动推导（比例来自验收效果）
FS_FRAC, LIFT_FRAC, WS_FRAC = 0.5134, 0.0667, 0.05
LEFT, RIGHT, BOTTOM = 175, 130, 100           # 左右/底边距（2× 坐标；换纸后按需调）
# handright 渲染微抖。两级随机，别混为一谈：
#   ①整字级（`_flow_layout`，每字消耗 3 个 gauss）：`line_spacing_sigma`=每个字基线的上下抖、
#     `font_size_sigma`=每个字的字号（**同时决定字宽推进**，会改换行/页数）、
#     `word_spacing_sigma`=每个字推进宽度的抖动（会改字距，累计 x 变→换行可能微变）。
#   ②部件级（`_draw_stroke`，每个**连通墨块**各消耗 3 个 gauss）：`perturb_x_sigma`/
#     `perturb_y_sigma`/`perturb_theta_sigma` 各自平移+绕自身中心旋转后重画。汉字通常拆成
#     2~4 块（如「的」= 白+勺+点），所以这几项改的是**字的内部结构**；英文小写字母多为单块，
#     所以对英文近似等于"逐字母"。这几项在布局定死之后才施加，**不影响换行与页数**。
# 同一个字出现两次之所以不完全一样，主因就是②的 theta（各部件各转各的）。全部取整到整像素。
# theta 三档实测（2026-10-17）：0.025（1.43°）部件贴得紧、整字像一个整体；0.040（2.29°）能看出
# 部件角度差、仍是一个整体；0.070（4.01°，handright 库默认）会让「职」「能」这类左右结构的字
# 出现部件散架感。曾取 0.040，2026-10-28 调回 0.025——同字差异更收敛、整字更像一个整体。
# 英文另走 SIGMAS_LATIN（仍 0.012）。
SIGMAS = dict(line_spacing_sigma=2, font_size_sigma=1.5, word_spacing_sigma=1.5,
              perturb_x_sigma=2, perturb_y_sigma=1.0, perturb_theta_sigma=0.025)

# ---- 英文模式专档（仅 latin=True 时生效；中文默认路径完全不受影响）----
LATIN_FS_FRAC = 0.6161    # 英文字号 / 横线间距（独立推导，与旧版 78px 一致；不随中文 FS_FRAC 变）
LATIN_LIFT = 2            # 基线相对横线的抬升（小 → 字母坐在线上，下伸字母自然探到线下）
LATIN_LINE_JITTER = 1.2   # 每行相对横线的随机偏移（与中文一致；旧值 2.8 更松弛）
LATIN_LINE_FOLLOW = 1.0   # 英文：跟线比例（1.0 = 基线完全顺应横线起伏，与中文一致；旧值 0.85）
SIGMAS_LATIN = dict(line_spacing_sigma=1, font_size_sigma=0.8, word_spacing_sigma=0.8,
                    perturb_x_sigma=1, perturb_y_sigma=1.0, perturb_theta_sigma=0.012)
EN_MISWRITE_COUNT = 3     # 英文默认错误数：单词级（池内同音/近形词）优先 + 长词字母换位补足
EN_MISWRITE_POOL = [      # 单词级错写池（正确 → 错写）；正文里碰巧有才用
    ("whether", "weather"), ("through", "though"), ("their", "there"), ("there", "their"),
    ("affect", "effect"), ("effect", "affect"), ("then", "than"), ("than", "then"),
    ("quiet", "quite"), ("quite", "quiet"), ("loose", "lose"),
    # —— 扩充（常见拼错 + 同音/近形词；均满足"错写不长于正确词"）——
    # 高频拼错（2025 Google 搜索数据 Top：definitely/separate/necessary 居前）
    ("definitely", "definately"), ("separate", "seperate"), ("necessary", "necesary"),
    ("believe", "beleive"), ("receive", "recieve"), ("because", "becuase"),
    ("friend", "freind"), ("business", "buisness"), ("probably", "probly"),
    ("weird", "wierd"), ("height", "hieght"), ("foreign", "foriegn"),
    ("government", "goverment"), ("tomorrow", "tommorow"), ("surprise", "suprise"),
    ("grammar", "grammer"), ("rhythm", "rythm"), ("address", "adress"),
    ("across", "acros"), ("beginning", "begining"), ("occurrence", "occurence"),
    ("embarrass", "embarass"), ("accommodate", "accomodate"),
    ("maintenance", "maintenence"), ("ensure", "insure"),
    # 常见同音/近形混淆（双向都收，哪边在正文里就先错哪边）
    ("accept", "except"), ("except", "accept"),
    ("principal", "principle"), ("principle", "principal"),
    ("whose", "who's"), ("who's", "whose"),
    ("passed", "past"), ("advice", "advise"), ("advise", "advice"),
    ("peace", "piece"), ("brake", "break"), ("breathe", "breath"),
    ("too", "to"), ("you're", "your"), ("it's", "its"), ("weather", "whether"),
]

# 涂改池：(短语, 第几个字(1起), 错字)；前 5 条为验收版效果指定，
# 自动挑选时按池序取正文中存在的短语（可用 --miswrites 完全接管）
MISWRITE_POOL = [
    ("坏账准备", 2, "帐"), ("原材料", 3, "科"), ("累计折旧", 3, "拆"),
    ("应付职工薪酬", 5, "新"), ("销售", 1, "消"),
    ("累计摊销", 4, "消"), ("应收账款", 3, "帐"), ("应付账款", 3, "帐"),
]
MISWRITE_COUNT = 6        # 中文默认错误数：先按池序取正文中存在的短语，不足的用通用字表补

# 中文通用涂改（非会计文档也能有错字）：(正确字, 错字, 允许的上下文词)。
# 只在给定的**普通词**里出现时才替换——不做全篇逐字扫描；成对括号/引号内的片段与紧邻
# ASCII 数字的候选跳过。这只是降误伤，**不能保证识别全部专有名词**（表里也不要放专名）。
# 每个正确字只出现一次（键唯一）；正文里碰巧没有上下文词就少一处，不硬凑。
# 某个替换能不能用由 zh_swap_ok 按该处实际字号逐个复核（见下）。
#
# 本表已按默认字体（方正静蕾简体）重建：默认字体是墨迹可溢出全角框的比例字宽字体，
# zh_swap_ok 的「推进宽相同」会挡掉很多字对，故逐条筛过——表内每条在**默认字体与旧字体
# （assets\font_shenhai.ttf）下、40~99 全字号 zh_swap_ok 全过**。自检：run.cmd --check-confusions；
# 候选池与重建脚本：scripts\table_rebuild\。
ZH_CHAR_CONFUSIONS = (
    ("已", "己", ("已经", "已知", "早已", "而已")),
    ("未", "末", ("未来", "未知", "尚未", "从未")),
    ("密", "蜜", ("密切", "密度", "紧密", "密封")),
    ("幕", "慕", ("屏幕", "幕布", "开幕", "闭幕")),
    ("在", "再", ("现在", "存在", "在于", "正在")),
    ("销", "消", ("销售", "经销", "畅销", "开销")),
    ("消", "销", ("消失", "消灭", "消息")),
    ("原", "源", ("原因", "原来", "高原", "平原", "原则")),
    ("源", "原", ("来源", "资源", "水源")),
    ("需", "须", ("需要", "需求", "必需")),
    ("须", "需", ("必须", "须知", "胡须")),
    ("竞", "竟", ("竞争", "竞赛", "竞技")),
    ("遵", "尊", ("遵守", "遵循")),
    ("尊", "遵", ("尊重", "尊敬", "尊严")),
    ("偿", "尝", ("偿还", "补偿")),
    ("崇", "祟", ("崇高", "崇拜")),
    ("废", "费", ("废除", "废品", "荒废")),
    ("毫", "豪", ("毫米", "毫毛")),
    ("获", "货", ("获得", "收获", "获取")),
    ("究", "纠", ("研究", "追究", "究竟")),
    ("拒", "距", ("拒绝", "抗拒")),
    ("卷", "券", ("试卷", "卷起", "卷入")),
    ("考", "拷", ("考试", "考虑", "参考")),
    ("蓝", "篮", ("蓝天", "蓝色", "蔚蓝")),
    ("厉", "历", ("厉害", "严厉")),
    ("虑", "虚", ("考虑", "忧虑", "顾虑")),
    ("慕", "幕", ("羡慕", "仰慕")),
    ("贫", "贪", ("贫穷", "贫困")),
    ("启", "起", ("启发", "启动", "开启")),
    ("情", "晴", ("情况", "感情", "热情")),
    ("请", "清", ("请求", "邀请", "申请")),
    ("盛", "胜", ("盛开", "茂盛", "盛大")),
    ("世", "事", ("世界", "世纪", "问世")),
    ("闻", "问", ("新闻", "听闻", "见闻")),
    ("问", "间", ("问题", "询问", "提问")),
    ("辛", "幸", ("辛苦", "辛勤", "艰辛")),
    ("幸", "辛", ("幸福", "幸运", "幸亏")),
    ("压", "庄", ("压力", "压迫", "压抑")),
    ("庄", "压", ("村庄", "庄严", "庄稼")),
    ("以", "已", ("以后", "以前")),
    ("影", "景", ("影响", "电影", "影子")),
    ("再", "在", ("再见", "再次", "一再")),
    ("张", "章", ("张开", "紧张", "夸张")),
    ("章", "张", ("文章", "规章", "章节")),
    ("招", "召", ("招待", "招手", "招聘")),
    ("召", "招", ("号召", "召开", "召唤")),
    ("证", "征", ("证明", "证据", "保证")),
    ("止", "正", ("停止", "禁止", "阻止")),
    ("正", "止", ("正在", "正确", "真正")),
    ("制", "治", ("制度", "制造", "控制")),
    ("治", "冶", ("治理", "政治", "治疗")),
    ("主", "住", ("主人", "主要", "主意")),
    ("住", "往", ("居住", "住房", "住宿")),
    ("注", "住", ("注意", "关注", "注视")),
    ("自", "白", ("自己", "自然", "自由")),
    ("字", "宇", ("文字", "字典", "汉字")),
    ("宇", "字", ("宇宙", "宇航")),
    ("坐", "座", ("坐下", "乘坐", "坐标")),
    ("座", "坐", ("座位", "讲座", "座谈会")),
    ("细", "系", ("仔细", "细节", "详细")),
    ("由", "田", ("由于", "自由", "理由")),
    ("油", "由", ("石油", "加油", "油腻")),
    ("图", "固", ("图画", "地图", "试图")),
    ("遗", "遣", ("遗憾", "遗留", "遗产")),
    ("照", "昭", ("照片", "照顾", "按照")),
    ("昨", "作", ("昨天", "昨夜")),
    ("早", "旱", ("早晨", "早上", "迟早")),
    ("位", "立", ("位置", "单位", "地位")),
    ("忠", "衷", ("忠诚", "忠实", "忠心")),
    ("装", "壮", ("装饰", "服装", "安装")),
    ("沾", "粘", ("沾染", "沾光")),
    ("粘", "沾", ("粘贴", "粘土")),
)
ZH_MIN_GAP = 12           # 自动补充的涂改点之间至少隔这么多「有效汉字」（避免挤在一处）

# 卡片阴影（text-to-handwriting 同款观感）
CARD_RADIUS, CARD_BLUR, CARD_ALPHA = 0.018, 0.04, 0.65

# 纸张池支持的图片扩展名（大小写不敏感）
PAPER_EXTS = (".jpg", ".jpeg", ".png")


@dataclass
class RenderConfig:
    """单次运行的不可变/局部配置，避免修改模块级常量污染同进程后续调用。"""
    seed: int = SEED
    left: int = LEFT
    right: int = RIGHT
    bottom: int = BOTTOM
    font_size: int = 65
    line_pitch: int = 127
    lift: int = 4
    word_spacing: int = -3
    line_follow: float = LINE_FOLLOW
    line_jitter: float = LINE_JITTER
    left_jitter: int = LEFT_JITTER
    sigmas: dict = field(default_factory=lambda: dict(SIGMAS))
    rules2: list[int] = field(default_factory=list)
    latin: bool = False


# ==================== md 解析：转成「纯连续正文」 ====================
# 生成标点一律先写成私有区占位符（正文不会出现），判明语言后才由 finalize_text() 还原：
# 中文用全角、英文用半角。这样英文文档不会再输出「；。：」这类全角标点。
# 判语言前用 restore_placeholders() 还原成中文原符号，保证语种判定与改动前逐字一致。
LABEL_SEP = "\ue000"   # 「小标题并入段落」的连接符：中文=全角空格「　」、英文=「 — 」
BULLET_SEP = "\ue001"  # 项目符号合并成句的分隔符：中文=「；」、英文=「; 」
PARA_END = "\ue002"    # 项目符号段的句末：中文=「。」、英文=「.」
LABEL_COLON = "\ue003" # 小标题后的冒号：中文=「：」、英文=「: 」


_SENTENCE_END = ("。", "！", "？", ".", "!", "?")
_MD_TABLE_SEP = re.compile(r"^\|?[\s:\-|]+\|?$")


def _strip_inline_md(s: str) -> str:
    """清理常见行内 Markdown 语法（图片/链接/行内代码/删除线/加粗/斜体），保留纯文本。"""
    s = re.sub(r"!\[([^\]]*)\]\([^)]+\)", r"\1", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = re.sub(r"`([^`]+)`", r"\1", s)
    s = re.sub(r"~~([^~]+)~~", r"\1", s)
    s = s.replace("**", "")
    s = re.sub(r"(?<!\w)__([^_]+)__(?!\w)", r"\1", s)
    s = re.sub(r"(?<!\*)\*(?!\s)([^*\n]+?)(?<!\s)\*(?!\*)", r"\1", s)
    return s.strip()


def build_text(md_path: str, label_sep: str = LABEL_SEP) -> str:
    """排版规则（按用户确认）：小标题并入段落（label_sep/： 连接）；项目符号合并成句（；分隔）；
    一级标题、借/贷分录各自独占一行；贷方行保留全角缩进。
    标点默认留占位符，由 main() 判明语言后经 finalize_text() 还原。"""
    lines = Path(md_path).read_text(encoding="utf-8-sig").splitlines()
    out: list[str] = []
    labels: list[str] = []
    bullets: list[str] = []
    in_code = False

    def flush_bullets():
        if bullets:
            para = BULLET_SEP.join(bullets) + PARA_END
            if labels:
                para = label_sep.join(labels) + LABEL_COLON + para
                labels.clear()
            out.append(para)
            bullets.clear()

    def flush_labels():
        if labels:
            out.append(label_sep.join(labels) + LABEL_COLON)
            labels.clear()

    for raw in lines:
        raw_s = raw.rstrip()
        s_raw = raw_s.strip()
        if s_raw.startswith(("```", "~~~")):  # 代码块围栏：跳过围栏行本身，内部按普通行保留
            flush_bullets()
            flush_labels()
            in_code = not in_code
            continue
        if in_code:
            if s_raw:
                out.append(s_raw)
            continue
        if not s_raw:
            flush_bullets()
            continue

        indent = re.match(r"^[　 \t]*", raw_s).group(0)
        has_fw_indent = "　" in indent

        # 先判分隔线（仅由 - / * / _ 与空格组成且符号数 >= 3）
        sep_chars = s_raw.replace(" ", "")
        if len(sep_chars) >= 3 and set(sep_chars) <= {"-", "*", "_"}:
            flush_bullets()
            flush_labels()
            if out and out[-1] != "":
                out.append("")
            continue

        # 标题须 # 后跟空白（避免误伤 #1、#hashtag）
        m_head = re.match(r"^(#{1,6})\s+(.*)$", s_raw)
        if m_head:
            flush_bullets()
            level = len(m_head.group(1))
            title = _strip_inline_md(m_head.group(2))
            if not title:
                continue
            if level == 1:
                flush_labels()
                if out and out[-1] != "":
                    out.append("")
                out.append(title)
                out.append("")
            elif title.endswith(_SENTENCE_END):
                flush_labels()
                out.append(title)
            else:
                labels.append(title)
            continue

        if s_raw.startswith(">"):  # 引用
            flush_bullets()
            flush_labels()
            quote = _strip_inline_md(s_raw.lstrip("> ").strip())
            if quote:
                if out and out[-1] != "":
                    out.append("")
                out.append(quote)
                if out and out[-1] != "":
                    out.append("")
            continue

        # 项目符号先于行内斜体/加粗清理判断，兼容 - / * / +（如 * **重点**）
        m_bullet = re.match(r"^[-*+]\s+(.*)$", s_raw)
        if m_bullet:
            item = _strip_inline_md(m_bullet.group(1))
            if item:
                bullets.append(item)
            continue

        # Markdown 表格：跳过分隔行，数据行用「 / 」连接单元格
        if "|" in s_raw and (s_raw.startswith("|") or s_raw.endswith("|")):
            if _MD_TABLE_SEP.fullmatch(s_raw) and "-" in s_raw:
                continue
            cells = [_strip_inline_md(c.strip()) for c in s_raw.strip("|").split("|")]
            row_txt = " / ".join(c for c in cells if c)
            if row_txt:
                flush_bullets()
                if labels:
                    out.append(label_sep.join(labels) + LABEL_COLON + row_txt)
                    labels.clear()
                else:
                    out.append(row_txt)
            continue

        # 仅当「整行独立加粗」才视为加粗小标题；「**主题词** 后面紧跟正文句子」属于普通段落
        whole_bold = (
            (s_raw.startswith("**") and s_raw.endswith("**") and s_raw.count("**") == 2)
            or (s_raw.startswith("__") and s_raw.endswith("__") and s_raw.count("__") == 2)
        )
        s = _strip_inline_md(s_raw)
        if not s:
            flush_bullets()
            continue

        core = s.lstrip("　 ")
        if core.startswith("借：") or core.startswith("贷：") or has_fw_indent:
            flush_bullets()
            flush_labels()
            out.append(indent + s if has_fw_indent else s)
            continue

        if whole_bold or (s.endswith(("：", ":")) and len(s) <= 30):
            flush_bullets()
            if s.endswith(_SENTENCE_END):
                flush_labels()
                out.append(s)
            else:
                labels.append(s.rstrip("：:"))
            continue

        flush_bullets()
        if labels:
            out.append(label_sep.join(labels) + LABEL_COLON + s)
            labels.clear()
        else:
            out.append(s)
    flush_bullets()
    flush_labels()

    cleaned: list[str] = []
    for line in out:
        if line == "" and (not cleaned or cleaned[-1] == ""):
            continue
        cleaned.append(line)
    return "\n".join(cleaned).strip()


def restore_placeholders(text: str) -> str:
    """判语言前把占位符还原成中文原符号，让语种判定与改动前逐字一致。"""
    return (text.replace(LABEL_SEP, "——").replace(BULLET_SEP, "；")
                .replace(PARA_END, "。").replace(LABEL_COLON, "："))


def finalize_text(text: str, latin: bool) -> str:
    """把生成标点的占位符按语言还原成真实标点（须在判语言之后调用）。

    中文分支的结果与改动前逐字相同；英文分支把「；。：」换成半角，并先去掉紧贴占位符
    之前的重复标点（源文项目符号自带句号时会拼出 ".;"、整词 "::" 这类瑕疵）。
    """
    if latin:
        text = re.sub(r"[\s.;:,。；：]+(?=[\ue001-\ue003])", "", text)
        return (text.replace(LABEL_SEP, " — ").replace(BULLET_SEP, "; ")
                    .replace(PARA_END, ".").replace(LABEL_COLON, ": "))
    return (text.replace(LABEL_SEP, "　").replace(BULLET_SEP, "；")
                .replace(PARA_END, "。").replace(LABEL_COLON, "："))


def is_latin_text(text: str) -> bool:
    """正文以拉丁字母为主（占非空白字符 >60%）→ 英文模式。"""
    chars = [c for c in text if not c.isspace()]
    if not chars:
        return False
    n = sum(1 for c in chars if c.isascii() and c.isalpha())
    return n / len(chars) > 0.6


def wrap_paragraphs(text: str, font, font_size: int, word_spacing: int, usable: int) -> str:
    """英文模式：按词边界硬换行（handright 按字符换行会把单词断开），段间空一行。

    行宽用字形墨迹宽估算（与 handright 的推进一致：bbox 宽 + 字距），
    行尾预留 font_size（handright 的换行判定阈值）再留抖动余量。
    """
    cw_cache: dict[str, int] = {}

    def cw(ch: str) -> int:
        got = cw_cache.get(ch)
        if got is None:
            bb = font.getbbox(ch)
            got = ((bb[2] - bb[0]) if bb else 0) + word_spacing
            cw_cache[ch] = got
        return got

    space_w = cw(" ")
    limit = max(font_size, usable - font_size - 45)  # 45px ≈ 字距/字号抖动累计的余量
    paras = []
    for para in text.split("\n"):
        para = para.strip()
        if not para:
            continue
        lines, cur, cur_w = [], "", 0
        for w in para.split(" "):
            if not w:
                continue
            ww = sum(cw(c) for c in w)
            if ww > limit:
                if cur:
                    lines.append(cur)
                    cur, cur_w = "", 0
                chunk, chunk_w = "", 0
                for ch in w:
                    chw = cw(ch)
                    if chunk and chunk_w + chw > limit:
                        lines.append(chunk)
                        chunk, chunk_w = ch, chw
                    else:
                        chunk += ch
                        chunk_w += chw
                cur, cur_w = chunk, chunk_w
                continue
            add = ww + (space_w if cur else 0)
            if cur and cur_w + add > limit:
                lines.append(cur)
                cur, cur_w = w, ww
            else:
                cur = f"{cur} {w}" if cur else w
                cur_w += add
        if cur:
            lines.append(cur)
        paras.append("\n".join(lines))
    return "\n\n".join(paras)


# ==================== 错字（涂改点） ====================
def _find_word(text: str, word: str) -> int:
    """词界匹配定位（避免命中长词内部，如 therefore 里的 there）；找不到返回 -1。"""
    m = re.search(rf"\b{re.escape(word)}\b", text)
    return m.start() if m else -1


def generate_english_miswrites(text: str, count: int):
    """英文自动错字：单词级从池里挑正文中存在的（至多约 2/3），再用长词相邻字母换位补足。

    按正文字符位置分段分散挑选（避免全部挤在第 1 页），所有条目均带原文绝对位置（第 6 项）
    与词界匹配标记；换位不改变长度，整词错写不长于正确词 → 行宽只减不增；完全确定。
    """
    if count <= 0 or not text:
        return []
    n_len = len(text)
    min_gap = max(80, n_len // max(count * 3, 1))

    def seg_of(pos: int) -> int:
        return min(count - 1, pos * count // n_len)

    def _pick_dispersed(cands, limit: int, taken_spans: list[tuple[int, int]],
                        used_segs: set[int], used_words: set[str]):
        """cands 元素为 (pos, end, word, idx, wrong, span, prio)。"""
        chosen: list[tuple] = []

        def ok(c) -> bool:
            pos, end, word = c[0], c[1], c[2]
            if word.lower() in used_words:
                return False
            if any(pos < y and x < end for x, y in taken_spans):
                return False
            return all(abs(pos - x) >= min_gap for x, _ in taken_spans)

        def rank(c):
            s = seg_of(c[0])
            center = (s + 0.5) * n_len / count
            return (abs(c[0] - center), c[6], c[0])

        by_seg: dict[int, list] = {}
        for c in cands:
            by_seg.setdefault(seg_of(c[0]), []).append(c)
        for seg in sorted(by_seg):
            if seg in used_segs or len(chosen) >= limit:
                continue
            for c in sorted(by_seg[seg], key=rank):
                if ok(c):
                    chosen.append(c)
                    taken_spans.append((c[0], c[1]))
                    used_segs.add(seg)
                    used_words.add(c[2].lower())
                    break
        if len(chosen) < limit:
            rest = sorted(cands, key=rank)
            while len(chosen) < limit:
                best = None
                for c in rest:
                    if not ok(c):
                        continue
                    d = min((abs(c[0] - x) for x, _ in taken_spans), default=n_len)
                    if best is None or d > best[0]:
                        best = (d, c)
                if best is None:
                    break
                c = best[1]
                chosen.append(c)
                taken_spans.append((c[0], c[1]))
                used_segs.add(seg_of(c[0]))
                used_words.add(c[2].lower())
        return chosen

    taken: list[tuple[int, int]] = []
    used_segs: set[int] = set()
    used_words: set[str] = set()

    # 1) 单词级：收集池中全部词界命中位置并按段分散挑
    word_target = count if count < 2 else round(count * 2 / 3)
    pool_cands = []
    for pi, (correct, wrong) in enumerate(EN_MISWRITE_POOL):
        if len(wrong) > len(correct):
            continue  # 自动错写只减不增：变长会撑长预换行后的行、挤爆换行余量
        for m in re.finditer(rf"\b{re.escape(correct)}\b", text):
            pool_cands.append((m.start(), m.end(), correct, 1, wrong, len(correct), pi))
    picked = _pick_dispersed(pool_cands, word_target, taken, used_segs, used_words)

    # 2) 字母级：挑正文长词做相邻字母换位补足（同样词界匹配 + 分散定位）
    need = count - len(picked)
    if need > 0:
        swap_cands = []
        for m in re.finditer(r"\b[A-Za-z]{7,}\b", text):
            w = m.group(0)
            c = len(w) // 2 + 1  # 从中段向两侧找第一对不同的相邻字母（更自然）
            order = sorted(range(1, len(w) - 1), key=lambda j: abs(j - c))
            j = next((j for j in order if w[j] != w[j + 1]), None)
            if j is None:
                continue
            wrong = w[j + 1] + w[j]
            # 优先级按词长降序（-len(w)）
            swap_cands.append((m.start(), m.end(), w, j + 1, wrong, 2, -len(w)))
        picked.extend(_pick_dispersed(swap_cands, need, taken, used_segs, used_words))

    picked.sort(key=lambda c: c[0])
    return [(word, idx, wrong, span, True, pos)
            for pos, _end, word, idx, wrong, span, _prio in picked]


def _split_miswrite_fields(part: str) -> list[str]:
    """按未转义的 ':' 切分 --miswrites 单条（支持用 '\\:' 在短语里写入半角冒号）。"""
    out: list[str] = []
    buf: list[str] = []
    i = 0
    while i < len(part):
        if part[i] == "\\" and i + 1 < len(part) and part[i + 1] == ":":
            buf.append(":")
            i += 2
        elif part[i] == ":":
            out.append("".join(buf).strip())
            buf.clear()
            i += 1
        else:
            buf.append(part[i])
            i += 1
    out.append("".join(buf).strip())
    return out


def resolve_miswrites(text: str, spec: str | None, count: int, latin: bool):
    """优先用 --miswrites 指定（"短语:序:错写[:跨度]"，跨度默认=错写长度，短语含冒号可写 '\\:'）；
    否则中文按池序挑正文中存在的短语（不足的部分由 zh_supplement 用通用字表补，
    见 main），英文按"错词池+换位生成器"自动生成。"""
    if spec:
        items = []
        for part in spec.split(";"):
            part = part.strip()
            if not part:
                continue
            f = _split_miswrite_fields(part)

            def num(s: str) -> bool:  # 只认 ASCII 数字：'²'.isdigit() 为 True 但 int() 会抛错
                return s.isascii() and s.isdigit()

            if not (len(f) in (3, 4) and f[0] and num(f[1]) and f[2]
                    and (len(f) == 3 or num(f[3]))):
                print(f'!! --miswrites 格式错误：「{part}」')
                print('   正确格式："短语:序:错写" 或 "短语:序:错写:跨度"（多项用 ; 分隔，序从 1 起，短语内冒号用 \\: 转义）')
                return None
            phrase, idx = f[0], int(f[1])
            span = int(f[3]) if len(f) == 4 else len(f[2])
            # 越界校验：否则序 0 / 超长会改到短语外甚至把整篇正文复制一遍
            if idx < 1 or idx > len(phrase) or span < 1 or idx + span - 1 > len(phrase):
                print(f'!! --miswrites 越界：「{part}」')
                print(f'   短语「{phrase}」长 {len(phrase)}：序须 1..{len(phrase)}、跨度 ≥ 1，'
                      f'且 序+跨度−1 ≤ {len(phrase)}')
                return None
            items.append((phrase, idx, f[2], int(f[3])) if len(f) == 4
                         else (phrase, idx, f[2]))
        return items
    if count <= 0:  # 0/负数 = 不加涂改（--miswrite-count 0 的"关掉"语义）
        return []   # 放在 --miswrites 之后：显式指定不受 count 影响
    if latin:
        return generate_english_miswrites(text, count)
    picked = []
    for phrase, idx, wrong in MISWRITE_POOL:
        if phrase in text:
            picked.append((phrase, idx, wrong))
        if len(picked) >= count:
            break
    return picked


# ---- 中文通用涂改：候选枚举 + 确定性分散选择（纯文本；字宽/字形校验另走 zh_swap_ok）----
def _is_cjk(ch: str) -> bool:
    return "\u4e00" <= ch <= "\u9fff"


def zh_char_sizes(text: str, tpl, seed: int) -> dict[int, int]:
    """正文每个非换行字符在 handright 实际排版时用到的字号（只重放 RNG，不做布局）。

    handright 每个字符固定消耗 3 个高斯随机数（y 抖动、字号、字距），换行与行首判断都
    不消耗随机数 —— 所以第 i 个字符用哪个字号只由 i 决定、与字形宽度无关。这既解释了
    「单字替换不会挪动后面的字」，也说明字宽校验必须按**该处实际字号**做：字体抖动会让
    同一对字在不同位置用到不同字号，只按基准字号校验是不够的。
    """
    try:
        from handright._util import gauss
    except ImportError as exc:
        raise RuntimeError("需要 handright==8.2.0（缺少私有接口 handright._util.gauss）") from exc
    rand = random.Random(seed)          # 独立实例：不触碰主流程的三个随机数流
    fs = tpl.get_font().size
    ls, ss, ws = (tpl.get_line_spacing_sigma(), tpl.get_font_size_sigma(),
                  tpl.get_word_spacing_sigma())
    out: dict[int, int] = {}
    for i, ch in enumerate(text):
        if ch == "\n":
            continue
        gauss(rand, 0, ls)                            # y 抖动
        out[i] = max(round(gauss(rand, fs, ss)), 0)   # 字号（handright _get_font）
        gauss(rand, 0, ws)                            # 字距
    return out


_ZH_SENTINELS = (0x0870, 0x0900, 0x0E00, 0x1400, 0x2C00, 0x1F600)  # 几乎不会被中文手写字体覆盖
_ZH_NOTDEF: dict = {}


def _mask_bytes(font, ch: str) -> bytes:
    """字符的墨迹位图字节（逐字节可比；实测 Pillow 12 的 getmask 是 L 模式，不是 1 位）。

    `Image.Image()._new(...)` 是 Pillow 私有接口（ImagingCore 没有 tobytes），升级 Pillow
    后需复测。缺字的返回值随字体而异：现用两款字体（方正静蕾、深海不及你心）都是空
    bytes，Arial 这类是有墨方框（见 _zh_notdef）。
    """
    img = Image.Image()
    if not hasattr(img, "_new"):
        raise RuntimeError("当前 Pillow 版本不支持 Image._new（需 Pillow 10.1~12.x）")
    return bytes(img._new(font.getmask(ch)).tobytes())


def _zh_notdef(font) -> frozenset:
    """该字体「缺字」的位图特征（按字体+字号缓存）。

    缺字的码位都渲染成同一个字形，所以哨兵码位的位图就是 .notdef 本身；比"有没有墨迹"
    可靠——有的字体（实测 Arial）缺字是一个**有墨**的方框，宽度还照样是整字宽。

    **这是启发式，不是缺字证明**：若某字体把全部哨兵码位都覆盖了，这个集合里就不含
    .notdef（那时只剩"位图非空""两者位图不同"两条在挡）。要严格判断得查字体的
    cmap / glyph index。也不要改成"多数一致"——只有一个哨兵缺失时，多数规则反而会丢掉
    真正的 .notdef。
    """
    key = (getattr(font, "path", None), font.size, getattr(font, "index", 0))
    got = _ZH_NOTDEF.get(key)
    if got is None:
        got = frozenset(_mask_bytes(font, chr(cp)) for cp in _ZH_SENTINELS)
        _ZH_NOTDEF[key] = got
    return got


def zh_swap_ok(font, size: int, correct: str, wrong: str) -> bool:
    """该处「正确字→错字」是否安全。四条都要过：

    ①推进宽相同——handright 的推进量就是 getbbox 的 right-left，宽度相同 ⇒ 累计 x 序列
      完全相同 ⇒ 换行判定与分页不可能改变（分页变了会多/少一页，是最难查的回归）；
    ②正确字与错字都真有字形（位图非空）；
    ③两者位图不同——完全相同说明该字体把两个字渲染成了同一个字形，划改看不出差别；
    ④都没命中该字体的缺字方框——「位图非空」挡不住 .notdef（有的字体缺字是有墨的方框），
      故用哨兵码位取出该字体缺字的真实位图逐字节比对。
    """
    f = font if font.size == size else font.font_variant(size=size)
    a, b = f.getbbox(correct), f.getbbox(wrong)
    if a is None or b is None or (a[2] - a[0]) != (b[2] - b[0]):
        return False
    mc, mw = _mask_bytes(f, correct), _mask_bytes(f, wrong)
    if not mc or not mw or mc == mw:
        return False
    nd = _zh_notdef(f)
    return mw not in nd and mc not in nd


def _zh_disperse(cands, text: str, n_seg: int, need: int, have_pos=(), have_char=()):
    """按「正文位置分散」挑候选：正文的有效汉字等分 n_seg 段，第一轮每段至多补一处。

    段内取离段中心最近的（平局按表序、上下文序、原文位置）；与**词池已涂改的目标**及已选
    之间都至少隔 ZH_MIN_GAP 个汉字；同一个正确字（含词池已用的）只用一次；词池目标所在的
    段视为已占用。第一轮挑不满再从剩余候选里补「离已选最远」的——那时允许落进已占用的段
    （即"最终每段至多一处"只在第一轮成立）。凑不够就少给，不放松安全条件硬凑。纯函数。
    """
    cjk = [i for i, ch in enumerate(text) if _is_cjk(ch)]
    if not cjk or need <= 0:
        return []
    n_cjk = len(cjk)
    ord_of = {p: n for n, p in enumerate(cjk)}

    def seg_of(n: int) -> int:
        return min(n_seg - 1, n * n_seg // n_cjk)

    used_seg = {seg_of(ord_of[p]) for p in have_pos if p in ord_of}
    chosen: list[tuple] = []
    chosen_ord = [ord_of[p] for p in have_pos if p in ord_of]
    used_char = set(have_char)

    def rank(c):
        o = ord_of[c[0]]
        return (abs(o - (seg_of(o) + 0.5) * n_cjk / n_seg), c[3], c[4], c[0])

    def fits(c) -> bool:
        if c[1] in used_char:
            return False
        o = ord_of[c[0]]
        return all(abs(o - q) >= ZH_MIN_GAP for q in chosen_ord)

    def take(c) -> None:
        chosen.append(c)
        chosen_ord.append(ord_of[c[0]])
        used_char.add(c[1])

    by_seg: dict[int, list] = {}
    for c in cands:
        by_seg.setdefault(seg_of(ord_of[c[0]]), []).append(c)
    for seg in sorted(by_seg):
        if seg in used_seg or len(chosen) >= need:
            continue
        for c in sorted(by_seg[seg], key=rank):
            if fits(c):
                take(c)
                break
    if len(chosen) < need:  # 段内挑不满：从剩余候选里补「离已选最远」的
        rest = sorted(cands, key=rank)
        while len(chosen) < need:
            best = None
            for c in rest:
                if c in chosen or not fits(c):
                    continue
                o = ord_of[c[0]]
                d = min((abs(o - q) for q in chosen_ord), default=n_cjk)
                if best is None or d > best[0]:
                    best = (d, c)
            if best is None:
                break
            take(best[1])
    return sorted(chosen, key=lambda c: c[0])


# 引号/书名号/括号内的片段不做自动涂改。**保守保护**：没有分词与实体识别，不可能覆盖
# 全部专有名词，这层只降低误伤（如「《未来简史》」）。未闭合的左括号不产生保护区间
# （宁可少保护，也不要静默吃掉一大段正文的涂改机会）。
_ZH_BRACKETS = (("《", "》"), ("〈", "〉"), ("「", "」"), ("『", "』"),
                ("“", "”"), ("‘", "’"), ("（", "）"), ("(", ")"),
                ("【", "】"), ("[", "]"))


def _zh_protected_spans(text: str) -> list[tuple[int, int]]:
    """成对引号/书名号/括号覆盖的区间（含括号本身），支持同类括号嵌套。

    按同类括号的**嵌套深度**配对：`（说明（附注）未来简史）` 整段都受保护，不会像朴素配对
    （外层左括号配内层第一个右括号）那样只保护到内层右括号、把后半段漏在外面。
    未闭合的左括号不产生区间。
    """
    spans = []
    for o, c in _ZH_BRACKETS:
        depth, start = 0, 0
        for i, ch in enumerate(text):
            if ch == o:
                if depth == 0:
                    start = i
                depth += 1
            elif ch == c and depth:
                depth -= 1
                if depth == 0:
                    spans.append((start, i + 1))
    return spans


def _zh_ctx_ok(text: str, k: int, ctx: str) -> bool:
    """上下文词紧邻 ASCII 数字/小数点时跳过（「30海拔」「海拔500米」这类不该被改）。"""
    for p in (k - 1, k + len(ctx)):
        if 0 <= p < len(text) and text[p].isascii() and (text[p].isdigit() or text[p] == "."):
            return False
    return True


def zh_supplement(text: str, pool_items, count: int, font, tpl, seed: int):
    """中文通用涂改：词池没凑够时，从近形/近音字表补差额（返回带绝对位置的条目）。

    只按上下文词枚举候选 → 过引号/数字邻接保护 → 按该处实际字号做字宽/字形校验 →
    确定性分散选择（避让词池已涂改的目标、不重复用字）。不读全局状态、不消耗主流程的
    随机数流。凑不够就少给，不硬凑。返回 (正确字, 1, 错字, 1, False, 位置)。
    """
    need = count - len(pool_items)
    if need <= 0:
        return []
    taken = []                          # 词池短语完整区间：候选一律不落进来（保守保护）
    have_pos, have_char = [], set()     # 词池**实际涂改目标**：新补充要避让间距、不重复用字
    for entry in pool_items:
        phrase, idx = entry[0], entry[1]
        p = text.find(phrase)
        if p < 0:
            continue
        taken.append((p, p + len(phrase)))
        t = p + idx - 1
        if 0 <= t < len(text):
            have_pos.append(t)
            have_char.add(text[t])
    prot = _zh_protected_spans(text)
    cands: list[tuple] = []
    seen: set[int] = set()
    for ti, (correct, wrong, ctxs) in enumerate(ZH_CHAR_CONFUSIONS):
        for ci, ctx in enumerate(ctxs):
            start = 0
            while True:                 # 该上下文词的全部出现位置都作为候选
                k = text.find(ctx, start)
                if k < 0:
                    break
                start = k + 1
                p = k + ctx.index(correct)
                if p in seen or text[p] != correct:
                    continue
                if any(a <= p < b for a, b in taken):
                    continue
                if any(k < y and x < k + len(ctx) for x, y in prot):
                    continue
                if not _zh_ctx_ok(text, k, ctx):
                    continue
                seen.add(p)
                cands.append((p, correct, wrong, ti, ci))
    if not cands:
        return []
    sizes = zh_char_sizes(text, tpl, seed)
    ok = [c for c in cands
          if zh_swap_ok(font, sizes.get(c[0], font.size), c[1], c[2])]
    picked = _zh_disperse(ok, text, count, need, have_pos, have_char)
    return [(c, 1, w, 1, False, p) for p, c, w, _ti, _ci in picked]


def apply_miswrites(text: str, items):
    """两阶段把错写写进正文；返回新正文和涂改点 (错处之前的前缀, 前缀+错写, 正确原文)。

    条目 (短语, 第几个字(1起), 错写[, 跨度][, 词界匹配][, 原文位置])：词内"跨度"个字符被
    替换为"错写"——单字母（跨度1）、字母换位（跨度2）、整词错写（跨度=词长）同一条路径。
    阶段一在**原文**上统一定位所有错处（避免后续条目命中前面条目刚改出的文本造成
    互相抵消；单词级按词界匹配）；重叠的错处跳过后一处。阶段二按位置替换，
    涂改点前缀取**最终正文**中的等价位置，供渲染阶段精确定位。

    第 6 项是生成器选定的原文绝对位置（零基）：同一个字在正文里出现多次时，只有它能
    让错处落在后文（否则 text.find 一律命中首次出现，涂改点会全挤在前几页）。
    """
    # 阶段一：原文上统一定位
    located: list[list] = []
    for entry in items:
        phrase, idx, wrong = entry[0], entry[1], entry[2]
        span = entry[3] if len(entry) > 3 else len(wrong)
        boundary = entry[4] if len(entry) > 4 else False
        # 用「有没有第 6 项」区分，不能拿 None 当哨兵：显式传 None 也属于"提供了位置"，
        # 否则会退回首次匹配，破坏"带第 6 项时绝不退回"的约定
        has_fixed = len(entry) > 5
        fixed = entry[5] if has_fixed else None
        if has_fixed and type(fixed) is not int:
            print(f"!! 涂改点位置类型错误：「{phrase}」@ {fixed!r}（须为整数），跳过")
            continue
        if not has_fixed:
            pos = _find_word(text, phrase) if boundary else text.find(phrase)
        elif not (0 <= fixed <= len(text) - len(phrase)) \
                or text[fixed:fixed + len(phrase)] != phrase:
            # 只认这个位置，绝不退回首次匹配（退回会静默改变涂改点分布）
            print(f"!! 涂改点位置失效：「{phrase}」@ {fixed}（正文已变），跳过")
            continue
        else:
            pos = fixed
        if pos < 0:
            print(f"!! 找不到错字目标：「{phrase}」（该短语不在正文中）")
            continue
        ci = pos + idx - 1
        correct = text[ci:ci + span]
        if wrong == correct:
            print(f"!! 涂改点无效：「{phrase}」错写与正确写法相同（{wrong}），跳过")
            continue
        located.append([ci, span, wrong, correct])

    located.sort(key=lambda x: x[0])
    kept: list[list] = []
    for it in located:
        if kept and it[0] < kept[-1][0] + kept[-1][1]:
            print(f"!! 涂改点重叠：「{it[3]}」与前一处在文本上重叠，跳过")
            continue
        kept.append(it)

    # 阶段二：按位置替换（自后向前，变长替换不影响前面的位置）
    for ci, span, wrong, _ in sorted(kept, key=lambda x: -x[0]):
        text = text[:ci] + wrong + text[ci + span:]

    spots = []
    delta = 0
    for ci, span, wrong, correct in sorted(kept, key=lambda x: x[0]):
        fci = ci + delta
        spots.append((fci, len(wrong), correct, wrong))
        delta += len(wrong) - span
    return text, spots


# ==================== 纸张：放大 / 横线自动量测 ====================
def upscale_paper(im: Image.Image) -> Image.Image:
    """纸张 2× 放大 + 轻微模糊（横线更柔）。"""
    im = im.resize((im.width * PU, im.height * PU), Image.LANCZOS)
    return im.filter(ImageFilter.GaussianBlur(PAPER_BLUR))


def detect_rules(paper_native: Image.Image) -> list[int] | None:
    """自动量测书写横线（原图像素坐标）：行均亮局部极小值 → 去掉页眉/页脚 → 取等距最长段。"""
    a = np.asarray(paper_native.convert("L"), dtype=np.float32)
    H, W = a.shape
    row = a[:, 60:W - 40].mean(axis=1)
    cands = []
    for y in range(2, H - 2):
        if (row[y] == row[max(0, y - 3):y + 4].min()
                and row[y] < row[y - 1] and row[y] <= row[y + 1] and row[y] < 245):
            cands.append(y)
    merged: list[list[int]] = []
    for y in cands:
        if merged and y - merged[-1][-1] <= 8:
            merged[-1].append(y)
        else:
            merged.append([y])
    ys = [int(round(sum(g) / len(g))) for g in merged]
    ys = [y for y in ys if 0.09 * H <= y <= 0.965 * H]
    if len(ys) < 6:
        return None
    d = np.diff(ys)
    med = float(np.median(d))
    best: list[int] = []
    cur = [ys[0]]
    for i, dd in enumerate(d):  # 取间距接近中位数的最长连续段
        if med * 0.6 <= dd <= med * 1.4:
            cur.append(ys[i + 1])
        else:
            if len(cur) > len(best):
                best = cur
            cur = [ys[i + 1]]
    if len(cur) > len(best):
        best = cur
    return best if len(best) >= 6 else None


def _writing_lines(a: np.ndarray) -> list[float] | None:
    """在灰度数组 a 上量测书写横线的 y（页眉两条框线已剔除）。

    去趋势用**按实际重叠数归一化**的移动平均：零填充的卷积会让画面底部的趋势被低估、
    注入 +10~+20 的正偏置，恰好吃掉最后一条横线（实测微信原图因此少一条）。书写区按
    0.105H~0.975H 界定——页眉框线在 0.083~0.097H、首条书写线在 0.119~0.135H、末条在
    0.923~0.966H，两端各留 20px 以上余量。允许个别中间线漏检（对照基准时按跨距定位，
    见 normalize_paper），不足 20 条则返回 None。
    """
    H, W = a.shape
    row = a[:, int(0.10 * W):int(0.90 * W)].mean(axis=1)
    win = max(3, int(round(0.10 * H)) | 1)
    ones = np.ones(win)
    d = row - np.convolve(row, ones, "same") / np.convolve(np.ones(H), ones, "same")
    cands = [y for y in range(1, H - 1)
             if d[y] < -1.5 and d[y] == d[max(0, y - 3):y + 4].min()]
    groups: list[list[int]] = []
    for y in cands:
        if groups and y - groups[-1][-1] <= 8:
            groups[-1].append(y)
        else:
            groups.append([y])
    ys = [float(sum(g)) / len(g) for g in groups if 0.105 * H <= g[0] <= 0.975 * H]
    if len(ys) < 20:
        return None
    pitch = float(np.median(np.diff(ys)))
    keep = [ys[0]]
    for y in ys[1:]:
        if y - keep[-1] >= 0.5 * pitch:
            keep.append(y)
    return keep if len(keep) >= 20 else None


def resolve_rules(paper_native: Image.Image) -> list[int] | None:
    """单张纸（显式 --paper / 池里只剩 1 张）的量测：detect_rules + 稳健量测交叉校验。

    detect_rules 对白底基准纸足够准，但对实拍照片会返回一串伪线（实测 7~18 条、间距
    16~25px，而真实是 25 条、间距 92~100px），且返回值非 None 所以不会打印"量测失败"，
    只会在后面表现为"行数超过横线条数"这种误导性提示。两条判据拦掉伪线：①跨度须覆盖
    半页以上（伪线只集中在局部）；②与 _writing_lines 的条数/间距须一致。基准纸实测
    detect_rules 与 _writing_lines 完全相同，故走原路径、逐像素不变。
    """
    r = detect_rules(paper_native)
    wl = _writing_lines(np.asarray(paper_native.convert("L"), dtype=np.float32))
    if r and len(r) >= 10 and (r[-1] - r[0]) >= 0.5 * paper_native.height:
        if wl is None or len(wl) < 2:
            return r
        pw = float(np.median(np.diff(wl)))
        if abs(len(r) - len(wl)) <= 2 and pw > 0 \
                and abs((r[-1] - r[0]) / (len(r) - 1) / pw - 1.0) <= 0.05:
            return r
    if wl:
        pr = (r[-1] - r[0]) / (len(r) - 1) if r and len(r) > 1 else float("nan")
        print(f"[2] detect_rules 结果不可信（{len(r) if r else 0} 条/间距 {pr:.1f}px），"
              f"改用稳健量测（{len(wl)} 条/间距 {float(np.median(np.diff(wl))):.1f}px）")
        return [int(round(v)) for v in wl]
    return None


def _locate_lines(g: np.ndarray, lines: list[float], half: int, xstep: int):
    """逐线在多个 x 处定位，返回 (各线在 x=0.5W 处的位置, 倾斜 dy/dx)。

    判据是"该列 ±half 邻域的中位数 − 像素值"而不是原始灰度：照片自带的明暗渐变（可达
    几十级）远大于线本身的暗度，直接用 argmin 会被渐变拽到窗口边缘。多列最小二乘也比
    单列 argmin 稳得多——实测单列定位有 ±5px 抖动，多点拟合后 <2px。
    """
    H, W = g.shape
    xs = np.arange(int(0.08 * W), int(0.92 * W), xstep)
    ys = np.empty((len(lines), len(xs)))
    for i, y_nom in enumerate(lines):
        y0, y1 = max(0, int(y_nom) - half), min(H, int(y_nom) + half + 1)
        for j, x in enumerate(xs):
            seg = g[y0:y1, x]
            ys[i, j] = y0 + int(np.argmax(np.median(seg) - seg))
    dx = xs - W / 2.0
    slopes = [float((dx * (row - row.mean())).sum() / (dx * dx).sum()) for row in ys]
    return ys.mean(axis=1), float(np.median(slopes))


def normalize_paper(im: Image.Image, canon: np.ndarray, size: tuple[int, int],
                    tag: str) -> Image.Image:
    """把照片归一化到基准纸几何：纵向仿射对齐 + 剪切拉平 + 横向等比缩放到基准宽。

    横向不做任何处理——实测七张纸的横线左右起止位置本就一致（离散约 2%），无需裁切或
    拉伸，照片零畸变。纵向要处理两件事：①首条横线位置最多差 0.42 个行距（仿射）；
    ②实拍照片的横线自带 0.6~1.2° 倾斜，页边处偏离标称位置最多约 30px，不拉平会顶到
    measure_rules 的搜索窗边界（剪切）。已对齐（k≈1、b≈0、s≈0、尺寸相同）时原样返回，
    保证基准纸逐像素不动。
    """
    tw, th = size
    g = np.asarray(im.convert("L"), dtype=np.float32)
    lines = _writing_lines(g)
    if lines is None or len(lines) < 2:
        print(f"!! 纸张「{tag}」横线量测失败：直接缩放到基准尺寸使用（该页文字可能不贴线）")
        return im.resize((tw, th), Image.LANCZOS)
    n = len(canon) - 1
    src, s = _locate_lines(g, lines, max(8, int(0.45 * (lines[-1] - lines[0]) / n)),
                           max(6, im.width // 240))
    if len(src) < 2 or src[-1] <= src[0]:
        print(f"!! 纸张「{tag}」横线量测退化：直接缩放到基准尺寸使用（该页文字可能不贴线）")
        return im.resize((tw, th), Image.LANCZOS)
    idx = np.clip(np.rint((src - src[0]) * n / (src[-1] - src[0])).astype(int), 0, n)
    k, b = np.polyfit(src, canon[idx], 1)
    if abs(k) < 1e-6:
        print(f"!! 纸张「{tag}」纵向缩放异常：直接缩放到基准尺寸使用（该页文字可能不贴线）")
        return im.resize((tw, th), Image.LANCZOS)
    resid = float(np.abs(canon[idx] - (k * src + b)).max())
    if abs(k - 1.0) < 1e-4 and abs(b) < 1e-3 and abs(s) < 1e-5 and im.size == (tw, th):
        return im
    # 条数一致性兜底：漏检/多检首末线时按跨距映射会把整页错一个比例，而残差仍然很小
    # （静默错位）。间距比 = k·源图行距中位数 / 基准行距均值：正常 0.992~0.997，
    # 少检一条线约 1.04~1.06，超出 2.5% 就当量测失败处理。
    if len(src) >= 2:
        ratio = float(k * np.median(np.diff(src)) / np.mean(np.diff(canon)))
        if abs(ratio - 1.0) > 0.025:
            print(f"!! 纸张「{tag}」横线量测可疑（间距比 {ratio:.3f}，疑漏检/多检横线）："
                  f"直接缩放到基准尺寸使用（该页文字可能不贴线）")
            return im.resize((tw, th), Image.LANCZOS)
    bad = "，残差偏大" if resid > 0.15 * float(np.mean(np.diff(canon))) else ""
    print(f"[2] 纸张 {tag}：纵向对齐 ×{k:.4f} {b:+.1f}px、拉平 {s * 1000:+.1f}‰"
          f"（残差 {resid:.1f}px{bad}）")
    a = np.asarray(im.convert("RGB").resize((tw, im.height), Image.LANCZOS), dtype=np.float32)
    H0 = a.shape[0]
    X = np.arange(tw, dtype=np.float64)[None, :] * im.width / tw   # 输出列对应的源 x
    Y = (np.arange(th, dtype=np.float64)[:, None] - b) / k + s * (X - im.width / 2)
    Y = np.clip(Y, 0.0, H0 - 1)
    y0 = np.floor(Y).astype(np.int32)
    y1 = np.minimum(y0 + 1, H0 - 1)
    t = (Y - y0).astype(np.float32)[..., None]
    cols = np.broadcast_to(np.arange(tw, dtype=np.int32)[None, :], y0.shape)
    out = a[y0, cols] * (1 - t) + a[y1, cols] * t
    return Image.fromarray(np.rint(out).astype(np.uint8))


def pick_paper_order(n_pool: int, prefix: str, need: int, seed: int = SEED) -> list[int]:
    """按文档名洗牌决定每页用哪张纸：同一文档每次生成一致，不同文档顺序不同。"""
    s = seed ^ int.from_bytes(hashlib.md5(prefix.encode("utf-8")).digest()[:8], "big")
    order = list(range(n_pool))
    random.Random(s).shuffle(order)
    return [order[i % n_pool] for i in range(need)]


def derive_layout(pitch_native: float):
    """按横线间距推导字号/行距/抬升/字距（比例来自验收效果）。"""
    p = pitch_native * PU
    fs = round(p * FS_FRAC)
    lp = round(p)
    lift = max(2, round(fs * LIFT_FRAC))
    ws = -round(fs * WS_FRAC)
    return fs, lp, lift, ws


def measure_rules(paper: Image.Image, cfg: RenderConfig):
    """返回 (xs, cur)：cur[i,j]=第 i 条横线在 xs[j] 处的 y（2× 坐标）。

    有效性判据分两档：白底基准纸（背景 ≥246）沿用固定阈值 col<246；非白底照片
    （背景 186~207）改用"列中位数 − 像素 ≥ RULE_MIN_CONTRAST"的对比度判据——固定阈值
    在池照片上永远不触发，横线印刷末端之后的列会取到噪声，导致满行末字被纵向撕裂。
    """
    g = np.asarray(paper.convert("L"), dtype=np.float32)
    H, W = g.shape
    # 采样列按页宽相对基准纸等比缩放（基准尺寸下与旧版完全相同）；不直接去掉上限，
    # 否则会改变 mean_i、进而改变已验收的贴线效果
    xs = np.arange(round(140 * W / REF_W2), min(round(2470 * W / REF_W2), W - 8), 8)
    half = max(30, round(0.45 * cfg.line_pitch))  # 照片横线有 0.6–1.2° 倾斜，窗口须覆盖页边偏移
    bg = float(np.median(g))                      # 整张纸背景：白底纸走固定阈值，照片走对比度判据
    cur = np.zeros((len(cfg.rules2), len(xs)), dtype=np.float32)
    for i, r2 in enumerate(cfg.rules2):
        w0, w1 = max(0, r2 - half), min(H, r2 + half + 1)
        band = g[w0:w1, xs]                       # 一次切片整条横线带（向量化替代内层循环）
        ks = np.argmin(band, axis=0)
        mins = band[ks, np.arange(len(xs))]
        if bg >= 246:
            ok = mins < 246
        else:
            ok = (mins < 246) & ((np.median(band, axis=0) - mins) >= RULE_MIN_CONTRAST)
        cur[i] = np.where(ok, w0 + ks, np.nan)
        good = ~np.isnan(cur[i])
        if good.sum() >= 4:
            cur[i] = np.interp(np.arange(len(xs)), np.where(good)[0], cur[i][good])
        else:
            cur[i][:] = r2
        if len(xs) >= 3:                          # 对称 3 点中值滤波（不原地覆盖左邻）
            cur[i, 1:-1] = np.median(
                np.stack((cur[i, :-2], cur[i, 1:-1], cur[i, 2:]), axis=0), axis=0
            )
    return xs, cur


# ==================== handright：模板 / 草稿层 / 行段 ====================
def make_template(bg: Image.Image, font: ImageFont.FreeTypeFont, cfg: RenderConfig) -> Template:
    ascent = font.getmetrics()[0]
    top_margin = (cfg.rules2[0] - cfg.lift - ascent) - cfg.line_pitch + cfg.font_size
    return Template(
        background=bg, font=font, line_spacing=cfg.line_pitch, fill=INK,
        left_margin=cfg.left, top_margin=top_margin, right_margin=cfg.right,
        bottom_margin=cfg.bottom, word_spacing=cfg.word_spacing, **cfg.sigmas,
    )


def draft_pages(text: str, tpl: Template, seed: int = SEED):
    """返回 handright._core._draft 产出的 Page 对象列表（复用给 _Renderer，避免二次排版）。"""
    try:
        from handright._core import _draft
    except ImportError as exc:
        raise RuntimeError("需要 handright==8.2.0（缺少私有接口 handright._core._draft）") from exc

    return list(_draft(text, (tpl,), seed=seed))


def _band_baseline(mask: np.ndarray, s: int, e: int) -> int:
    """行段基线估计：各列墨迹底部行号的平滑众数（多数字母坐在基线上，下伸字母是少数）。"""
    seg = mask[s:e + 1]
    has = seg.any(axis=0)
    if has.sum() < 5:
        return e
    bottoms = (seg.shape[0] - 1) - seg[::-1].argmax(axis=0)
    hist = np.bincount(bottoms[has], minlength=seg.shape[0]).astype(np.float64)
    hist = np.convolve(hist, np.ones(5), mode="same")
    return s + int(np.argmax(hist))


def text_bands(draft: Image.Image, cfg: RenderConfig, baseline: bool = False) -> list[int]:
    """墨迹行段锚点；段间空行用行距推算虚拟锚点。

    baseline=False：锚点=行墨迹底边（中文——字形基本无下伸，底边≈基线）；
    baseline=True： 锚点≈基线（英文——下伸字母 g/y/p 不参与锚点，字母底坐在线上）。
    """
    a = np.asarray(draft.convert("L"))
    mask = a > 128
    ink = mask.sum(axis=1) > 1
    ys = np.where(ink)[0]
    if len(ys) == 0:
        return []
    bands = []
    start = prev = int(ys[0])
    for y in ys[1:]:
        y = int(y)
        if y - prev > 6:
            bands.append((start, prev))
            start = y
        prev = y
    bands.append((start, prev))
    bands = [(s, e) for s, e in bands if e - s >= 5]
    anchors: list[int] = []
    for s, e in bands:
        anchor = _band_baseline(mask, s, e) if baseline else e
        if not anchors:
            # 页首存在空行时，handright 从第 2+ 行起绘，前置补齐虚拟锚点避免整页上移
            lead = max(0, round((anchor - (cfg.rules2[0] - cfg.lift)) / cfg.line_pitch))
            for k in range(lead, 0, -1):
                anchors.append(anchor - k * cfg.line_pitch)
        else:
            # 统一用 anchor 算行间距，避免英文模式 e（下伸底边）与基线混算误插空行
            for _ in range(max(0, round((anchor - anchors[-1]) / cfg.line_pitch) - 1)):
                anchors.append(anchors[-1] + cfg.line_pitch)
        anchors.append(anchor)
    return anchors


# ==================== 墨迹层：反解 / 贴线变形 / 模糊梯度 ====================
def ink_alpha(page: Image.Image) -> np.ndarray:
    """从白底页反解墨迹 alpha（0..1）。自动选取与白底对比度最大的通道（避免改红墨时除零），
    默认黑墨 (15,15,15) 取通道 0，与旧实现位级一致。"""
    ch = min(range(3), key=lambda c: INK[c])
    denom = 255.0 - INK[ch]
    if denom <= 0:
        return np.zeros((page.height, page.width), dtype=np.float32)
    d = (255.0 - np.asarray(page, dtype=np.float32)[..., ch]) / denom
    return np.clip(((d + d) + d) / 3.0, 0.0, 1.0).astype(np.float32)


def target_lines(cur, xs, n: int, W: int, rng, cfg: RenderConfig):
    """每行目标线：跟随横线弧度的 line_follow 部分 + 每行小幅随机偏移（松弛感）。

    line_follow=1（默认）时整行底边与实测横线曲线只差一个逐行常量 eps——即完全顺应
    横线的起伏波动；<1 时按比例留下未跟随的起伏。"""
    cols = np.arange(W)
    out = np.zeros((n, W), dtype=np.float32)
    pitch = float(np.mean(np.diff(cfg.rules2)))
    for i in range(n):
        if i < cur.shape[0]:
            yline = np.interp(cols, xs, cur[i])
        else:  # 兜底：超出横线数时按行距外推
            yline = np.interp(cols, xs, cur[-1]) + (i - cur.shape[0] + 1) * pitch
        mean_i = float(yline.mean())
        yline = mean_i + cfg.line_follow * (yline - mean_i)
        eps = max(-2 * cfg.line_jitter, min(2 * cfg.line_jitter, rng.gauss(0, cfg.line_jitter)))
        out[i] = yline - cfg.lift + eps
    return out


def warp_to_rules(alpha: np.ndarray, anchors, targets: np.ndarray) -> np.ndarray:
    """逐列纵向平移：第 i 行墨迹底边对齐 targets[i]，行间线性过渡。"""
    H, W = alpha.shape
    n = min(len(anchors), targets.shape[0])
    if n == 0:
        return alpha
    A = np.asarray(anchors[:n], dtype=np.float64)
    A = np.clip(np.maximum.accumulate(A), 0, H - 1)  # 单调化+收边：防越界/乱序锚点崩页或脏像素
    D = targets[:n] - A[:, None]
    S = np.empty((H, W), dtype=np.float32)
    r0 = int(A[0])
    S[:r0 + 1] = D[0]
    for i in range(n - 1):
        ra, rb = int(A[i]), int(A[i + 1])
        if rb <= ra:
            continue
        t = ((np.arange(ra, rb, dtype=np.float32) - A[i]) / (A[i + 1] - A[i]))[:, None]
        S[ra:rb] = D[i][None, :] * (1 - t) + D[i + 1][None, :] * t
    S[int(A[-1]):] = D[-1]
    rows = np.arange(H, dtype=np.float32)
    src = np.clip(np.rint(rows[:, None] - S), 0, H - 1).astype(np.int32)
    return np.take_along_axis(alpha, src, axis=0)


def sample_left_offsets(n: int, rng, amp: int) -> np.ndarray | None:
    """确定性预采样每行左端偏移（第 1 行固定为 0），便于多线程渲染时保持严格可复现。"""
    if rng is None or amp <= 0 or n < 2:
        return None
    return np.array([0.0] + [rng.uniform(-amp, amp) for _ in range(n - 1)], dtype=np.float64)


def jitter_left_edges(alpha: np.ndarray, line_y, offs: np.ndarray | None,
                      font_size: int, pin_boxes=()) -> np.ndarray:
    """中文专用：每行整体水平偏移 ±amp，打散过于笔直的左边缘。

    在 warp_to_rules 之前（行仍是严格水平时）施加，避免纸张曲率下沉导致字底被邻行偏移
    错切；分界点落在上一行墨迹底下方 8px，行间用窄核平滑过渡。第 1 行偏移固定为 0。

    pin_boxes：含涂改补写字的 (行号, 字格 box)。在补写字所在的局部列区间内，从上一行
    底向下找「第一段无墨空隙」（即补写字正上方的空隙）硬切，把本行偏移向上延伸覆盖
    补写字，避免被整宽投影或补写字下方的空隙误导而拦腰错切。
    """
    H, W = alpha.shape
    n = len(line_y)
    if offs is None or n < 2:
        return alpha
    yy = np.arange(H, dtype=np.float64)
    ly = np.asarray(line_y, dtype=np.float64)
    idx = np.searchsorted(ly[:-1] + 8.0, yy)
    shift = offs[idx]
    k = np.ones(11) / 11.0                      # 只在行间跳变处起作用的窄核
    shift = np.convolve(shift, k, mode="same")
    if pin_boxes:
        by_row: dict[int, list[tuple[int, int]]] = {}
        for row_i, box in pin_boxes:
            if 1 <= row_i < n:
                by_row.setdefault(int(row_i), []).append((int(box[0]), int(box[2])))
        for i in sorted(by_row):
            top = max(0, int(ly[i - 1]))
            bot = min(H - 1, int(ly[i] - 0.5 * font_size))
            if bot - top < 3:
                continue
            # 局部列带：覆盖本行所有补写字，不受页宽其他位置高字/低字干扰
            x_min = max(0, min(b[0] for b in by_row[i]) - 40)
            x_max = min(W, max(b[1] for b in by_row[i]) + 40)
            local_ink = (alpha[top:bot + 1, x_min:x_max] > 0.1).any(axis=1)
            empty = ~local_ink
            # 优先取紧贴上一行底下方（补写字上方）的第一段连续空隙（>=3px）
            gap_start, gap_len = None, 0
            cur = None
            for j, e in enumerate(empty):
                if e and cur is None:
                    cur = j
                elif not e and cur is not None:
                    if j - cur >= 3:
                        gap_start, gap_len = cur, j - cur
                        break
                    cur = None
            if gap_start is None and cur is not None and len(empty) - cur >= 3:
                gap_start, gap_len = cur, len(empty) - cur
            if gap_start is None:
                continue
            b = top + gap_start + gap_len // 2
            end_y = min(H, int(ly[i]) + 1)
            shift[int(np.ceil(b)):end_y] = offs[i]
    xx = np.arange(W, dtype=np.float64)[None, :]
    sx = np.clip(np.rint(xx - shift[:, None]), 0, W - 1).astype(np.int32)
    return np.take_along_axis(alpha, sx, axis=1)


def render_text_layer(page: Image.Image, anchors, targets: np.ndarray, W: int, H: int,
                      cfg: RenderConfig, left_offs: np.ndarray | None = None,
                      pin_boxes=()) -> Image.Image:
    alpha = ink_alpha(page)
    # 先在严格水平的行上做左端参差（零曲率错切），再逐列贴合实测横线曲线
    if left_offs is not None:
        alpha = jitter_left_edges(alpha, anchors, left_offs, cfg.font_size, pin_boxes)
    warped = warp_to_rules(alpha, anchors, targets)
    rgba = np.empty((H, W, 4), dtype=np.uint8)
    rgba[..., 0], rgba[..., 1], rgba[..., 2] = INK
    rgba[..., 3] = np.rint(warped * 255).astype(np.uint8)
    return Image.fromarray(rgba, "RGBA")


def blur_layer_gradient(layer: Image.Image) -> Image.Image:
    """墨迹模糊沿页高平滑过渡：上下两端 TEXT_BLUR_EDGE，中部 TEXT_BLUR_MID。

    只模糊 alpha 通道（RGB 恒为 INK、模糊后被丢弃），结果与原 RGBA 四通道
    模糊逐值一致，耗时约一半。"""
    ch = layer.getchannel("A")
    lo = np.asarray(ch.filter(ImageFilter.GaussianBlur(TEXT_BLUR_MID)), dtype=np.float32)
    hi = np.asarray(ch.filter(ImageFilter.GaussianBlur(TEXT_BLUR_EDGE)), dtype=np.float32)
    H, W = lo.shape
    yy = np.arange(H, dtype=np.float32)
    d = np.abs(yy - (H - 1) / 2) / ((H - 1) / 2)
    u = np.clip((d - 0.30) / 0.45, 0.0, 1.0)
    w = (u * u * (3 - 2 * u))[:, None]
    mix = lo * (1 - w) + hi * w
    rgba = np.empty((H, W, 4), dtype=np.uint8)
    rgba[..., 0], rgba[..., 1], rgba[..., 2] = INK
    rgba[..., 3] = np.rint(mix).astype(np.uint8)
    return Image.fromarray(rgba, "RGBA")


def add_page_noise(im: Image.Image, sigma: float, seed: int) -> Image.Image:
    """确定性整页细噪点（同种子逐像素完全可复现，多线程下与页序无关）。"""
    if sigma <= 0:
        return im
    a = np.asarray(im, dtype=np.int16)
    noise = np.rint(np.random.default_rng(seed).normal(0.0, sigma, size=a.shape[:2])).astype(np.int16)
    return Image.fromarray(np.clip(a + noise[..., None], 0, 255).astype(np.uint8))


# ==================== 每页几何抖动：裁边 / 弯曲 / 倾斜 ====================
def bend_page(im: Image.Image, ax: float, ay: float) -> Image.Image:
    """纸面平缓弯曲：中部先横向鼓出 ax、再纵向鼓出 ay（正负=方向）。"""
    a = np.asarray(im, dtype=np.uint8)
    H, W = a.shape[:2]
    yy = np.arange(H, dtype=np.float32)[:, None]
    xx = np.arange(W, dtype=np.float32)[None, :]
    dx = ax * np.sin(np.pi * yy / H)
    dy = ay * np.sin(np.pi * xx / W)
    sx = np.clip(np.rint(xx - dx), 0, W - 1).astype(np.int32)
    sy = np.clip(np.rint(yy - dy), 0, H - 1).astype(np.int32)
    idx = (sy * W + sx).ravel()
    out = a.reshape(-1, 3)[idx].reshape(H, W, 3)
    return Image.fromarray(out)


def sample_page_geometry(W: int, H: int, rnd: random.Random) -> tuple:
    """预采样单页几何参数（裁边盒 / 弯曲 / 倾斜），保证多线程渲染与单线程逐值一致。"""
    crop_box = None
    if rnd.random() < CROP_PROB:
        box = [0, 0, W, H]
        for e in rnd.sample(["左", "右", "上", "下"], k=rnd.choice([1, 1, 2])):
            amt = rnd.randint(*CROP_PX)
            if e == "左":
                box[0] += amt
            elif e == "右":
                box[2] -= amt
            elif e == "上":
                box[1] += amt
            else:
                box[3] -= amt
        crop_box = tuple(box)
    bend = None
    if rnd.random() < BEND_PROB:
        ax = rnd.uniform(*BEND_X) * rnd.choice([-1, 1])
        ay = rnd.uniform(*BEND_Y) * rnd.choice([-1, 1])
        bend = (ax, ay)
    tilt = None
    if rnd.random() < TILT_PROB:
        tilt = rnd.uniform(*TILT_RANGE) * rnd.choice([-1, 1])
    return crop_box, bend, tilt


def apply_page_geometry(im: Image.Image, params: tuple) -> Image.Image:
    """应用预采样的几何小变化：裁边（拉伸回原尺寸）→ 平缓弯曲 → 轻微倾斜。"""
    W, H = im.size
    crop_box, bend, tilt = params
    if crop_box is not None:
        im = im.crop(crop_box).resize((W, H), Image.LANCZOS)
    if bend is not None:
        im = bend_page(im, bend[0], bend[1])
    if tilt is not None:
        im = im.rotate(tilt, resample=Image.BICUBIC, expand=False, fillcolor=(252, 252, 252))
    return im


def page_geometry(im: Image.Image, rnd: random.Random) -> Image.Image:
    """单页几何小变化便捷入口。"""
    return apply_page_geometry(im, sample_page_geometry(*im.size, rnd))


# ==================== 涂改：单遍精确布局定位 / 划线+旁注 ====================
def locate_spots(text: str, spots: list[tuple[int, int, str, str]],
                 tpl: Template, cfg: RenderConfig) -> dict[int, list[tuple[tuple[int, int, int, int], str]]]:
    """单遍重放 handright==8.2.0 布局算法，直接算出全部涂改点的页号与精确字格。

    相比逐点两次渲染全前缀草稿图（O(M×P)），单遍纯坐标重放耗时 <0.05s，且用局部 1-bit
    小画布测算墨迹外接框，与草稿层像素级一致；可准确检出跨页/跨行与无墨迹情况。
    """
    if not spots:
        return {}
    try:
        from handright._core import Feature, _check_template
        from handright._util import Page, gauss
    except ImportError as exc:
        raise RuntimeError("需要 handright==8.2.0（缺少内部布局接口）") from exc

    norm_text = text.replace("\r\n", "\n").replace("\r", "\n")
    # 校验模板与 handright 一致
    width, height = tpl.get_size()
    _check_template(Page("1", (width, height), 0, 0), tpl)

    # 建字符索引 → 所属涂改点序号的查找表（spots 互不重叠）
    char_to_spot: dict[int, int] = {}
    for si, (fci, wlen, _corr, _wrong) in enumerate(spots):
        for idx in range(fci, fci + wlen):
            char_to_spot[idx] = si
    max_target = max(char_to_spot)

    top_margin = tpl.get_top_margin()
    bottom_margin = tpl.get_bottom_margin()
    left_margin = tpl.get_left_margin()
    right_margin = tpl.get_right_margin()
    line_spacing = tpl.get_line_spacing()
    base_font = tpl.get_font()
    font_size = base_font.size
    ls_sigma = tpl.get_line_spacing_sigma()
    fs_sigma = tpl.get_font_size_sigma()
    ws_base = tpl.get_word_spacing()
    ws_sigma = tpl.get_word_spacing_sigma()
    start_chars = tpl.get_start_chars()
    end_chars = tpl.get_end_chars()
    is_grid = Feature.GRID_LAYOUT in tpl.get_features()

    font_cache: dict[int, ImageFont.FreeTypeFont] = {font_size: base_font}
    bbox_w_cache: dict[tuple[int, str], int] = {}
    rand = random.Random(x=cfg.seed)

    records: dict[int, list[tuple[int, int, tuple[int, int], ImageFont.FreeTypeFont, str]]] = {}
    start = 0
    page_idx = 0
    n_text = len(norm_text)
    while start < n_text and start <= max_target:
        y = top_margin + line_spacing - font_size
        while y <= height - bottom_margin - font_size and start < n_text and start <= max_target:
            x = left_margin
            while True:
                ch = norm_text[start]
                if ch == "\n":
                    start += 1
                    if start == n_text or start > max_target:
                        break
                    break
                if x > width - right_margin - 2 * font_size and ch in start_chars:
                    break
                if x > width - right_margin - font_size and ch not in end_chars:
                    break
                if is_grid:
                    xy = (round(gauss(rand, x, ws_sigma)), round(gauss(rand, y, ls_sigma)))
                else:
                    xy = (round(x), round(gauss(rand, y, ls_sigma)))
                actual_fs = max(round(gauss(rand, font_size, fs_sigma)), 0)
                f = font_cache.get(actual_fs)
                if f is None:
                    f = base_font.font_variant(size=actual_fs)
                    font_cache[actual_fs] = f
                key = (actual_fs, ch)
                offset = bbox_w_cache.get(key)
                if offset is None:
                    bb = f.getbbox(ch)
                    offset = (bb[2] - bb[0]) if bb else 0
                    bbox_w_cache[key] = offset
                if start in char_to_spot:
                    records.setdefault(char_to_spot[start], []).append((page_idx, y, xy, f, ch))
                if is_grid:
                    x += ws_base + font_size
                else:
                    x += gauss(rand, ws_base + offset, ws_sigma)
                start += 1
                if start == n_text or start > max_target:
                    break
            y += line_spacing
        page_idx += 1

    boxes: dict[int, list[tuple[tuple[int, int, int, int], str]]] = {}
    pad = 6
    for si, (_fci, wlen, correct, wrong) in enumerate(spots):
        placed = records.get(si, [])
        if len(placed) != wlen:
            print(f"!! 涂改点定位失败：「{wrong[:16]}」未完整落入排版范围，该处跳过")
            continue
        pages_set = {p for p, _, _, _, _ in placed}
        if len(pages_set) > 1:
            print(f"!! 涂改点跨页：「{wrong[:16]}」跨越分页边界，该处跳过")
            continue
        lines_set = {ly for _, ly, _, _, _ in placed}
        if len(lines_set) > 1:
            print(f"!! 涂改点跨行：「{wrong[:16]}」跨越换行边界，无法单行划线，该处跳过")
            continue
        pi = placed[0][0]
        # 用局部 1-bit 画布测出与 handright._draft 逐像素一致的墨迹包围盒
        xs_p = [xy[0] for _, _, xy, _, _ in placed]
        ys_p = [xy[1] for _, _, xy, _, _ in placed]
        ox = max(0, min(xs_p) - font_size)
        oy = max(0, min(ys_p) - font_size)
        pw = min(width - ox, max(xs_p) - ox + font_size * 3)
        ph = min(height - oy, max(ys_p) - oy + font_size * 3)
        if pw <= 0 or ph <= 0:
            print(f"!! 涂改点定位失败：「{wrong[:16]}」落在画幅之外，该处跳过")
            continue
        patch = Image.new("1", (pw, ph), 0)
        pdraw = ImageDraw.Draw(patch)
        for _, _, xy, f, ch in placed:
            pdraw.text((xy[0] - ox, xy[1] - oy), ch, fill=1, font=f)
        bb = patch.getbbox()
        if bb is None:
            print(f"!! 涂改点定位失败：「{wrong[:16]}」无可见墨迹（空格或字体缺字），该处跳过")
            continue
        box = (bb[0] + ox - pad, bb[1] + oy - pad, bb[2] + ox + pad, bb[3] + oy + pad)
        print(f"[3] 涂改点「{correct}」→ 第 {pi + 1} 页 字格 {box}")
        boxes.setdefault(pi, []).append((box, correct))
    return boxes


def strike_and_rewrite(page: Image.Image, box, correct: str, font_path: str,
                       cfg: RenderConfig, rewrite_font: ImageFont.FreeTypeFont | None = None):
    """划掉错写、上方补写正确写法。单字保持两段手绘划线；整词（宽框）一笔划过。"""
    fs = cfg.font_size
    d = ImageDraw.Draw(page)
    x0, y0, x1, y1 = box
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    half = (x1 - x0) * 0.5
    w = max(2, fs // 18)
    if x1 - x0 <= fs * 1.3:  # 单字/字母：两段手绘感划线（中文原样）
        d.line([(cx - half, cy - w), (cx + half * 0.1, cy + w * 0.4)], fill=INK, width=w)
        d.line([(cx + half * 0.1, cy + w * 0.4), (cx + half, cy - w * 0.6)], fill=INK, width=w)
    else:  # 整词/多字母：一笔带弧度的横划
        d.line([(x0 + w, cy + w * 0.3), (cx, cy - w * 0.5), (x1 - w, cy + w * 0.2)],
               fill=INK, width=w, joint="curve")
    f = rewrite_font or ImageFont.truetype(font_path, int(fs * 0.92))
    n = max(1, len(correct))
    if n == 1:  # 单字/字母：保持原路径（画布锚点式粘贴）
        canvas = Image.new("RGBA", (fs * 2, fs * 2), (0, 0, 0, 0))
        wd = ImageDraw.Draw(canvas)
        wd.text((fs * 0.5, fs * 0.5), correct, font=f, fill=INK + (255,))
        canvas = canvas.rotate(-3, resample=Image.BICUBIC, expand=True)
        ink_x, ink_y = x0 + 4, y0 - fs * 0.9
        px = max(0, min(int(ink_x - fs // 2), page.width - canvas.width))
        py = max(0, int(ink_y - fs // 2))
        page.paste(canvas, (px, py), canvas)
    else:  # 整词补写：按旋转后墨迹包围盒对齐（左缘贴划痕左侧、底缘贴被划词上方）
        cw_ = int(fs * 1.5 + n * fs * 1.05)
        canvas = Image.new("RGBA", (cw_, fs * 2), (0, 0, 0, 0))
        wd = ImageDraw.Draw(canvas)
        wd.text((fs * 0.5, fs * 0.5), correct, font=f, fill=INK + (255,))
        canvas = canvas.rotate(-3, resample=Image.BICUBIC, expand=True)
        bb = canvas.getbbox()  # 旋转后的墨迹范围（仅 alpha 非零区域）
        if bb is None:         # 空白或字体缺字：只保留划痕，避免空框解包崩溃
            return page
        ink_w = bb[2] - bb[0]
        target_x = max(4, min(int(x0 + 4), max(4, page.width - ink_w - 8)))
        px = target_x - bb[0]
        py = max(-bb[1], int(y0 - fs * 0.08 - bb[3]))
        page.paste(canvas, (px, py), canvas)
    return page


# ==================== 卡片阴影 / 归档 / 交付 ====================
def card_shadow(im: Image.Image) -> Image.Image:
    """圆角纸片 + 贴边柔和投影（纸面铺满画面，投影只在四角透出）。"""
    w, h = im.size
    m = 0
    canvas = Image.new("RGB", (w + 2 * m, h + 2 * m), (255, 255, 255))
    radius = max(int(w * CARD_RADIUS), 8)
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, w - 1, h - 1], radius=radius, fill=255)
    off = max(int(w * 0.008), 6)
    blur = max(int(w * CARD_BLUR), 12)
    sh = Image.new("L", canvas.size, 0)
    sh.paste(mask, (m + off, m + off))
    sh = sh.filter(ImageFilter.GaussianBlur(blur)).point(lambda v: int(v * CARD_ALPHA))
    canvas = Image.composite(Image.new("RGB", canvas.size, (0, 0, 0)), canvas, sh)
    canvas.paste(im, (m, m), mask)
    return canvas


def _page_no(p: Path) -> int:
    """page_07.png → 7（按数字排序：字典序会把 page_100 排到 page_11 前面）。"""
    m = re.search(r"(\d+)$", p.stem)
    return int(m.group(1)) if m else 0


def _page_files(out: Path, prefix: str) -> list[Path]:
    """交付目录里属于本前缀的页图：<前缀>_<数字>.png 精确匹配。

    用正则而不是通配：通配 <前缀>_*.png 会把「笔记_v2_01.png」也当成「笔记」的页图，
    于是渲染「笔记」时会误归档另一个文档的交付物（而它的 PDF 不动）。
    """
    pat = re.compile(re.escape(prefix) + r"_\d{2,}\.png")
    return sorted((p for p in out.iterdir() if p.is_file() and pat.fullmatch(p.name)),
                  key=_page_no)


def archive_old(out: Path, prefix: str, pdf_name: str) -> bool:
    """交付前把旧的同名页图与 PDF 移入 旧版_<时间戳>\（移动而非删除）。

    PDF 常被阅读器打开着，此时 rename 会抛 PermissionError。两层保护：①移动前先探测
    （被独占锁定时立刻放弃）；②逐个改名时兜底——中途失败就把已移走的挪回来、删掉空的
    归档目录，绝不留下"PNG 已移走、PDF 没移走"的半成品交付目录。同秒重复运行自动加序号
    后缀，避免 FileExistsError 被误判为文件占用。
    """
    pdf = out / pdf_name
    if pdf.exists():
        try:                      # 探测占用（Windows 下探测不总是能触发，故另有 ② 兜底）
            with open(pdf, "r+b"):
                pass
        except OSError:
            print(f"!! {pdf.name} 正被占用（请关闭阅读器/预览器后重试）：本次不归档、不交付")
            return False
    olds = _page_files(out, prefix)
    if pdf.exists():
        olds.append(pdf)
    if not olds:
        return True
    stamp = f"旧版_{datetime.now():%Y%m%d_%H%M%S}"
    arch = out / stamp
    seq = 1
    while arch.exists():
        arch = out / f"{stamp}_{seq}"
        seq += 1
    arch.mkdir(parents=True, exist_ok=True)
    moved: list[Path] = []
    for p in olds:
        try:
            p.rename(arch / p.name)
            moved.append(p)
        except OSError:
            for q in moved:       # 回滚：把已移走的挪回原处
                try:
                    (arch / q.name).rename(q)
                except OSError:
                    pass
            try:
                arch.rmdir()
            except OSError:
                pass
            print(f"!! 「{p.name}」正被占用（请关闭阅读器/预览器后重试）：本次不归档、不交付")
            return False
    print(f"旧版已归档 {len(moved)} 个文件 → {arch}")
    return True


def preview_crops(out_img: Image.Image, prev_dir: Path, boxes, save_full: bool = True) -> list[str]:
    """样张切片：整页半尺寸 + 三段 1:1 局部 + 涂改点局部，返回实际保存的切片名。"""
    W, H = out_img.size
    if save_full:
        out_img.resize((W // 2, H // 2), Image.LANCZOS).save(prev_dir / "prev_full.png")
    saved: list[str] = []
    for name, cb in boxes.items():
        cb = (max(0, cb[0]), max(0, cb[1]), min(W, cb[2]), min(H, cb[3]))
        if cb[2] <= cb[0] or cb[3] <= cb[1]:  # 小纸：收边后框退化，跳过（否则 Pillow 抛 ValueError）
            print(f"    预览切片 {name} 超出画面，已跳过")
            continue
        out_img.crop(cb).save(prev_dir / f"{name}.png")
        saved.append(name)
    return saved


def deliver(flats: list[Path], out: Path, prefix: str, pdf_name: str) -> bool:
    """交付：归档旧版 → 并行加阴影存 PNG → 用磁盘页图拼 PDF → 汇总。

    页图统一从 _工作\\flat 的平页读入（全量交付与 --from-flat 共用这一条路径）：
    card_shadow 与 PNG 编码均为 Pillow C 扩展（释放 GIL），线程池并行显著提速；
    PDF 用"延迟打开"的页图拼（Pillow 逐张编码），峰值内存可控。
    """
    if not flats:
        print("!! 没有可交付的平页")
        return False
    out.mkdir(parents=True, exist_ok=True)
    if not archive_old(out, prefix, pdf_name):   # PDF 被占用：一个文件都不动，直接失败
        return False

    def _finish_one(idx_path: tuple[int, Path]) -> str:
        idx, p = idx_path
        with Image.open(p) as src:
            im = card_shadow(src.convert("RGB"))
        name = f"{prefix}_{idx:02d}.png"
        im.save(out / name)
        return name

    workers = min(4, os.cpu_count() or 2, len(flats))
    tasks = list(enumerate(flats, 1))
    if workers > 1:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            names = list(ex.map(_finish_one, tasks))
    else:
        names = [_finish_one(t) for t in tasks]

    appended: list[Image.Image] = []
    try:
        with Image.open(out / names[0]) as first:
            first.load()
            W2, H2 = first.size
            ratio = W2 / H2
            a4 = 0.69 <= ratio <= 0.725
            res = W2 * 72.0 / 595.28 if a4 else 300.0
            if not a4:
                print(f"提示：页面比例 {ratio:.3f} 非 A4，PDF 按 {res:.0f} DPI 换算（非精确 A4）")
            for n in names[1:]:  # 延迟打开：拼 PDF 时逐张编码；在 try 内确保异常时已开句柄也关闭
                appended.append(Image.open(out / n))
            first.save(out / pdf_name, "PDF", save_all=True,
                       append_images=appended, resolution=res)
            c_tl = first.getpixel((2, 2))[0]
            c_br = first.getpixel((W2 - 3, H2 - 3))[0]
            c_tm = first.getpixel((W2 // 2, 2))[0]
    finally:
        for im in appended:
            im.close()
    total = sum(f.stat().st_size for f in _page_files(out, prefix)) \
        + (out / pdf_name).stat().st_size
    print(f"[7] 交付 {len(names)} 页 + PDF（{W2}×{H2}，{res:.0f} DPI{' ≈ A4' if a4 else ''}）"
          f"→ {out}，合计 {total / 1e6:.1f}MB")
    print(f"    阴影角像素 左上{c_tl} 右下{c_br}，边中{c_tm}")
    return True


def _is_under_dir(p: str, folder: Path) -> bool:
    try:
        Path(p).resolve().relative_to(folder.resolve())
        return True
    except ValueError:
        return False


# ==================== 主流程 ====================
def main() -> int:
    ap = argparse.ArgumentParser(description="Markdown 笔记 → 真实纸张手写页（PNG + A4 PDF）")
    ap.add_argument("--md", default=None, help="输入 Markdown 文件（用 --from-flat 时可省略）")
    ap.add_argument("--out-dir", required=True, help="交付文件夹（自动创建）")
    ap.add_argument("--test", action="store_true", help="只渲染第 1 页并输出预览切片")
    ap.add_argument("--from-flat", action="store_true",
                    help="跳过渲染：复用 _工作\\flat 里已有的平页，只重出卡片阴影 + PDF")
    ap.add_argument("--crisp", action="store_true", help="关闭模糊梯度与噪点（锐利版）")
    ap.add_argument("--prefix", default=None, help="页图命名前缀（默认=MD 文件名）")
    ap.add_argument("--pdf", default=None, help="PDF 文件名（默认=<前缀>_手写版.pdf）")
    ap.add_argument("--paper", default=None,
                    help="纸张照片：多张用逗号分隔=逐页轮换；单张=只用该张（默认 assets/papers/ 全部）")
    ap.add_argument("--font", default=str(DEFAULT_FONT), help="手写字体（默认 assets/font.ttf）")
    ap.add_argument("--rules", default=None, help="横线 y 坐标（原图尺寸，逗号分隔；默认自动量测）")
    ap.add_argument("--miswrites", default=None, help='手工指定涂改："短语:序:错字;短语:序:错字"')
    ap.add_argument("--lang", choices=["auto", "zh", "en"], default="auto",
                    help="语言模式：auto=按正文识别；en=英文（按词换行+字号按 LATIN_FS_FRAC 独立推导）；zh=中文")
    ap.add_argument("--miswrite-count", type=int, default=None,
                    help="自动涂改处数（默认：中文 6 处 / 英文 3 处）")
    ap.add_argument("--seed", type=int, default=SEED, help="全局种子（同种子=同输出）")
    ap.add_argument("--left", type=int, default=None, help="左边距覆盖")
    ap.add_argument("--right", type=int, default=None, help="右边距覆盖")
    ap.add_argument("--bottom", type=int, default=None, help="底边距覆盖")
    a = ap.parse_args()

    cfg = RenderConfig(
        seed=a.seed,
        left=LEFT if a.left is None else a.left,
        right=RIGHT if a.right is None else a.right,
        bottom=BOTTOM if a.bottom is None else a.bottom,
    )

    if a.test and a.from_flat:
        print("!! --test 与 --from-flat 不能同时使用")
        return 1
    md = Path(a.md) if a.md else None
    out = Path(a.out_dir)
    work = out / "_工作"
    flat_dir, prev_dir = work / "flat", work / "预览"
    manifest = flat_dir / "manifest.json"
    man = None
    if a.from_flat and manifest.exists():  # 平页清单（全量生成时写入）：用于校验前缀与页数
        try:
            man = json.loads(manifest.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            man = None

    if a.prefix:
        prefix = a.prefix
    elif md:
        prefix = md.stem
    elif man:
        prefix = man["prefix"]      # 只给 --from-flat 时直接用清单里的前缀
    else:
        print("!! 需要 --prefix（或提供 --md 以推导命名）")
        return 1
    pdf_name = a.pdf or f"{prefix}_手写版.pdf"

    if a.from_flat:  # 只重出阴影/PDF：复用已有平页（改了 CARD_* 或 PDF 参数后不必重渲染）
        if man:  # 有清单：严格按清单校验，避免复用别的文档/上一轮的残留平页
            if man.get("prefix") != prefix:
                print(f'!! 平页属于「{man.get("prefix")}」（{man.get("pages")} 页），'
                      f'与当前前缀「{prefix}」不符：请换 --prefix/--out-dir，或重跑一次全量')
                return 1
            n = int(man["pages"])
            if n <= 0:
                print("!! --from-flat：清单页数为 0，请重跑一次全量生成")
                return 1
            flats = [flat_dir / f"page_{i:02d}.png" for i in range(1, n + 1)]
            missing = [p for p in flats if not p.exists()]
            if missing:
                print(f"!! --from-flat：清单声明 {n} 页，但缺 {len(missing)} 张平页"
                      f"（如 {missing[0].name}），请重跑一次全量生成")
                return 1
        else:  # 旧版产物没有清单：提示，并按文件名里的数字顺序复用
            flats = sorted(flat_dir.glob("page_*.png"), key=_page_no)
            if not flats:
                print(f"!! --from-flat：{flat_dir} 里没有平页，请先跑一次全量生成")
                return 1
            print("提示：_工作\\flat 里没有清单（旧版产物），按文件名数字顺序复用平页")
        print(f"[6] --from-flat：复用 {len(flats)} 张平页（未重新渲染）")
        return 0 if deliver(flats, out, prefix, pdf_name) else 1

    if md is None or not md.exists():
        print(f"!! 找不到 --md 文件：{a.md}")
        return 1

    # ---- 1) 正文（英文自动识别）----
    text = build_text(str(md))
    if not text.strip():
        print("!! 正文为空：md 里没有可渲染的文字（检查文件内容或编码）")
        return 1
    # 判语言时把占位符还原成中文原符号（「——」「；。：」），让语种判定与改动前逐字一致
    latin = a.lang == "en" or (a.lang == "auto"
                               and is_latin_text(restore_placeholders(text)))
    cfg.latin = latin
    text = finalize_text(text, latin)  # 生成标点：中文全角、英文半角（连接符英文为「 — 」）
    print(f"[1] 正文 {len(text)} 字，{text.count(chr(10)) + 1} 行（模式：{'英文' if latin else '中文'}）")

    # ---- 2) 纸张与横线 ----
    specs = [p.strip() for p in (a.paper or "").split(",") if p.strip()]
    if not specs:  # 默认轮换池：assets/papers/ 下全部 jpg/jpeg/png（文件名排序保证顺序稳定）
        specs = sorted(
            str(p) for p in PAPERS_DIR.iterdir()
            if p.is_file() and p.suffix.lower() in PAPER_EXTS
        ) if PAPERS_DIR.is_dir() else []
    if not specs:
        specs = [str(DEFAULT_PAPER)]
    specs = [resolve_skill_asset(p) for p in specs]
    rotate = len(specs) > 1
    # 几何基准：默认池（无论 1 张还是多张）或显式指定内置池照片时，均以 DEFAULT_PAPER 定版式；
    # 显式 --paper 传入自定义外部照片（单张或多张）时，以首张 specs[0] 为几何基准（--rules 也作用于它）
    all_in_pool = all(_is_under_dir(p, PAPERS_DIR) for p in specs)
    use_default_base = (a.paper is None and specs[0] != str(DEFAULT_PAPER)) or (rotate and all_in_pool)
    base_path = str(DEFAULT_PAPER) if use_default_base else specs[0]
    need_normalize = use_default_base or rotate
    for p in dict.fromkeys([base_path] + specs):
        if not Path(p).is_file():
            print(f"!! 找不到纸张文件：{p}")
            return 1
    with Image.open(base_path) as _bp:
        base_native = _bp.convert("RGB")
    if a.rules:
        norm = a.rules
        for sep in ("，", ";", "、", " ", "\t"):
            norm = norm.replace(sep, ",")
        try:
            rules = [int(v) for v in norm.split(",") if v]
        except ValueError:
            rules = []
        if len(rules) < 2 or any(y2 <= y1 for y1, y2 in zip(rules, rules[1:])):
            print("!! --rules 格式错误：需要至少 2 个递增的整数 y（原图像素，逗号分隔）")
            return 1
        if len(rules) < 6:
            print(f"提示：--rules 只给了 {len(rules)} 条横线，可书写行数可能不足")
    else:
        rules = resolve_rules(base_native)
        if not rules:
            print("!! 横线自动量测失败：请用 --rules 按原图 y 坐标手工指定（逗号分隔）")
            return 1
    cfg.rules2 = [r * PU for r in rules]
    pitch_native = (rules[-1] - rules[0]) / (len(rules) - 1)
    cfg.font_size, cfg.line_pitch, cfg.lift, cfg.word_spacing = derive_layout(pitch_native)
    if latin:  # 英文专档：字号按间距独立推导 + 基线贴线 + 工整抖动
        cfg.font_size = round(pitch_native * PU * LATIN_FS_FRAC)
        cfg.lift = LATIN_LIFT
        cfg.word_spacing = -round(cfg.font_size * WS_FRAC)
        cfg.line_follow = LATIN_LINE_FOLLOW
        cfg.line_jitter = LATIN_LINE_JITTER
        cfg.sigmas = dict(SIGMAS_LATIN)
    print(f"[2] 横线 {len(rules)} 条（间距 {pitch_native:.1f}px → 字号 {cfg.font_size}、行距 {cfg.line_pitch}、"
          f"抬升 {cfg.lift}、字距 {cfg.word_spacing}）")
    W, H = base_native.width * PU, base_native.height * PU
    pool_names = [Path(p).stem for p in specs]
    if need_normalize:
        print(f"[2] 纸张池 {len(specs)} 张"
              + ("（按文档名轮换，按需归一化）" if rotate else "（以基准纸定版式，按需归一化）")
              + f"：{'、'.join(pool_names)}")

    font_path = resolve_skill_asset(a.font)
    if not Path(font_path).is_file():
        print(f"!! 找不到字体文件：{a.font}")
        return 1
    font = ImageFont.truetype(font_path, cfg.font_size)
    rewrite_font = ImageFont.truetype(font_path, int(cfg.font_size * 0.92))
    white = Image.new("RGB", (W, H), (255, 255, 255))
    tpl = make_template(white, font, cfg)

    if latin:  # 英文：按词边界预换行（不断词）+ 段间空行
        text = wrap_paragraphs(text, font, cfg.font_size, cfg.word_spacing, W - cfg.left - cfg.right)
        print(f"[2] 英文按词换行 → {text.count(chr(10)) + 1} 行（含段间空行）")

    # ---- 3) 涂改点（单遍精确布局定位）----
    count = a.miswrite_count if a.miswrite_count is not None \
        else (EN_MISWRITE_COUNT if latin else MISWRITE_COUNT)
    items = resolve_miswrites(text, a.miswrites, count, latin)
    if items is None:  # --miswrites 格式错误（已打印说明）
        return 1
    pool_n = len(items)
    supp_n = 0
    if not a.miswrites and not latin:  # 中文词池没凑够 → 通用字表补差额（英文有自己的生成器）
        extra = zh_supplement(text, items, count, font, tpl, cfg.seed)
        supp_n = len(extra)
        items = items + extra
    target = len(items) if a.miswrites else count
    text, spots = apply_miswrites(text, items)
    print(f"[3] 涂改 {len(spots)}/{target} 处"
          + (f"（词池 {pool_n} + 通用补充 {supp_n}）" if supp_n else ""))
    if len(spots) < target:
        if a.miswrites:
            print(f"    提示：手动指定 {target} 处，实际生效 {len(spots)} 处（目标缺失、无效或重叠）")
        elif latin:
            print("    提示：未达设定涂改数——正文里可用的英文错词/长词太少，"
                  "可用 --miswrite-count 调低")
        else:
            print(f"    提示：未达设定涂改数——词池命中 {pool_n} 处、通用补充 {supp_n} 处，"
                  f"其余候选被上下文/间距/字宽校验挡掉。可用 --miswrites 手工指定，"
                  f"或用 --miswrite-count 调低（0 关闭自动涂改）")
    boxes = locate_spots(text, spots, tpl, cfg)
    n_located = sum(len(v) for v in boxes.values())
    if n_located < len(spots):
        print(f"[3] 定位成功 {n_located}/{len(spots)} 处（其余跳过，见上面的 !! 提示）")

    # ---- 4) 分页行段（草稿层；Page 对象直接复用给 _Renderer，省去二次 _draft）----
    draft_objs = draft_pages(text, tpl, seed=cfg.seed)
    anchors_per_page = [text_bands(p.image, cfg, baseline=latin) for p in draft_objs]
    for i, an in enumerate(anchors_per_page):
        print(f"[4] 第 {i + 1} 页 书写行数 {len(an)}")
    if any(len(an) > len(cfg.rules2) for an in anchors_per_page):
        print("!! 有页面行数超过横线条数：请调小 --bottom 后重跑")

    # ---- 5) 渲染与合成（按需纸张归一化 + 确定性预采样 + 线程池并行）----
    n_page = 1 if a.test else len(draft_objs)
    if n_page == 0:
        print("!! 正文未生成任何页面")
        return 1
    print(f"[5] 共渲染 {n_page} 页" + ("（--test）" if a.test else ""))
    if a.test:
        prev_dir.mkdir(parents=True, exist_ok=True)   # 样张只写预览，不碰 _工作\flat
    else:
        flat_dir.mkdir(parents=True, exist_ok=True)
        for p in flat_dir.glob("page_*.png"):         # 清掉上一轮平页：页数变少时旧页会混入交付
            p.unlink()
        manifest.unlink(missing_ok=True)

    tl_rng = random.Random(cfg.seed + 7)     # 每行贴线随机偏移
    left_rng = None if latin else random.Random(cfg.seed + 23)  # 中文左端参差
    geo_rng = random.Random(cfg.seed + 192)  # 每页几何抖动（+192 为均衡分布的一组）
    order = pick_paper_order(len(specs), prefix, n_page, seed=cfg.seed) if rotate else [0] * n_page

    # 懒加载 + 并行准备本轮实际用到的纸张（--test 只归一化 1 张）
    canon = np.asarray(rules, dtype=np.float64)
    needed_pis = sorted(set(order))

    def _prepare_paper(pi: int):
        p_path = specs[pi]
        if need_normalize and Path(p_path).resolve() != Path(base_path).resolve():
            with Image.open(p_path) as raw_im:
                norm_im = normalize_paper(raw_im.convert("RGB"), canon,
                                          base_native.size, Path(p_path).name)
        else:
            norm_im = base_native
        pimg = upscale_paper(norm_im)
        return pi, pimg.convert("RGBA"), measure_rules(pimg, cfg)

    ready: dict[int, tuple] = {}
    p_workers = min(4, os.cpu_count() or 2, len(needed_pis))
    if p_workers > 1:
        with ThreadPoolExecutor(max_workers=p_workers) as ex:
            for pi, p_rgba, rules_data in ex.map(_prepare_paper, needed_pis):
                ready[pi] = (p_rgba, rules_data)
    else:
        for pi in needed_pis:
            _, p_rgba, rules_data = _prepare_paper(pi)
            ready[pi] = (p_rgba, rules_data)

    # 严格按页序预采样每页随机量（保证多线程下输出与单线程逐值一致）
    page_plans = []
    for i in range(n_page):
        pi = order[i]
        _p_rgba, (xs, cur) = ready[pi]
        an = anchors_per_page[i]
        targets = target_lines(cur, xs, len(an), W, tl_rng, cfg)
        left_offs = sample_left_offsets(len(an), left_rng, cfg.left_jitter)
        geo_params = sample_page_geometry(W, H, geo_rng)
        pin_boxes = []
        for box, _corr in boxes.get(i, []):
            if an:
                j = min(range(len(an)), key=lambda k: abs(an[k] - (box[3] - 6)))
                if j > 0:
                    pin_boxes.append((j, box))
        page_plans.append((i, pi, an, targets, left_offs, geo_params, pin_boxes))

    try:
        from handright._core import _Renderer
    except ImportError as exc:
        raise RuntimeError("需要 handright==8.2.0（缺少私有接口 handright._core._Renderer）") from exc

    def _render_one(plan):
        i, pi, an, targets, left_offs, geo_params, pin_boxes = plan
        # 每任务独立 _Renderer，线程安全且直接复用草稿 Page（无需再跑一次 _draft）
        page = _Renderer((tpl,), cfg.seed)(draft_objs[i])
        for box, correct in boxes.get(i, []):
            strike_and_rewrite(page, box, correct, font_path, cfg, rewrite_font=rewrite_font)
        paper_rgba, _ = ready[pi]
        layer = render_text_layer(page, an, targets, W, H, cfg, left_offs, pin_boxes)
        if a.crisp:
            out_img = Image.alpha_composite(paper_rgba, layer).convert("RGB")
        else:
            lay = blur_layer_gradient(layer)
            out_img = Image.alpha_composite(paper_rgba, lay).convert("RGB")
            out_img = add_page_noise(out_img, NOISE, cfg.seed + 1000 + i)
        out_img = apply_page_geometry(out_img, geo_params)
        if a.test:
            return i, pi, out_img
        fp = flat_dir / f"page_{i + 1:02d}.png"
        out_img.save(fp)
        return i, pi, fp

    flat_paths: list[Path] = []
    test_img: Image.Image | None = None
    r_workers = min(4, os.cpu_count() or 2, n_page)
    if r_workers > 1:
        with ThreadPoolExecutor(max_workers=r_workers) as ex:
            results = list(ex.map(_render_one, page_plans))
    else:
        results = [_render_one(pl) for pl in page_plans]

    for i, pi, res in results:
        if a.test:
            test_img = res
        else:
            flat_paths.append(res)
        print(f"[6] 平页 {i + 1}/{n_page} 完成（纸 {pool_names[pi]}）")

    if len(results) != n_page:
        print(f"!! 渲染页数异常：预期 {n_page} 页，实际 {len(results)} 页")
        return 1

    if not a.test:  # 平页清单：--from-flat 用它校验前缀/页数并按 page_NN 精确定位
        manifest.write_text(json.dumps(
            {"prefix": prefix, "pages": len(flat_paths), "seed": cfg.seed,
             "lang": "en" if latin else "zh", "md": str(md) if md else None},
            ensure_ascii=False, indent=1), encoding="utf-8")

    if a.test:  # 样张模式：不碰交付文件
        prev_dir.mkdir(parents=True, exist_ok=True)
        for p in prev_dir.glob("*.png"):  # 清掉上一轮预览，避免残留旧切片误导验收
            p.unlink()
        carded0 = card_shadow(test_img)
        pw, ph = carded0.size
        carded0.resize((pw // 2, ph // 2), Image.LANCZOS).save(prev_dir / "prev_card.png")
        carded0.save(prev_dir / "card_p01.png")
        # 预览框按页宽/页高相对基准纸缩放（基准尺寸下与旧版完全相同），否则小纸会裁出退化框
        sx, sy = W / REF_W2, H / REF_H2

        def sc(bx):
            return tuple(round(v * f) for v, f in zip(bx, (sx, sy, sx, sy)))

        crops = {
            "crop_top": sc((120, 240, 1560, 1220)),
            "crop_mid": sc((960, 1500, 2440, 2360)),
            "crop_bottom": sc((1400, 2900, 2558, 3618)),
        }
        preview_crops(test_img, prev_dir, crops)
        spots0 = boxes.get(0, [])
        pad_l, pad_t = round(300 * sx), round(190 * sy)
        pad_r, pad_b = round(350 * sx), round(130 * sy)
        saved_miswrites: list[str] = []
        for k, (box, correct) in enumerate(spots0, 1):
            x0, y0, x1, y1 = box
            key = "crop_miswrite" if len(spots0) == 1 else f"crop_miswrite_{k}"
            if preview_crops(test_img, prev_dir,
                             {key: (x0 - pad_l, y0 - pad_t, x1 + pad_r, y1 + pad_b)},
                             save_full=False):
                saved_miswrites.append(key)
                print(f"[7] 涂改切片已输出（字：「{correct}」→ {key}.png）")
        if saved_miswrites:
            tail = f"{saved_miswrites[0]}.png" if len(saved_miswrites) == 1 else "crop_miswrite_*.png"
            hint = f"    先看 prev_full.png / {tail}，确认后再全量。"
        elif spots0:
            hint = "    先看 prev_full.png，确认后再全量（第 1 页涂改切片均超出画幅被跳过）。"
        elif boxes:  # 涂改都在第 2 页及以后：样张只渲第 1 页，切不出切片（≠ 整份没有涂改）
            n = sum(len(v) for v in boxes.values())
            pages = "/".join(str(i + 1) for i in sorted(boxes))
            hint = (f"    先看 prev_full.png，确认后再全量（第 1 页无涂改；共 {n} 处分布在"
                    f"第 {pages} 页，样张只渲第 1 页故无切片）。")
        else:
            hint = "    先看 prev_full.png，确认后再全量（本文档无涂改）。"
        print(f"[7] 样张与预览 → {prev_dir}\n{hint}")
        return 0

    # ---- 7) 交付：归档旧版 → 页图 → PDF ----
    return 0 if deliver(flat_paths, out, prefix, pdf_name) else 1


if __name__ == "__main__":
    sys.exit(main())
