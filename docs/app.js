"use strict";
// Estado só em memória: nada vai para localStorage, cookies ou rede externa.
const state = {
  docs: [],          // {id, name, description, text, kind, size, status, error, removed, warnings}
  ignored: new Set(),
  included: new Set(),
  mapping: {},
  categories: {},
  catLabels: {},
};
let seq = 0;
const openPreviews = new Set();
let buildTimer = null;
let buildToken = 0;

const $ = (s, el = document) => el.querySelector(s);
const H = { "X-Requested-By": "contexto-voto" };

// ------------------------------------------------------------------ início

// Dois motores, mesma interface: o servidor local (app.py) quando existe, ou o Python rodando dentro
// do navegador (worker.js + Pyodide) quando a página é servida como site estático.
const api = { extract: null, build: null, reset: null };

async function serverEngine() {
  try {
    const r = await fetch("api/categorias");
    if (!r.ok || !(r.headers.get("Content-Type") || "").includes("json")) return null;
    const cats = await r.json();
    const post = async (path, body, headers) => {
      const res = await fetch(path, { method: "POST", body, headers: { ...H, ...headers } });
      const j = await res.json();
      if (!res.ok && !j.error) j.error = "Falha no servidor local.";
      return j;
    };
    api.extract = (blob, filename) => post("api/extract", blob,
      { "X-Filename": encodeURIComponent(filename), "Content-Type": "application/octet-stream" });
    api.build = (body) => post("api/build", JSON.stringify(body), { "Content-Type": "application/json" });
    api.reset = () => post("api/reset", null, {}).catch(() => {});
    return cats;
  } catch (e) { return null; }
}

async function browserEngine() {
  const w = new Worker("worker.js");
  const waiting = new Map(); let n = 0;
  const box = $("#engine");
  w.onmessage = (ev) => {
    const m = ev.data;
    if ("status" in m) {
      box.textContent = m.status; box.hidden = !m.status;
      if (m.rede) document.body.dataset.rede = m.rede;
      return;
    }
    const res = waiting.get(m.id); waiting.delete(m.id);
    if (res) res(JSON.parse(m.json));
  };
  const fail = () => {
    box.textContent = "Não foi possível carregar o motor neste navegador. Recarregue a página ou use um navegador atualizado.";
    box.hidden = false; box.classList.add("err");
  };
  w.onerror = fail;
  const call = (msg, transfer) => new Promise((res) => { const id = ++n; waiting.set(id, res); w.postMessage({ ...msg, id }, transfer || []); });
  api.extract = async (blob, filename) => { const data = await blob.arrayBuffer(); return call({ op: "extract", name: filename, data }, [data]); };
  api.build = (body) => call({ op: "build", payload: JSON.stringify(body) });
  api.reset = () => call({ op: "reset" });
  document.body.dataset.engine = "navegador";
  const cats = await call({ op: "categorias" });
  if (cats.error) { fail(); return {}; }
  return cats;
}

async function init() {
  bind();
  renderDocs();
  state.catLabels = (await serverEngine()) || (await browserEngine());
  for (const k of Object.keys(state.catLabels)) state.categories[k] = true;
  renderCats();
  engineReady();
}
let engineReady; const engineLoaded = new Promise((r) => { engineReady = r; });

function bind() {
  const drop = $("#drop"), file = $("#file");
  drop.addEventListener("click", () => file.click());
  drop.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") file.click(); });
  file.addEventListener("change", () => { addFiles([...file.files]); file.value = ""; });
  ["dragenter", "dragover"].forEach((ev) => document.addEventListener(ev, (e) => {
    e.preventDefault(); drop.classList.add("over");
  }));
  ["dragleave", "drop"].forEach((ev) => document.addEventListener(ev, (e) => {
    e.preventDefault();
    if (ev === "drop" || !e.relatedTarget) drop.classList.remove("over");
  }));
  document.addEventListener("drop", (e) => {
    const files = [...(e.dataTransfer?.files || [])];
    if (files.length) addFiles(files);
    else {
      const t = e.dataTransfer?.getData("text/plain");
      if (t) addText("Texto colado", "", t);
    }
  });

  $("#pasteToggle").addEventListener("click", () => {
    const p = $("#pastePanel"); p.hidden = !p.hidden; if (!p.hidden) $("#pasteText").focus();
  });
  $("#pasteCancel").addEventListener("click", closePaste);
  $("#pasteAdd").addEventListener("click", () => {
    const t = $("#pasteText").value;
    if (!t.trim()) return toast("Cole algum texto primeiro.");
    addText($("#pasteName").value.trim() || "Texto colado", $("#pasteDesc").value.trim(), t);
    closePaste();
  });

  $("#anon").addEventListener("change", scheduleBuild);
  $("#preamble").addEventListener("change", scheduleBuild);
  $("#terms").addEventListener("input", scheduleBuild);
  $("#entFilter").addEventListener("input", renderEntities);
  $("#copy").addEventListener("click", () => copy($("#output"), "Contexto copiado."));
  $("#restoreBtn").addEventListener("click", restore);
  $("#restoreCopy").addEventListener("click", () => copy($("#restoreOut"), "Texto restaurado copiado."));

  // Ctrl+V fora de um campo: arquivos copiados entram direto; texto abre o painel de colar
  document.addEventListener("paste", (e) => {
    if (e.target.closest?.("input, textarea")) return;
    const files = [...(e.clipboardData?.files || [])];
    if (files.length) { e.preventDefault(); return addFiles(files); }
    const t = e.clipboardData?.getData("text/plain");
    if (t && t.trim()) {
      e.preventDefault();
      $("#pastePanel").hidden = false; $("#pasteText").value = t; $("#pasteName").focus();
    }
  });
  // evita perder o trabalho por um F5 acidental (nada é salvo)
  window.addEventListener("beforeunload", (e) => { if (state.docs.length) e.preventDefault(); });
  $("#reset").addEventListener("click", resetAll);
  $("#request").addEventListener("input", scheduleBuild);
  $("#theme").addEventListener("click", cycleTheme);
  applyTheme();
  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", applyTheme);
}

function closePaste() {
  $("#pastePanel").hidden = true;
  $("#pasteName").value = $("#pasteDesc").value = $("#pasteText").value = "";
}

// ------------------------------------------------------------- documentos
function baseName(n) { return n.replace(/\.[^.]+$/, "").replace(/[_]+/g, " ").trim(); }

function addFiles(files) {
  for (const f of files) {
    const d = { id: ++seq, name: baseName(f.name), description: "", text: "", kind: ext(f.name),
                size: f.size, status: "loading", removed: [], warnings: [] };
    state.docs.push(d);
    extractFile(d, f);
  }
  renderDocs();
}

function addText(name, desc, text) {
  const d = { id: ++seq, name, description: desc, text: "", kind: "colado", size: text.length,
              status: "loading", removed: [], warnings: [] };
  state.docs.push(d);
  renderDocs();
  extractBlob(d, new Blob([text], { type: "text/plain" }), "colado.txt");
}

function ext(n) { const m = n.match(/\.([^.]+)$/); return m ? m[1].toLowerCase() : "?"; }

// fila simples: no máximo 2 extrações simultâneas
const queue = []; let running = 0;
function extractFile(d, f) { extractBlob(d, f, f.name); }
function extractBlob(d, blob, filename) { queue.push([d, blob, filename]); pump(); }
async function pump() {
  while (running < 2 && queue.length) {
    const [d, blob, filename] = queue.shift();
    running++;
    doExtract(d, blob, filename).finally(() => { running--; pump(); });
  }
}
async function doExtract(d, blob, filename) {
  try {
    await engineLoaded;
    const j = await api.extract(blob, filename);
    if (!state.docs.includes(d)) return;          // removido/zerado enquanto processava
    if (j.error) throw new Error(j.error);
    Object.assign(d, { text: j.text, kind: d.kind === "colado" ? "colado" : j.kind,
                       removed: j.removed, warnings: j.warnings, status: "ok" });
  } catch (e) {
    if (!state.docs.includes(d)) return;
    d.status = "error"; d.error = e.message;
  }
  renderDocs();
  scheduleBuild();
}

function fmtSize(n) {
  if (n < 1024) return n + " B";
  if (n < 1048576) return (n / 1024).toFixed(0) + " KB";
  return (n / 1048576).toFixed(1) + " MB";
}

function renderDocs() {
  const list = $("#docs");
  const focused = document.activeElement;
  const focusKey = focused?.closest?.(".doc") ? [focused.closest(".doc").dataset.id, focused.className] : null;
  list.innerHTML = "";
  const tpl = $("#docTpl");
  state.docs.forEach((d, i) => {
    const li = tpl.content.firstElementChild.cloneNode(true);
    li.dataset.id = d.id;
    li.classList.toggle("loading", d.status === "loading");
    li.classList.toggle("error", d.status === "error");
    $(".num", li).textContent = i + 1;
    $(".kind", li).textContent = d.kind;
    const name = $(".name", li), desc = $(".desc", li);
    name.value = d.name; desc.value = d.description;
    name.addEventListener("input", () => { d.name = name.value; scheduleBuild(); });
    desc.addEventListener("input", () => { d.description = desc.value; scheduleBuild(); });
    $(".up", li).disabled = i === 0;
    $(".down", li).disabled = i === state.docs.length - 1;
    $(".up", li).addEventListener("click", () => move(i, -1));
    $(".down", li).addEventListener("click", () => move(i, 1));
    $(".del", li).addEventListener("click", () => {
      state.docs.splice(i, 1); renderDocs(); scheduleBuild();
    });

    const meta = $(".meta", li);
    if (d.status === "loading") meta.textContent = `${fmtSize(d.size)} · lendo e limpando…`;
    else if (d.status === "error") meta.innerHTML = `<span class="err"></span>`, $(".err", meta).textContent = d.error;
    else meta.textContent = `${fmtSize(d.size)} · ${d.text.length.toLocaleString("pt-BR")} caracteres de texto`;

    const chips = $(".chips", li);
    const rem = d.removed || [];
    if (rem.length) {
      const total = rem.filter((r) => r.key !== "ocr_paginas").reduce((n, r) => n + r.count, 0);
      const det = document.createElement("details"); det.className = "clean";
      const sum = document.createElement("summary");
      sum.textContent = total ? `✓ Limpeza: ${total} trecho(s) removido(s)` : "✓ Limpeza";
      const ul = document.createElement("ul");
      for (const r of rem) {
        const x = document.createElement("li");
        x.textContent = r.key === "ocr_paginas" ? `${r.count} ${r.label}` : `${r.count}× ${r.label}`;
        ul.appendChild(x);
      }
      det.append(sum, ul); chips.appendChild(det);
    }
    if (d.warnings?.length) {
      const w = $(".warn", li); w.hidden = false;
      $("summary", w).textContent = `⚠ ${d.warnings.length} aviso(s) — revise`;
      const ul = $("ul", w);
      d.warnings.forEach((t) => { const x = document.createElement("li"); x.textContent = t; ul.appendChild(x); });
    }
    const pv = $(".preview", li);
    if (d.status !== "ok") pv.hidden = true;
    const ta = $("textarea", pv);
    if (openPreviews.has(d.id)) { pv.open = true; ta.value = d.text; }
    pv.addEventListener("toggle", () => {
      if (pv.open) { ta.value = d.text; openPreviews.add(d.id); } else openPreviews.delete(d.id);
    });
    ta.addEventListener("input", () => { d.text = ta.value; scheduleBuild(); });
    list.appendChild(li);
  });
  $("#empty").hidden = state.docs.length > 0;
  const n = state.docs.length;
  $("#docCount").textContent = n ? `${n} documento${n > 1 ? "s" : ""}` : "";
  if (focusKey) {
    const el = list.querySelector(`.doc[data-id="${focusKey[0]}"] .${focusKey[1].split(" ").pop()}`);
    if (el) { el.focus(); if (el.setSelectionRange && el.value) el.setSelectionRange(el.value.length, el.value.length); }
  }
}

function move(i, delta) {
  const j = i + delta;
  [state.docs[i], state.docs[j]] = [state.docs[j], state.docs[i]];
  renderDocs(); scheduleBuild();
}

// -------------------------------------------------------------- categorias
function renderCats() {
  const box = $("#cats"); box.innerHTML = "";
  for (const [k, label] of Object.entries(state.catLabels)) {
    if (k === "TERMO") continue;
    const l = document.createElement("label"); l.className = "check";
    const cb = document.createElement("input"); cb.type = "checkbox"; cb.checked = state.categories[k];
    cb.addEventListener("change", () => { state.categories[k] = cb.checked; updateCatSummary(); scheduleBuild(); });
    l.append(cb, " " + label); box.appendChild(l);
  }
  updateCatSummary();
}
function updateCatSummary() {
  const keys = Object.keys(state.catLabels).filter((k) => k !== "TERMO");
  const on = keys.filter((k) => state.categories[k]).length;
  $("#catSummary").textContent = `(${on} de ${keys.length} ativos)`;
}

// ------------------------------------------------------------ montar saída
function scheduleBuild() {
  clearTimeout(buildTimer);
  $("#busy").hidden = false;
  buildTimer = setTimeout(build, 350);
}

async function build() {
  const docs = state.docs.filter((d) => d.status === "ok" && (d.text.trim() || d.name.trim()));
  const token = ++buildToken;
  if (!docs.length) {
    setOutput(""); state.mapping = {}; state.entities = []; renderEntities(); $("#busy").hidden = true;
    return;
  }
  const body = {
    docs: docs.map((d) => ({ name: d.name, description: d.description, text: d.text })),
    options: { anonymize: $("#anon").checked, preamble: $("#preamble").checked, categories: state.categories },
    customTerms: $("#terms").value,
    request: $("#request").value,
    ignored: [...state.ignored],
    included: [...state.included],
  };
  try {
    await engineLoaded;
    const j = await api.build(body);
    if (token !== buildToken) return;
    if (j.error) throw new Error(j.error);
    state.mapping = j.mapping; state.entities = j.entities;
    setOutput(j.output);
    renderEntities();
  } catch (e) {
    if (token === buildToken) toast("Erro ao montar o contexto: " + e.message);
  } finally {
    if (token === buildToken) $("#busy").hidden = true;
  }
}

function setOutput(t) {
  const o = $("#output"); const top = o.scrollTop;
  o.value = t; o.scrollTop = top;
  $("#copy").disabled = !t;
  const tokens = Math.round(t.length / 3.6);
  const w = $("#sizeWarn");
  w.hidden = tokens < 100000;
  w.textContent = "⚠ Contexto muito grande para colar de uma vez no ChatGPT: pode ser truncado ou recusado. "
    + "Considere remover documentos menos relevantes ou dividir em mais de uma conversa.";
  const pending = state.docs.filter((d) => d.status === "loading").length;
  $("#stats").textContent = t
    ? `${t.length.toLocaleString("pt-BR")} caracteres · ~${Math.round(t.length / 3.6).toLocaleString("pt-BR")} tokens`
      + (pending ? ` · ${pending} ainda processando` : "")
    : "";
}

function renderEntities() {
  const ents = state.entities || [];
  const box = $("#ents"); box.innerHTML = "";
  $("#entBox").hidden = !ents.length;
  const active = ents.filter((e) => !e.ignored).length;
  const mags = ents.filter((e) => e.magistrado).length;
  const sugg = ents.filter((e) => e.suggested && e.ignored && !e.magistrado).length;
  $("#entCount").textContent = ents.length
    ? `${active} anonimizados` + (mags ? ` · ${mags} magistrados mantidos` : "") + (sugg ? ` · ${sugg} possíveis` : "") : "";
  const f = $("#entFilter").value.trim().toLowerCase();
  let group = null;
  for (const e of ents) {
    if (f && !(e.text.toLowerCase().includes(f) || (e.placeholder || "").toLowerCase().includes(f))) continue;
    if (e.label !== group) {
      group = e.label;
      const g = document.createElement("div"); g.className = "ent-group"; g.textContent = group; box.appendChild(g);
    }
    const row = document.createElement("label");
    row.className = "ent-row" + (e.ignored ? " off" : "") + (e.suggested ? " sug" : "");
    const cb = document.createElement("input"); cb.type = "checkbox"; cb.checked = !e.ignored;
    cb.title = e.magistrado ? "Marque para anonimizar este nome também" : "Desmarque para NÃO anonimizar este item";
    cb.addEventListener("change", () => {
      if (e.suggested) { if (cb.checked) state.included.add(e.key); else state.included.delete(e.key); }
      else if (cb.checked) state.ignored.delete(e.key); else state.ignored.add(e.key);
      scheduleBuild();
    });
    const t = document.createElement("span"); t.className = "t"; t.textContent = e.text; t.title = e.text;
    const p = document.createElement("span"); p.className = "p"; p.textContent = e.placeholder || "—";
    const c = document.createElement("span"); c.className = "c"; c.textContent = e.count ? `${e.count}×` : "";
    row.append(cb, t, p, c); box.appendChild(row);
  }
}

// ---------------------------------------------------------------- restaurar
function restore() {
  const src = $("#restoreIn").value;
  if (!src.trim()) return toast("Cole a resposta da LLM primeiro.");
  const keys = Object.keys(state.mapping).sort((a, b) => b.length - a.length);
  if (!keys.length) return toast("Não há marcadores no contexto atual.");
  let n = 0;
  const re = new RegExp(keys.map((k) => k.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|"), "g");
  const out = src.replace(re, (m) => { n++; return state.mapping[m]; });
  const o = $("#restoreOut"); o.hidden = false; o.value = out;
  $("#restoreCopy").disabled = false;
  toast(`${n} marcador(es) restaurado(s).`);
}

// ------------------------------------------------------------------ utilitários
async function copy(el, msg) {
  try { await navigator.clipboard.writeText(el.value); }
  catch { el.select(); document.execCommand("copy"); }
  toast(msg);
}

let toastTimer;
function toast(msg) {
  const t = $("#toast"); t.textContent = msg; t.hidden = false;
  clearTimeout(toastTimer); toastTimer = setTimeout(() => { t.hidden = true; }, 2200);
}

function resetAll() {
  if (state.docs.length && !confirm("Apagar todos os documentos, termos e o contexto gerado?")) return;
  state.docs = []; state.ignored.clear(); state.included.clear(); state.mapping = {}; state.entities = [];
  $("#request").value = "";
  queue.length = 0; buildToken++;
  if (api.reset) api.reset();   // esvazia o cache do motor
  for (const k of Object.keys(state.categories)) state.categories[k] = true;
  $("#terms").value = ""; $("#anon").checked = true; $("#preamble").checked = true;
  $("#restoreIn").value = ""; $("#restoreOut").value = ""; $("#restoreOut").hidden = true;
  $("#restoreCopy").disabled = true; $("#entFilter").value = "";
  closePaste(); renderCats(); renderDocs(); setOutput(""); renderEntities();
  $("#busy").hidden = true;
  toast("Tudo zerado.");
}

// ------------------------------------------------------------------ tema
// Não é salvo (a página não guarda nada); começa seguindo o sistema.
const THEMES = ["auto", "light", "dark"];
const THEME_LABEL = { auto: "automático", light: "claro", dark: "escuro" };
let themePref = "auto";
function cycleTheme() {
  themePref = THEMES[(THEMES.indexOf(themePref) + 1) % THEMES.length];
  applyTheme();
}
function applyTheme() {
  const dark = themePref === "dark" || (themePref === "auto" && matchMedia("(prefers-color-scheme: dark)").matches);
  document.documentElement.dataset.theme = dark ? "dark" : "light";
  $("#theme").textContent = `◐ Tema: ${THEME_LABEL[themePref]}`;
}

init();
