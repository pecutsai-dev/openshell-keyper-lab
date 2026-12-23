{
const STAGES=[["request","Request"],["decision","Human decision"],["consumption","Approval consumption"],["gateway","Gateway response"],["runtime","Runtime activation"],["outcome","Action outcome"]];
const STAGE_NAME=Object.fromEntries(STAGES);
const STATUS=new Set(["success","refused","error","expired","info"]);
const MOCK_STAGES=["request","decision","consumption"];
const HELP={
 created:"The agent's request was stored with a fingerprint of the exact operation. Nothing is allowed yet.",
 approved:"A verified identity with the network_approver role approved this exact operation. Approval alone does not change any policy.",
 denied:"A verified approver refused the request. It can never be consumed.",
 approver_not_authorized:"The identity exists but lacks the network_approver role. The request is unchanged.",
 identity_not_verified:"The identity could not be verified. The request is unchanged.",
 expired:"The request passed its expiry time. Decisions and applies after this point are refused.",
 already_decided:"A decision already exists. Later attempts are logged but cannot change it.",
 change_mismatch:"The operation being applied differs from the approved one (for example a different port). The approval is not used by this attempt.",
 consumed:"The approval matched the exact operation and was used. It cannot be used again.",
 already_consumed:"The approval was already used once. This attempt (a replay or a concurrent apply) is refused.",
 not_approved:"There is no approval to use: the request is pending or denied.",
 not_found:"No request with this ID exists in the store.",
 gateway_rpc_unavailable:"The gateway call failed after the approval was consumed. This version does not restore the approval or retry.",
 PERMISSION_DENIED:"The interceptor denied a direct policy change that had no approval.",
 replay_rejected:"Submitting the same approval a second time was refused.",
};
const help=r=>HELP[r]||(/^curl exit 0$/.test(r)?"The network request from inside the sandbox succeeded.":/^curl exit/.test(r)?"The network request from inside the sandbox failed, so the destination was not reachable.":/^accepted version/.test(r)?"The gateway accepted the policy change. Activation inside the sandbox is a separate piece of evidence.":/^active version/.test(r)?"The sandbox reported this policy version as active.":"No description for this result code.");
const esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const $=id=>document.getElementById(id);
const outcomeValue=()=>document.querySelector('input[name="outcome"]:checked').value;
const ts=t=>t===null||t===undefined?null:Date.parse(t);
let base=[],imported=[],cases=[],loadErrors=[],page=1,sort={key:"created",dir:-1},indexFile=null;const bundleCache={};
const rebuild=()=>{cases=base.concat(imported)};

function validate(f,name){
  const bad=m=>{throw new Error(name+": "+m)};
  if(!f||f.schema!=="approval-timeline/v1")bad("schema must be approval-timeline/v1");
  if(typeof f.request_id!=="string"||!f.request_id)bad("missing request_id");
  if(!Array.isArray(f.events))bad("events must be an array");
  if(!Array.isArray(f.recorded_stages))bad("recorded_stages must be an array");
  if(!f.source||typeof f.source!=="object")bad("missing source");
  if(f.request!=null&&typeof f.request!=="object")bad("request must be an object or null");
  f.events.forEach((e,i)=>{
    if(!e||typeof e!=="object")bad("event "+i+" is not an object");
    if(!e.evidence||typeof e.evidence!=="object")bad("event "+i+" has no evidence");
    if(!STAGE_NAME[e.stage])bad("event "+i+" has unknown stage "+e.stage);
    if(!STATUS.has(e.status))bad("event "+i+" has unknown status "+e.status);
    if(e.time!==null&&!/(Z|[+-]\d\d:\d\d)$/.test(e.time))bad("event "+i+" time lacks a timezone");
  });
  return f;
}

// ---- interpretation (same rules as generate_fixtures.py) ----
// The decision that settled the request: approved/denied, else the expiry (derived, or proven by any row refused as expired).
const finalDecision=f=>f.events.find(e=>e.stage==="decision"&&["approved","denied"].includes(e.result))||f.events.find(e=>e.stage==="decision"&&e.result==="expired"&&e.evidence.kind==="derived")||f.events.find(e=>e.result==="expired");
function outcomeOf(f){
  const ev=f.events;
  if(ev.some(e=>e.stage==="outcome"&&e.status==="success"))return"executed";
  const consumed=ev.some(e=>e.stage==="consumption"&&e.status==="success");
  if(f.recorded_stages.includes("decision")&&!finalDecision(f)&&!consumed)return"pending";
  if(f.recorded_stages.includes("consumption")&&!consumed&&!ev.some(e=>["gateway","runtime","outcome"].includes(e.stage)&&e.status==="success"))return"blocked";
  return"unknown";
}
function stageState(f,key){
  const ev=f.events.filter(e=>e.stage===key);
  if(key==="decision"&&outcomeOf(f)==="pending")return{cls:"pending",text:"Waiting for a decision",n:ev.length};
  if(key==="decision"){const fd=finalDecision(f);if(fd)return{cls:fd.status==="success"?"success":fd.result==="expired"?"expired":fd.status,text:fd.result,n:ev.length}}
  if(ev.length){const last=ev.filter(e=>e.status!=="info").pop()||ev[ev.length-1];const ok=ev.find(e=>e.status==="success");
    return{cls:ok?"success":last.status,text:ok?ok.result:last.result,n:ev.length}}
  const consumed=f.events.some(e=>e.stage==="consumption"&&e.status==="success");
  if(["gateway","runtime","outcome"].includes(key)&&f.recorded_stages.includes("consumption")&&!consumed)return{cls:"notapplied",text:"Not applied: no approval consumed",n:0};
  if(!f.recorded_stages.includes(key))return{cls:"notrecorded",text:"Unknown: not recorded by this source",n:0};
  return{cls:"unknown",text:"Unknown: no evidence",n:0};
}

// ---- formatting ----
function fmt(t,zone=$("tz").value){
  if(t===null||t===undefined)return"Time not recorded";
  const opt={year:"numeric",month:"short",day:"numeric",hour:"2-digit",minute:"2-digit",second:"2-digit",hourCycle:"h23",timeZoneName:"shortOffset"};
  if(zone!=="local")opt.timeZone=zone;
  try{return new Intl.DateTimeFormat("en-US",opt).format(new Date(t))}catch(_){return t}
}
function dur(ms){const s=Math.round(Math.abs(ms)/1000);const m=Math.floor(s/60),r=s%60;return m?`${m}:${String(r).padStart(2,"0")} min`:`${r} s`}

// ---- time axis ----
function axis(f,cid){
  const timed=f.events.map((e,i)=>({e,i,t:ts(e.time)})).filter(x=>x.t!==null);
  if(!timed.length)return`<p class="small ap-mute mb-0">This source has no timestamps, so there is no time axis. Events are listed in source order below.</p>`;
  const created=ts(f.request?.created_at),expires=ts(f.request?.expires_at);
  const start=Math.min(created??Infinity,...timed.map(x=>x.t));
  const end=Math.max(expires??-Infinity,...timed.map(x=>x.t),start+1000);
  const pct=t=>((t-start)/(end-start))*100;
  const rows=[];let html="";
  if(created!==null&&expires!==null)html+=`<div class="win" style="left:${pct(created)}%;width:${pct(expires)-pct(created)}%" title="Approval window"></div>`;
  html+=`<div class="track"></div>`;
  if(expires!==null)html+=`<div class="exp${pct(expires)>70?" right":""}" style="left:${pct(expires)}%"><span>Expiry</span></div>`;
  timed.forEach(({e,i,t})=>{const x=pct(t);let row=0;while(rows[row]!==undefined&&x-rows[row]<4.5)row++;rows[row]=x;
    const top=Math.max(0,52-row*28);
    html+=`<button type="button" class="ap-dot s-${e.status}" style="left:${x}%;top:${top}px;--stem:${65-top-26}px" data-case="${cid}" data-ev="${i}" aria-label="Event ${i+1}: ${esc(STAGE_NAME[e.stage])} ${esc(e.result)}, ${esc(fmt(e.time))}" title="${i+1} · ${esc(STAGE_NAME[e.stage])} · ${esc(e.result)} (select for details)">${i+1}</button>`});
  html+=`<span class="tick l" style="left:0">+0 s</span>`;
  if(expires!==null&&pct(expires)>15&&pct(expires)<85)html+=`<span class="tick" style="left:${pct(expires)}%">+${dur(expires-start)}</span>`;
  html+=`<span class="tick r" style="left:100%">+${dur(end-start)}</span>`;
  return`<div class="ap-axis" role="group" aria-label="Events on a time axis">${html}</div><p class="small ap-mute mt-1 mb-2">Select a numbered dot to see that event's details.</p>`;
}
function metrics(f){
  const created=ts(f.request?.created_at),expires=ts(f.request?.expires_at);
  const dec=f.events.find(e=>e.stage==="decision"&&["approved","denied"].includes(e.result));
  const con=f.events.find(e=>e.stage==="consumption"&&e.status==="success");
  const out=[];
  if(dec&&created!==null)out.push(`Decided <b>${dur(ts(dec.time)-created)}</b> after request${expires!==null?` (window ${dur(expires-created)})`:""}`);
  if(con&&dec&&dec.result==="approved")out.push(`Consumed <b>${dur(ts(con.time)-ts(dec.time))}</b> after approval`);
  const refused=f.events.filter(e=>e.status==="refused"&&e.evidence.kind!=="derived").length;
  if(refused)out.push(`<b>${refused}</b> refused attempt${refused>1?"s":""}`);
  if(f.exported_at)out.push(`Exported ${esc(fmt(f.exported_at))}`);
  return out.length?`<div class="ap-metrics ap-mute mb-3">${out.map(x=>`<span>${x}</span>`).join("")}</div>`:"";
}

// ---- cards ----
const OUT={executed:["Executed (per evidence)","success"],blocked:["Blocked","refused"],pending:["Pending","pending"],unknown:["Outcome unknown","unknown"]};
function card(f,cid){
  const [ot,oc]=OUT[outcomeOf(f)],r=f.request||{};
  const stages=STAGES.map(([k,label])=>{const s=stageState(f,k);return`<li class="ap-stage s-${s.cls}"><b>${label}</b><span class="v">${esc(s.text)}</span>${s.n>1?` · ${s.n} events`:""}</li>`}).join("");
  const fact=(l,v)=>`<div><span>${l}</span>${v==null?'<em class="ap-mute">Not in source</em>':`<code>${esc(v)}</code>`}</div>`;
  const events=f.events.map((e,i)=>`<li class="ap-ev s-${e.status}"><button type="button" class="num" data-case="${cid}" data-ev="${i}" tabindex="-1" aria-hidden="true" title="Event ${i+1}: details">${i+1}</button>
    <div class="d-flex flex-wrap align-items-baseline gap-2"><time${e.time?` datetime="${esc(e.time)}"`:""}>${esc(fmt(e.time))}</time><span class="ap-pill s-${e.status}">${esc(STAGE_NAME[e.stage])}</span><span class="res">${esc(e.result)}</span>${e.actor?`<span class="who">by ${esc(e.actor)}</span>`:""}</div>
    <p>${esc(e.summary)}</p><div class="src">Evidence: ${esc(e.evidence.kind)} · ${esc(e.evidence.ref)} · <button type="button" class="btn btn-ap det" data-case="${cid}" data-ev="${i}">Details ›</button></div></li>`).join("");
  return`<article class="ap-card p-3 p-md-4 mb-4" aria-labelledby="h-${cid}">
  <div class="d-flex flex-wrap justify-content-between align-items-start gap-2 mb-1"><h2 class="h5 fw-semibold mb-0" id="h-${cid}">${esc(f.title)}</h2><span class="ap-pill s-${oc}">${ot}</span></div>
  <div class="small mb-3 ap-mute">Request <code>${esc(f.request_id)}</code> · mode <b style="color:var(--ap-ink)">${esc(f.mode)}</b> · source ${esc(f.source.kind)}</div>
  <ol class="ap-stages mb-3" aria-label="Stage summary">${stages}</ol>
  ${axis(f,cid)}
  ${metrics(f)}
  <div class="ap-facts mb-3">${fact("Sandbox",r.sandbox_id)}${fact("Destination",r.destination)}${fact("Operation",r.operation)}${fact("Created",r.created_at&&fmt(r.created_at))}${fact("Expires",r.expires_at&&fmt(r.expires_at))}${fact("Fingerprint",r.fingerprint&&r.fingerprint.slice(0,16)+"…")}</div>
  ${r.reason?`<div class="ap-reason mb-3"><span>Agent-provided reason · untrusted text, not an authorization fact</span>${esc(r.reason)}</div>`:""}
  <ol class="ap-tl mt-4" aria-label="Events in order">${events}</ol>
  <hr style="border-color:var(--ap-hair);opacity:1">
  <p class="ap-notes mb-1">${esc(f.source.description)}</p>
  ${f.notes&&f.notes.length?`<ul class="ap-notes mb-0 ps-3">${f.notes.map(n=>`<li>${esc(n)}</li>`).join("")}</ul>`:""}</article>`;
}

// ---- overview ----
function overview(){
  const pool=filtered({ignoreOutcome:true}).map(i=>cases[i]);
  const counts={executed:0,blocked:0,pending:0,unknown:0};pool.forEach(f=>counts[outcomeOf(f)]++);
  const sel=outcomeValue();
  const tile=(v,label,n,cls)=>`<button type="button" class="ap-tile ${cls}" data-outcome="${v}" aria-pressed="${sel===v}"><span class="hint" aria-hidden="true">${sel===v?'<span class="t">✓ Showing</span>':`<span class="t">${v?"Show only":"Show all"} </span>›`}</span><b>${n}</b><span>${label}</span></button>`;
  $("tiles").innerHTML=tile("",pool.length===cases.length?"All requests":"Matching other filters",pool.length,"")+tile("executed","Executed (per evidence)",counts.executed,"s-success")+tile("blocked","Blocked",counts.blocked,"s-refused")+tile("pending","Pending",counts.pending,"s-pending")+tile("unknown","Outcome unknown",counts.unknown,"s-unknown");
  const n=pool.length||1;
  $("funnel").innerHTML=STAGES.map(([k,label])=>{let g=0,r=0,u=0;pool.forEach(f=>{const s=stageState(f,k).cls;if(s==="success"||s==="info")g++;else if(["refused","error","expired"].includes(s))r++;else u++});
    return`<span>${label}</span><div class="ap-bar" role="img" aria-label="${label}: ${g} with success, ${r} refused or error only, ${u} without evidence"><i class="g" style="width:${g/n*100}%"></i><i class="r" style="width:${r/n*100}%"></i><i class="u" style="width:${u/n*100}%"></i></div><span class="n">${g} · ${r} · ${u}</span>`}).join("");
}

// ---- list: filter, sort, paginate ----
const OUT_ORDER={executed:0,unknown:1,pending:2,blocked:3};
const createdOf=f=>ts(f.request?.created_at)??(f.events.map(e=>ts(e.time)).find(t=>t!==null)??-Infinity);
const SORTS={id:f=>f.request_id,outcome:f=>OUT_ORDER[outcomeOf(f)],events:f=>f.events.length,created:createdOf,mode:f=>f.mode};
function filtered(opts={}){
  const q=$("q").value.trim().toLowerCase(),o=outcomeValue(),m=$("mode").value;
  const idx=cases.map((f,i)=>i).filter(i=>{const f=cases[i];return(opts.ignoreRange||inRange(f))&&(opts.ignoreOutcome||!o||outcomeOf(f)===o)&&(!m||f.mode===m)&&(!q||[f.request_id,f.title,f.request?.destination,f.request?.sandbox_id,...f.events.map(e=>e.result)].join(" ").toLowerCase().includes(q))});
  const key=SORTS[sort.key];
  return idx.sort((x,y)=>{const a=key(cases[x]),b=key(cases[y]);return(a<b?-1:a>b?1:0)*sort.dir||x-y});
}
function fmtShort(t){
  if(!t)return"—";const zone=$("tz").value,opt={month:"short",day:"numeric",hour:"2-digit",minute:"2-digit",hourCycle:"h23"};
  if(zone!=="local")opt.timeZone=zone;
  try{return new Intl.DateTimeFormat("en-US",opt).format(new Date(t))}catch(_){return t}
}
const href=f=>"#req="+encodeURIComponent(f.request_id);
// ---- date range (inputs are wall-clock time in the selected time zone) ----
function zoneOffset(ms,zone){
  const p=Object.fromEntries(new Intl.DateTimeFormat("en-US",{timeZone:zone,hourCycle:"h23",year:"numeric",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",second:"2-digit"}).formatToParts(new Date(ms)).map(x=>[x.type,x.value]));
  return Date.UTC(+p.year,+p.month-1,+p.day,+p.hour,+p.minute,+p.second)-Math.floor(ms/1000)*1000;
}
function wallToMs(v){
  if(!v)return null;const zone=$("tz").value;
  if(zone==="local")return new Date(v).getTime();
  const [d,t]=v.split("T"),[Y,M,D]=d.split("-").map(Number),[h,m]=t.split(":").map(Number);
  const guess=Date.UTC(Y,M-1,D,h,m);return guess-zoneOffset(guess-zoneOffset(guess,zone),zone);
}
function msToWall(ms){
  const zone=$("tz").value,o={year:"numeric",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",hourCycle:"h23"};if(zone!=="local")o.timeZone=zone;
  const p=Object.fromEntries(new Intl.DateTimeFormat("en-CA",o).formatToParts(new Date(ms)).map(x=>[x.type,x.value]));
  return `${p.year}-${p.month}-${p.day}T${p.hour}:${p.minute}`;
}
let range={from:null,to:null};
const toText=v=>v?v.replace("T"," "):"";
function syncDateText(){["from","to"].forEach(k=>{$(k+"-text").value=toText($(k).value);$(k+"-text").classList.remove("bad")})}
// Accepts "YYYY-MM-DD HH:MM" (also "T" or no time). No time means 00:00 for From and 23:59 for To.
function parseDateText(v,k){v=v.trim();if(!v)return"";const m=v.match(/^(\d{4})-(\d{1,2})-(\d{1,2})(?:[ T](\d{1,2}):(\d{2}))?$/);if(!m)return null;
  const [Y,M,D,h,mi]=[+m[1],+m[2],+m[3],m[4]===undefined?(k==="to"?23:0):+m[4],m[5]===undefined?(k==="to"?59:0):+m[5]];
  const d=new Date(Date.UTC(Y,M-1,D));if(d.getUTCMonth()!==M-1||d.getUTCDate()!==D||h>23||mi>59)return null;
  const p=n=>String(n).padStart(2,"0");return `${Y}-${p(M)}-${p(D)}T${p(h)}:${p(mi)}`}
function readRange(which){syncDateText();const v=k=>wallToMs($(k).value);range=which?{...range,[which]:v(which)}:{from:v("from"),to:v("to")};
  const on=range.from!==null||range.to!==null;$("range-chip").hidden=!on;
  if(on){const z=$("tz").selectedOptions[0].textContent;$("range-chip-text").textContent=`Time range: ${range.from===null?"start":fmtShort(range.from)} – ${range.to===null?"latest":fmtShort(range.to)} (${z})`}
  const bad=range.from!==null&&range.to!==null&&range.from>range.to;
  $("range-note").textContent=bad?"“From” is after “To”: no request can match.":range.from!==null||range.to!==null?"Filtering by creation time. Requests without a creation time are hidden while a range is set.":"";}
// Keeps the exact instants (not a round trip through wall-clock strings), so a second click on the same bar always matches.
// ---- time scale (Day / Week / All) for the chart: Day and Week set the time range to one calendar day or week
// in the selected time zone, and the arrows move it. Any other change of the range falls back to All.
let zoom={unit:"all"};
const dateOf=ms=>msToWall(ms).slice(0,10);
const addDays=(d,n)=>{const [Y,M,D]=d.split("-").map(Number);return new Date(Date.UTC(Y,M-1,D+n)).toISOString().slice(0,10)};
const midnight=d=>wallToMs(d+"T00:00");
const dayName=(d,o)=>{const [Y,M,D]=d.split("-").map(Number);return new Intl.DateTimeFormat("en-US",{timeZone:"UTC",...o}).format(Date.UTC(Y,M-1,D))};
function zoomTo(unit,d){
  if(unit==="all"){zoom={unit:"all"};setRange(null,null);return}
  if(unit==="week"){const [Y,M,D]=d.split("-").map(Number);d=addDays(d,-((new Date(Date.UTC(Y,M-1,D)).getUTCDay()+6)%7))}
  const from=midnight(d),to=midnight(addDays(d,unit==="day"?1:7));
  zoom={unit,date:d,from,to};setRange(from,to-60e3,null,true);
}
const zoomActive=()=>zoom.unit!=="all"&&range.from!==null&&range.to!==null&&range.from>=zoom.from&&range.to<zoom.to;
function setRange(fromMs,toMs,preset=null,keepZoom=false){if(!keepZoom)zoom={unit:"all"};$("from").value=fromMs===null?"":msToWall(fromMs);$("to").value=toMs===null?"":msToWall(toMs);readRange();range={from:fromMs,to:toMs};activePreset=preset;page=1;render()}
let activePreset=null;
const inRange=f=>{if(range.from===null&&range.to===null)return true;const c=ts(f.request?.created_at);if(c===null)return false;return(range.from===null||c>=range.from)&&(range.to===null||c<range.to+60e3)};
function renderList(){
  const list=filtered(),size=+$("size").value,pages=Math.max(1,Math.ceil(list.length/size));
  page=Math.min(Math.max(1,page),pages);
  const rows=list.slice((page-1)*size,page*size);
  const errs=loadErrors.map(m=>`<div class="ap-err p-3 m-3" role="alert"><b>Fixture could not be shown.</b> ${esc(m)}</div>`).join("");
  const th=(k,label,cls="")=>`<th class="${cls}"${sort.key===k?` aria-sort="${sort.dir>0?"ascending":"descending"}"`:""}><button type="button" data-sort="${k}">${label}${sort.key===k?(sort.dir>0?" ↑":" ↓"):""}</button></th>`;
  if(!list.length){
    $("list").innerHTML=errs+(cases.length?`<div class="p-5 text-center ap-mute"><p class="mb-2">No request matches these filters.</p><button type="button" class="btn btn-ap" id="clear2">Clear filters</button></div>`:`<p class="ap-mute p-4 mb-0">No requests loaded.</p>`);
    const c2=$("clear2");if(c2)c2.onclick=clear;
  }else{
    $("list").innerHTML=errs+`<div style="overflow-x:auto"><table class="ap-table"><thead><tr>${th("id","Request")}<th>What</th>${th("outcome","Outcome")}<th class="hide-sm">Stages</th>${th("events","Events","num hide-sm hide-md")}${th("created","Created","hide-sm")}${th("mode","Mode","hide-sm hide-md")}<th class="go" aria-hidden="true"></th></tr></thead><tbody>${rows.map(i=>{const f=cases[i],[ot,oc]=OUT[outcomeOf(f)],r=f.request||{};
      const dots=STAGES.map(([k,l])=>{const st=stageState(f,k);return`<i class="s-${st.cls}" title="${esc(l)}: ${esc(st.text)}"></i>`}).join("");
      const summary=STAGES.map(([k,l])=>`${l}: ${stageState(f,k).text}`).join("; ");
      return`<tr data-href="${esc(href(f))}"><td><a class="rid" href="${esc(href(f))}">${esc(f.request_id.length>14?f.request_id.slice(0,8)+"…":f.request_id)}</a></td><td><div class="t">${esc(f.title)}</div><div class="d">${esc([r.destination,r.sandbox_id].filter(Boolean).join(" · ")||"Destination not in source")}</div></td><td><span class="ap-pill s-${oc}">${ot}</span></td><td class="hide-sm"><span class="ap-mini" role="img" aria-label="${esc(summary)}">${dots}</span></td><td class="num hide-sm hide-md">${f.events.length}</td><td class="when hide-sm">${esc(fmtShort(r.created_at))}</td><td class="hide-sm hide-md d">${esc(f.mode)}</td><td class="go" aria-hidden="true">›</td></tr>`}).join("")}</tbody></table></div>`;
  }
  const from=list.length?(page-1)*size+1:0,to=Math.min(page*size,list.length);
  $("count").textContent=`Showing ${from}–${to} of ${list.length} matching · ${cases.length} loaded`;
  const nums=[];for(let n=1;n<=pages;n++)if(n===1||n===pages||Math.abs(n-page)<=1)nums.push(n);else if(nums[nums.length-1]!=="…")nums.push("…");
  $("pager").innerHTML=pages<2?"":`<button type="button" data-page="${page-1}" ${page===1?"disabled":""} aria-label="Previous page">‹</button>`+nums.map(n=>n==="…"?"<span>…</span>":`<button type="button" data-page="${n}" ${n===page?'aria-current="page"':""}>${n}</button>`).join("")+`<button type="button" data-page="${page+1}" ${page===pages?"disabled":""} aria-label="Next page">›</button>`;
}
function renderDetail(id){
  const i=cases.findIndex(f=>f.request_id===id);
  if(i<0){$("detail").innerHTML=`<div class="ap-empty p-5 text-center"><p class="mb-2">Request <code>${esc(id)}</code> is not in the loaded dataset.</p><a class="btn btn-ap" href="#requests">Back to all requests</a></div>`;$("pos").textContent="";["prev-r","next-r"].forEach(x=>$(x).hidden=true);return}
  const list=filtered(),at=list.indexOf(i);
  $("detail").innerHTML=card(cases[i],"c"+i);
  const nav=(el,j)=>{el.hidden=j<0||j>=list.length;if(!el.hidden)el.href=href(cases[list[j]])};
  if(at>=0){$("pos").textContent=`${at+1} of ${list.length} in current list`;nav($("prev-r"),at-1);nav($("next-r"),at+1)}
  else{$("pos").textContent="Not in the current filtered list";$("prev-r").hidden=$("next-r").hidden=true}
}
function route(scroll=true){
  const m=location.hash.match(/^#req=(.+)$/);
  const detail=!!m;$("detail-view").hidden=!detail;$("list-view").hidden=detail;
  if(detail){let id=m[1];try{id=decodeURIComponent(id)}catch(_){}renderDetail(id);if(scroll)window.scrollTo({top:$("detail-view").offsetTop-70})}
}
// ---- chart view ----
const viewValue=()=>document.querySelector('input[name="view"]:checked').value;
const OUT_COLOR={executed:"var(--ap-green)",blocked:"var(--ap-red)",pending:"var(--ap-blue)",unknown:"var(--ap-gray)"};
const ST_COLOR={success:"var(--ap-green)",refused:"var(--ap-red)",expired:"var(--ap-red)",error:"var(--ap-orange)",info:"var(--ap-gray)"};
// Re-layout the chart when its width changes (window resize, phone rotation): bucket size and swimlane width depend on it.
let lastW=0,rsz;addEventListener("resize",()=>{clearTimeout(rsz);rsz=setTimeout(()=>{const w=$("chart").clientWidth;if(!$("chart").hidden&&w!==lastW)renderChart()},150)});
function renderChart(){
  tipFor(null);
  lastW=$("chart").clientWidth;
  const list=filtered().map(i=>({f:cases[i],i}));
  $("count").textContent=`${list.length} matching requests in the chart · ${cases.length} loaded`;
  // histogram: context of all hours (time range ignored), selected hours highlighted
  if(zoom.unit!=="all"&&!zoomActive())zoom={unit:"all"};
  const zw=zoom.unit!=="all";
  const allTimed=filtered({ignoreRange:true}).map(i=>({f:cases[i],i})).filter(x=>ts(x.f.request?.created_at)!==null);
  const timed=zw?allTimed.filter(x=>{const c=ts(x.f.request.created_at);return c>=zoom.from&&c<zoom.to}):allTimed;
  const hasSel=(range.from!==null||range.to!==null)&&!(zw&&range.from===zoom.from&&range.to===zoom.to-60e3);
  document.querySelectorAll("#zoom-bar [data-zoom]").forEach(b=>b.setAttribute("aria-pressed",String(b.dataset.zoom===zoom.unit)));
  const tsAll=allTimed.map(x=>ts(x.f.request.created_at)),tMin=Math.min(...tsAll),tMax=Math.max(...tsAll);
  $("zoom-nav").hidden=!zw;
  if(zw){$("z-label").textContent=zoom.unit==="day"?dayName(zoom.date,{weekday:"short",month:"short",day:"numeric",year:"numeric"}):`${dayName(zoom.date,{month:"short",day:"numeric"})} – ${dayName(addDays(zoom.date,6),{month:"short",day:"numeric",year:"numeric"})}`;
    const u=zoom.unit==="day"?"day":"week";$("z-prev").setAttribute("aria-label",`Previous ${u}`);$("z-next").setAttribute("aria-label",`Next ${u}`);
    $("z-prev").disabled=!(tMin<zoom.from);$("z-next").disabled=!(tMax>=zoom.to)}
  $("hist").classList.toggle("has-sel",hasSel);
  if(!timed.length){$("hist").innerHTML=`<p class="small ap-mute m-auto">${zw?`No requests in this ${zoom.unit}. Use the arrows to move, or select All.`:"No creation times in the matching requests."}</p>`;$("hist-x").innerHTML=""}
  else{
    const ts0=Math.min(...timed.map(x=>ts(x.f.request.created_at))),ts1=Math.max(...timed.map(x=>ts(x.f.request.created_at)));
    // Buckets are absolute spans on UTC hour boundaries, so DST and half-hour zones never merge or drop requests.
    // On narrow screens a bucket covers several hours so each bar stays wide enough to select.
    const fit=Math.max(1,Math.floor(($("hist").clientWidth||600)/16));let span,hours=[];
    if(zw){const base=zoom.unit==="day"?3600e3:6*3600e3,n=Math.ceil((zoom.to-zoom.from)/base);span=base*Math.max(1,Math.ceil(n/fit));for(let t=zoom.from;t<zoom.to;t+=span)hours.push(t)}
    else{const nHours=Math.floor(ts1/3600e3)-Math.floor(ts0/3600e3)+1;span=3600e3*Math.max(1,Math.ceil(nHours/fit));for(let t=Math.floor(ts0/span)*span;t<=ts1;t+=span)hours.push(t)}
    const first=hours[0],buckets=hours.map(h=>({h,c:{executed:0,blocked:0,pending:0,unknown:0}}));
    timed.forEach(x=>{const b=buckets[Math.floor((ts(x.f.request.created_at)-first)/span)];if(b)b.c[outcomeOf(x.f)]++});
    const unit=span===3600e3?"hour":`${span/3600e3} hours`;$("hist-unit").textContent=unit;
    const max=Math.max(1,...buckets.map(b=>Object.values(b.c).reduce((a,c)=>a+c,0)));
    $("hist").setAttribute("aria-label",`Requests per ${unit}, ${buckets.length} bars, peak ${max}`);
    $("hist").innerHTML=buckets.map(b=>{const tot=Object.values(b.c).reduce((a,c)=>a+c,0);
      const sel=hasSel&&(range.from===null||b.h+span>range.from)&&(range.to===null||b.h<=range.to);
      const label=`${fmtShort(b.h)}–${fmtShort(b.h+span).replace(/^\w+ \d+, /,"")}: ${tot} request${tot===1?"":"s"}${tot?" ("+Object.entries(b.c).filter(e=>e[1]).map(e=>e[1]+" "+e[0]).join(", ")+")":""}`;
      return`<button type="button" class="bar${sel?" sel":""}" data-hour="${b.h}" data-span="${span}" aria-pressed="${sel}" aria-label="${esc(label)}" data-tip="${esc(label)}" data-act="${sel?(zw?`Select again to show the whole ${zoom.unit}`:"Select again to show everything"):"Select to show only this time"}">${["executed","unknown","pending","blocked"].map(o=>b.c[o]?`<i style="height:${b.c[o]/max*100}%;background:${OUT_COLOR[o]}"></i>`:"").join("")}</button>`}).join("");
    const every=zoom.unit==="week"?Math.round(24*3600e3/span):Math.ceil(buckets.length/8);
    const lab=b=>zoom.unit==="week"?dayName(dateOf(b.h),{weekday:"short",day:"numeric"}):fmtShort(b.h).replace(/^\w+ \d+, /,"");
    $("hist-x").innerHTML=buckets.map((b,k)=>`<span>${k%every===0?esc(lab(b)):""}</span>`).join("");
  }
  drawGantt(list);
}
function drawGantt(list){
  const box=$("gantt"),W=Math.max(box.clientWidth,640),labelW=Math.min(150,Math.max(110,W*.22)),rowH=matchMedia("(pointer:coarse)").matches?36:22,top=30,padR=16;
  if(!list.length){box.innerHTML='<p class="ap-mute p-3 mb-0">No request matches these filters.</p>';return}
  const rel=x=>{const c=ts(x.f.request?.created_at)??x.f.events.map(e=>ts(e.time)).find(t=>t!==null);return c??null};
  let maxRel=360e3;
  list.forEach(x=>{const c=rel(x);if(c===null)return;x.f.events.forEach(e=>{const t=ts(e.time);if(t!==null)maxRel=Math.max(maxRel,t-c)});const ex=ts(x.f.request?.expires_at);if(ex!==null)maxRel=Math.max(maxRel,ex-c)});
  maxRel*=1.04;
  const X=ms=>labelW+(ms/maxRel)*(W-labelW-padR),H=top+list.length*rowH+8;
  const ticks=[];const step=maxRel>1200e3?300e3:60e3;for(let t=0;t<=maxRel;t+=step)ticks.push(t);
  // Axis and request-ID column are separate sticky layers, so they stay visible while the 70vh box scrolls either way.
  const BH=list.length*rowH+8;box.style.scrollPaddingTop=top+"px";box.style.scrollPaddingLeft=labelW+"px";
  const axis=`<div class="g-axis" aria-hidden="true" style="width:${W}px;height:${top}px"><div class="g-corner" style="width:${labelW-14}px;height:${top}px"></div><svg class="ax" width="${W}" height="${top}">${ticks.map(t=>`<line x1="${X(t)}" x2="${X(t)}" y1="${top-6}" y2="${top}" stroke="var(--ap-hair)"/><text x="${X(t)}" y="${top-12}" text-anchor="middle">${t===0?"0":dur(t).replace(" min","m").replace(" s","s")}</text>`).join("")}</svg></div>`;
  let labels=`<svg class="g-labels" aria-hidden="true" width="${labelW}" height="${BH}"><rect width="${labelW}" height="${BH}" style="fill:var(--ap-card)"/>`;
  let svg=`<svg viewBox="0 0 ${W} ${BH}" width="${W}" height="${BH}" role="list" aria-label="Requests aligned to creation time">`;
  svg+=`<g>${ticks.map(t=>`<line x1="${X(t)}" x2="${X(t)}" y1="0" y2="${BH}" stroke="var(--ap-hair)"/>`).join("")}</g>`;
  list.forEach((x,k)=>{const f=x.f,y=k*rowH,c=rel(x),ex=ts(f.request?.expires_at),[ot]=OUT[outcomeOf(f)];
    labels+=`<rect class="lrow" data-k="${k}" x="0" y="${y}" width="${labelW}" height="${rowH}"/><text class="chev" data-k="${k}" x="${labelW-18}" y="${y+rowH/2+5}">›</text>`;
    let g=`<g class="lane" data-k="${k}" role="listitem" tabindex="0" data-href="${esc(href(f))}" aria-label="${esc(f.request_id)}: ${esc(f.title)}, ${esc(ot)}"><title>${esc(f.request_id)} · ${esc(f.title)} · ${esc(ot)}</title>`;
    g+=`<rect class="hov" x="0" y="${y}" width="${W}" height="${rowH}" style="fill:var(--ap-blue);fill-opacity:0"/>`;
    labels+=`<circle cx="8" cy="${y+rowH/2}" r="4" fill="${OUT_COLOR[outcomeOf(f)]}"/><text class="lid" x="18" y="${y+rowH/2+4}">${esc(f.request_id.length>16?f.request_id.slice(0,8)+"…":f.request_id)}</text>`;
    if(c===null){g+=`<text x="${labelW}" y="${y+rowH/2+4}" style="font-family:inherit">No timestamps in this source</text>`}
    else{
      if(ex!==null){g+=`<rect x="${X(0)}" y="${y+7}" width="${Math.max(1,X(ex-c)-X(0))}" height="8" rx="4" style="fill:var(--ap-blue);fill-opacity:.22"/><line x1="${X(ex-c)}" x2="${X(ex-c)}" y1="${y+3}" y2="${y+rowH-3}" stroke="var(--ap-red)" stroke-width="2"/>`}
      f.events.forEach(e=>{const t=ts(e.time);if(t===null)return;const cx=X(t-c),cy=y+rowH/2,col=ST_COLOR[e.status]||"var(--ap-gray)";
        g+=e.stage==="consumption"&&e.status==="success"?`<path d="M${cx} ${cy-6}L${cx+6} ${cy}L${cx} ${cy+6}L${cx-6} ${cy}Z" fill="${col}" stroke="var(--ap-card)" stroke-width="1.5"/>`:`<circle cx="${cx}" cy="${cy}" r="${e.status==="info"?3.5:4.5}" fill="${e.status==="info"?"var(--ap-card)":col}" stroke="${e.status==="info"?col:"var(--ap-card)"}" stroke-width="1.5"/>`});
    }
    svg+=g+"</g>"});
  box.innerHTML=axis+`<div class="g-body" style="width:${W}px">${svg}</svg>${labels}</svg></div>`;
}
function render(){overview();const chart=viewValue()==="chart";$("list").hidden=chart;$("pager-ctl").classList.toggle("d-none",chart);$("chart").hidden=!chart;if(chart)renderChart();else renderList();
  document.querySelectorAll("#presets [data-range]").forEach(b=>b.setAttribute("aria-pressed",String(activePreset!==null&&+b.dataset.range===activePreset)));
  if(!$("detail-view").hidden)route(false)}
function clear(){$("q").value="";$("o-all").checked=true;$("mode").value="";$("from").value="";$("to").value="";readRange();activePreset=null;page=1;render();$("q").focus()}
function goList(){if(location.hash.startsWith("#req="))history.pushState(null,"","#requests");route()}
function setOutcome(v){(document.querySelector(`input[name="outcome"][value="${v}"]`)||$("o-all")).checked=true;page=1;goList();render();
  const t=document.querySelector(`.ap-tile[data-outcome="${v}"]`);if(t)t.focus({preventScroll:true})}
$("list").addEventListener("click",e=>{
  const s=e.target.closest("[data-sort]");if(s){const k=s.dataset.sort;sort=sort.key===k?{key:k,dir:-sort.dir}:{key:k,dir:k==="created"?-1:1};renderList();const nb=$("list").querySelector(`[data-sort="${k}"]`);if(nb)nb.focus();return}
  const tr=e.target.closest("tr[data-href]");if(tr&&!e.target.closest("a"))location.hash=tr.dataset.href;
});
document.querySelectorAll('input[name="view"]').forEach(r=>r.addEventListener("change",()=>{syncUrl();render()}));
function syncUrl(){const u=new URL(location.href);const d=$("dataset").value;if(d!=="examples")u.searchParams.set("dataset",d);else u.searchParams.delete("dataset");
  if(viewValue()==="chart")u.searchParams.set("view","chart");else u.searchParams.delete("view");history.replaceState(history.state,"",u)}
$("hist").addEventListener("click",e=>{const c=e.target.closest("[data-hour]");if(!c)return;const h=+c.dataset.hour,sp=+c.dataset.span||3600e3,before=$("hist").getBoundingClientRect().top;
  const zw=zoomActive();
  if(range.from===h&&range.to===h+sp-60e3){if(zw)setRange(zoom.from,zoom.to-60e3,null,true);else setRange(null,null)}else setRange(h,h+sp-60e3,null,zw);
  const shift=$("hist").getBoundingClientRect().top-before;if(shift)window.scrollBy(0,shift);
  const again=$("hist").querySelector(`[data-hour="${h}"]`);if(again){again.focus({preventScroll:true});tipFor(again)}});
$("zoom-bar").addEventListener("click",e=>{const b=e.target.closest("[data-zoom]");
  if(b){const u=b.dataset.zoom;if(u==="all"){zoomTo("all");b.focus();return}
    const latest=Math.max(...cases.map(f=>ts(f.request?.created_at)??-Infinity));if(!isFinite(latest))return;
    // Land on real data: the latest request inside the current day/week or time range, else the latest overall.
    const lo=zoomActive()?zoom.from:range.from??-Infinity,hi=zoomActive()?zoom.to:range.to!==null?range.to+60e3:Infinity;
    const inside=cases.map(f=>ts(f.request?.created_at)).filter(t=>t!==null&&t>=lo&&t<hi);
    zoomTo(u,dateOf(inside.length?Math.max(...inside):latest));b.focus();return}
  const step=e.target.closest("#z-prev")?-1:e.target.closest("#z-next")?1:0;if(!step||zoom.unit==="all")return;
  const btn=step<0?$("z-prev"):$("z-next");zoomTo(zoom.unit,addDays(zoom.date,step*(zoom.unit==="day"?1:7)));if(!btn.disabled)btn.focus()});
$("range-clear").onclick=()=>{setRange(null,null);$("q").focus()};
// Re-read only the edited field: the other may hold an exact instant (preset, histogram) finer than the picker's minutes.
["from","to"].forEach(id=>$(id).addEventListener("change",()=>{readRange(id);activePreset=null;page=1;render()}));
["from","to"].forEach(k=>{const t=$(k+"-text");
  const apply=()=>{const v=parseDateText(t.value,k);if(v===null){t.classList.add("bad");$("range-note").textContent=`“${t.value.trim()}” is not a date. Use YYYY-MM-DD HH:MM, for example 2026-12-03 09:30 (24-hour).`;return}
    if(v===$(k).value){t.value=toText(v);t.classList.remove("bad");return}$(k).value=v;$(k).dispatchEvent(new Event("change"))};
  t.addEventListener("change",apply);t.addEventListener("keydown",e=>{if(e.key==="Enter"){e.preventDefault();apply()}})});
// The calendar button picks a date only. The browser's own time picker follows the OS language
// (it can show AM/PM), so the time is always typed in the text box, 24-hour.
document.querySelectorAll("[data-cal]").forEach(b=>b.addEventListener("click",()=>{const k=b.dataset.cal,n=$(k+"-cal");
  n.value=$(k).value.slice(0,10);
  try{n.showPicker()}catch(_){n.style.pointerEvents="auto";n.focus();n.click();n.style.pointerEvents=""}}));
["from","to"].forEach(k=>$(k+"-cal").addEventListener("change",e=>{const d=e.target.value;if(!d)return;
  const time=$(k).value.slice(11,16)||(k==="to"?"23:59":"00:00");$(k).value=`${d}T${time}`;$(k).dispatchEvent(new Event("change"));
  const t=$(k+"-text");t.focus();t.setSelectionRange(11,16)}));
$("presets").addEventListener("click",e=>{const b=e.target.closest("[data-range]");if(!b)return;const hrs=+b.dataset.range;
  if(!hrs){setRange(null,null,0);b.focus();return}
  const latest=Math.max(...cases.map(f=>ts(f.request?.created_at)??-Infinity));if(!isFinite(latest))return;setRange(latest-hrs*3600e3,latest,hrs);b.focus()});
function tipFor(bar){const t=$("hist-tip");if(!bar){t.hidden=true;return}
  const wrap=t.parentElement.getBoundingClientRect(),r=bar.getBoundingClientRect();
  t.innerHTML=`<b>${esc(bar.dataset.tip)}</b><span>${esc(bar.dataset.act)}</span>`;t.hidden=false;
  const half=t.offsetWidth/2,x=Math.min(Math.max(r.left+r.width/2-wrap.left,half),wrap.width-half);
  const segs=[...bar.children].map(i=>i.getBoundingClientRect().top),topY=segs.length?Math.min(...segs):r.bottom;
  t.style.left=x+"px";t.style.top=Math.max(40,topY-wrap.top)+"px"}
$("hist").addEventListener("pointerover",e=>tipFor(e.target.closest(".bar")));
$("hist").addEventListener("pointerleave",()=>tipFor(null));
let tipTimer;$("hist").addEventListener("pointerup",e=>{if(e.pointerType!=="mouse"){clearTimeout(tipTimer);tipTimer=setTimeout(()=>tipFor(null),1800)}});
$("hist").addEventListener("focusin",e=>tipFor(e.target.closest(".bar")));
$("hist").addEventListener("focusout",()=>tipFor(null));
function laneHi(k){$("gantt").querySelectorAll(".lrow.on,.chev.on").forEach(n=>n.classList.remove("on"));if(k==null)return;$("gantt").querySelectorAll(`.lrow[data-k="${k}"],.chev[data-k="${k}"]`).forEach(n=>n.classList.add("on"))}
const focusedLane=()=>{const a=document.activeElement;return a&&a.closest&&a.closest("#gantt .lane")?a.closest(".lane").dataset.k:null};
function laneFocus(k){$("gantt").querySelectorAll(".lrow.focus").forEach(n=>n.classList.remove("focus"));if(k!=null){const r=$("gantt").querySelector(`.lrow[data-k="${k}"]`);if(r)r.classList.add("focus")}}
$("gantt").addEventListener("pointerover",e=>{const g=e.target.closest(".lane");laneHi(g?g.dataset.k:null)});
$("gantt").addEventListener("pointerleave",()=>laneHi(focusedLane()));
$("gantt").addEventListener("focusin",e=>{const g=e.target.closest(".lane");laneHi(g?g.dataset.k:null);laneFocus(g?g.dataset.k:null)});
$("gantt").addEventListener("focusout",()=>{setTimeout(()=>{const k=focusedLane();laneHi(k);laneFocus(k)})});
$("gantt").addEventListener("click",e=>{const g=e.target.closest(".lane[data-href]");if(g)location.hash=g.dataset.href});
$("gantt").addEventListener("keydown",e=>{const g=e.target.closest(".lane[data-href]");if(g&&(e.key==="Enter"||e.key===" ")){e.preventDefault();location.hash=g.dataset.href}});
const ganttObs=new ResizeObserver(()=>{if(!$("chart").hidden)drawGantt(filtered().map(i=>({f:cases[i],i})))});ganttObs.observe($("gantt"));
$("pager").addEventListener("click",e=>{const b=e.target.closest("[data-page]");if(b&&!b.disabled){page=+b.dataset.page;renderList();$("list").scrollIntoView();const cur=$("pager").querySelector('[aria-current="page"]');if(cur)cur.focus({preventScroll:true})}});
window.addEventListener("hashchange",()=>route(true));

// ---- detail sheet ----
let lastFocus=null;
function openSheet(cid,i){
  const f=cases[+cid.slice(1)],e=f.events[i];if(!e)return;
  const t=ts(e.time),created=ts(f.request?.created_at),expires=ts(f.request?.expires_at);
  const rel=[];
  if(t!==null&&created!==null)rel.push(`+${dur(t-created)} after the request`);
  if(t!==null&&expires!==null)rel.push(t<=expires?`${dur(expires-t)} before expiry`:`${dur(t-expires)} after expiry`);
  const prev=f.events.slice(0,i).reverse().find(x=>ts(x.time)!==null);
  if(t!==null&&prev)rel.push(`+${dur(t-ts(prev.time))} after the previous event`);
  $("sheet-h").textContent=`Event ${i+1} of ${f.events.length}`;
  $("sheet-body").innerHTML=`<div class="d-flex flex-wrap gap-2 align-items-center mb-2"><span class="ap-pill s-${e.status}">${esc(STAGE_NAME[e.stage])}</span><span class="fw-semibold s-${e.status}" style="color:var(--c)">${esc(e.result)}</span></div>
  <p class="mb-3">${esc(e.summary)}</p>
  <div class="ap-help mb-3"><div class="ap-label mb-1">What this result means</div>${esc(help(e.result))}</div>
  <dl class="ap-kv mb-3"><dt>Request</dt><dd><code>${esc(f.request_id)}</code></dd><dt>Actor</dt><dd>${esc(e.actor||"Not recorded")}</dd><dt>Status</dt><dd>${esc(e.status)}</dd>
  <dt>Time (${esc($("tz").selectedOptions[0].textContent)})</dt><dd>${esc(fmt(e.time))}</dd>${$("tz").value!=="UTC"?`<dt>Time (UTC)</dt><dd>${esc(fmt(e.time,"UTC"))}</dd>`:""}${rel.length?`<dt>Relative</dt><dd>${rel.map(esc).join("<br>")}</dd>`:""}
  <dt>Evidence</dt><dd>${esc(e.evidence.kind)}<br><span class="ap-mute small">${esc(e.evidence.ref)}</span></dd><dt>Mode</dt><dd>${esc(f.mode)}</dd></dl>
  ${e.evidence.kind==="derived"?`<div class="ap-help mb-3">This event has no audit row. It is computed from the request's expiry time.</div>`:""}
  ${e.evidence.kind==="synthetic"?`<div class="ap-err p-3 mb-3">Synthetic event, written for this example. It is not recorded evidence.</div>`:""}
  ${e.evidence.raw?`<div class="ap-label">Raw audit row</div><pre>${esc(JSON.stringify(e.evidence.raw,null,2))}</pre>`:""}
  <div class="d-flex justify-content-between mt-3"><button type="button" class="btn btn-apsoft" ${i===0?"disabled":""} data-nav="${i-1}">Previous</button><button type="button" class="btn btn-apsoft" ${i===f.events.length-1?"disabled":""} data-nav="${i+1}">Next</button></div>`;
  $("sheet-body").querySelectorAll("[data-nav]").forEach(b=>b.onclick=()=>openSheet(cid,+b.dataset.nav));
  if(!$("sheet").open){lastFocus=document.activeElement;$("sheet").showModal()}
  $("sheet-close").focus();
}
$("sheet-close").onclick=()=>$("sheet").close();
$("sheet").addEventListener("click",e=>{if(e.target!==$("sheet"))return;const r=$("sheet").getBoundingClientRect();
  if(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom)$("sheet").close()});
$("sheet").addEventListener("close",()=>{if(lastFocus&&document.contains(lastFocus))lastFocus.focus()});
document.addEventListener("click",e=>{
  const b=e.target.closest("[data-case][data-ev]");if(b){openSheet(b.dataset.case,+b.dataset.ev);return}
  const t=e.target.closest(".ap-tile");if(t)setOutcome(t.dataset.outcome);
});

// ---- import (same normalisation rules as generate_fixtures.py) ----
// Same as generate_fixtures.iso(): whole seconds, UTC, "Z".
const iso=sec=>new Date(Math.floor(Math.round(sec*1000)/1000)*1000).toISOString().replace(".000Z","Z");
function normalize(row){
  const base={time:iso(row.timestamp),actor:row.actor,evidence:{kind:"audit_event",ref:`audit_events.event_id=${row.event_id}`,raw:{event:row.event,actor:row.actor,detail:row.detail,request_id:row.request_id}}};
  const d=row.detail;
  if(row.event==="requested")return{...base,stage:"request",status:"info",result:"created",summary:"Agent request recorded with operation fingerprint."};
  if(row.event==="decision_rejected")return{...base,stage:"decision",status:"refused",result:d,summary:"Decision attempt rejected before reaching the request; state unchanged."};
  if(row.event==="decision"){if(d==="approved"||d==="denied")return{...base,stage:"decision",status:d==="approved"?"success":"refused",result:d,summary:`Human decision: ${d}.`};
    return{...base,stage:"decision",status:"refused",result:d,summary:`Decision attempt refused (${d}). Logged as event 'decision', but no decision was made.`}}
  if(row.event==="consume")return d==="consumed"?{...base,stage:"consumption",status:"success",result:d,summary:"Approval matched the exact operation and was consumed once."}:{...base,stage:"consumption",status:"refused",result:d,summary:`Consumption refused (${d}); approval not used by this attempt.`};
  throw new Error(`Unknown audit event "${row.event}" (event_id ${row.event_id}).`);
}
function parseJSON(text,label){if(!text.trim())return null;try{return JSON.parse(text)}catch(e){throw new Error(`${label} is not valid JSON: ${e.message}`)}}
function importAudit(audit,statuses){
  const rows=Array.isArray(audit)?audit:audit&&audit.events;
  if(!Array.isArray(rows)||!rows.length)throw new Error('Audit JSON must be the output of "approval-lab audit", with a non-empty "events" list.');
  rows.forEach((r,i)=>{if(!r||typeof r!=="object"||Array.isArray(r))throw new Error(`Audit event ${i+1} is not an object.`);for(const k of["event_id","request_id","event","actor","timestamp","detail"])if(!(k in r))throw new Error(`Audit event ${i+1} is missing "${k}".`);if(typeof r.timestamp!=="number")throw new Error(`Audit event ${i+1}: timestamp must be a number of seconds.`)});
  const groups={};rows.forEach(r=>(groups[r.request_id]??=[]).push(r));
  const made=[];
  for(const [id,rs] of Object.entries(groups)){
    rs.sort((a,b)=>a.event_id-b.event_id);
    let events=rs.map(normalize);
    const st=statuses.find(s=>s&&s.request_id===id);
    const ch=st&&st.change||{};
    const reqEv=rs.find(r=>r.event==="requested");
    const request={sandbox_id:ch.sandbox_id??null,destination:ch.domain?`${ch.domain}:${ch.port}`:null,operation:ch.operation??null,fingerprint:st?.fingerprint??(reqEv?reqEv.detail:null),reason:st?.reason??null,created_at:reqEv?iso(reqEv.timestamp):null,expires_at:st&&typeof st.expires_at==="number"?iso(st.expires_at):null};
    // Expired only on evidence: the service itself reported "expired" when status ran, or an audit row is at/after expires_at.
    // The browser clock is not used, so the result does not depend on when or where the page is opened.
    const lastAudit=Math.max(...rs.map(r=>r.timestamp));
    if(st&&typeof st.expires_at==="number"&&(st.status==="expired"||lastAudit>=st.expires_at)&&!events.some(e=>e.stage==="decision"&&["approved","denied"].includes(e.result))){
      const d={stage:"decision",time:iso(st.expires_at),actor:null,status:"expired",result:"expired",summary:`Request expired with no decision. Derived from the status expires_at (${st.status==="expired"?"status reported expired":"a later audit row exists"}); the audit store writes no event when a request simply times out.`,evidence:{kind:"derived",ref:"status.expires_at"}};
      events=[...events.filter(e=>ts(e.time)<=ts(d.time)),d,...events.filter(e=>ts(e.time)>ts(d.time))];
    }
    made.push(validate({schema:"approval-timeline/v1",request_id:id,title:`Imported audit · ${id.slice(0,8)}`,mode:"imported",imported:true,
      source:{kind:"audit_import",description:"Pasted output of approval-lab audit"+(st?" and status":"")+". Interpreted in this browser tab; not saved or uploaded. Lab record, not tamper-proof."},
      exported_at:new Date().toISOString().replace(/\.\d+Z$/,"Z"),recorded_stages:MOCK_STAGES,request,events,
      notes:st?[]:["No status JSON for this request: destination, reason and expiry are unknown, and an expiry cannot be derived."]},"import "+id));
  }
  return made;
}
function msg(kind,html){$("im-msg").innerHTML=`<div class="${kind==="ok"?"ap-ok":"ap-err"} p-3" role="${kind==="ok"?"status":"alert"}">${html}</div>`}
$("do-import").onclick=()=>{
  try{
    const audit=parseJSON($("in-audit").value,"Audit JSON");if(!audit)throw new Error("Paste the audit JSON first, or select Load sample.");
    const status=parseJSON($("in-status").value,"Status JSON");
    const made=importAudit(audit,[].concat(status||[]));
    made.forEach(m=>{const at=imported.findIndex(c=>c.request_id===m.request_id);if(at>=0)imported[at]=m;else imported.push(m)});
    rebuild();$("q").value="";$("o-all").checked=true;$("mode").value="";$("from").value="";$("to").value="";readRange();activePreset=null;page=1;render();
    msg("ok",`Added ${made.length} request${made.length>1?"s":""} to the timeline: ${made.map(m=>`<code>${esc(m.request_id)}</code>`).join(", ")}. <a href="${esc(href(made[0]))}">Open</a>`);
  }catch(e){msg("err",esc(e.message))}
};
$("sample").onclick=async()=>{
  try{const [a,s]=await Promise.all(["audit","status"].map(n=>fetch(`fixtures/sample-import/${n}.json`).then(r=>{if(!r.ok)throw new Error(n+".json: HTTP "+r.status);return r.text()})));
    $("in-audit").value=a;$("in-status").value=s;msg("ok","Sample loaded: real CLI output shape, produced by the same generator. Select Add to timeline.")}
  catch(e){msg("err","Sample could not be loaded. "+esc(e.message))}
};
$("drop-imported").onclick=()=>{const n=imported.length;imported=[];rebuild();render();msg("ok",`Removed ${n} imported request${n===1?"":"s"}.`)};
async function readFiles(list){
  const events=[],statuses=[];
  for(const file of list){
    try{const j=JSON.parse(await file.text());
      if(j&&(Array.isArray(j.events)||Array.isArray(j)))events.push(...(Array.isArray(j)?j:j.events));
      else if(j&&j.request_id&&j.change)statuses.push(j);
      else throw new Error("not an audit or status export");
    }catch(e){msg("err",`${esc(file.name)}: ${esc(e.message)}`);return}
  }
  if(events.length)$("in-audit").value=JSON.stringify({events},null,2);
  if(statuses.length)$("in-status").value=JSON.stringify(statuses.length===1?statuses[0]:statuses,null,2);
  msg("ok",`Read ${list.length} file${list.length>1?"s":""}: ${events.length} audit event${events.length===1?"":"s"}, ${statuses.length} status record${statuses.length===1?"":"s"}. Select Add to timeline.`);
}
// Import is collapsed by default (most visitors only browse the examples); the nav link or #import opens it.
function setImport(open,focus){$("im-body").hidden=!open;$("im-toggle").setAttribute("aria-expanded",String(open));$("im-toggle").innerHTML=open?'Close import <span aria-hidden="true">▴</span>':'Open import <span aria-hidden="true">▾</span>';if(open&&focus)$("in-audit").focus({preventScroll:true})}
$("im-toggle").onclick=()=>setImport($("im-body").hidden,true);
const openFromHash=()=>{if(location.hash==="#import"){setImport(true);$("import").scrollIntoView()}};
addEventListener("hashchange",openFromHash);openFromHash();
document.querySelector('.ap-nav a[href="#import"]').addEventListener("click",()=>setImport(true));
$("files").onchange=e=>readFiles([...e.target.files]);
const drop=$("drop");
["dragenter","dragover"].forEach(t=>drop.addEventListener(t,e=>{e.preventDefault();drop.classList.add("over")}));
["dragleave","drop"].forEach(t=>drop.addEventListener(t,e=>{e.preventDefault();drop.classList.remove("over")}));
drop.addEventListener("drop",e=>readFiles([...e.dataTransfer.files]));

// ---- filters and data loading ----
$("q").addEventListener("input",()=>{page=1;render()});
$("tz").addEventListener("change",()=>{const keep={...range};$("from").value=keep.from===null?"":msToWall(keep.from);$("to").value=keep.to===null?"":msToWall(keep.to);readRange();range=keep;if(zoom.unit!=="all"){const z=zoom;zoomTo(z.unit,dateOf(z.from+12*3600e3))}else render()});$("mode").addEventListener("change",()=>{page=1;render()});
$("size").addEventListener("change",()=>{page=1;renderList()});
document.querySelectorAll('input[name="outcome"]').forEach(r=>r.addEventListener("change",()=>{page=1;render()}));
$("clear").onclick=clear;
const errorCache={};let loadToken=0;
async function loadDataset(name){
  const token=++loadToken;const errs=[];
  if(name==="examples"){
    if(!bundleCache.examples){const list=[];
      for(const f of indexFile.fixtures){
        try{const res=await fetch("fixtures/"+encodeURIComponent(f));if(!res.ok)throw new Error(f+": HTTP "+res.status);list.push(validate(await res.json(),f))}
        catch(e){errs.push(e.message)}}
      bundleCache.examples=list;errorCache.examples=errs}
    if(token!==loadToken)return;base=bundleCache.examples;
  }else{
    if(!bundleCache[name]){const file=indexFile.bundles?.[name];if(!file)throw new Error("Unknown dataset "+name);
      const res=await fetch("fixtures/"+encodeURIComponent(file));if(!res.ok)throw new Error(file+": HTTP "+res.status);
      const body=await res.json();const list=[];
      (body.fixtures||[]).forEach((f,i)=>{try{list.push(validate(f,`${file} #${i+1}`))}catch(e){errs.push(e.message)}});
      bundleCache[name]=list;errorCache[name]=errs}
    if(token!==loadToken)return;base=bundleCache[name];
  }
  loadErrors=errorCache[name]||[];rebuild();page=1;
}
$("dataset").addEventListener("change",async e=>{
  $("list").innerHTML='<p class="ap-mute p-4 mb-0">Loading…</p>';
  const want=e.target.value;
  try{await loadDataset(want)}catch(err){if($("dataset").value===want){loadErrors=[err.message];base=[];rebuild()}}
  if($("dataset").value!==want)return;
  $("from").value="";$("to").value="";readRange();activePreset=null;syncUrl();goList();render();
});

(async()=>{
  try{
    indexFile=await (await fetch("fixtures/index.json")).json();
    const want=new URLSearchParams(location.search).get("dataset");
    const start=want&&indexFile.bundles?.[want]?want:"examples";
    $("dataset").value=start;
    if(new URLSearchParams(location.search).get("view")==="chart")$("v-chart").checked=true;
    await loadDataset(start);
    render();route(true);
  }catch(e){
    $("count").textContent="";overview();
    $("list").innerHTML=`<div class="ap-err p-3 m-3" role="alert"><b>Fixtures could not be loaded.</b> Browsers block fetch() from file:// pages. Serve this folder instead:<pre class="mt-2 mb-2">cd prototypes/event-timeline
python -m http.server 8000</pre>then open http://localhost:8000. You can still import your own audit JSON below. (${esc(e.message)})</div>`;
  }
})();
}
