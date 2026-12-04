#!/usr/bin/env python3
"""生成内置合成样例 sample/synthetic_portfolio.csv（确定性，可重复运行）。

样例刻意构造了一个“临界同额”结构，便于在页面上直接看到 5% 边界处的
同比例计入：

* S001-S004：权重各 100，组合损失均为 10000 分（全部来自 H1）——最高损失组，
  4 笔权重合计 400，会被全额纳入原尾部。
* S005-S008：权重各 100，组合损失均为 9000 分（全部来自 H1）——临界同额组，
  权重合计 400。
* S009-S112：104 个填充情景，权重各 100，组合损失由确定性公式落在
  [-400, 7599]，严格低于 9000，且分散在 5 笔持仓上。

总权重 W = 11200，5% 目标 T = 560。原尾部：最高组 400 全额 + 临界组
lambda = (560-400)/400 = 2/5。清零 H1 后，S001-S008 的组合损失归零，
尾部换由填充情景组成，形成明显的“进出尾部”换组。

运行：python3 scripts/make_sample.py
"""

from __future__ import annotations

import csv
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "sample" / "synthetic_portfolio.csv"

HOLDINGS = ["H1", "H2", "H3", "H4", "H5"]


def split_loss(total: int) -> list[int]:
    """把组合损失 total 按 3/10,2/10,2/10,1/10 拆到 H1..H4，余数归 H5。

    任意整数（含负数）下五列之和都严格等于 total。
    """
    h1 = (total * 3) // 10
    h2 = (total * 2) // 10
    h3 = (total * 2) // 10
    h4 = (total * 1) // 10
    h5 = total - h1 - h2 - h3 - h4
    return [h1, h2, h3, h4, h5]


def main() -> None:
    OUT.parent.mkdir(parents=True, exist_ok=True)
    rows: list[list[object]] = [["scenario_id", "weight", *HOLDINGS]]

    # 最高损失组：4 个同额情景，损失 10000，全部来自 H1
    for k in range(1, 5):
        sid = f"S{k:03d}"
        losses = [10000, 0, 0, 0, 0]
        rows.append([sid, 100, *losses])

    # 临界同额组：4 个同额情景，损失 9000，全部来自 H1
    for k in range(5, 9):
        sid = f"S{k:03d}"
        losses = [9000, 0, 0, 0, 0]
        rows.append([sid, 100, *losses])

    # 填充情景 S009..S112（k = 0..103）
    for k in range(104):
        sid = f"S{k + 9:03d}"
        total = (k * 7919) % 8000 - 400  # [-400, 7599]，确定性伪散布
        rows.append([sid, 100, *split_loss(total)])

    with OUT.open("w", encoding="utf-8", newline="") as f:
        csv.writer(f).writerows(rows)

    print(f"wrote {OUT} ({len(rows) - 1} scenarios, {len(HOLDINGS)} holdings)")


if __name__ == "__main__":
    main()
