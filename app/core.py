"""离线减仓尾部试算核心算法。

规则（与任务说明一一对应）：

* CSV 每行 = 一个情景：情景编号、正整数权重、若干笔持仓的损失（整数分，可为负）。
* 对任意一个组合（原组合 / 清零某持仓后的减仓组合），逐情景计算组合损失
  ``L_s = Σ_h loss[s, h]``（减仓组合即把所选持仓那一列视为 0）。
* 按损失从高到低排序，取总权重的 5%（``T = W / 20``）。
* 临界处与截止损失同额的情景视为一个同额组：若整组纳入会越过 T，则该组所有
  情景按同一比例 ``lambda = (T - A) / B`` 计入（A 为已全额纳入权重，B 为同额组
  总权重），即“按原权重同比例计入”。
* 尾部加权均值 = ``Σ f_s * w_s * L_s / T``，其中 f_s 为计入系数（全额=1，
  临界组=lambda）。全程使用 :class:`fractions.Fraction` 精确计算，不提前舍入。
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
import uuid
from dataclasses import dataclass, field
from fractions import Fraction
from time import time
from typing import Any, Iterable

MAX_SCENARIOS = 50_000
MAX_HOLDINGS = 20
TAIL_RATIO = Fraction(1, 20)  # 5%

_ID_HEADERS = {"scenario_id", "scenario id", "id", "sid", "scenario",
               "情景编号", "场景编号", "编号", "情景id"}
_WEIGHT_HEADERS = {"weight", "weights", "w", "wt", "权重", "权数", "权值"}

_INT_RE = re.compile(r"^[+-]?[0-9]+$")


class CSVFormatError(ValueError):
    """CSV 结构或数值不合法。"""


class DatasetNotFound(KeyError):
    pass


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Holding:
    key: str          # 列名（唯一），也是 API 中选择持仓的标识
    index: int        # 在 holdings 列表中的序号
    losses: tuple[int, ...]  # 每个情景下该持仓的损失（整数分）


@dataclass
class Dataset:
    id: str
    source_name: str
    ids: list[str]
    weights: list[int]              # 上传时的原始权重（规范版本）
    holdings: list[Holding]
    base_loss: list[int]            # 原组合每情景损失 = 全部持仓损失之和
    created_at: float = field(default_factory=time)

    @property
    def row_count(self) -> int:
        return len(self.ids)

    def holding(self, key: str) -> Holding:
        for h in self.holdings:
            if h.key == key:
                return h
        # 宽容：允许用序号字符串 "0".."19" 选择
        if re.fullmatch(r"[0-9]+", key):
            idx = int(key)
            if 0 <= idx < len(self.holdings):
                return self.holdings[idx]
        raise KeyError(f"未知持仓: {key!r}")

    def canonical_weights_signature(self) -> str:
        return weights_signature(self.weights)


def weights_signature(weights: Iterable[int]) -> str:
    """权重向量的稳定 SHA-256 签名，用于核对“同一版权重”。"""
    h = hashlib.sha256()
    for w in weights:
        h.update(str(int(w)).encode("ascii"))
        h.update(b",")
    return h.hexdigest()


def trial_id_for(
    dataset_id: str,
    holding: str,
    revision: str | None,
    weights: Iterable[int],
) -> str:
    """一次试算的稳定标识：相同输入（数据集/持仓/版本/权重快照）得到相同 ID。

    该 ID 既用于服务端分页缓存，也让客户端在缓存被淘汰后携带发起时的
    权重快照重建同一试算。
    """
    h = hashlib.sha256()
    h.update(b"tail-trial\0")
    h.update(dataset_id.encode("utf-8"))
    h.update(b"\0")
    h.update(holding.encode("utf-8"))
    h.update(b"\0")
    h.update((revision or "").encode("utf-8"))
    h.update(b"\0")
    h.update(weights_signature(weights).encode("ascii"))
    return h.hexdigest()[:32]


# ---------------------------------------------------------------------------
# CSV 解析
# ---------------------------------------------------------------------------

def _parse_int_cell(cell: str, what: str, row_no: int, col: str) -> int:
    s = cell.strip()
    if not _INT_RE.match(s):
        raise CSVFormatError(
            f"第 {row_no} 行 {col} 列的{what}不是整数: {cell!r}")
    return int(s)


def parse_csv(content: bytes | str, source_name: str = "upload.csv") -> Dataset:
    """解析合成 CSV 为 :class:`Dataset`。

    表头约定（中英文均可识别）：第一列为情景编号（表头可为 scenario_id / 情景编号
    等），第二列为正整数权重（weight / 权重），其余每列一笔持仓，列名即持仓名，
    单元格为整数分损失（可负）。
    """
    if isinstance(content, bytes):
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = content.decode("utf-8", errors="replace")
    else:
        text = content

    if not text.strip():
        raise CSVFormatError("CSV 内容为空")

    reader = csv.reader(io.StringIO(text))
    try:
        rows = list(reader)
    except csv.Error as exc:  # pragma: no cover - 极端畸形 CSV
        raise CSVFormatError(f"CSV 解析失败: {exc}") from exc

    if not rows:
        raise CSVFormatError("CSV 缺少表头行")

    header = [c.strip() for c in rows[0]]
    if len(header) < 3:
        raise CSVFormatError(
            "表头至少需要 3 列：情景编号、权重、至少一笔持仓损失")

    lower = [h.lower() for h in header]
    id_idx = next((i for i, h in enumerate(lower) if h in _ID_HEADERS), 0)
    weight_idx = next((i for i, h in enumerate(lower) if h in _WEIGHT_HEADERS), 1)
    if id_idx == weight_idx:
        # 两个别名撞在同一列时退回位置约定
        id_idx, weight_idx = 0, 1
    holding_idx = [i for i in range(len(header))
                   if i not in (id_idx, weight_idx)]

    if not holding_idx:
        raise CSVFormatError("未找到任何持仓损失列")
    if len(holding_idx) > MAX_HOLDINGS:
        raise CSVFormatError(
            f"持仓最多 {MAX_HOLDINGS} 笔，当前 {len(holding_idx)} 笔")

    holding_keys: list[str] = []
    seen_keys: set[str] = set()
    for i in holding_idx:
        key = header[i]
        if not key:
            key = f"H{i + 1}"  # 空表头给一个兜底名
        if key in seen_keys:
            raise CSVFormatError(f"持仓列名重复: {key!r}")
        seen_keys.add(key)
        holding_keys.append(key)

    ids: list[str] = []
    weights: list[int] = []
    loss_cols: list[list[int]] = [[] for _ in holding_idx]
    base_loss: list[int] = []
    seen_ids: set[str] = set()

    for r, row in enumerate(rows[1:], start=2):
        if not row or all((c is None or c.strip() == "") for c in row):
            continue  # 跳过末尾/中间的纯空行
        if len(row) != len(header):
            raise CSVFormatError(
                f"第 {r} 行有 {len(row)} 个字段，表头有 {len(header)} 列")
        sid = row[id_idx].strip()
        if not sid:
            raise CSVFormatError(f"第 {r} 行情景编号为空")
        if sid in seen_ids:
            raise CSVFormatError(f"情景编号重复: {sid!r}（第 {r} 行）")
        seen_ids.add(sid)

        w = _parse_int_cell(row[weight_idx], "权重", r, header[weight_idx] or "weight")
        if w <= 0:
            raise CSVFormatError(f"第 {r} 行权重必须为正整数，实际为 {w}")

        row_total = 0
        for j, ci in enumerate(holding_idx):
            loss = _parse_int_cell(row[ci], "持仓损失", r, holding_keys[j])
            loss_cols[j].append(loss)
            row_total += loss

        ids.append(sid)
        weights.append(w)
        base_loss.append(row_total)

    if not ids:
        raise CSVFormatError("CSV 没有任何数据行")
    if len(ids) > MAX_SCENARIOS:
        raise CSVFormatError(
            f"情景最多 {MAX_SCENARIOS} 个，当前 {len(ids)} 个")

    holdings = [
        Holding(key=holding_keys[j], index=j, losses=tuple(loss_cols[j]))
        for j in range(len(holding_idx))
    ]
    return Dataset(
        id=uuid.uuid4().hex,
        source_name=source_name,
        ids=ids,
        weights=weights,
        holdings=holdings,
        base_loss=base_loss,
    )


# ---------------------------------------------------------------------------
# 尾部选择（精确比例规则）
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TailRow:
    """尾部中一个情景的计入情况。factor = f_s（Fraction，1 表示全额）。"""
    id: str
    loss: int
    weight: int
    factor: Fraction

    @property
    def included_weight(self) -> Fraction:
        return self.factor * self.weight

    @property
    def weighted_loss(self) -> Fraction:
        return self.factor * self.weight * self.loss


@dataclass
class BoundaryInfo:
    loss: int                 # 临界同额组的损失值（截止损失）
    group_size: int           # 同额组情景数
    group_weight: int         # 同额组原始权重合计 B
    factor: Fraction          # 同额组统一计入比例 lambda
    partial: bool             # False 表示恰好整组全额达到 5%


@dataclass
class TailResult:
    total_weight: int
    target_weight: Fraction
    cutoff_loss: int
    boundary: BoundaryInfo
    rows: list[TailRow]
    mean_loss: Fraction       # 尾部加权均值（整数分单位），精确值

    @property
    def full_count(self) -> int:
        return sum(1 for r in self.rows if r.factor == 1)

    @property
    def partial_count(self) -> int:
        return sum(1 for r in self.rows if r.factor < 1)

    def factor_of(self, sid: str) -> Fraction | None:
        for r in self.rows:
            if r.id == sid:
                return r.factor
        return None


def select_tail(
    ids: list[str],
    weights: list[int],
    losses: list[int],
    ratio: Fraction = TAIL_RATIO,
) -> TailResult:
    """按“损失降序 + 临界同额同比例”规则选出尾部并计算精确加权均值。

    ``ratio`` 默认 1/20（5%）。返回的 ``rows`` 按损失降序、同额按编号排序，
    只包含计入系数 > 0 的情景（即尾部成员；临界组全体都以同一 lambda 计入）。
    """
    if len(ids) != len(weights) or len(ids) != len(losses):
        raise ValueError("ids / weights / losses 长度不一致")
    if not ids:
        raise ValueError("空情景集合")
    if any((not isinstance(w, int)) or isinstance(w, bool) or w <= 0
           for w in weights):
        raise ValueError("权重必须全部为正整数")

    w_total = sum(weights)
    # 目标权重 T = ratio * W；ratio = p/q（默认 1/20）
    p, q = ratio.numerator, ratio.denominator
    target = Fraction(w_total * p, q)

    ordered = sorted(
        zip(losses, weights, ids),
        key=lambda t: (-t[0], t[2]),  # 损失从高到低；同额按编号确定性排序
    )

    rows: list[TailRow] = []
    acc_weight = 0          # 已全额纳入的权重 A（整数）
    boundary: BoundaryInfo | None = None
    cutoff = ordered[0][0]

    i = 0
    n = len(ordered)
    while i < n:
        loss = ordered[i][0]
        j = i + 1
        group_weight = ordered[i][1]
        while j < n and ordered[j][0] == loss:
            group_weight += ordered[j][1]
            j += 1

        # 整组纳入后是否仍不超过目标：(A + B) * q <= W * p
        if (acc_weight + group_weight) * q <= w_total * p:
            for k in range(i, j):
                l, w, sid = ordered[k]
                rows.append(TailRow(id=sid, loss=l, weight=w, factor=Fraction(1)))
            acc_weight += group_weight
            cutoff = loss
            if acc_weight * q == w_total * p:
                # 恰好在该同额组结束时达到 5%：该组全额计入，无比例折减
                boundary = BoundaryInfo(
                    loss=loss, group_size=j - i, group_weight=group_weight,
                    factor=Fraction(1), partial=False)
                i = j
                break
            i = j
            continue

        # 临界同额组：lambda = (T - A) / B = (W*p - A*q) / (B*q)
        lam = Fraction(w_total * p - acc_weight * q, group_weight * q)
        if not (0 < lam <= 1):  # 理论上必然成立
            raise RuntimeError(f"临界比例异常: lambda={lam}")
        for k in range(i, j):
            l, w, sid = ordered[k]
            rows.append(TailRow(id=sid, loss=l, weight=w, factor=lam))
        cutoff = loss
        boundary = BoundaryInfo(
            loss=loss, group_size=j - i, group_weight=group_weight,
            factor=lam, partial=True)
        i = j
        break

    if boundary is None:  # pragma: no cover - 数学上不可达
        raise RuntimeError("未能确定尾部临界组")

    included_weight = sum((r.included_weight for r in rows), Fraction(0))
    weighted_loss_sum = sum((r.weighted_loss for r in rows), Fraction(0))
    # 构造保证：计入权重合计恰好等于 T
    if included_weight != target:
        raise RuntimeError(
            f"尾部权重合计 {included_weight} != 目标 {target}")
    mean_loss = weighted_loss_sum / included_weight
    return TailResult(
        total_weight=w_total,
        target_weight=target,
        cutoff_loss=cutoff,
        boundary=boundary,
        rows=rows,
        mean_loss=mean_loss,
    )


# ---------------------------------------------------------------------------
# 一次试算：原组合 vs 清零所选持仓后的减仓组合
# ---------------------------------------------------------------------------

@dataclass
class DiffRow:
    id: str
    weight: int
    orig_loss: int
    reduced_loss: int
    orig_factor: Fraction | None   # None 表示不在原尾部（系数 0）
    reduced_factor: Fraction | None


@dataclass
class TrialResult:
    dataset_id: str
    holding_key: str
    revision: str | None
    weights_signature: str
    request_weights_signature: str
    trial_id: str
    weights: list[int]
    original: TailResult
    reduced: TailResult
    contribution_cents: Fraction
    contribution_share: Fraction | None
    entered: list[DiffRow]
    exited: list[DiffRow]
    factor_changed: list[DiffRow]


def _diff_rows(
    ids: list[str],
    weights: list[int],
    orig_losses: list[int],
    red_losses: list[int],
    orig_tail: TailResult,
    red_tail: TailResult,
) -> tuple[list[DiffRow], list[DiffRow], list[DiffRow]]:
    o_map = {r.id: r for r in orig_tail.rows}
    r_map = {r.id: r for r in red_tail.rows}

    entered: list[DiffRow] = []
    exited: list[DiffRow] = []
    changed: list[DiffRow] = []

    for i, sid in enumerate(ids):
        o = o_map.get(sid)
        r = r_map.get(sid)
        common = dict(id=sid, weight=weights[i],
                      orig_loss=orig_losses[i], reduced_loss=red_losses[i])
        if o is None and r is not None:
            entered.append(DiffRow(orig_factor=None,
                                   reduced_factor=r.factor, **common))
        elif o is not None and r is None:
            exited.append(DiffRow(orig_factor=o.factor,
                                 reduced_factor=None, **common))
        elif o is not None and r is not None and o.factor != r.factor:
            changed.append(DiffRow(orig_factor=o.factor,
                                   reduced_factor=r.factor, **common))

    entered.sort(key=lambda d: (-d.reduced_loss, d.id))
    exited.sort(key=lambda d: (-d.orig_loss, d.id))
    changed.sort(key=lambda d: d.id)
    return entered, exited, changed


def run_trial(
    dataset: Dataset,
    holding_key: str,
    weights: list[int] | None = None,
    revision: str | None = None,
) -> TrialResult:
    """对一笔持仓执行“清零试算”。

    原组合与减仓组合使用**同一个** ``weights`` 向量（发起时的同一版权重）。
    """
    h = dataset.holding(holding_key)
    w = list(dataset.weights if weights is None else weights)
    if len(w) != dataset.row_count:
        raise ValueError(
            f"权重数量 {len(w)} 与情景数 {dataset.row_count} 不一致")
    if any((not isinstance(x, int)) or isinstance(x, bool) or x <= 0 for x in w):
        raise ValueError("权重必须全部为正整数")

    orig_tail = select_tail(dataset.ids, w, dataset.base_loss)
    reduced_losses = [
        base - loss_k for base, loss_k in zip(dataset.base_loss, h.losses)
    ]
    red_tail = select_tail(dataset.ids, w, reduced_losses)

    # 所选持仓按【原尾部计入权重】算出的贡献（单位：分/单位权重）：
    # C_k = Σ_s f^orig_s * w_s * loss[s,k] / T_orig
    orig_factor = {r.id: r.factor for r in orig_tail.rows}
    contrib_num = Fraction(0)
    for i, sid in enumerate(dataset.ids):
        f = orig_factor.get(sid)
        if f is not None:
            contrib_num += f * w[i] * h.losses[i]
    contribution = contrib_num / orig_tail.target_weight

    orig_mean = orig_tail.mean_loss
    share: Fraction | None = None
    if orig_mean != 0:
        share = contribution / orig_mean

    entered, exited, changed = _diff_rows(
        dataset.ids, w, dataset.base_loss, reduced_losses,
        orig_tail, red_tail)

    sig = weights_signature(w)
    return TrialResult(
        dataset_id=dataset.id,
        holding_key=h.key,
        revision=revision,
        weights_signature=sig,
        request_weights_signature=sig,
        trial_id=trial_id_for(dataset.id, h.key, revision, w),
        weights=w,
        original=orig_tail,
        reduced=red_tail,
        contribution_cents=contribution,
        contribution_share=share,
        entered=entered,
        exited=exited,
        factor_changed=changed,
    )


# ---------------------------------------------------------------------------
# 序列化（Fraction -> 精确分子/分母 + 固定位小数显示串）
# ---------------------------------------------------------------------------

def frac_parts(f: Fraction) -> dict[str, int]:
    return {"num": f.numerator, "den": f.denominator}


def format_fraction(f: Fraction, places: int = 6) -> str:
    """精确分数 -> 固定小数位字符串（对显示值做四舍五入，计算本身不经过它）。"""
    if places < 0:
        raise ValueError("places must be >= 0")
    scale = 10 ** places
    n, d = f.numerator, f.denominator
    sign = "-" if n < 0 else ""
    q, rem = divmod(abs(n) * scale, d)
    if 2 * rem >= d:  # 半进一（half-up，对绝对值）
        q += 1
    if places == 0:
        return f"{sign}{q}"
    s = str(q).zfill(places + 1)
    return f"{sign}{s[:-places]}.{s[-places:]}"


def fraction_payload(f: Fraction, decimal_places: int = 6) -> dict[str, Any]:
    return {
        "num": f.numerator,
        "den": f.denominator,
        "text": f"{f.numerator}/{f.denominator}",
        "decimal": format_fraction(f, decimal_places),
    }


DETAIL_PAGE_SIZE = 50
DETAIL_TABLES = ("original", "reduced", "entered", "exited", "factor_changed")


def tail_row_payload(r: TailRow) -> dict[str, Any]:
    return {
        "id": r.id,
        "loss": r.loss,
        "weight": r.weight,
        "fn": r.factor.numerator,
        "fd": r.factor.denominator,
    }


def tail_payload(t: TailResult, with_rows: bool = True) -> dict[str, Any]:
    bp = t.boundary
    payload: dict[str, Any] = {
        "total_weight": t.total_weight,
        "target_weight": fraction_payload(t.target_weight, 4),
        "cutoff_loss": t.cutoff_loss,
        "mean_loss_cents": fraction_payload(t.mean_loss, 6),
        "mean_loss_yuan": fraction_payload(t.mean_loss / 100, 8),
        "boundary": {
            "loss": bp.loss,
            "group_size": bp.group_size,
            "group_weight": bp.group_weight,
            "factor": fraction_payload(bp.factor, 10),
            "partial": bp.partial,
        },
        "full_scenario_count": t.full_count,
        "partial_scenario_count": t.partial_count,
        "tail_member_count": len(t.rows),
    }
    if with_rows:
        payload["scenarios"] = [tail_row_payload(r) for r in t.rows]
    return payload


def diff_row_payload(d: DiffRow) -> dict[str, Any]:
    def fac(f: Fraction | None) -> list[int] | None:
        return None if f is None else [f.numerator, f.denominator]
    return {
        "id": d.id,
        "weight": d.weight,
        "orig_loss": d.orig_loss,
        "reduced_loss": d.reduced_loss,
        "orig_factor": fac(d.orig_factor),
        "reduced_factor": fac(d.reduced_factor),
    }


def detail_table_counts(tr: TrialResult) -> dict[str, int]:
    """各明细表的总行数。首次响应只返回这些计数与分页参数。"""
    return {
        "original": len(tr.original.rows),
        "reduced": len(tr.reduced.rows),
        "entered": len(tr.entered),
        "exited": len(tr.exited),
        "factor_changed": len(tr.factor_changed),
    }


def detail_descriptor(tr: TrialResult) -> dict[str, Any]:
    counts = detail_table_counts(tr)
    return {
        "page_size": DETAIL_PAGE_SIZE,
        "trial_id": tr.trial_id,
        "tables": {
            name: {
                "total": counts[name],
                "page_size": DETAIL_PAGE_SIZE,
                "page_count": max(1, (counts[name] + DETAIL_PAGE_SIZE - 1)
                                  // DETAIL_PAGE_SIZE),
            }
            for name in DETAIL_TABLES
        },
    }


def detail_table_rows(tr: TrialResult, table: str) -> list[dict[str, Any]]:
    if table == "original":
        return [tail_row_payload(r) for r in tr.original.rows]
    if table == "reduced":
        return [tail_row_payload(r) for r in tr.reduced.rows]
    if table == "entered":
        return [diff_row_payload(d) for d in tr.entered]
    if table == "exited":
        return [diff_row_payload(d) for d in tr.exited]
    if table == "factor_changed":
        return [diff_row_payload(d) for d in tr.factor_changed]
    raise ValueError(f"未知明细表: {table!r}")


def trial_payload(
    tr: TrialResult,
    include_rows: bool = True,
    summary_only: bool = False,
) -> dict[str, Any]:
    """试算响应。

    * ``summary_only=True``：只返回指标、各表总行数与分页信息，不含任何明细行
      （新的按需取页流程）。
    * ``summary_only=False``：保持原有的完整响应；``include_rows`` 控制两组
      尾部 ``scenarios`` 是否内联（原有调用兼容）。
    """
    delta = tr.reduced.mean_loss - tr.original.mean_loss
    with_rows = include_rows and not summary_only
    payload: dict[str, Any] = {
        "dataset_id": tr.dataset_id,
        "holding": tr.holding_key,
        "revision": tr.revision,
        "trial_id": tr.trial_id,
        "weights_signature": tr.weights_signature,
        "request_weights_signature": tr.request_weights_signature,
        "summary_only": summary_only,
        "original": tail_payload(tr.original, with_rows),
        "reduced": tail_payload(tr.reduced, with_rows),
        "delta_mean_cents": fraction_payload(delta, 6),
        "delta_mean_yuan": fraction_payload(delta / 100, 8),
        "contribution": {
            "holding": tr.holding_key,
            "cents": fraction_payload(tr.contribution_cents, 6),
            "yuan": fraction_payload(tr.contribution_cents / 100, 8),
            "share_of_original_mean": (
                fraction_payload(tr.contribution_share, 6)
                if tr.contribution_share is not None else None),
            "share_percent": (
                format_fraction(tr.contribution_share * 100, 2)
                if tr.contribution_share is not None else None),
        },
        "diff": {
            "entered_count": len(tr.entered),
            "exited_count": len(tr.exited),
            "factor_changed_count": len(tr.factor_changed),
        },
        "detail": detail_descriptor(tr),
        "limits": {"max_scenarios": MAX_SCENARIOS, "max_holdings": MAX_HOLDINGS},
    }
    if not summary_only:
        payload["diff"]["entered"] = [diff_row_payload(d) for d in tr.entered]
        payload["diff"]["exited"] = [diff_row_payload(d) for d in tr.exited]
        payload["diff"]["factor_changed"] = [
            diff_row_payload(d) for d in tr.factor_changed]
    return payload


def detail_page_payload(
    tr: TrialResult,
    table: str,
    offset: int,
    limit: int,
) -> dict[str, Any]:
    """某一明细表的指定页（offset/limit），行顺序与完整试算完全相同。"""
    if table not in DETAIL_TABLES:
        raise ValueError(f"未知明细表: {table!r}")
    if offset < 0:
        raise ValueError("offset 必须 >= 0")
    if not (1 <= limit <= DETAIL_PAGE_SIZE):
        raise ValueError(f"limit 必须在 1..{DETAIL_PAGE_SIZE} 之间")
    rows = detail_table_rows(tr, table)
    page = rows[offset:offset + limit]
    return {
        "trial_id": tr.trial_id,
        "dataset_id": tr.dataset_id,
        "holding": tr.holding_key,
        "revision": tr.revision,
        "weights_signature": tr.weights_signature,
        "table": table,
        "offset": offset,
        "limit": limit,
        "total": len(rows),
        "page_size": DETAIL_PAGE_SIZE,
        "returned": len(page),
        "has_more": offset + len(page) < len(rows),
        "rows": page,
    }
