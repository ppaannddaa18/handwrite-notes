# coding: utf-8
"""ZH_CHAR_CONFUSIONS 自检（只读）。

用法（推荐经 run.cmd 调用，勿直接裸跑 python）：
    run.cmd --check-confusions                # 检查默认字体 + 旧字体（若在）
    run.cmd --check-confusions 新字体.ttf ...  # 额外指定字体也一并检查

自检项（与 SKILL.md「扩表后要重跑字表自检」一致）：
  1. 每条 1 字 → 1 字；
  2. 都是汉字；
  3. 正确字键唯一；
  4. 每个上下文词含正确字恰好一次；
  5. 每个待检字体下 40~99 全字号 zh_swap_ok 全过。

任何一项失败都会打印明细并以非 0 退出。默认字体（assets\\font.ttf）必须存在且全过；
旧字体 assets\\font_shenhai.ttf 存在就一并检查（表就是为这两款字体筛的），不存在则跳过。
"""
import sys
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8", errors="replace")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from PIL import ImageFont  # noqa: E402

import handwrite_notes as H  # noqa: E402

SIZES = range(40, 100)


def check_font(path: Path, table, errors: list) -> None:
    font = ImageFont.truetype(str(path), 65)
    failed = []
    for correct, wrong, _ctxs in table:
        bad = [s for s in SIZES if not H.zh_swap_ok(font, s, correct, wrong)]
        if bad:
            failed.append(f"{correct}→{wrong}(字号 {bad[:4]}{'…' if len(bad) > 4 else ''})")
    if failed:
        errors.append(f"{path.name}：{len(failed)} 组 zh_swap_ok 未过 → " + "、".join(failed[:8]))


def main() -> int:
    args = sys.argv[1:]
    if args and args[0] == "--check-confusions":
        args = args[1:]
    table = H.ZH_CHAR_CONFUSIONS
    errors: list[str] = []
    print(f"检查 {len(table)} 条 ZH_CHAR_CONFUSIONS")

    keys: dict[str, int] = {}
    for correct, wrong, ctxs in table:
        if len(correct) != 1 or len(wrong) != 1:
            errors.append(f"{correct}/{wrong}：非单字")
        if correct == wrong:
            errors.append(f"{correct}/{wrong}：正确字与错字相同")
        if not H._is_cjk(correct) or not H._is_cjk(wrong):
            errors.append(f"{correct}/{wrong}：非汉字")
        if not ctxs:
            errors.append(f"{correct}/{wrong}：上下文词为空")
        if len(set(ctxs)) != len(ctxs):
            errors.append(f"{correct}/{wrong}：上下文词含重复项 {ctxs}")
        keys[correct] = keys.get(correct, 0) + 1
        for cw in ctxs:
            n = cw.count(correct)
            if n != 1:
                errors.append(f"{correct}/{wrong}：上下文「{cw}」含正确字 {n} 次（须恰好 1 次）")
    dup = {k: v for k, v in keys.items() if v > 1}
    if dup:
        errors.append(f"正确字键重复：{dup}")

    raw_fonts = [H.DEFAULT_FONT] + [Path(H.resolve_skill_asset(a)) for a in args]
    backup = H.ASSETS / "font_shenhai.ttf"
    if backup.exists():
        raw_fonts.append(backup)
    fonts: list[Path] = []
    seen_fonts: set[Path] = set()
    for p in raw_fonts:
        key = p.resolve() if p.exists() else p
        if key not in seen_fonts:
            seen_fonts.add(key)
            fonts.append(p)
    for path in fonts:
        if not Path(path).exists():
            errors.append(f"字体不存在：{path}")
            continue
        check_font(Path(path), table, errors)
        print(f"  {Path(path).name}：40~99 全字号 zh_swap_ok 检查完毕")

    if errors:
        print(f"\n!! 自检失败 {len(errors)} 条：")
        for e in errors:
            print("   ", e)
        return 1
    print("\n自检全部通过（1字→1字 / 汉字 / 键唯一 / 上下文词含正确字恰好一次 / "
          f"{len(fonts)} 款字体 40~99 全过）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
