"use strict";
const el = id => document.getElementById(id);
const put = (id, text) => { el(id).textContent = text; };
const node = (tag, text, cls="") => {
  const n = document.createElement(tag);
  n.textContent = text;
  n.className = cls;
  return n;
};
const versions = {
  v1: ["Baseline", "Original shipment contract", "ShipDesk reads shipments from ParcelHub and records its starting output."],
  v2: ["Response schema", "Fields and weight units", "ParcelHub flattens destinations, renames status to state and returns weight in grams."],
  v3: ["Auth & pagination", "Bearer token and cursors", "ParcelHub switches to bearer authentication and replaces page numbers with cursors."]
};
let firstLoad = true;
let recording, live, selected = "v2", tab = "patch", mode = "recorded", follow = true;
let lastRender = "", configured = false;
function stoppedMessage(d) {
  if (d.reason === "Groq connection failed")
    return "The server could not reach Groq. Check its internet access and retry the live demo.";
  if (d.reason === "Groq rejected the API key")
    return "Groq rejected the key. Update GROQ_API_KEY in .env and retry.";
  return (d.reason || "Repair verification did not finish") + ". Review the checks and retry.";
}
function renderBoard(stage, ok, stopped) {
  const box = el("board");
  box.replaceChildren();
  put("health", ok ? (selected === "v1" ? "Baseline" : "Matches v1") : stopped ? "Stopped" : stage?.error ? "Interrupted" : "Pending");
  el("health").classList.toggle("bad", !ok && !!stage?.error);
  if (!ok) {
    if (stopped) {
      box.append(node("p", "Run stopped before ShipDesk could verify the dispatch board. Select v1 to see the original output."));
      return;
    }
    box.append(node("p", stage?.error ? "ShipDesk failed to load shipments. Waiting for verified output." : "Waiting for ShipDesk to complete."));
    return;
  }
  for (const line of stage.board.slice(2)) {
    if (!line.trim()) continue;
    if (!line.startsWith(" ")) {
      box.append(node("h3", line.replace(/:$/, "")));
      continue;
    }
    const shipment = line.match(/(PH\d+) -> (.+) \((.+)\)/);
    const row = node("div", "", "row");
    if (shipment) {
      row.append(node("strong", shipment[1]), node("span", shipment[2]), node("small", shipment[3].replaceAll("_"," ")));
    } else {
      const [name,value] = line.trim().split(/\s+/);
      row.append(node("span", name), node("strong", value));
    }
    box.append(row);
  }
}
function draw() {
  const d = mode === "recorded" ? recording : live;
  if (!d) return;
  const signature = JSON.stringify([d,selected,tab,mode,configured,!!live,live?.running]);
  if (signature === lastRender) return;
  lastRender = signature;
  el("current").hidden = !live;
  el("start").disabled = !!live?.running;
  put("current", live?.running ? "View live" : "Latest run");
  for (const k of ["recorded","current"]) el(k).setAttribute("aria-pressed", k === mode);
  put("mode", mode === "recorded" ? "RECORDED GROQ RUN" : d.running ? "LIVE · RUNNING" : "LATEST GROQ RUN");
  put("count", d.checks + " checks passed");
  put("status", d.running ? d.step : d.complete ? "ShipDesk recovered after both API upgrades" : "Stopped · " + d.step);
  el("track").replaceChildren();
  for (const [v,[label]] of Object.entries(versions)) {
    const s = d.versions[v], button = node("button","");
    button.disabled = !s;
    const done = s?.checks.some(x => x.startsWith(v === "v1" ? "dispatch board" : "accept makes"));
    const count = s?.summaries[0]?.[0];
    const caption = !s ? "Waiting" : done ? (v === "v1" ? "✓ Baseline saved" : "✓ " + count + " breaking → 0") :
      !d.running ? "Stopped" : count ? count + " breaking" : "In progress";
    button.append(node("b",v),node("span",label),node("small",caption));
    button.setAttribute("aria-pressed", selected === v);
    button.onclick = () => {follow=false; selected=v; tab=v==="v1"?"checks":"patch"; draw();};
    el("track").append(button);
  }
  const s = d.versions[selected];
  const stopped = !d.running && !d.complete;
  put("start", live && !live.running && !live.complete ? "Retry live demo" : "?  Run live demo");
  put("version", "PARCELHUB " + selected.toUpperCase());
  put("title",versions[selected][1]);
  put("description",versions[selected][2]);
  el("error").hidden = !s?.error;
  put("error","Original failure · " + (s?.error || ""));
  el("stats").replaceChildren();
  if (s?.summaries.length) {
    const stats = [["Breaking before",s.summaries[0][0]],["Breaking after",s.summaries[1]?.[0] ?? "—"],["Safe after",s.summaries[1]?.[2] ?? "—"]];
    for (const [label,n] of stats) {
      const stat = node("span",label);
      stat.prepend(node("b",n));
      el("stats").append(stat);
    }
  }
  put("patch", s?.unverified ? "Unverified proposal" : "Code changes");
  el("patch").hidden = selected === "v1";
  const view = selected === "v1" ? "checks" : tab;
  for (const k of ["checks","patch"]) el(k).setAttribute("aria-pressed",k === view);
  put("checks","Checks (" + (s?.checks.length || 0) + ")");
  const detail=el("detail"), oldScroll=detail.scrollTop;
  detail.replaceChildren();
  if (view==="checks") {
    for (const check of s?.checks || []) detail.append(node("div","✓  " + check,"check"));
  } else if (s?.patch.length) {
    const pre=node("pre","");
    for (const line of s.patch) pre.append(node("span",line || " ",line.startsWith("+")?"add":line.startsWith("-")?"del":""));
    detail.append(pre);
  }
  if (!detail.childElementCount) detail.append(node("p",stopped ? "No verified patch. " + stoppedMessage(d) :
    d.running ? "The patch will appear after the consumer tests and dispatch board pass." : "No patch for this version.","pad"));
  detail.scrollTop = d.running ? oldScroll : 0;
  renderBoard(s, s?.checks.includes(selected==="v1"?"dispatch board rendered":"dispatch output matches v1"), stopped);
}
function show(which) {
  mode=which; follow=true; tab="patch";
  selected=which==="recorded"?"v2":Object.keys(live.versions).at(-1)||"v1";
  draw();
}
async function refresh() {
  const response = await fetch("/state");
  if (!response.ok) throw Error("Server unavailable");
  ({live,configured}=await response.json());
  put("connection",configured?"Groq key loaded":"Groq key missing");
  el("connection").classList.toggle("ready",configured);
  if (firstLoad && live) mode="current";
  firstLoad=false;
  if (mode==="current" && live && follow) selected=Object.keys(live.versions).at(-1)||"v1";
  if (mode==="current" && !live) mode="recorded";
  draw();
}
el("recorded").onclick=()=>show("recorded");
el("current").onclick=()=>show("current");
for(const t of ["checks","patch"]) el(t).onclick=()=>{tab=t;draw();};
el("start").onclick=()=>el("confirm").showModal();
el("cancel").onclick=()=>el("confirm").close();
el("launch").onclick=async()=>{
  el("launch").disabled=true;
  try {
    const response=await fetch("/run",{method:"POST",headers:{"X-DriftPilot":"shipdesk"}});
    if (!response.ok) throw Error((await response.json()).detail);
    await refresh(); show("current");
  } catch(e) {alert(e.message);}
  finally {el("launch").disabled=false;el("confirm").close();}
};
async function poll() {
  try {await refresh();}
  catch {put("connection","Server disconnected");el("connection").classList.remove("ready");}
  setTimeout(poll,live?.running?1000:5000);
}
fetch("/recording.json").then(r=>r.json()).then(data=>{recording=data;draw();poll();})
  .catch(()=>put("status","Unable to load the recorded demo."));
