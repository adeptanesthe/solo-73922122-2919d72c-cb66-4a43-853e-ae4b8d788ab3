"""核心算法测试 + 交付核对脚本（仅依赖标准库，可直接 `python3 tests/test_core.py`）。

覆盖：
  1. 临界同额 5% 规则：全额组 + 临界同额组按 lambda 同比例计入，均值全程精确；
  2. 更正单个情景权重后，原尾部换组（临界组从最高组移到下一组）；
  3. 内置合成样例的预期结构（lambda=2/5、均值 68000/7、H1 清零后 S001-S008 退出）；
  4. 上限校验与显示格式化。
"""

from __future__ import annotations

import sys
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.core import (  # noqa: E402
    MAX_HOLDINGS,
    MAX_SCENARIOS,
    CSVFormatError,
    format_fraction,
    parse_csv,
    run_trial,
    select_tail,
    weights_signature,
)

FIX = ROOT / "tests" / "fixtures"
SAMPLE = ROOT / "sample" / "synthetic_portfolio.csv"

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(cond), detail))
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def load(path: Path):
    return parse_csv(path.read_bytes(), source_name=path.name)


# ---------------------------------------------------------------------------
# 用例 1：临界同额 + 同比例计入（手工精确数）
# ---------------------------------------------------------------------------

def test_critical_tie() -> None:
    print("\n== 用例 1：临界同额按原权重同比例计入 ==")
    ds = load(FIX / "critical_tie.csv")
    check("解析 30 情景 / 2 持仓", ds.row_count == 30 and len(ds.holdings) == 2,
          f"rows={ds.row_count}, holdings={len(ds.holdings)}")
    check("总权重 W=3000，目标 T=150", sum(ds.weights) == 3000)

    tr = run_trial(ds, "A")
    o = tr.original
    check("原尾部截止损失=900（临界同额组）", o.cutoff_loss == 900,
          f"cutoff={o.cutoff_loss}")
    check("临界组 2 个同额情景、B=200",
          o.boundary.group_size == 2 and o.boundary.group_weight == 200)
    check("临界比例 lambda=1/4", o.boundary.factor == Fraction(1, 4),
          f"lambda={o.boundary.factor}")
    factors = {r.id: r.factor for r in o.rows}
    check("H1 全额 f=1", factors.get("H1") == Fraction(1))
    check("B1/B2 各按 1/4 计入",
          factors.get("B1") == Fraction(1, 4) and factors.get("B2") == Fraction(1, 4))
    included = sum(r.included_weight for r in o.rows)
    check("计入权重合计恰好 T=150（无提前舍入）", included == Fraction(150),
          f"sum={included}")
    check("原尾部加权均值 = 2900/3 分 ≈ 966.6667",
          o.mean_loss == Fraction(2900, 3), f"mean={o.mean_loss}")
    check("所选持仓 A 的原尾部贡献 = 2900/3（占比 100%）",
          tr.contribution_cents == Fraction(2900, 3)
          and tr.contribution_share == Fraction(1),
          f"C_A={tr.contribution_cents}, share={tr.contribution_share}")
    cb = run_trial(ds, "B")
    check("清零全零列 B 时其原尾部贡献为 0", cb.contribution_cents == 0)

    r = tr.reduced
    check("清零 A 后所有尾部情景的减仓损失均为 0",
          all(row.loss == 0 for row in r.rows))
    check("减仓尾部为全部 30 个情景、统一 lambda=1/20",
          len(r.rows) == 30 and r.boundary.factor == Fraction(1, 20),
          f"members={len(r.rows)}, lambda={r.boundary.factor}")
    check("减仓尾部均值=0", r.mean_loss == 0)
    ids_in = {d.id for d in tr.entered}
    ids_out = {d.id for d in tr.exited}
    check("进出清单：27 个 L 情景新进入", len(tr.entered) == 27
          and all(i.startswith("L") for i in ids_in), f"entered={len(tr.entered)}")
    check("进出清单：无退出", len(tr.exited) == 0)
    changed_ids = {d.id for d in tr.factor_changed}
    check("系数变化保留情景 = H1,B1,B2",
          changed_ids == {"H1", "B1", "B2"}, f"changed={sorted(changed_ids)}")


# ---------------------------------------------------------------------------
# 用例 2：更正单个权重 -> 尾部换组
# ---------------------------------------------------------------------------

def test_weight_edit_swaps_tail() -> None:
    print("\n== 用例 2：更正单个情景权重后尾部换组 ==")
    ds = load(FIX / "weight_swap.csv")

    # v1：上传时原始权重（C1=100），W=1300，T=65；最高组 A1(w=100,L=1000) 自身为临界组
    v1 = run_trial(ds, "P", weights=ds.weights[:], revision="v0")
    o1 = v1.original
    f1 = {r.id: r.factor for r in o1.rows}
    check("v1 原尾部仅 A1", set(f1) == {"A1"}, f"members={sorted(f1)}")
    check("v1 A1 计入系数 = 13/20", f1["A1"] == Fraction(13, 20), f"f={f1['A1']}")
    check("v1 尾部加权均值 = 1000 分", o1.mean_loss == 1000, f"mean={o1.mean_loss}")

    # 更正 C1 的权重 100 -> 900（仅此一个情景），形成 v2 权重版本
    w2 = ds.weights[:]
    c1_index = ds.ids.index("C1")
    assert w2[c1_index] == 100
    w2[c1_index] = 900
    v2 = run_trial(ds, "P", weights=w2, revision="v1")
    o2 = v2.original
    f2 = {r.id: r.factor for r in o2.rows}
    check("v2 总权重 W'=2100、T'=105", o2.total_weight == 2100
          and o2.target_weight == Fraction(105))
    check("v2 A1 变为全额 f=1", f2.get("A1") == Fraction(1))
    check("v2 临界组换成 B1/B2（loss=500），lambda=1/40",
          o2.cutoff_loss == 500 and o2.boundary.group_size == 2
          and o2.boundary.factor == Fraction(1, 40),
          f"cutoff={o2.cutoff_loss}, lambda={o2.boundary.factor}")
    check("v2 尾部成员 = A1,B1,B2（B 组新进入）",
          set(f2) == {"A1", "B1", "B2"}, f"members={sorted(f2)}")
    check("v2 计入权重合计=105",
          sum(r.included_weight for r in o2.rows) == Fraction(105))
    # v2 均值精确值：(1*100*1000 + 1/40*(100*500+100*500)) / 105
    # = (100000 + 2500) / 105 = 102500/105 = 20500/21
    check("v2 均值 = 20500/21 分", o2.mean_loss == Fraction(20500, 21),
          f"mean={o2.mean_loss}")
    check("两次试算权重签名不同（版本可区分）",
          v1.weights_signature != v2.weights_signature)
    check("请求签名与所用权重向量一致（两边同一版）",
          v2.weights_signature == weights_signature(w2))


# ---------------------------------------------------------------------------
# 用例 3：内置合成样例
# ---------------------------------------------------------------------------

def test_sample() -> None:
    print("\n== 用例 3：内置合成样例结构与清零 H1 换组 ==")
    ds = load(SAMPLE)
    check("样例 112 情景 / 5 持仓", ds.row_count == 112 and len(ds.holdings) == 5)
    check("样例总权重 W=11200", sum(ds.weights) == 11200)
    tr = run_trial(ds, "H1")
    o = tr.original
    check("样例原尾部 8 个成员（S001-S008）",
          [r.id for r in o.rows] == [f"S{i:03d}" for i in range(1, 9)],
          f"members={[r.id for r in o.rows]}")
    check("样例临界 lambda=2/5", o.boundary.factor == Fraction(2, 5),
          f"lambda={o.boundary.factor}")
    check("样例原尾部均值 = 68000/7 分", o.mean_loss == Fraction(68000, 7),
          f"mean={o.mean_loss}")
    check("H1 贡献等于原尾部均值（尾部损失全来自 H1）",
          tr.contribution_cents == Fraction(68000, 7))
    out_ids = {d.id for d in tr.exited}
    check("清零 H1 后 S001-S008 全部退出尾部",
          {f"S{i:03d}" for i in range(1, 9)} <= out_ids,
          f"exited={len(tr.exited)}")
    check("清零 H1 后有填充情景新进入", len(tr.entered) >= 5,
          f"entered={len(tr.entered)}: {[d.id for d in tr.entered[:8]]}")
    check("减仓尾部截止损失低于 9000（换了一批）",
          tr.reduced.cutoff_loss < 9000, f"red cutoff={tr.reduced.cutoff_loss}")


# ---------------------------------------------------------------------------
# 用例 4：校验与格式化
# ---------------------------------------------------------------------------

def test_validation_and_format() -> None:
    print("\n== 用例 4：上限校验与精确格式化 ==")
    big_rows = ["id,weight," + ",".join(f"H{i}" for i in range(MAX_HOLDINGS + 1))]
    for i in range(3):
        big_rows.append(f"X{i},1," + ",".join(["0"] * (MAX_HOLDINGS + 1)))
    try:
        parse_csv("\n".join(big_rows))
        check("21 笔持仓被拒绝", False)
    except CSVFormatError:
        check("21 笔持仓被拒绝", True)

    many = ["id,weight,H1"] + [f"S{i},1,0" for i in range(MAX_SCENARIOS + 1)]
    try:
        parse_csv("\n".join(many))
        check("50001 个情景被拒绝", False)
    except CSVFormatError:
        check("50001 个情景被拒绝", True)

    bad_weight = "id,weight,H1\nA,0,1\n"
    try:
        parse_csv(bad_weight)
        check("零权重被拒绝", False)
    except CSVFormatError:
        check("零权重被拒绝", True)

    neg_loss = parse_csv("id,weight,H1\nA,2,-35\n")
    check("负损失可解析", neg_loss.base_loss == [-35])

    check("format_fraction 半进一", format_fraction(Fraction(2900, 3), 2) == "966.67",
          format_fraction(Fraction(2900, 3), 2))
    check("format_fraction 精确整除", format_fraction(Fraction(1, 4), 6) == "0.250000")
    check("format_fraction 负数", format_fraction(Fraction(-1, 3), 4) == "-0.3333")

    # 直接验证 select_tail 在“单情景权重超过 5%”时比例仍正确：
    # W=11，T=11/20；最高组 A 权重 10 越过 T，lambda = T/10 = 11/200
    t = select_tail(["A", "B"], [10, 1], [100, 0])
    check("单大权重情景边界 lambda=11/200",
          t.boundary.factor == Fraction(11, 200), f"lambda={t.boundary.factor}")
    check("该情形均值仍等于 A 的损失 100", t.mean_loss == 100)


def main() -> int:
    for fn in (test_critical_tie, test_weight_edit_swaps_tail,
               test_sample, test_validation_and_format):
        fn()
    failed = [n for n, ok, _ in CHECKS if not ok]
    print(f"\n==== 核心核对：{len(CHECKS) - len(failed)}/{len(CHECKS)} 通过 ====")
    if failed:
        print("失败项：")
        for n in failed:
            print("  -", n)
        return 1
    print("全部核心断言通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
