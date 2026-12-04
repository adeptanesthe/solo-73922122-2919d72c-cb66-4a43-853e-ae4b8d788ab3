"""FastAPI 离线试算页后端。

路由：
  GET  /                       单页工作台（app/static/index.html）
  GET  /static/*               静态资源（本地，无任何外部 CDN）
  GET  /api/health             健康检查
  GET  /api/sample.csv         内置合成样例 CSV
  POST /api/upload             上传合成 CSV（multipart），返回数据集元信息
  GET  /api/datasets/{id}      查询已上传数据集元信息
  POST /api/trial              用请求携带的同一版权重，试算清零一笔持仓
  POST /api/trial/details      按表 + offset/limit 取一页明细（≤50 行/页）

数据集与“回看用”试算结果保存在进程内存中，均有固定上限（LRU 淘汰）。
被淘汰的试算结果只要原数据集仍在，可用发起时的权重快照按需重建，翻页不受影响。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .core import (
    CSVFormatError,
    DETAIL_PAGE_SIZE,
    DETAIL_TABLES,
    Dataset,
    MAX_HOLDINGS,
    MAX_SCENARIOS,
    TrialResult,
    detail_descriptor,
    detail_page_payload,
    detail_table_counts,
    parse_csv,
    run_trial,
    trial_id_for,
    trial_payload,
    weights_signature,
)

BASE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = BASE_DIR.parent
STATIC_DIR = BASE_DIR / "static"
SAMPLE_CSV = PROJECT_DIR / "sample" / "synthetic_portfolio.csv"

MAX_UPLOAD_BYTES = 64 * 1024 * 1024  # 5 万行 × 20 列的整数 CSV 远小于此
MAX_DATASETS_KEPT = 16
# 回看留存：最多 32 次试算结果、合计最多 120,000 行明细；超出按 LRU 淘汰。
# 两个都是固定常量，故留存内存有确定上限（不随请求次数增长）。
MAX_RETAINED_TRIALS = 32
MAX_RETAINED_DETAIL_ROWS = 120_000

app = FastAPI(
    title="减仓尾部试算工作台",
    description="离线 FastAPI 页面：上传合成 CSV，反复选择持仓试算清零，"
                "按 5% 总权重 + 临界同额同比例规则计算两组尾部加权均值。",
    version="1.0.0",
)

_datasets: dict[str, Dataset] = {}
_store_lock = threading.Lock()
_store_order: list[str] = []


@dataclass
class _RetainedTrial:
    result: TrialResult
    row_count: int  # 该结果明细占用行数（用于固定内存上限的计量）


# 回看与分页只依赖这些“发起时输入”；明细全部由它们确定性重算，
# 因此被淘汰后仍可重建出与当初逐字节一致的行顺序和精确值。
_trials: dict[str, _RetainedTrial] = {}
_trial_order: list[str] = []
_retained_rows = 0
_trial_lock = threading.Lock()


# ---------------------------------------------------------------------------
# 请求模型
# ---------------------------------------------------------------------------

class TrialRequest(BaseModel):
    dataset_id: str = Field(..., description="上传时获得的数据集 ID")
    holding: str = Field(..., description="持仓列名（或列序号字符串）")
    weights: list[int] | None = Field(
        default=None,
        description="发起试算时的权重版本（每行一个正整数）；原组合与减仓组合共用")
    revision: str | None = Field(default=None, description="客户端权重版本标签，原样回显")
    include_rows: bool = Field(
        default=True,
        description="兼容原有调用：是否在响应中内联尾部情景明细。"
                    "新流程用 summary_only=true 只看摘要，再按页取明细")
    summary_only: bool = Field(
        default=False,
        description="只返回指标、各表总行数与分页信息，不含任何明细行")
    retain: bool = Field(
        default=True,
        description="是否把本次结果留存到服务端回看缓存（固定内存上限，LRU 淘汰）")


class DetailRequest(BaseModel):
    dataset_id: str = Field(..., description="上传时获得的数据集 ID")
    holding: str = Field(..., description="该次试算的持仓（缓存重建时使用）")
    trial_id: str | None = Field(
        default=None, description="试算 ID；若缓存已淘汰，用它校验权重快照的一致性")
    weights: list[int] | None = Field(
        default=None,
        description="该次试算发起时的权重快照。回看旧记录时必须原样携带，"
                    "服务端绝不用当前权重替代")
    revision: str | None = Field(default=None, description="该次试算的权重版本标签")
    table: str = Field(..., description="original / reduced / entered / exited / factor_changed")
    offset: int = Field(default=0, ge=0, description="起始行（从 0 开始）")
    limit: int = Field(default=DETAIL_PAGE_SIZE, ge=1,
                       description=f"本页最多行数，上限 {DETAIL_PAGE_SIZE}")


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------

def _dataset_meta(ds: Dataset) -> dict[str, Any]:
    return {
        "dataset_id": ds.id,
        "source_name": ds.source_name,
        "row_count": ds.row_count,
        "holding_count": len(ds.holdings),
        "holdings": [{"key": h.key, "index": h.index} for h in ds.holdings],
        "ids": ds.ids,
        "weights": ds.weights,
        "total_weight": sum(ds.weights),
        "weights_signature": ds.canonical_weights_signature(),
        "limits": {"max_scenarios": MAX_SCENARIOS, "max_holdings": MAX_HOLDINGS},
    }


def _store_dataset(ds: Dataset) -> None:
    with _store_lock:
        _datasets[ds.id] = ds
        _store_order.append(ds.id)
        while len(_store_order) > MAX_DATASETS_KEPT:
            old_id = _store_order.pop(0)
            _datasets.pop(old_id, None)


def _get_dataset(dataset_id: str) -> Dataset:
    ds = _datasets.get(dataset_id)
    if ds is None:
        raise HTTPException(status_code=404,
                            detail=f"数据集不存在或已被服务端清理: {dataset_id}")
    return ds


def _validate_weights(weights: list[int] | None, ds: Dataset) -> list[int] | None:
    if weights is None:
        return None
    if len(weights) != ds.row_count:
        raise HTTPException(
            status_code=400,
            detail=f"weights 长度 {len(weights)} 与情景数 {ds.row_count} 不一致；"
                   f"每次试算必须携带发起时的完整权重版本")
    for i, w in enumerate(weights):
        if isinstance(w, bool) or not isinstance(w, int):
            raise HTTPException(status_code=400,
                                detail=f"第 {i + 1} 个权重不是整数: {w!r}")
        if w <= 0:
            raise HTTPException(status_code=400,
                                detail=f"第 {i + 1} 个权重必须为正整数，实际为 {w}")
    return list(weights)


# ---------------------------------------------------------------------------
# 回看缓存（固定内存上限的 LRU）
# ---------------------------------------------------------------------------

def _retained_row_count(result: TrialResult) -> int:
    counts = detail_table_counts(result)
    return sum(counts.values())


def _retain_trial(result: TrialResult) -> bool:
    """留存一次试算结果供回看；超过固定行数/条数上限时按 LRU 淘汰。"""
    global _retained_rows
    tid = result.trial_id
    rows = _retained_row_count(result)
    evicted: list[str] = []
    with _trial_lock:
        existing = _trials.pop(tid, None)
        if existing is not None:
            _retained_rows -= existing.row_count
            _trial_order.remove(tid)
        if rows > MAX_RETAINED_DETAIL_ROWS:
            # 单次结果的明细就超过整块预算：不留存，但服务端仍可用原数据集重建
            return False
        _trials[tid] = _RetainedTrial(result=result, row_count=rows)
        _trial_order.append(tid)
        _retained_rows += rows
        while len(_trial_order) > MAX_RETAINED_TRIALS:
            evicted.append(_trial_order.pop(0))
        while _retained_rows > MAX_RETAINED_DETAIL_ROWS and _trial_order:
            evicted.append(_trial_order.pop(0))
        for old in evicted:
            old_entry = _trials.pop(old, None)
            if old_entry is not None:
                _retained_rows -= old_entry.row_count
    return True


def _lookup_trial(tid: str) -> TrialResult | None:
    """命中则刷新 LRU 位置并返回；未命中返回 None（调用方再按快照重建）。"""
    with _trial_lock:
        entry = _trials.get(tid)
        if entry is None:
            return None
        try:
            _trial_order.remove(tid)
        except ValueError:  # pragma: no cover - 内部状态理应一致
            pass
        _trial_order.append(tid)
        return entry.result


def _trial_from_inputs(ds: Dataset, weights: list[int] | None,
                       holding: str, revision: str | None,
                       expected_trial_id: str | None) -> tuple[TrialResult, bool]:
    """按“发起时输入”重建一次试算。

    ``weights`` 缺失时回退到数据集的规范权重（与 /api/trial 原有语义一致）；
    但若指定了 trial_id 且与服务端规范权重算出的 ID 不符，说明该记录发起于
    另一版权重，必须显式携带快照，不能悄悄用当前权重。

    返回 ``(结果, 是否命中缓存)``；重建成功的结果会重新进入有上限的回看缓存，
    避免连续翻页时每页都重算整次试算。
    """
    try:
        if weights is None and expected_trial_id is not None:
            probe = trial_id_for(
                ds.id, holding, revision, ds.weights)
            if probe != expected_trial_id:
                raise HTTPException(
                    status_code=409,
                    detail="该试算记录的权重快照未随请求提供，且与服务端规范权重不同；"
                           "请携带发起时的完整 weights 快照再取明细")
        result = run_trial(ds, holding_key=holding, weights=weights,
                           revision=revision)
    except KeyError as exc:
        raise HTTPException(status_code=400, detail=str(exc).strip("'")) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if expected_trial_id is not None and result.trial_id != expected_trial_id:
        raise HTTPException(
            status_code=409,
            detail="请求中的权重/持仓/版本与 trial_id 不匹配（明细可能串到别的记录）")
    if expected_trial_id is not None:
        _retain_trial(result)  # 重新进入有上限的缓存（仍受固定内存上限约束）
    return result, False  # False = 本次不是缓存命中（按快照重建）


def _resolve_trial_for_details(req: DetailRequest) -> tuple[Dataset, TrialResult, bool]:
    ds = _get_dataset(req.dataset_id)
    weights = _validate_weights(req.weights, ds)
    if req.trial_id:
        hit = _lookup_trial(req.trial_id)
        if hit is not None:
            if hit.dataset_id != ds.id:
                raise HTTPException(status_code=409,
                                    detail="trial_id 不属于该数据集")
            if hit.holding_key != req.holding:
                raise HTTPException(
                    status_code=409,
                    detail=f"trial_id 对应持仓 {hit.holding_key}，与请求的 "
                           f"{req.holding} 不一致")
            if weights is not None and \
                    weights_signature(weights) != hit.weights_signature:
                raise HTTPException(
                    status_code=409,
                    detail="请求携带的权重快照与 trial_id 那次试算的权重不一致；"
                           "翻页必须使用该记录发起时的同一版权重")
            return ds, hit, True
        # 已淘汰：只要原数据集在，按发起时快照重建同一结果
        result, cached = _trial_from_inputs(ds, weights, req.holding,
                                            req.revision, req.trial_id)
        return ds, result, cached
    result, cached = _trial_from_inputs(ds, weights, req.holding, req.revision,
                                        None)
    return ds, result, cached


def _retention_stats() -> dict[str, Any]:
    with _trial_lock:
        return {
            "retained_trials": len(_trial_order),
            "retained_rows": _retained_rows,
            "max_retained_trials": MAX_RETAINED_TRIALS,
            "max_retained_detail_rows": MAX_RETAINED_DETAIL_ROWS,
        }


# ---------------------------------------------------------------------------
# 页面与静态资源
# ---------------------------------------------------------------------------

@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------

@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "tail-trial"}

@app.get("/api/sample.csv")
def sample_csv() -> FileResponse:
    if not SAMPLE_CSV.is_file():
        raise HTTPException(status_code=404, detail="内置合成样例文件缺失")
    return FileResponse(
        str(SAMPLE_CSV),
        media_type="text/csv; charset=utf-8",
        filename="synthetic_portfolio.csv",
    )


@app.post("/api/upload")
async def upload_csv(file: UploadFile = File(...)) -> dict[str, Any]:
    data = await file.read()
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413,
                            detail=f"CSV 超过 {MAX_UPLOAD_BYTES // 1024 // 1024}MB 上限")
    try:
        ds = parse_csv(data, source_name=file.filename or "upload.csv")
    except CSVFormatError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _store_dataset(ds)
    return _dataset_meta(ds)


@app.get("/api/datasets/{dataset_id}")
def get_dataset(dataset_id: str) -> dict[str, Any]:
    return _dataset_meta(_get_dataset(dataset_id))


@app.post("/api/trial")
def trial(req: TrialRequest) -> dict[str, Any]:
    ds = _get_dataset(req.dataset_id)
    weights = _validate_weights(req.weights, ds)
    try:
        result = run_trial(
            ds,
            holding_key=req.holding,
            weights=weights,
            revision=req.revision,
        )
    except KeyError as exc:
        raise HTTPException(status_code=400, detail=str(exc).strip("'")) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    retained = _retain_trial(result) if req.retain else False
    payload = trial_payload(result, include_rows=req.include_rows,
                            summary_only=req.summary_only)
    payload["retained"] = retained
    return JSONResponse(payload)


@app.post("/api/trial/details")
def trial_details(req: DetailRequest) -> dict[str, Any]:
    """按表与 offset/limit 返回一页明细，每次最多 50 行。

    行的小数级顺序与精确值与相同输入的完整 /api/trial 响应完全一致；
    权重只取本次请求携带的“发起时快照”，不回退到当前权重。
    """
    ds, result, cached = _resolve_trial_for_details(req)
    try:
        page = detail_page_payload(result, req.table, req.offset, req.limit)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # 该页是否来自服务端留存（hit）还是按原数据集 + 发起时快照重建（rebuilt）。
    # 两种路径的行顺序与精确值完全一致。
    page["cache"] = "hit" if cached else "rebuilt"
    return page


@app.get("/api/trial/details/limits")
def trial_detail_limits() -> dict[str, Any]:
    return {
        "page_size": DETAIL_PAGE_SIZE,
        "tables": list(DETAIL_TABLES),
        **_retention_stats(),
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="0.0.0.0", port=8000, reload=False)
