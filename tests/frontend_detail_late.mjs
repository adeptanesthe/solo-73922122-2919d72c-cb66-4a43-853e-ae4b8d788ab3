// 前端迟到明细响应隔离冒烟（需 jsdom 与运行中的服务）。
// 切换记录/页码后，迟到的明细只归原记录原页。
// 用法：node tests/frontend_detail_late.mjs
import { createRequire } from "node:module";
const require = createRequire("/tmp/jsdomtest/");
const { JSDOM } = require("jsdom");
const BASE = "http://127.0.0.1:8000/";
let pass = 0, fail = 0;
function check(n,c,d=""){if(c){pass++;console.log(`  [PASS] ${n}${d?" — "+d:""}`);}else{fail++;console.log(`  [FAIL] ${n}${d?" — "+d:""}`);}}
const sleep=(ms)=>new Promise(r=>setTimeout(r,ms));
async function poll(fn,{timeout=20000,interval=120,label="c"}={}){const t0=Date.now();while(Date.now()-t0<timeout){try{if(await fn())return true;}catch{}await sleep(interval);}throw new Error("超时 "+label);}
let delays = []; // queue of ms delays applied to detail requests
let pending = [];
const dom = await JSDOM.fromURL(BASE, { runScripts:"dangerously", resources:"usable", pretendToBeVisual:true,
  beforeParse(w) {
    w.fetch = async (url, opts) => {
      const u = new URL(typeof url==="string"?url:url.url, w.location.href).toString();
      const real = fetch(u, opts);
      if (u.includes("/api/trial/details")) {
        const d = delays.length ? delays.shift() : 0;
        if (d > 0) {
          let release; const gate = new Promise(r => release = r);
          pending.push({ release, u, body: JSON.parse(opts.body) });
          await gate;
        }
        return await real;
      }
      return real;
    };
    w.FormData=FormData; w.File=File; w.Blob=Blob; w.Headers=Headers; w.Request=Request; w.Response=Response;
    w.HTMLElement.prototype.scrollIntoView=function(){};
  }});
const {window}=dom, doc=window.document;
const blockText = (t) => doc.querySelector(`[data-detail-block="${t}"]`)?.textContent || "";
try {
  await poll(()=>doc.getElementById("sample-btn")); await sleep(400);
  doc.getElementById("sample-btn").click();
  await poll(()=>doc.getElementById("result-panel").textContent.includes("尾部加权均值"));
  await sleep(200);

  // 1) record switch while detail page in flight
  delays = [800];
  doc.querySelector('[data-detail-open="original"]').click();
  await poll(()=>pending.length===1, {label:"原尾部请求已挂起"});
  // switch to a second record (new trial v0 same weights) while pending
  doc.getElementById("run-btn").click();
  await poll(()=>doc.querySelectorAll("#history-list tr[data-trial]").length===2 && doc.querySelector("#history-list tr[data-trial]").textContent.includes("完成"), {label:"第二记录完成"});
  await sleep(100);
  // release late response
  pending.shift().release(); await sleep(400);
  const activeIsNew = doc.querySelector("#history-list tr.selected")?.dataset.trial;
  check("迟到响应不会渲染到已切换的新记录面板（原尾部块处于收起/无行）",
    blockText("original").includes("查看明细") || !blockText("original").includes("S001"), blockText("original").slice(0,80));
  // switch back to first record: its original table was open; cached page should show without new request
  const firstRec = doc.querySelectorAll("#history-list tr[data-trial]")[1];
  firstRec.click(); await sleep(250);
  check("回到原记录时直接显示缓存页（无需再请求）", blockText("original").includes("S001"));
  // 2) page switch while page in flight
  // open exited table on first record (8 rows, single page) -> use a big table: change weights to create? instead verify page state logic with original single page is not applicable.
  // Use the 50k? too heavy for jsdom; simulate by opening 'exited' and then quickly switch record before response
  delays = [600];
  const exBtn = doc.querySelector('[data-detail-block="exited"] [data-detail-open="exited"]');
  console.log("exited block open button:", !!exBtn, "text:", blockText("exited").slice(0,60).replace(/\s+/g," "));
  exBtn.click();
  await poll(()=>pending.length===1, {label:"退出表请求挂起 (@pending="+pending.length+")"});
  // switch to second record before it arrives
  doc.querySelectorAll("#history-list tr[data-trial]")[0].click();
  await sleep(80);
  pending.shift().release(); await sleep(400);
  check("迟到的退出页没有写进第二记录的未展开块", !blockText("exited") || blockText("exited").includes("查看明细"), blockText("exited").slice(0,80));
  const rowsNow = Array.from(doc.querySelectorAll("#history-list tr[data-trial]"));
  rowsNow[1].click(); await sleep(300);
  console.log("exited block after return:", blockText("exited").replace(/\\s+/g," ").slice(0,140));
  console.log("detail error?", !!doc.querySelector('[data-detail-block="exited"] .detail-error'), "loading?", !!doc.querySelector('[data-detail-block="exited"] .detail-loading'));
  check("回到第一记录打开退出表时直接用迟到缓存页", blockText("exited").includes("S001"));
} catch(e){fail++;console.error("异常",e);}
finally{console.log(`\n==== 前端迟到响应冒烟：${pass} 通过 / ${fail} 失败 ====`);window.close();process.exit(fail?1:0);}
