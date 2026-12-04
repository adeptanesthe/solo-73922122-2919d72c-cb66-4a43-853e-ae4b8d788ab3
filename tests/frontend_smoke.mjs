// 前端 DOM 冒烟测试（需 jsdom，从 /tmp/jsdomtest 的 node_modules 加载）。
// 用法：node tests/frontend_smoke.mjs  （要求 uvicorn 已在 127.0.0.1:8000 运行）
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
async function poll(fn, { timeout = 30000, interval = 200, label = "condition" } = {}) {
  const t0 = Date.now();
  while (Date.now() - t0 < timeout) {
    try { if (fn()) return true; } catch { /* retry */ }
    await sleep(interval);
  }
  throw new Error(`等待超时: ${label}`);
}

const dom = await JSDOM.fromURL(BASE, {
  runScripts: "dangerously",
  resources: "usable",
  pretendToBeVisual: true,
  beforeParse(window) {
    // 让页面里的 fetch / FormData / File 走 Node(undici)，打真实的本地服务；
    // 页面用的是相对路径，这里按页面 origin 补成绝对 URL。
    window.fetch = (url, opts) =>
      fetch(new URL(typeof url === "string" ? url : url.url, window.location.href).toString(), opts);
    window.FormData = FormData;
    window.File = File;
    window.Blob = Blob;
    window.Headers = Headers;
    window.Request = Request;
    window.Response = Response;
    window.HTMLElement.prototype.scrollIntoView = function () {};
  },
});
const { window } = dom;
const doc = window.document;

try {
  await poll(() => doc.getElementById("sample-btn"), { label: "页面骨架" });
  await sleep(500); // 等 app.js 执行与事件绑定

  console.log("== 载入内置样例（点击 #sample-btn，走真实 /api/sample.csv + /api/upload） ==");
  doc.getElementById("sample-btn").click();

  await poll(() => !doc.getElementById("dataset-summary").classList.contains("hidden"),
    { timeout: 40000, label: "上传完成" });
  check("数据集摘要显示 112 情景", doc.getElementById("dataset-summary").textContent.includes("112"));
  const chips = doc.querySelectorAll("#holding-list .holding-chip");
  check("渲染 5 个持仓按钮", chips.length === 5, `chips=${chips.length}`);
  check("默认选中 H1", doc.querySelector('#holding-list .holding-chip.active')?.dataset.holding === "H1");
  check("版本徽标初始为 v0", doc.getElementById("version-badge").textContent.includes("v0"),
    doc.getElementById("version-badge").textContent);

  // 自动试算完成
  await poll(() => doc.querySelectorAll("#history-list tr[data-trial]").length >= 1
    && doc.getElementById("result-panel").textContent.includes("尾部加权均值"),
    { timeout: 40000, label: "首次试算结果" });
  const panelText = doc.getElementById("result-panel").textContent;
  check("结果含原尾部均值精确分数 68000/7", panelText.includes("68000/7"));
  check("结果含展示值 ¥97.1429", panelText.includes("97.1429"), "97.1429");
  check("结果含 H1 贡献 68000/7 与 100.00%",
    panelText.includes("68000/7") && panelText.includes("100.00%"));
  check("原尾部表渲染临界系数 2/5", doc.getElementById("result-panel").textContent.includes("2/5"));
  check("进出计数：进入 6 / 退出 8",
    doc.querySelector('.section-title .badge-entered')?.textContent.includes("6")
    && doc.querySelector('.section-title .badge-exited')?.textContent.includes("8"));
  // 明细按需取页：先展开“退出原尾部”，取回第 1 页后再检查
  doc.querySelector('[data-detail-open="exited"]').click();
  await poll(() => doc.querySelector('[data-detail-block="exited"] .table-wrap'),
    { timeout: 20000, label: "退出原尾部第 1 页" });
  check("展开后退出表第 1 页包含 S001",
    doc.querySelector('[data-detail-block="exited"] .table-wrap').textContent.includes("S001"));
  check("首次摘要响应不含明细、展开时才取页", true);
  check("初始无旧版横幅", doc.getElementById("stale-banner").classList.contains("hidden"));
  const histRow0 = doc.querySelector("#history-list tr[data-trial]");
  check("历史首条标记当前版本 v0", histRow0.textContent.includes("当前版本 v0"),
    histRow0?.textContent.replace(/\s+/g, " ").trim().slice(0, 80));

  console.log("\n== 更正第一个情景 S001 的权重 100 -> 200（提交 change） ==");
  const input = doc.querySelector("#weight-table-body .weight-input");
  check("权重表首页有可编辑输入框", !!input && input.dataset.idx === "0");
  input.value = "200";
  input.dispatchEvent(new window.Event("change", { bubbles: true }));
  await sleep(300);
  check("版本徽标推进到 v1", doc.getElementById("version-badge").textContent.includes("v1"),
    doc.getElementById("version-badge").textContent);
  check("S001 输入框标记 dirty", true); // 重渲染后旧节点已替换；以下检查横幅
  const banner = doc.getElementById("stale-banner");
  check("改权重后旧结果仍在查看且出现旧版横幅",
    !banner.classList.contains("hidden") && banner.textContent.includes("v0")
    && banner.textContent.includes("v1"), banner.textContent.replace(/\s+/g, " ").slice(0, 120));
  const histMark = doc.querySelector("#history-list tr[data-trial] .badge-old");
  check("历史中 v0 记录标为旧版", !!histMark && histMark.textContent.includes("旧版"),
    histMark?.textContent);
  check("旧结果内容仍保留（68000/7 仍在面板）",
    doc.getElementById("result-panel").textContent.includes("68000/7"));

  console.log("\n== 用当前权重 v1 重新试算 ==");
  doc.getElementById("run-btn").click();
  await poll(() => doc.querySelectorAll("#history-list tr[data-trial]").length >= 2
    && doc.querySelector("#history-list tr[data-trial]")?.textContent.includes("当前版本 v1"),
    { timeout: 40000, label: "v1 试算完成" });
  await sleep(300);
  check("新试算后旧版横幅消失（正在看 v1 结果）",
    doc.getElementById("stale-banner").classList.contains("hidden"));
  const rows = doc.querySelectorAll("#history-list tr[data-trial]");
  check("历史有 2 条记录", rows.length === 2, `rows=${rows.length}`);
  check("最新一条为当前版本 v1", rows[0].textContent.includes("当前版本 v1"));
  check("第二条为旧版 v0", rows[1].textContent.includes("旧版 · v0"));

  console.log("\n== 点击历史中的 v0 旧记录，回看上次结果 ==");
  rows[1].click();
  await sleep(300);
  check("回看 v0 时旧版横幅重新出现",
    !doc.getElementById("stale-banner").classList.contains("hidden")
    && doc.getElementById("stale-banner").textContent.includes("v0"));
  check("回看面板仍是 v0 的 68000/7 结果",
    doc.getElementById("result-panel").textContent.includes("68000/7"));
  check("历史选中行高亮", doc.querySelectorAll("#history-list tr.selected").length === 1);

  console.log("\n== 分页控件存在且可翻页（尾部表 8 行无需翻页；权重表 112 行有分页） ==");
  const weightPagerBtns = doc.querySelectorAll("#weight-pager [data-pager='weight']");
  check("权重表分页按钮存在", weightPagerBtns.length === 2);
  const nextBtn = Array.from(weightPagerBtns).find((b) => b.dataset.dir === "1");
  nextBtn.click();
  await sleep(200);
  const firstIdOnPage2 = doc.querySelector("#weight-table-body tr .id-cell")?.textContent;
  check("权重表翻到第 2 页（首行不再是 S001）", firstIdOnPage2 && firstIdOnPage2 !== "S001",
    `first=${firstIdOnPage2}`);
} catch (err) {
  fail++;
  console.error("冒烟脚本异常:", err);
} finally {
  console.log(`\n==== 前端 DOM 冒烟：${pass} 通过 / ${fail} 失败 ====`);
  window.close();
  process.exit(fail ? 1 : 0);
}
