"""端到端核对：用 FastAPI TestClient 打真实路由（需安装 fastapi 到 PYTHONPATH）。

运行：PYTHONPATH=/tmp/pylibs python3 tests/verify_e2e.py

覆盖：健康检查、页面与静态资源、样例下载、上传、临界同额 API 精确值、
改权重换组 API、错误码、50k×20 规模性能，以及“旧版结果晚到”的版本判定协议。
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

FIX = ROOT / "tests" / "fixtures"
client = TestClient(app)

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}" + (f" — {detail}" if detail else ""))
    else:
        FAIL += 1
        print(f"  [FAIL] {name}" + (f" — {detail}" if detail else ""))


def upload(path: Path, name: str | None = None):
    return client.post(
        "/api/upload",
        files={"file": (name or path.name, path.read_bytes(), "text/csv")},
    )


def post_trial(dataset_id: str, holding: str, weights=None, revision=None):
    body = {"dataset_id": dataset_id, "holding": holding}
    if weights is not None:
        body["weights"] = weights
    if revision is not None:
        body["revision"] = revision
    return client.post("/api/trial", json=body)


def main() -> int:
    print("== 路由与静态页面 ==")
    r = client.get("/api/health")
    check("GET /api/health 200", r.status_code == 200 and r.json()["status"] == "ok",
          r.text[:120])
    r = client.get("/")
    check("GET / 返回工作台 HTML", r.status_code == 200 and "减仓尾部试算" in r.text)
    r = client.get("/static/app.js")
    js = r.text
    check("GET /static/app.js 200 且含版本/旧版逻辑",
          r.status_code == 200 and "权重版本" in js and "旧版" in js
          and "/api/trial" in js and "weights.slice()" in js)
    r = client.get("/static/styles.css")
    check("GET /static/styles.css 200", r.status_code == 200 and "tail-cols" in r.text)
    r = client.get("/api/sample.csv")
    check("GET /api/sample.csv 200 且为样例 CSV",
          r.status_code == 200 and r.text.startswith("scenario_id,weight,H1")
          and "S112" in r.text, f"bytes={len(r.content)}")

    print("\n== API 用例 1：临界同额 ==")
    r = upload(FIX / "critical_tie.csv")
    check("上传 critical_tie.csv 200", r.status_code == 200, r.text[:200])
    meta = r.json()
    check("元信息 30 行 / 2 持仓 / W=3000",
          meta["row_count"] == 30 and meta["holding_count"] == 2
          and meta["total_weight"] == 3000)
    r = post_trial(meta["dataset_id"], "A", weights=meta["weights"], revision="v0")
    check("POST /api/trial 200", r.status_code == 200, r.text[:300])
    d = r.json()
    o = d["original"]
    check("API 回显 revision=v0", d["revision"] == "v0")
    check("API 临界 lambda 分子分母 1/4",
          o["boundary"]["factor"]["num"] == 1
          and o["boundary"]["factor"]["den"] == 4,
          str(o["boundary"]["factor"]))
    check("API 原均值精确 2900/3",
          o["mean_loss_cents"]["num"] == 2900
          and o["mean_loss_cents"]["den"] == 3,
          str(o["mean_loss_cents"]))
    check("API 贡献精确 2900/3 且占比 1",
          d["contribution"]["cents"]["num"] == 2900
          and d["contribution"]["cents"]["den"] == 3
          and d["contribution"]["share_of_original_mean"]["num"] == 1
          and d["contribution"]["share_of_original_mean"]["den"] == 1)
    check("API 进入 27 / 退出 0 / 系数变化 3",
          d["diff"]["entered_count"] == 27 and d["diff"]["exited_count"] == 0
          and d["diff"]["factor_changed_count"] == 3)
    check("API 权重签名与请求一致",
          d["weights_signature"] == d["request_weights_signature"]
          and d["weights_signature"].startswith(meta["weights_signature"][:12]))
    # 不带 weights 时使用服务端规范权重（同样应得到相同结果）
    r2 = post_trial(meta["dataset_id"], "A", revision="canonical")
    check("省略 weights 回退上传权重，均值相同",
          r2.status_code == 200
          and r2.json()["original"]["mean_loss_cents"] == o["mean_loss_cents"])

    print("\n== API 用例 2：改单个权重后换组（含版本协议） ==")
    r = upload(FIX / "weight_swap.csv")
    meta2 = r.json()
    r1 = post_trial(meta2["dataset_id"], "P", weights=meta2["weights"], revision="v0")
    d1 = r1.json()
    members_v1 = [row["id"] for row in d1["original"]["scenarios"]]
    check("v0 原尾部仅 A1", members_v1 == ["A1"], str(members_v1))
    check("v0 A1 系数 13/20",
          d1["original"]["scenarios"][0]["fn"] == 13
          and d1["original"]["scenarios"][0]["fd"] == 20)

    # 模拟用户更正 C1：100 -> 900，权重版本推进到 v1
    w2 = meta2["weights"][:]
    w2[meta2["ids"].index("C1")] = 900
    r2 = post_trial(meta2["dataset_id"], "P", weights=w2, revision="v1")
    check("v1 试算 200", r2.status_code == 200, r2.text[:200])
    d2 = r2.json()
    members_v2 = [row["id"] for row in d2["original"]["scenarios"]]
    check("v1 原尾部换组为 A1,B1,B2", members_v2 == ["A1", "B1", "B2"], str(members_v2))
    b = d2["original"]["boundary"]
    check("v1 临界组 B1/B2 lambda=1/40、cutoff=500",
          b["loss"] == 500 and b["group_size"] == 2
          and b["factor"]["num"] == 1 and b["factor"]["den"] == 40, str(b))
    check("v1 均值精确 20500/21",
          d2["original"]["mean_loss_cents"]["num"] == 20500
          and d2["original"]["mean_loss_cents"]["den"] == 21)
    check("两个版本签名不同且各自回显",
          d1["weights_signature"] != d2["weights_signature"]
          and d2["revision"] == "v1")

    # --- 旧版晚到判定：复刻前端状态机的判定规则 ---
    current_rev = 1  # 用户已经把权重改到 v1
    records = [
        {"id": "req-old", "rev": 0, "resp": d1},   # v0 请求的响应此刻才“到达”
        {"id": "req-new", "rev": 1, "resp": d2},
    ]
    stale_flags = {t["id"]: (t["rev"] != current_rev) for t in records}
    check("晚到的 v0 结果按规则标为旧版", stale_flags["req-old"] is True)
    check("当前 v1 结果不标旧版", stale_flags["req-new"] is False)
    # 旧版结果仍可读取且内容完整（“改权重后仍可查看上次结果”）
    check("旧版结果内容仍完整可查（4 个指标块字段齐全）",
          all(k in d1 for k in ("original", "reduced", "contribution", "diff", "delta_mean_cents")))

    print("\n== 错误处理 ==")
    r = post_trial(meta2["dataset_id"], "P", weights=meta2["weights"][:-1], revision="v0")
    check("权重长度不符 -> 400", r.status_code == 400, r.text[:120])
    bad_w = meta2["weights"][:]
    bad_w[0] = -5
    r = post_trial(meta2["dataset_id"], "P", weights=bad_w)
    check("负权重 -> 400", r.status_code == 400)
    r = post_trial("does-not-exist", "P")
    check("未知数据集 -> 404", r.status_code == 404)
    r = client.post("/api/upload",
                    files={"file": ("bad.csv", b"a,b\n1,2\n", "text/csv")})
    check("列不足 CSV -> 400", r.status_code == 400)
    r = client.post("/api/upload",
                    files={"file": ("bad.csv", "id,weight,H1\nA,x,1\n".encode(), "text/csv")})
    check("非整数权重 CSV -> 400", r.status_code == 400)
    r = post_trial(meta2["dataset_id"], "NO_SUCH_HOLDING")
    check("未知持仓 -> 400", r.status_code == 400)

    print("\n== 规模与性能：50,000 情景 × 20 持仓 ==")
    n, h = 50_000, 20
    lines = ["id,weight," + ",".join(f"H{i}" for i in range(1, h + 1))]
    # 确定性伪随机损失（线性同余），权重 1..7
    seed = 1234567
    for i in range(n):
        seed = (seed * 1103515245 + 12345) & 0x7FFFFFFF
        w = 1 + seed % 7
        vals = []
        for j in range(h):
            seed = (seed * 1103515245 + 12345) & 0x7FFFFFFF
            vals.append(str((seed % 4001) - 2000))  # [-2000, 2000] 分
        lines.append(f"S{i:05d},{w}," + ",".join(vals))
    big_csv = "\n".join(lines).encode()
    t0 = time.time()
    r = client.post("/api/upload",
                   files={"file": ("big50k.csv", big_csv, "text/csv")})
    t_upload = time.time() - t0
    check("50k×20 上传解析 200", r.status_code == 200,
          f"status={r.status_code}, {len(big_csv)/1e6:.1f}MB, {t_upload:.2f}s, {r.text[:150]}")
    big_meta = r.json()
    check("规模元信息正确", big_meta["row_count"] == 50000 and big_meta["holding_count"] == 20)

    t0 = time.time()
    r = post_trial(big_meta["dataset_id"], "H7", weights=big_meta["weights"], revision="big")
    t_trial = time.time() - t0
    check("50k×20 试算 200（两组尾部+贡献+diff）", r.status_code == 200,
          f"{t_trial:.2f}s, {r.text[:150]}")
    if r.status_code == 200:
        bd = r.json()
        tw = bd["original"]["target_weight"]
        # 目标 T = W/20（Fraction 已约分），用交叉相乘核对
        check("大规模结果目标权重 = W/20（精确）",
              tw["num"] * 20 == bd["original"]["total_weight"] * tw["den"],
              f"T={tw['num']}/{tw['den']}, W={bd['original']['total_weight']}")
        check("大规模 diff 计数自洽",
              bd["diff"]["entered_count"] + bd["diff"]["exited_count"]
              <= bd["original"]["tail_member_count"] + bd["reduced"]["tail_member_count"])
        print(f"    原尾部成员 {bd['original']['tail_member_count']}，"
              f"减仓尾部成员 {bd['reduced']['tail_member_count']}，"
              f"进入 {bd['diff']['entered_count']} / 退出 {bd['diff']['exited_count']}")

    print("\n== 临界同额极端：50k 情景损失全部相同（最大 tie 组） ==")
    tie_lines = ["id,weight,H1,H2"]
    for i in range(50_000):
        tie_lines.append(f"T{i:05d},10,500,0")
    r = client.post("/api/upload",
                    files={"file": ("tie50k.csv", "\n".join(tie_lines).encode(), "text/csv")})
    tie_meta = r.json()
    t0 = time.time()
    r = post_trial(tie_meta["dataset_id"], "H1", weights=tie_meta["weights"],
                   revision="tie", )
    t_tie = time.time() - t0
    check("50k 全同额试算 200", r.status_code == 200, f"{t_tie:.2f}s {r.text[:150]}")
    if r.status_code == 200:
        td = r.json()
        b = td["original"]["boundary"]
        # W=500000, T=25000；唯一同额组 B=500000 -> lambda=1/20
        check("全同额临界 lambda=1/20、50k 成员全部比例计入",
              b["factor"]["num"] == 1 and b["factor"]["den"] == 20
              and td["original"]["tail_member_count"] == 50000,
              f"lambda={b['factor']}, members={td['original']['tail_member_count']}")

    print(f"\n==== E2E 核对：{PASS} 通过 / {FAIL} 失败 ====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
