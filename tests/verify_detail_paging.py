"""按需取页 / 回看留存 / 明细一致性核对（FastAPI TestClient，需 fastapi 依赖）。

运行：PYTHONPATH=/tmp/pylibs python3 tests/verify_detail_paging.py

覆盖：
  * 首次响应（summary_only）只含指标、各表总行数与分页信息，不含明细行；
  * 明细按 offset/limit 取页，每次 ≤ 50 行；逐页拼起来与完整响应逐字节一致
    （顺序、精确分子分母、全部 5 张表，含 50k 规模）；
  * 改权重后回看旧记录：每页用的是那次试算发起时的权重快照；
  * 回看留存的内存上限固定；被 LRU 淘汰的记录只要原数据集还在仍可翻页
    （按快照重建，结果与当初完全一致）；快照缺失/不符时拒绝而不是串记录；
  * 取页失败可单独重试而摘要仍可看（接口返回明确错误，摘要独立返回成功）；
  * /api/trial 原有调用与响应字段保持不变。
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

import app.main as main_mod  # noqa: E402
from app.core import (  # noqa: E402
    DETAIL_PAGE_SIZE,
    DETAIL_TABLES,
    detail_page_payload,
    parse_csv,
    run_trial,
    trial_payload,
)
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


def upload_bytes(name: str, content: bytes):
    return client.post("/api/upload",
                       files={"file": (name, content, "text/csv")})


def post_trial(dataset_id, holding, weights=None, revision=None, **kw):
    body = {"dataset_id": dataset_id, "holding": holding, **kw}
    if weights is not None:
        body["weights"] = weights
    if revision is not None:
        body["revision"] = revision
    return client.post("/api/trial", json=body)


def fetch_page(dataset_id, holding, trial_id, weights, table, offset,
               limit=DETAIL_PAGE_SIZE, revision=None):
    body = {"dataset_id": dataset_id, "holding": holding,
            "trial_id": trial_id, "weights": weights, "table": table,
            "offset": offset, "limit": limit}
    if revision is not None:
        body["revision"] = revision
    return client.post("/api/trial/details", json=body)


def fetch_all_pages(dataset_id, holding, trial_id, weights, table,
                    total, revision=None):
    """按 50 行/页逐页取回，返回拼接后的全部行 + 每页字节数。"""
    rows, sizes = [], []
    offset = 0
    while offset < total or (total == 0 and offset == 0):
        r = fetch_page(dataset_id, holding, trial_id, weights, table, offset,
                       DETAIL_PAGE_SIZE, revision)
        assert r.status_code == 200, r.text[:200]
        page = r.json()
        assert page["returned"] <= DETAIL_PAGE_SIZE
        rows.extend(page["rows"])
        sizes.append(len(r.content))
        offset += page["returned"]
        if page["returned"] == 0:
            break
    return rows, sizes


def all_tables_from_trial(data):
    return {
        "original": data["original"]["scenarios"],
        "reduced": data["reduced"]["scenarios"],
        "entered": data["diff"]["entered"],
        "exited": data["diff"]["exited"],
        "factor_changed": data["diff"]["factor_changed"],
    }


def main() -> int:
    print("== 首次响应：只含指标 / 总行数 / 取页信息 ==")
    sample = (ROOT / "sample" / "synthetic_portfolio.csv").read_bytes()
    r = upload_bytes("sample.csv", sample)
    meta = r.json()
    dsid, w0 = meta["dataset_id"], meta["weights"]
    r = post_trial(dsid, "H1", weights=w0, revision="v0", summary_only=True)
    check("summary_only 200", r.status_code == 200, r.text[:150])
    d = r.json()
    check("摘要不含尾部明细行", "scenarios" not in d["original"]
          and "scenarios" not in d["reduced"])
    check("摘要不含进出/系数变化明细",
          all(k not in d["diff"] for k in ("entered", "exited", "factor_changed"))
          and all(d["diff"][k + "_count"] >= 0
                  for k in ("entered", "exited", "factor_changed")))
    check("摘要含四张指标与精确值",
          d["original"]["mean_loss_cents"]["text"] == "68000/7"
          and d["contribution"]["share_percent"] == "100.00")
    desc = d["detail"]
    check("detail 给出每表 total / page_size=50 / page_count",
          desc["page_size"] == DETAIL_PAGE_SIZE
          and desc["tables"]["original"]["total"] == 8
          and desc["tables"]["exited"]["total"] == 8
          and desc["tables"]["entered"]["total"] == 6
          and desc["tables"]["factor_changed"]["total"] == 0
          and desc["tables"]["original"]["page_count"] == 1)
    check("摘要响应体积远小于完整响应",
          len(r.content) < 4000, f"{len(r.content)} bytes")
    check("trial_id 稳定且随输入变化",
          d["trial_id"] == d["detail"]["trial_id"] and len(d["trial_id"]) == 32)

    print("\n== 原有 /api/trial 调用与响应兼容 ==")
    r_old = post_trial(dsid, "H1", weights=w0, revision="v0")
    full = r_old.json()
    check("不带新参数仍是完整响应", r_old.status_code == 200
          and "scenarios" in full["original"] and "entered" in full["diff"])
    check("原有字段全部保留",
          all(k in full for k in ("dataset_id", "holding", "revision",
                                  "weights_signature", "request_weights_signature",
                                  "original", "reduced", "delta_mean_cents",
                                  "delta_mean_yuan", "contribution", "diff",
                                  "limits"))
          and full["request_weights_signature"] == full["weights_signature"]
          and full["revision"] == "v0")
    check("原有精确值与基线一致",
          full["original"]["mean_loss_cents"]["text"] == "68000/7"
          and full["original"]["boundary"]["factor"]["text"] == "2/5")
    r_old2 = post_trial(dsid, "H1", weights=w0, include_rows=False)
    check("include_rows=false 兼容（尾部不带 scenarios）",
          r_old2.status_code == 200
          and "scenarios" not in r_old2.json()["original"])

    print("\n== 明细按页取：顺序与精确值和完整试算一致 ==")
    full_tables = all_tables_from_trial(full)
    for table in DETAIL_TABLES:
        expected = full_tables[table]
        rows, sizes = fetch_all_pages(dsid, "H1", d["trial_id"], w0, table,
                                      len(expected), revision="v0")
        check(f"{table}: 逐页拼接 == 完整响应的该表（{len(expected)} 行）",
              rows == expected, f"rows={len(rows)}")
        check(f"{table}: 每页请求返回 ≤ 50 行", all(s and s < 4096 for s in sizes)
              if expected else True, f"page bytes={sizes}")
        if expected:
            check(f"{table}: 单页一次最多 {DETAIL_PAGE_SIZE} 行",
                  len(fetch_page(dsid, "H1", d["trial_id"], w0, table, 0,
                                 DETAIL_PAGE_SIZE).json()["rows"]) <= DETAIL_PAGE_SIZE)
    # 超过 50 例的 offset/limit 语义
    r = fetch_page(dsid, "H1", d["trial_id"], w0, "original", 0, 51)
    check("limit=51 被拒（每次最多 50 行）", r.status_code == 400, r.text[:120])
    r = fetch_page(dsid, "H1", d["trial_id"], w0, "original", 8, 50)
    check("offset 越过末行返回空页而不是报错",
          r.status_code == 200 and r.json()["returned"] == 0
          and r.json()["has_more"] is False)
    r = fetch_page(dsid, "H1", d["trial_id"], w0, "bogus", 0)
    check("未知明细表 -> 400", r.status_code == 400)

    print("\n== 50,000 情景：只取所需页、拼回与完整响应一致 ==")
    n, h = 50_000, 20
    lines = ["id,weight," + ",".join(f"H{i}" for i in range(1, h + 1))]
    seed = 987654
    for i in range(n):
        seed = (seed * 1103515245 + 12345) & 0x7FFFFFFF
        w = 1 + seed % 7
        vals = []
        for _j in range(h):
            seed = (seed * 1103515245 + 12345) & 0x7FFFFFFF
            vals.append(str((seed % 4001) - 2000))
        lines.append(f"S{i:05d},{w}," + ",".join(vals))
    big_csv = "\n".join(lines).encode()
    t0 = time.time()
    r = upload_bytes("big50k.csv", big_csv)
    t_up = time.time() - t0
    bm = r.json()
    check("50k×20 上传 200", r.status_code == 200 and bm["row_count"] == 50000,
          f"{t_up:.2f}s {len(big_csv)/1e6:.1f}MB")
    bd, bwg = bm["dataset_id"], bm["weights"]

    t0 = time.time()
    r = post_trial(bd, "H7", weights=bwg, revision="big", summary_only=True,
                   retain=False)
    t_sum = time.time() - t0
    bs = r.json()
    check("50k 摘要 200 且不含明细", r.status_code == 200
          and "scenarios" not in bs["original"], f"{t_sum:.2f}s")
    sum_bytes = len(r.content)
    check("50k 摘要响应体积很小（明细不在首次响应里）",
          sum_bytes < 6000, f"summary={sum_bytes} bytes")

    # 完整响应做对照（retain=False，避免占用回看缓存）
    t0 = time.time()
    r = post_trial(bd, "H7", weights=bwg, revision="big", retain=False)
    t_full = time.time() - t0
    bf = r.json()
    check("50k 完整响应 200", r.status_code == 200, f"{t_full:.2f}s")
    full_bytes = len(r.content)

    tables = all_tables_from_trial(bf)
    total_detail_rows = sum(len(v) for v in tables.values())
    bytes_pages = 0
    pages_fetched = 0
    for table in DETAIL_TABLES:
        expected = tables[table]
        if not expected:
            continue
        t0 = time.time()
        rows, sizes = fetch_all_pages(bd, "H7", bs["trial_id"], bwg, table,
                                      len(expected), revision="big")
        bytes_pages += sum(sizes)
        pages_fetched += len(sizes)
        check(f"50k {table}: 逐页拼接 == 完整响应（{len(expected)} 行，"
              f"{len(sizes)} 页）", rows == expected,
              f"{time.time()-t0:.2f}s")
    print(f"    50k: 完整响应 {full_bytes} B / 摘要 {sum_bytes} B / "
          f"明细共 {total_detail_rows} 行、{pages_fetched} 页")
    print(f"    50k: 明细逐页传输合计 {bytes_pages} B（{pages_fetched} 页、"
          f"每页 ≤50 行），完整内联为 {full_bytes} B；"
          f"只打开原尾部第 1 页时仅需 1 页")
    # 只取需要的一页时的传输量
    r = fetch_page(bd, "H7", bs["trial_id"], bwg, "original", 0, DETAIL_PAGE_SIZE,
                   revision="big")
    one_page = len(r.content)
    print(f"    50k: 摘要 + 原尾部第 1 页 = {sum_bytes + one_page} B "
          f"(vs 完整 {full_bytes} B)")
    check("按需取一页的传输量显著小于完整内联",
          one_page < full_bytes / 3,
          f"one_page={one_page} full={full_bytes}")

    print("\n== 改权重后回看旧记录：每页仍用发起时的权重 ==")
    w_old = w0[:]
    w_new = w0[:]
    w_new[meta["ids"].index("S009")] = 5000
    r = post_trial(dsid, "H1", weights=w_new, revision="v1", summary_only=True)
    newd = r.json()
    check("v1 试算产生新 trial_id 且总权重变化",
          newd["trial_id"] != d["trial_id"]
          and newd["original"]["total_weight"] == 16100)
    old_rows, _ = fetch_all_pages(dsid, "H1", d["trial_id"], w_old, "original",
                                  full["original"]["tail_member_count"],
                                  revision="v0")
    check("用旧快照回看旧记录，明细与旧完整响应逐字节一致",
          old_rows == full["original"]["scenarios"])
    # 若误用新权重去取旧记录，服务端必须拒绝（缓存命中时 409）
    r = fetch_page(dsid, "H1", d["trial_id"], w_new, "original", 0, 50,
                   revision="v0")
    check("旧记录 + 新权重快照 -> 409 而不是串记录",
          r.status_code == 409, r.text[:150])
    # 新记录用新快照，明细与 v1 完整响应一致
    r = post_trial(dsid, "H1", weights=w_new, revision="v1")
    v1full = r.json()
    new_rows, _ = fetch_all_pages(dsid, "H1", newd["trial_id"], w_new,
                                  "original",
                                  v1full["original"]["tail_member_count"],
                                  revision="v1")
    check("新记录用新快照取页与 v1 完整响应一致",
          new_rows == v1full["original"]["scenarios"])
    check("新旧两版权重取出的原尾部不同（确实按各自版本）",
          old_rows != new_rows)

    print("\n== 回看留存：固定内存上限 + 淘汰后仍可翻页 ==")
    limits = client.get("/api/trial/details/limits").json()
    check("留存上限为固定常量",
          limits["max_retained_trials"] == 32
          and limits["max_retained_detail_rows"] == 120000
          and limits["page_size"] == 50)
    # 直接对核心层做“淘汰后重建”核对（不依赖 API 的全局状态）
    ds_obj = parse_csv(sample, source_name="sample.csv")
    tr = run_trial(ds_obj, "H1")
    pg_a = detail_page_payload(tr, "entered", 0, 50)
    # 模拟“缓存已被淘汰”：同一数据集对象按同一份权重快照重算
    tr2 = run_trial(ds_obj, "H1", weights=ds_obj.weights[:])
    pg_b = detail_page_payload(tr2, "entered", 0, 50)
    check("重建（同一输入/同一权重快照）得到相同 trial_id 与相同行",
          tr2.trial_id == tr.trial_id and pg_b["rows"] == pg_a["rows"])

    # 触发真实 LRU 淘汰：连续多次不同 revision 的试算，旧条目被逐出后仍可重建
    old_tid, old_weights = d["trial_id"], w_old
    for k in range(main_mod.MAX_RETAINED_TRIALS + 4):
        rr = post_trial(dsid, "H1", weights=w_new, revision=f"churn{k}",
                        summary_only=True)
        assert rr.status_code == 200, rr.text[:120]
    stats = client.get("/api/trial/details/limits").json()
    check("留存条数受固定上限约束（不会无限增长）",
          stats["retained_trials"] <= main_mod.MAX_RETAINED_TRIALS
          and stats["retained_rows"] <= main_mod.MAX_RETAINED_DETAIL_ROWS,
          f"{stats['retained_trials']} 条 / {stats['retained_rows']} 行")
    old_page, _sz = fetch_all_pages(dsid, "H1", old_tid, old_weights, "original",
                                    full["original"]["tail_member_count"],
                                    revision="v0")
    check("被淘汰的旧记录只要数据集还在，仍可翻页且内容一致",
          old_page == full["original"]["scenarios"])
    # 再淘汰一次（上一步取页会把旧结果重新放回缓存）
    for k in range(main_mod.MAX_RETAINED_TRIALS + 2):
        rr = post_trial(dsid, "H1", weights=w_new, revision=f"churn2-{k}",
                        summary_only=True)
        assert rr.status_code == 200, rr.text[:120]
    # 快照缺失且与服务端规范权重不符 -> 409，绝不悄悄用当前权重
    r = client.post("/api/trial/details",
                    json={"dataset_id": dsid, "holding": "H1",
                          "trial_id": old_tid, "table": "original",
                          "offset": 0, "limit": 50})
    check("淘汰后不携带权重快照 -> 409（不串到别的权重）",
          r.status_code == 409, r.text[:150])
    # 带对快照、但 trial_id 被篡改 -> 409
    r = fetch_page(dsid, "H1", "deadbeef" * 4, old_weights, "original", 0, 50,
                   revision="v0")
    check("trial_id 与快照不匹配 -> 409", r.status_code == 409, r.text[:150])
    # 数据集被清理则明细不可重建（404）
    r = client.post("/api/trial/details",
                    json={"dataset_id": "no-such-ds", "holding": "H1",
                          "table": "original", "offset": 0})
    check("数据集不在 -> 404", r.status_code == 404)

    print("\n== 取页失败可单独重试、摘要仍可看 ==")
    r = fetch_page(dsid, "H1", d["trial_id"], w_old, "original", 0, 50,
                   revision="v0")
    # 先让一页失败（超限），再重试正确页：摘要数据独立于明细请求
    bad = fetch_page(dsid, "H1", d["trial_id"], w_old, "original", 0, 5000)
    check("越界 limit 的取页失败是独立错误（400）", bad.status_code == 400, f"{bad.status_code} {bad.text[:120]}")
    again = post_trial(dsid, "H1", weights=w_old, revision="v0",
                       summary_only=True, retain=False)
    check("取页失败后摘要仍可另行获取并完整",
          again.status_code == 200
          and again.json()["original"]["mean_loss_cents"]["text"] == "68000/7")
    ok = fetch_page(dsid, "H1", d["trial_id"], w_old, "original", 0, 50,
                    revision="v0")
    check("同一页随后可成功重试", ok.status_code == 200
          and ok.json()["rows"][0]["id"] == "S001")

    print("\n== 明细页 JSON 与完整响应的行逐字段一致（无额外/缺失字段）==")
    r = fetch_page(dsid, "H1", d["trial_id"], w_old, "original", 0, 50,
                   revision="v0")
    row = r.json()["rows"][0]
    check("尾部行字段集合与完整响应相同",
          set(row) == set(full["original"]["scenarios"][0]),
          f"{sorted(row)}")
    r = fetch_page(dsid, "H1", d["trial_id"], w_old, "exited", 0, 50,
                   revision="v0")
    row2 = r.json()["rows"][0]
    check("退出/进入行字段集合与完整响应相同（含系数分数对）",
          set(row2) == set(full["diff"]["exited"][0])
          and row2["orig_factor"] == full["diff"]["exited"][0]["orig_factor"],
          f"{sorted(row2)}")

    print(f"\n==== 明细分页核对：{PASS} 通过 / {FAIL} 失败 ====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
