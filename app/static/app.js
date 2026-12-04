/* 减仓尾部试算工作台前端逻辑（原生 JS，无外部依赖，离线可用）。 */
(function () {
  "use strict";

  // ------------------------------------------------------------------ helpers
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  const ESC_MAP = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
  function esc(v) {
    return String(v == null ? "" : v).replace(/[&<>"']/g, (c) => ESC_MAP[c]);
  }

  /** 给服务端给出的十进制字符串加千分位（仅展示）。 */
  function fmtDec(s) {
    if (s == null || s === "") return "—";
    const neg = s.startsWith("-");
    const t = neg ? s.slice(1) : s;
    const dot = t.indexOf(".");
    const intPart = dot >= 0 ? t.slice(0, dot) : t;
    const fracPart = dot >= 0 ? t.slice(dot + 1) : "";
    const grouped = intPart.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
    return (neg ? "-" : "") + grouped + (fracPart ? "." + fracPart : "");
  }

  /** 把服务端给出的固定位十进制串按四舍五入（half-up，对绝对值）截到 places 位（仅展示）。 */
  function roundDec(s, places) {
    if (s == null || s === "") return "—";
    const neg = s.startsWith("-");
    const t = neg ? s.slice(1) : s;
    const dot = t.indexOf(".");
    const i = dot >= 0 ? t.slice(0, dot) : t;
    const f = dot >= 0 ? t.slice(dot + 1) : "";
    if (f.length <= places) {
      return (neg ? "-" : "") + i + (places ? "." + f.padEnd(places, "0") : "");
    }
    const keep = f.slice(0, places);
    const roundUp = Number(f[places]) >= 5;
    // i + keep 即“放大 10^places 倍”的整数（字符串）
    let scaled = (i + keep).replace(/^0+(?=\d)/, "") || "0";
    if (roundUp) {
      const digits = scaled.split("").reverse();
      let carry = 1;
      for (let k = 0; k < digits.length && carry; k++) {
        const d = Number(digits[k]) + carry;
        if (d >= 10) { digits[k] = "0"; carry = 1; }
        else { digits[k] = String(d); carry = 0; }
      }
      if (carry) digits.push("1");
      scaled = digits.reverse().join("");
    }
    let out;
    if (places === 0) out = scaled;
    else {
      const intPart = scaled.slice(0, -places) || "0";
      const fracPart = scaled.slice(-places);
      out = intPart + "." + fracPart;
    }
    const isZero = /^0+(\.0+)?$/.test(out);
    return neg && !isZero ? "-" + out : out;
  }

  function moneyYuan(payload) {
    if (!payload) return "—";
    return "¥" + fmtDec(roundDec(payload.decimal, 4));
  }
  function moneyCents(payload) {
    if (!payload) return "—";
    return fmtDec(roundDec(payload.decimal, 2)) + " 分";
  }

  function lossClass(v) { return v > 0 ? "loss-pos" : v < 0 ? "loss-neg" : ""; }
  function fmtInt(v) { return fmtDec(String(v)); }

  function fracHTML(fn, fd) {
    if (fd === 1) return `<span class="frac">1</span>`;
    const approx = Number(fn) / Number(fd);
    return `<span class="frac" title="精确计入系数 ${fn}/${fd}">${fn}/${fd}</span>
            <span class="dim">≈${approx.toFixed(6)}</span>`;
  }
  function factorCell(f) {
    if (!f) return `<span class="dim">—</span>`;
    return fracHTML(f[0], f[1]);
  }
  function timeStr(d) {
    return d ? d.toLocaleTimeString("zh-CN", { hour12: false }) : "—";
  }

  let toastTimer = null;
  function toast(msg, isError) {
    const el = $("#toast");
    el.textContent = msg;
    el.style.background = isError ? "#922b21" : "#1c2433";
    el.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add("hidden"), 3200);
  }

  // ------------------------------------------------------------------ state
  const TABLE_PAGE = 50;
  const WEIGHT_PAGE = 50;

  const state = {
    meta: null,            // /api/upload 返回的数据集元信息
    weights: [],           // 当前权重版本（提交后的值）
    baseWeights: [],       // 上传时原始权重
    edited: new Set(),     // 被更正过的情景下标
    rev: 0,                // 权重版本号：每次提交更正/恢复都 +1
    selectedHolding: null,
    trials: [],            // 试算记录（最新在前）
    viewingId: null,
    seq: 0,
    weightPage: 0,
    weightFilter: "",
    pages: { orig: 0, red: 0, entered: 0, exited: 0, changed: 0 },
  };

  const currentRec = () =>
    state.trials.find((t) => t.id === state.viewingId) || state.trials[0] || null;
  const isStaleRec = (t) => !!t && t.status !== "pending" && t.rev !== state.rev;

  // ------------------------------------------------------------------ health
  async function pingHealth() {
    const badge = $("#health-badge");
    const text = $("#health-text");
    try {
      const r = await fetch("/api/health", { cache: "no-store" });
      if (!r.ok) throw new Error("bad status");
      badge.classList.add("ok");
      text.textContent = "服务在线 · 本地离线计算";
    } catch (e) {
      badge.classList.add("bad");
      text.textContent = "服务不可达";
    }
  }

  // ------------------------------------------------------------------ upload
  async function uploadFile(file) {
    if (!file) return;
    const btn = $("#upload-btn");
    btn.disabled = true;
    $("#upload-error").classList.add("hidden");
    $("#upload-hint").textContent = `正在上传并解析 ${file.name} …`;
    try {
      const fd = new FormData();
      fd.append("file", file);
      const r = await fetch("/api/upload", { method: "POST", body: fd });
      const data = await r.json().catch(() => null);
      if (!r.ok) throw new Error((data && data.detail) || `上传失败 HTTP ${r.status}`);
      loadDataset(data);
      toast(`已载入 ${data.source_name}：${data.row_count} 个情景、${data.holding_count} 笔持仓`);
    } catch (err) {
      const box = $("#upload-error");
      box.textContent = "❌ " + (err.message || String(err));
      box.classList.remove("hidden");
      $("#upload-hint").textContent = "CSV 上限：50,000 个情景、20 笔持仓；列为 情景编号,权重,持仓1,…,持仓N；损失为整数分，可为负。";
    } finally {
      btn.disabled = false;
    }
  }

  function loadDataset(meta) {
    state.meta = meta;
    state.weights = meta.weights.slice();
    state.baseWeights = meta.weights.slice();
    state.edited = new Set();
    state.rev = 0;
    state.trials = [];
    state.viewingId = null;
    state.seq = 0;
    state.weightPage = 0;
    state.weightFilter = "";
    state.pages = { orig: 0, red: 0, entered: 0, exited: 0, changed: 0 };
    state.selectedHolding = meta.holdings.length ? meta.holdings[0].key : null;
    $("#weight-search").value = "";

    $("#dataset-summary").innerHTML =
      `<span>数据集：<b>${esc(meta.dataset_id.slice(0, 8))}</b></span>` +
      `<span>文件：<b>${esc(meta.source_name)}</b></span>` +
      `<span>情景：<b>${meta.row_count}</b> / ${meta.limits.max_scenarios}</span>` +
      `<span>持仓：<b>${meta.holding_count}</b> / ${meta.limits.max_holdings}</span>` +
      `<span>总权重 W：<b>${fmtInt(meta.total_weight)}</b></span>` +
      `<span>5% 目标 T：<b>${fmtDec((meta.total_weight / 20).toFixed(4))}</b></span>`;
    $("#dataset-summary").classList.remove("hidden");
    $("#work-card").classList.remove("hidden");
    $("#result-card").classList.remove("hidden");
    $("#history-card").classList.remove("hidden");

    renderHoldings();
    renderWeightTable();
    renderVersionBar();
    renderHistory();
    renderResultPanel();
    // 上传后自动对第一笔持仓发起一次试算（使用 v0 原始权重）
    if (state.selectedHolding) runTrial(state.selectedHolding);
  }

  // ------------------------------------------------------------------ holdings
  function renderHoldings() {
    const list = $("#holding-list");
    list.innerHTML = state.meta.holdings
      .map((h) => {
        const active = h.key === state.selectedHolding ? " active" : "";
        return `<button type="button" class="holding-chip${active}" data-holding="${esc(h.key)}"
                  role="radio" aria-checked="${h.key === state.selectedHolding}">
                  ${esc(h.key)}<span class="chip-sub">清零试算</span></button>`;
      })
      .join("");
  }

  // ------------------------------------------------------------------ weights
  function filteredWeightIndices() {
    const q = state.weightFilter.trim().toLowerCase();
    const all = state.weights.map((_, i) => i);
    if (!q) return all;
    return all.filter((i) => state.meta.ids[i].toLowerCase().includes(q));
  }

  function renderWeightTable() {
    const body = $("#weight-table-body");
    const indices = filteredWeightIndices();
    const pages = Math.max(1, Math.ceil(indices.length / WEIGHT_PAGE));
    state.weightPage = Math.min(state.weightPage, pages - 1);
    const start = state.weightPage * WEIGHT_PAGE;
    const slice = indices.slice(start, start + WEIGHT_PAGE);

    body.innerHTML = slice
      .map((i) => {
        const dirty = state.edited.has(i) ? " dirty" : "";
        return `<tr>
          <td class="dim num">${i + 1}</td>
          <td class="id-cell">${esc(state.meta.ids[i])}</td>
          <td><input class="weight-input${dirty}" type="text" inputmode="numeric"
                     data-idx="${i}" value="${esc(state.weights[i])}"
                     aria-label="情景 ${esc(state.meta.ids[i])} 的权重"></td>
        </tr>`;
      })
      .join("") || `<tr><td colspan="3" class="hint" style="padding:16px;text-align:center">没有匹配的情景</td></tr>`;

    $("#weight-edit-count").textContent = state.edited.size
      ? `已更正 ${state.edited.size} 个情景权重（当前版本 v${state.rev}）`
      : "尚未更正权重";

    $("#weight-pager").innerHTML = pagerHTML("weight", state.weightPage, pages,
      `筛选结果 ${indices.length} 行`);
  }

  function pagerHTML(key, page, pages, totalLabel) {
    if (pages <= 1) {
      return `<span class="hint">${esc(totalLabel || "")}</span>`;
    }
    return `<span class="hint">${esc(totalLabel || "")} · 第 ${page + 1}/${pages} 页</span>
      <button type="button" class="btn btn-ghost btn-small" data-pager="${key}" data-dir="-1"
              data-scope="result" ${page === 0 ? "disabled" : ""}>上一页</button>
      <button type="button" class="btn btn-ghost btn-small" data-pager="${key}" data-dir="1"
              data-scope="result" ${page >= pages - 1 ? "disabled" : ""}>下一页</button>`;
  }

  function commitWeightInput(input) {
    const i = Number(input.dataset.idx);
    const raw = input.value.trim();
    if (!/^[+]?[0-9]+$/.test(raw)) {
      input.classList.add("invalid");
      toast(`权重必须是正整数；情景 ${state.meta.ids[i]} 已还原为 ${state.weights[i]}`, true);
      input.value = state.weights[i];
      setTimeout(() => input.classList.remove("invalid"), 1600);
      return;
    }
    const v = Number(raw);
    if (!Number.isSafeInteger(v) || v <= 0) {
      input.classList.add("invalid");
      toast(`权重必须是正整数；情景 ${state.meta.ids[i]} 已还原为 ${state.weights[i]}`, true);
      input.value = state.weights[i];
      setTimeout(() => input.classList.remove("invalid"), 1600);
      return;
    }
    input.classList.remove("invalid");
    if (v !== state.weights[i]) {
      state.weights[i] = v;
      state.edited.add(i);
      state.rev += 1; // 每一次提交形成一个新的权重版本
      toast(`情景 ${state.meta.ids[i]} 权重更正为 ${v}，已生成权重版本 v${state.rev}；旧结果仍可回看`);
      renderWeightTable();
      renderVersionBar();
      renderHistory();
      renderResultPanel();
    } else {
      input.classList.toggle("dirty", state.edited.has(i));
    }
  }

  function commitActiveWeightInput() {
    const el = document.activeElement;
    if (el && el.classList && el.classList.contains("weight-input")) {
      commitWeightInput(el);
    }
  }

  function resetWeights() {
    if (!state.meta) return;
    state.weights = state.baseWeights.slice();
    state.edited.clear();
    state.rev += 1;
    state.weightPage = 0;
    toast(`已恢复上传时的原始权重，生成新版本 v${state.rev}；历史结果保留并标注版本`);
    renderWeightTable();
    renderVersionBar();
    renderHistory();
    renderResultPanel();
  }

  function renderVersionBar() {
    const badge = $("#version-badge");
    badge.textContent = `权重版本 v${state.rev}${state.edited.size ? ` · 已更正 ${state.edited.size} 项` : ""}`;
    const rec = currentRec();
    badge.classList.toggle("stale", !!rec && rec.status === "done" && rec.rev !== state.rev);
  }

  // ------------------------------------------------------------------ trial
  async function runTrial(holdingKey) {
    commitActiveWeightInput();
    if (!state.meta) { toast("请先上传 CSV 或载入内置合成样例", true); return; }
    const key = holdingKey || state.selectedHolding;
    if (!key) { toast("请先选择一笔持仓", true); return; }

    state.selectedHolding = key;
    renderHoldings();

    const rev = state.rev;
    const rec = {
      id: "t" + (++state.seq),
      holding: key,
      rev,
      status: "pending",
      startedAt: new Date(),
      result: null,
      error: null,
    };
    state.trials.unshift(rec);
    state.viewingId = rec.id;
    state.pages = { orig: 0, red: 0, entered: 0, exited: 0, changed: 0 };

    renderVersionBar();
    renderHistory();
    renderResultPanel();

    try {
      const resp = await fetch("/api/trial", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          dataset_id: state.meta.dataset_id,
          holding: key,
          weights: state.weights.slice(), // 发起时刻的同一版权重快照
          revision: "v" + rev,
        }),
      });
      const data = await resp.json().catch(() => null);
      if (!resp.ok) {
        throw new Error((data && data.detail) || `试算失败 HTTP ${resp.status}`);
      }
      rec.result = data;
      rec.status = "done";
      rec.arrivedAt = new Date();
    } catch (err) {
      rec.status = "error";
      rec.error = err.message || String(err);
    }
    // 无论响应何时到达（哪怕用户已经改了权重），都按记录自身版本渲染，
    // 旧版本会在横幅与历史表中明确标为“旧版”。
    renderVersionBar();
    renderHistory();
    renderResultPanel();
  }

  // ------------------------------------------------------------------ history
  function renderHistory() {
    const body = $("#history-list");
    if (!state.trials.length) {
      body.innerHTML = `<tr><td colspan="6" class="hint" style="text-align:center;padding:14px">尚无试算记录</td></tr>`;
      return;
    }
    body.innerHTML = state.trials
      .map((t) => {
        const selected = t.id === state.viewingId ? " selected" : "";
        let statusCell;
        if (t.status === "pending") statusCell = `<span class="badge badge-pending">计算中…</span>`;
        else if (t.status === "error") statusCell = `<span class="badge badge-err" title="${esc(t.error || "")}">失败</span>`;
        else statusCell = `<span class="badge badge-cur">完成</span>`;
        const stale = t.rev !== state.rev;
        const mark = stale
          ? `<span class="badge badge-old">旧版 · v${t.rev}</span>`
          : `<span class="badge badge-cur">当前版本 v${t.rev}</span>`;
        const sig = t.result && t.result.weights_signature
          ? esc(t.result.weights_signature.slice(0, 12)) : "—";
        return `<tr data-trial="${t.id}" class="${selected}" tabindex="0"
                  title="点击回看该次结果（持仓 ${esc(t.holding)}，权重版本 v${t.rev}）">
          <td class="mono">${timeStr(t.startedAt)}</td>
          <td class="mono"><b>${esc(t.holding)}</b></td>
          <td class="mono">v${t.rev}</td>
          <td>${statusCell}</td>
          <td>${mark}</td>
          <td class="mono dim">${sig}</td>
        </tr>`;
      })
      .join("");
  }

  // ------------------------------------------------------------------ result
  function renderResultPanel() {
    const rec = currentRec();
    const banner = $("#stale-banner");
    const errBox = $("#result-error");
    const loading = $("#result-loading");
    const panel = $("#result-panel");

    errBox.classList.add("hidden");
    errBox.textContent = "";
    loading.classList.toggle("hidden", !(rec && rec.status === "pending"));

    if (!rec) {
      banner.classList.add("hidden");
      panel.innerHTML = `<p class="hint" style="text-align:center;padding:30px">上传 CSV 后，选择一笔持仓即可开始清零试算。</p>`;
      return;
    }

    const stale = rec.rev !== state.rev;
    if (rec.status === "done" && stale) {
      banner.classList.remove("hidden");
      $("#stale-text").innerHTML =
        `当前权重版本为 <b>v${state.rev}</b>，而该结果发起于 <b>v${rec.rev}</b>。` +
        `它被保留以供查看；如需最新结论，请点击“用当前权重重算”。`;
    } else {
      banner.classList.add("hidden");
    }

    if (rec.status === "pending") {
      panel.innerHTML = `<div class="metric-grid">
        <div class="metric accent"><div class="m-label">请求已发起</div>
          <div class="m-value" style="font-size:16px">持仓 ${esc(rec.holding)} · 权重 v${rec.rev}</div>
          <div class="m-sub">原组合与减仓组合使用同一版权重；结果返回后展示于此。</div></div></div>`;
      return;
    }

    if (rec.status === "error") {
      errBox.classList.remove("hidden");
      errBox.textContent = "试算失败：" + (rec.error || "未知错误");
      panel.innerHTML = "";
      return;
    }

    const d = rec.result;
    const o = d.original, r = d.reduced, c = d.contribution, df = d.diff;
    const recStaleTag = stale
      ? `<span class="badge badge-old">旧版结果 · 权重 v${rec.rev}</span>`
      : `<span class="badge badge-cur">权重版本 v${rec.rev}</span>`;

    panel.innerHTML = `
      <div class="result-meta-line" style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:14px">
        ${recStaleTag}
        <span class="hint">持仓 <b class="mono">${esc(d.holding)}</b> 清零试算 ｜
        响应版本回显 <b class="mono">${esc(d.revision || "—")}</b> ｜
        权重签名 <b class="mono" title="${esc(d.weights_signature)}">${esc(d.weights_signature.slice(0, 20))}…</b>
        （请求签名 ${esc(d.request_weights_signature.slice(0, 12))}…，两边同一版）</span>
      </div>

      <div class="metric-grid">
        <div class="metric">
          <div class="m-label">原组合 · 尾部加权均值（5%）</div>
          <div class="m-value ${o.mean_loss_cents.num >= 0 ? "red" : "green"}">${moneyYuan(o.mean_loss_yuan)}</div>
          <div class="m-sub">${moneyCents(o.mean_loss_cents)}</div>
          <details class="exact-detail"><summary>精确分数（不提前舍入）</summary>
            <div class="exact-box">μ原 = ${o.mean_loss_cents.text} 分<br>= ${o.mean_loss_cents.decimal} 分（展示 6 位）<br>= ${o.mean_loss_yuan.text} 元</div></details>
        </div>
        <div class="metric">
          <div class="m-label">减仓组合（清零 ${esc(d.holding)}）· 尾部加权均值</div>
          <div class="m-value ${r.mean_loss_cents.num >= 0 ? "red" : "green"}">${moneyYuan(r.mean_loss_yuan)}</div>
          <div class="m-sub">${moneyCents(r.mean_loss_cents)}</div>
          <details class="exact-detail"><summary>精确分数（不提前舍入）</summary>
            <div class="exact-box">μ减 = ${r.mean_loss_cents.text} 分<br>= ${r.mean_loss_cents.decimal} 分（展示 6 位）<br>= ${r.mean_loss_yuan.text} 元</div></details>
        </div>
        <div class="metric">
          <div class="m-label">差值 Δ = 减仓 − 原（分/权重）</div>
          <div class="m-value ${d.delta_mean_cents.num > 0 ? "red" : d.delta_mean_cents.num < 0 ? "green" : ""}">
            ${d.delta_mean_yuan.num >= 0 ? "+" : ""}${moneyYuan(d.delta_mean_yuan)}</div>
          <div class="m-sub">${d.delta_mean_cents.text} 分（精确）</div>
          <details class="exact-detail"><summary>查看精确值</summary>
            <div class="exact-box">Δ = ${d.delta_mean_cents.text} 分 = ${d.delta_mean_cents.decimal} 分</div></details>
        </div>
        <div class="metric accent">
          <div class="m-label">所选持仓 ${esc(d.holding)} · 按【原尾部权重】的贡献</div>
          <div class="m-value brand">${moneyYuan(c.yuan)}</div>
          <div class="m-sub">${moneyCents(c.cents)} ｜ 占原尾部均值
            <b>${c.share_percent == null ? "—" : esc(c.share_percent) + "%"}</b></div>
          <details class="exact-detail"><summary>精确分数与占比</summary>
            <div class="exact-box">C = ${c.cents.text} 分<br>
              ${c.share_of_original_mean ? "C / μ原 = " + c.share_of_original_mean.text + "（" + c.share_percent + "%）" : "原尾部均值为 0，占比无定义"}</div></details>
        </div>
      </div>

      <div class="section-title">两组尾部构成（按损失从高到低；临界同额组同比例计入）</div>
      <div class="tail-cols">
        ${tailBoxHTML("orig", "原组合尾部", o)}
        ${tailBoxHTML("red", `减仓组合尾部（清零 ${esc(d.holding)}）`, r)}
      </div>

      <div class="section-title">进出尾部的情景
        <span class="badge badge-entered">新进入 ${df.entered_count}</span>
        <span class="badge badge-exited">退出 ${df.exited_count}</span>
        <span class="badge badge-pending">计入系数变化 ${df.factor_changed_count}</span>
      </div>
      <div class="diff-grid">
        ${diffBoxHTML("entered", "新进入减仓尾部", df.entered, true)}
        ${diffBoxHTML("exited", "退出原尾部", df.exited, false)}
      </div>
      <details class="exact-detail" style="margin-top:12px">
        <summary>计入系数发生变化的保留情景（${df.factor_changed_count}）</summary>
        <div id="changed-box"></div>
      </details>
    `;

    // 系数变化表单独挂载（避免模板嵌套过深）
    mountChangedTable(df.factor_changed);
  }

  function tailBoxHTML(key, title, t) {
    const b = t.boundary;
    const rows = t.scenarios;
    const { rows: pageRows, page, pages } = pageSlice(rows, key);
    const headRows = pageRows
      .map((r) => `<tr>
        <td class="id-cell">${esc(r.id)}</td>
        <td class="num ${lossClass(r.loss)}">${fmtInt(r.loss)}</td>
        <td class="num">${fmtInt(r.weight)}</td>
        <td class="num">${fracHTML(r.fn, r.fd)}</td>
        <td class="num dim">≈${fmtDec((roundDec(String((r.weight * r.fn) / r.fd), 4)))} </td>
      </tr>`)
      .join("");
    return `<div class="tail-box">
      <div class="tail-box-head"><span>${title}</span><span class="badge badge-pending">成员 ${t.tail_member_count}</span></div>
      <div class="tail-meta">
        <span>总权重 W = <b class="mono">${fmtInt(t.total_weight)}</b>；目标 T = W/20 =
          <b class="mono">${esc(t.target_weight.text)}</b> ≈ ${fmtDec(t.target_weight.decimal)}</span>
        <span>截止损失 <b class="mono ${lossClass(t.cutoff_loss)}">${fmtInt(t.cutoff_loss)}</b> 分；
          临界同额组 <b>${b.group_size}</b> 个情景、组权重 B = <b class="mono">${fmtInt(b.group_weight)}</b></span>
        <span>临界比例 λ = <b class="frac">${esc(b.factor.text)}</b> ≈ ${fmtDec(b.factor.decimal)}
          ${b.partial ? "（同额组按原权重同比例折减）" : "（恰在组末达到 5%，整组全额计入）"}</span>
        <span>全额计入 ${t.full_scenario_count} 个 ｜ 比例计入 ${t.partial_scenario_count} 个</span>
      </div>
      <div class="table-wrap">
        <table class="data-table">
          <thead><tr><th>情景编号</th><th class="num">组合损失(分)</th><th class="num">权重</th>
            <th class="num">计入系数 f</th><th class="num">计入权重(展示)</th></tr></thead>
          <tbody>${headRows || `<tr><td colspan="5" class="hint" style="text-align:center;padding:14px">无</td></tr>`}</tbody>
        </table>
      </div>
      ${pagerHTML(key, page, pages, `共 ${rows.length} 个尾部情景`)}
    </div>`;
  }

  function diffRowHTML(d, kind) {
    const cls = kind === "entered" ? "row-entered" : "row-exited";
    return `<tr class="${cls}">
      <td class="id-cell">${esc(d.id)}</td>
      <td class="num">${fmtInt(d.weight)}</td>
      <td class="num ${lossClass(d.orig_loss)}">${fmtInt(d.orig_loss)}</td>
      <td class="num ${lossClass(d.reduced_loss)}">${fmtInt(d.reduced_loss)}</td>
      <td class="num">${factorCell(d.orig_factor)}</td>
      <td class="num">${factorCell(d.reduced_factor)}</td>
    </tr>`;
  }

  function diffBoxHTML(key, title, rows, entered) {
    const { rows: pageRows, page, pages } = pageSlice(rows, key);
    const body = pageRows.map((d) => diffRowHTML(d, entered ? "entered" : "exited")).join("");
    return `<div class="diff-box ${entered ? "entered" : "exited"}">
      <div class="diff-box-head">
        <span>${title}</span>
        <span class="badge ${entered ? "badge-entered" : "badge-exited"}">${rows.length}</span>
      </div>
      <div class="table-wrap">
        <table class="data-table">
          <thead><tr><th>情景编号</th><th class="num">权重</th><th class="num">原损失</th>
            <th class="num">减仓后损失</th><th class="num">原系数</th><th class="num">新系数</th></tr></thead>
          <tbody>${body || `<tr><td colspan="6" class="hint" style="text-align:center;padding:14px">${entered ? "没有新进入尾部的情景" : "没有退出尾部的情景"}</td></tr>`}</tbody>
        </table>
      </div>
      ${pagerHTML(key, page, pages, `共 ${rows.length} 行`)}
    </div>`;
  }

  function mountChangedTable(rows) {
    const box = $("#changed-box");
    if (!box) return;
    const key = "changed";
    const { rows: pageRows, page, pages } = pageSlice(rows, key);
    box.innerHTML = `<div class="table-wrap" style="max-height:360px">
      <table class="data-table">
        <thead><tr><th>情景编号</th><th class="num">权重</th><th class="num">原损失</th>
          <th class="num">减仓后损失</th><th class="num">原系数</th><th class="num">新系数</th></tr></thead>
        <tbody>${pageRows.map((d) => diffRowHTML(d, "changed")).join("") ||
          `<tr><td colspan="6" class="hint" style="text-align:center;padding:14px">无系数变化</td></tr>`}</tbody>
      </table></div>${pagerHTML(key, page, pages, `共 ${rows.length} 行`)}`;
  }

  // pageSlice 依赖 state.pages；changed 表挂载时再次切片可能与模板内分页状态一致
  function pageSlice(rows, key, size = TABLE_PAGE) {
    const p = state.pages[key] || 0;
    const pages = Math.max(1, Math.ceil(rows.length / size));
    const cur = Math.min(Math.max(0, p), pages - 1);
    state.pages[key] = cur;
    return { rows: rows.slice(cur * size, cur * size + size), page: cur, pages };
  }

  // ------------------------------------------------------------------ events
  $("#upload-btn").addEventListener("click", () => {
    const input = $("#file-input");
    if (!input.files || !input.files.length) { toast("请先选择一个 CSV 文件", true); return; }
    uploadFile(input.files[0]);
  });
  $("#file-input").addEventListener("change", function () {
    if (this.files && this.files.length) {
      $("#upload-hint").textContent = `已选择 ${this.files[0].name}，点击“上传并解析”。`;
    }
  });
  $("#sample-btn").addEventListener("click", async () => {
    const btn = $("#sample-btn");
    btn.disabled = true;
    try {
      const r = await fetch("/api/sample.csv", { cache: "no-store" });
      if (!r.ok) throw new Error(`样例下载失败 HTTP ${r.status}`);
      const blob = await r.blob();
      const file = new File([blob], "synthetic_portfolio.csv", { type: "text/csv" });
      await uploadFile(file);
    } catch (err) {
      toast("载入合成样例失败：" + (err.message || err), true);
    } finally {
      btn.disabled = false;
    }
  });
  $("#run-btn").addEventListener("click", () => runTrial());
  $("#rerun-btn").addEventListener("click", () => runTrial(state.selectedHolding));
  $("#reset-weights-btn").addEventListener("click", resetWeights);

  $("#holding-list").addEventListener("click", (e) => {
    const chip = e.target.closest("[data-holding]");
    if (chip) runTrial(chip.dataset.holding);
  });

  $("#weight-search").addEventListener("input", (e) => {
    state.weightFilter = e.target.value;
    state.weightPage = 0;
    renderWeightTable();
  });
  $("#weight-table-body").addEventListener("change", (e) => {
    if (e.target.classList && e.target.classList.contains("weight-input")) {
      commitWeightInput(e.target);
    }
  });
  $("#weight-table-body").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && e.target.classList && e.target.classList.contains("weight-input")) {
      e.preventDefault();
      e.target.blur(); // 触发 change 提交
    }
  });

  $("#history-list").addEventListener("click", (e) => {
    const tr = e.target.closest("tr[data-trial]");
    if (!tr) return;
    const rec = state.trials.find((t) => t.id === tr.dataset.trial);
    if (!rec) return;
    state.viewingId = rec.id;
    state.selectedHolding = rec.holding;
    state.pages = { orig: 0, red: 0, entered: 0, exited: 0, changed: 0 };
    renderHoldings();
    renderHistory();
    renderResultPanel();
    $("#result-card").scrollIntoView({ behavior: "smooth", block: "start" });
  });
  $("#history-list").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      const tr = e.target.closest("tr[data-trial]");
      if (tr) tr.click();
    }
  });

  // 所有分页按钮（结果表 + 系数变化表；权重表使用同一处理器的 weight scope 外的 key）
  document.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-pager]");
    if (!btn) return;
    const key = btn.dataset.pager;
    const dir = Number(btn.dataset.dir);
    if (key === "weight") {
      state.weightPage = Math.max(0, state.weightPage + dir);
      renderWeightTable();
    } else {
      state.pages[key] = Math.max(0, (state.pages[key] || 0) + dir);
      renderResultPanel();
    }
  });

  // ------------------------------------------------------------------ init
  pingHealth();
  setInterval(pingHealth, 15000);
})();
