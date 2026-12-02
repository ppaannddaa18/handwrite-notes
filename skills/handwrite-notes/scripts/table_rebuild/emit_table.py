# coding: utf-8
"""从 build_table 的幸存字对里取人工精选子集，做完整自检并生成可粘贴的字面量。

自检项（与 SKILL.md「扩表后要重跑字表自检」一致）：
  1. 每条 1 字 → 1 字；
  2. 都是汉字；
  3. 正确字键唯一；
  4. 每个上下文词含正确字恰好一次；
  5. 两个字体（新默认 + 旧字体）下 40~99 全字号 zh_swap_ok 全过。
"""
import argparse
import sys
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8", errors="replace")

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PIL import ImageFont  # noqa: E402

import build_table as B  # noqa: E402
import handwrite_notes as H  # noqa: E402

# 人工精选：只保留形近/同音且上下文词高频的字对
# 2026-10 二轮删减：去掉 9 组「不像笔误却因高频被频繁选中」的字对
# （有→友、中→申、重→童、直→真、阳→阴、阴→阳、意→义、习→羽、商→伤），26+55→72 条
KEEP = [
    ("已", "己"), ("未", "末"), ("密", "蜜"), ("幕", "慕"), ("在", "再"),
    ("销", "消"), ("消", "销"), ("原", "源"), ("源", "原"), ("需", "须"),
    ("须", "需"), ("竞", "竟"), ("遵", "尊"), ("尊", "遵"), ("偿", "尝"),
    ("崇", "祟"), ("废", "费"), ("毫", "豪"), ("获", "货"), ("究", "纠"),
    ("拒", "距"), ("卷", "券"), ("考", "拷"), ("蓝", "篮"), ("厉", "历"),
    ("虑", "虚"), ("慕", "幕"), ("贫", "贪"), ("启", "起"), ("情", "晴"),
    ("请", "清"), ("盛", "胜"), ("世", "事"), ("闻", "问"), ("问", "间"),
    ("辛", "幸"), ("幸", "辛"), ("压", "庄"), ("庄", "压"), ("以", "已"),
    ("影", "景"), ("再", "在"), ("张", "章"), ("章", "张"), ("招", "召"),
    ("召", "招"), ("证", "征"), ("止", "正"), ("正", "止"), ("制", "治"),
    ("治", "冶"), ("主", "住"), ("住", "往"), ("注", "住"), ("自", "白"),
    ("字", "宇"), ("宇", "字"), ("坐", "座"), ("座", "坐"), ("细", "系"),
    ("由", "田"), ("油", "由"), ("图", "固"), ("遗", "遣"), ("照", "昭"),
    ("昨", "作"), ("早", "旱"), ("位", "立"), ("忠", "衷"), ("装", "壮"),
    ("沾", "粘"), ("粘", "沾"),
]


def main() -> int:
    ap = argparse.ArgumentParser(description="按 KEEP 列表自检并生成 ZH_CHAR_CONFUSIONS 字面量")
    ap.add_argument("--out", default=None,
                    help="可选输出文件路径（如 ./table_literal.txt）；省略时只输出到 stdout")
    args = ap.parse_args()

    pool = {(c, w): ctxs for c, w, ctxs in B.CANDIDATES}
    missing = [p for p in KEEP if p not in pool]
    if missing:
        print("!! KEEP 里有候选池中没有的字对：", missing)
        return 1
    table = [(c, w, pool[(c, w)]) for c, w in KEEP]

    fonts = {"新默认": ImageFont.truetype(str(B.NEW), 65),
             "旧字体": ImageFont.truetype(str(B.OLD), 65)}
    errors = []
    keys = {}
    for correct, wrong, ctxs in table:
        if len(correct) != 1 or len(wrong) != 1:
            errors.append(f"{correct}/{wrong}: 非单字")
        if correct == wrong:
            errors.append(f"{correct}/{wrong}: 正确字与错字相同")
        if not H._is_cjk(correct) or not H._is_cjk(wrong):
            errors.append(f"{correct}/{wrong}: 非汉字")
        if not ctxs or len(set(ctxs)) != len(ctxs):
            errors.append(f"{correct}/{wrong}: 上下文词为空或含重复项 {ctxs}")
        keys.setdefault(correct, []).append(wrong)
        for cw in ctxs:
            if cw.count(correct) != 1:
                errors.append(f"{correct}/{wrong}: 上下文「{cw}」含正确字 {cw.count(correct)} 次")
        for name, f in fonts.items():
            bad = [s for s in range(40, 100) if not H.zh_swap_ok(f, s, correct, wrong)]
            if bad:
                errors.append(f"{correct}/{wrong}: {name} 字号 {bad[:5]} 不过")
    dup = {k: v for k, v in keys.items() if len(v) > 1}
    if dup:
        errors.append(f"正确字键重复：{dup}")

    print(f"精选 {len(table)} 组")
    if errors:
        print(f"!! 自检失败 {len(errors)} 条：")
        for e in errors:
            print("   ", e)
        return 1
    print("自检全部通过（1字→1字 / 汉字 / 键唯一 / 上下文词含正确字恰好一次 / 两字体 40~99 全过）")

    lines = ["ZH_CHAR_CONFUSIONS = ("]
    for correct, wrong, ctxs in table:
        ctx = ", ".join(f'"{c}"' for c in ctxs)
        lines.append(f'    ("{correct}", "{wrong}", ({ctx})),')
    lines.append(")")
    literal = "\n".join(lines)
    if args.out:
        out_path = Path(args.out)
        out_path.write_text(literal + "\n", encoding="utf-8", newline="\n")
        print(f"\n字面量已写入 {out_path}（{len(table)} 条）")
    else:
        print(f"\n字面量（{len(table)} 条）：")
    print(literal)
    return 0


if __name__ == "__main__":
    sys.exit(main())
