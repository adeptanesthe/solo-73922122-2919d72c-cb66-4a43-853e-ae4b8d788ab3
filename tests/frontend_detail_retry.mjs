import { createRequire } from "node:module";
const require = createRequire("/tmp/jsdomtest/");
const { JSDOM } = require("jsdom");
const BASE = "http://127.0.0.1:8000/";
let pass = 0, fail = 0;
function check(n, c, d="") { if(c){pass++;console.log(`  [PASS] ${n}${d?" — "+d:""}`);} else {fail++;console.log(`  [FAIL] ${n}${d?" — "+d:""}`);} }
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
async function poll(fn, {timeout=20000, interval=150, label="c"}={}) { const t0=Date.now(); while(Date.now()-t0<timeout){try{if(await fn())return true;}catch{} await sleep(interval);} throw new Error("超时 "+label); }
let failNext = true;
const dom = await JSDOM.fromURL(BASE, { runScripts:"dangerously", resources:"usable", pretendToBeVisual:true,
  beforeParse(w) {
    w.fetch = async (url, opts) => {
      const u = new URL(typeof url==="string"?url:url.url, w.location.href).toString();
      if (failNext && u.includes("/api/trial/details")) { failNext=false; return new Response(JSON.stringify({detail:"模拟网络错误"}), {status:500, headers:{"Content-Type":"application/json"}}); }
      return fetch(u, opts);
    };
    w.FormData=FormData; w.File=File; w.Blob=Blob; w.Headers=Headers; w.Request=Request; w.Response=Response;
    w.HTMLElement.prototype.scrollIntoView=function(){};
  }});
const {window}=dom, doc=window.document;
try {
  await poll(()=>doc.getElementById("sample-btn")); await sleep(400);
  doc.getElementById("sample-btn").click();
  await poll(()=>doc.getElementById("result-panel").textContent.includes("尾部加权均值"));
  await sleep(200);
  check("摘要正常显示（即便下一明细请求会失败）", doc.getElementById("result-panel").textContent.includes("68000/7"));
  doc.querySelector('[data-detail-open="original"]').click();
  await poll(()=>doc.querySelector('[data-detail-block="original"] .detail-error'), {label:"错误块"});
  check("取页失败显示独立错误信息", doc.querySelector('[data-detail-block="original"] .detail-error').textContent.includes("取明细失败"));
  check("取页失败时摘要仍在（同页四张指标卡未清空）", doc.getElementById("result-panel").textContent.includes("68000/7") && doc.querySelectorAll(".metric").length===4);
  check("失败页有单独重试按钮", !!doc.querySelector('[data-detail-block="original"] [data-detail-retry]'));
  doc.querySelector('[data-detail-block="original"] [data-detail-retry]').click();
  await poll(()=>doc.querySelector('[data-detail-block="original"] .data-table'));
  check("重试后同一页成功渲染", doc.querySelector('[data-detail-block="original"] .table-wrap').textContent.includes("S001"));
  check("重试后错误块消失", !doc.querySelector('[data-detail-block="original"] .detail-error'));
} catch(e) { fail++; console.error("异常", e); }
finally { console.log(`\n==== 前端失败重试冒烟：${pass} 通过 / ${fail} 失败 ====`); window.close(); process.exit(fail?1:0); }
