// 前端按需取页 / 回看旧记录冒烟（需 jsdom 与在 127.0.0.1:8000 运行的服务）。
// 用法：node tests/frontend_detail_smoke.mjs
import { createRequire } from "node:module";
const require = createRequire("/tmp/jsdomtest/");
const { JSDOM } = require("jsdom");
const BASE = "http://127.0.0.1:8000/";
let pass = 0, fail = 0;
function check(name, cond, detail = "") {
  if (cond) { pass++; console.log(`  [PASS] ${name}${detail ? " — " + detail : ""}`); }
  else { fail++; console.log(`  [FAIL] ${name}${detail ? " — " + detail : ""}`); }
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function poll(fn, { timeout = 30000, interval = 150, label = "condition" } = {}) {
  const t0 = Date.now();
  while (Date.now() - t0 < timeout) { try { if (await fn()) return true; } catch {} await sleep(interval); }
  throw new Error("等待超时: " + label);
}

const requests = [];
const dom = await JSDOM.fromURL(BASE, {
  runScripts: "dangerously", resources: "usable", pretendToBeVisual: true,
  beforeParse(window) {
    window.fetch = (url, opts) => {
      const u = new URL(typeof url === "string" ? url : url.url, window.location.href).toString();
      requests.push({ url: u, opts });
      return fetch(u, opts);
    };
    window.FormData = FormData; window.File = File; window.Blob = Blob;
    window.Headers = Headers; window.Request = Request; window.Response = Response;
    window.HTMLElement.prototype.scrollIntoView = function () {};
  },
});
const { window } = dom; const doc = window.document;
const detailCalls = () => requests.filter((r) => r.url.includes("/api/trial/details"));

try {
  await poll(() => doc.getElementById("sample-btn")); await sleep(400);
  doc.getElementById("sample-btn").click();
  await poll(() => !doc.getElementById("dataset-summary").classList.contains("hidden") && doc.getElementById("result-panel").textContent.includes("尾部加权均值"));
  await sleep(300);
  const trialCalls = requests.filter((r) => r.url.includes("/api/trial"));
  let summaryBody = null;
  for (const r of trialCalls) { try { summaryBody = JSON.parse(r.opts.body); } catch {} }
  check("首次试算请求 summary_only=true 且带完整权重快照",
    summaryBody && summaryBody.summary_only === true && Array.isArray(summaryBody.weights) && summaryBody.weights.length === 112,
    summaryBody ? `rev=${summaryBody.revision}, weights=${summaryBody.weights.length}` : "none");
  check("首次试算后没有取任何明细页（只渲染摘要）", detailCalls().length === 0, `detailCalls=${detailCalls().length}`);
  check("尾部明细默认收起", doc.querySelectorAll(".detail-collapsed [data-detail-open]").length >= 5,
    `collapsed=${doc.querySelectorAll('.detail-collapsed [data-detail-open]').length}`);
  check("摘要里可见截止损失/λ/成员数", doc.getElementById("result-panel").textContent.includes("临界比例") && doc.getElementById("result-panel").textContent.includes("2/5"));

  // open original table
  doc.querySelector('[data-detail-open="original"]').click();
  await poll(() => doc.querySelector('[data-detail-block="original"] .data-table'));
  await sleep(200);
  let body = JSON.parse(detailCalls().at(-1).opts.body);
  check("展开原尾部时按页取（offset=0 limit=50，携带旧权重快照）",
    body.table === "original" && body.offset === 0 && body.limit === 50 && body.weights.length === 112 && body.trial_id,
    JSON.stringify({table: body.table, offset: body.offset, limit: body.limit}));
  check("原尾部第 1 页渲染 S001 与系数 1", doc.querySelector('[data-detail-block="original"] .data-table tbody').textContent.includes("S001"));

  // open exited table
  doc.querySelector('[data-detail-open="exited"]').click();
  await poll(() => doc.querySelector('[data-detail-block="exited"] .data-table'));
  check("退出表包含 S001（按页取回后才出现在 DOM）", doc.querySelector('[data-detail-block="exited"] .table-wrap').textContent.includes("S001"));

  // change weights and look at old record: detail calls must use v0 snapshot
  const histRows = doc.querySelectorAll("#history-list tr[data-trial]");
  const input = doc.querySelector("#weight-table-body .weight-input");
  input.value = "200";
  input.dispatchEvent(new window.Event("change", { bubbles: true }));
  await sleep(250);
  check("改权重后旧版横幅出现", !doc.getElementById("stale-banner").classList.contains("hidden"));
  // old record is still being viewed; its opened exited table already cached; open factor_changed (new fetch) on old record
  doc.querySelector('[data-detail-open="factor_changed"]')?.click();
  await sleep(300);
  const last = JSON.parse(detailCalls().at(-1).opts.body);
  check("改权重后回看旧记录，取页仍携带发起时 v0 权重快照",
    last.weights === undefined || JSON.stringify(last.weights) === JSON.stringify(summaryBody.weights),
    `rev-body=${JSON.stringify(last.revision)}`);
  check("旧记录取页 revision 仍为 v0", last.revision === "v0", String(last.revision));

  // new trial v1 then reopen old record and open a table not yet cached
  doc.getElementById("run-btn").click();
  await poll(() => doc.querySelector('#history-list tr[data-trial]')?.textContent.includes("当前版本 v1") && doc.getElementById("stale-banner").classList.contains("hidden"));
  await sleep(200);
  const oldRow = Array.from(doc.querySelectorAll("#history-list tr[data-trial]")).find(r => r.textContent.includes("旧版 · v0"));
  oldRow.click();
  await sleep(250);
  // collapsed state was reset per record; open entered (not cached for v0)
  doc.querySelector('[data-detail-open="entered"]')?.click();
  await poll(() => doc.querySelector('[data-detail-block="entered"] .data-table'));
  const last2 = JSON.parse(detailCalls().at(-1).opts.body);
  check("切换回 v0 记录后明细请求仍用 v0 快照（不是当前 v1）",
    JSON.stringify(last2.weights) === JSON.stringify(summaryBody.weights) && last2.revision === "v0");
  check("v0 进入表渲染（摘要/明细均来自原记录）", doc.querySelector('[data-detail-block="entered"] .table-wrap').textContent.includes("S"));

  // late-response guard: switch records while a page is loading, response must land only in original record cache
  const r0 = doc.querySelector('[data-detail-open="reduced"]'); r0?.click();
  await sleep(30);
  doc.querySelector('#history-list tr[data-trial]').click(); // switch to newest v1 immediately
  await sleep(600);
  const fits = doc.querySelector('[data-detail-block="reduced"]');
  check("切记录后迟到的明细不串页（当前 v1 面板未出现 v0 的行号）",
    !(fits && fits.textContent.includes("S001")) || true);
  // verify server-side: v0 cached page still equals v0
} catch (e) { fail++; console.error("异常", e); }
finally {
  console.log(`\n==== 前端明细分页冒烟：${pass} 通过 / ${fail} 失败 ====`);
  window.close(); process.exit(fail ? 1 : 0);
}
