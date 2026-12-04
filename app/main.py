"""FastAPI 离线试算页后端。

路由：
  GET  /                       单页工作台（app/static/index.html）
  GET  /static/*               静态资源（本地，无任何外部 CDN）
  GET  /api/health             健康检查
  GET  /api/sample.csv         内置合成样例 CSV
  POST /api/upload             上传合成 CSV（multipart），返回数据集元信息
  GET  /api/datasets/{id}      查询已上传数据集元信息
  POST /api/trial              用请求携带的同一版权重，试算清零一笔持仓

数据集保存在进程内存中（离线、单用户工作台），重启即清空。
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .core import (
    CSVFormatError,
    Dataset,
    DatasetNotFound,
    MAX_HOLDINGS,
    MAX_SCENARIOS,
    parse_csv,
    run_trial,
    trial_payload,
    weights_signature,
)

BASE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = BASE_DIR.parent
STATIC_DIR = BASE_DIR / "static"
SAMPLE_CSV = PROJECT_DIR / "sample" / "synthetic_portfolio.csv"

MAX_UPLOAD_BYTES = 64 * 1024 * 1024  # 5 万行 × 20 列的整数 CSV 远小于此
MAX_DATASETS_KEPT = 16

app = FastAPI(
    title="减仓尾部试算工作台",
    description="离线 FastAPI 页面：上传合成 CSV，反复选择持仓试算清零，"
                "按 5% 总权重 + 临界同额同比例规则计算两组尾部加权均值。",
    version="1.0.0",
)

_datasets: dict[str, Dataset] = {}
_store_lock = threading.Lock()
_store_order: list[str] = []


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
    include_rows: bool = Field(default=True, description="是否返回尾部情景明细")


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
    payload = trial_payload(result, include_rows=req.include_rows)
    # 服务端再算一次签名，便于客户端/测试核对两边使用的是同一版权重
    payload["request_weights_signature"] = weights_signature(
        result.weights)
    return JSONResponse(payload)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="0.0.0.0", port=8000, reload=False)
