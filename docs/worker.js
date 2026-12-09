"use strict";
// Motor da versão web: o mesmo código Python do servidor local, rodando dentro do navegador (Pyodide).
// Todos os arquivos vêm do próprio site; depois de carregado, o acesso à rede deste worker é desligado.
const BASE = new URL(".", self.location.href).href;
const PY = ["textclean.py", "extractors.py", "anonymizer.py", "builder.py", "web.py"];
const DATA = ["nomes_ibge.txt", "sobrenomes_ibge.txt", "magistrados.txt"];
let web = null;

function status(text) { self.postMessage({ status: text }); }

async function get(path) {
  const r = await fetch(BASE + path, { cache: "no-cache" });   // revalida: não mistura versões após atualização
  if (!r.ok) throw new Error("não foi possível baixar " + path);
  return new Uint8Array(await r.arrayBuffer());
}

const ready = (async () => {
  status("Carregando o motor (1/3)…");
  importScripts(BASE + "pyodide/pyodide.js");
  const py = await self.loadPyodide({ indexURL: BASE + "pyodide/" });
  status("Carregando o leitor de PDF (2/3)…");
  await py.loadPackage(["numpy", "pymupdf"]);
  status("Carregando listas de nomes (3/3)…");
  py.FS.mkdirTree("/app/data");
  const files = await Promise.all([...PY.map((f) => get("py/" + f)), ...DATA.map((f) => get("py/data/" + f))]);
  PY.forEach((f, i) => py.FS.writeFile("/app/" + f, files[i]));
  DATA.forEach((f, i) => py.FS.writeFile("/app/data/" + f, files[PY.length + i]));
  py.runPython("import sys; sys.path.insert(0, '/app')");
  web = py.pyimport("web");
  // Daqui em diante nada mais precisa de rede: bloqueia qualquer tentativa de conexão.
  const blocked = () => { throw new Error("rede desativada"); };
  for (const k of ["fetch", "XMLHttpRequest", "WebSocket", "EventSource", "importScripts", "WebTransport"]) {
    try { Object.defineProperty(self, k, { value: blocked, writable: false, configurable: false }); } catch (e) { /* segue */ }
  }
  let off = false;
  try { self.fetch(BASE); } catch (e) { off = true; }
  self.postMessage({ status: "", rede: off ? "desligada" : "ativa" });
})();

self.onmessage = async (ev) => {
  const { id, op, name, data, payload } = ev.data;
  try {
    await ready;
    let out;
    if (op === "categorias") out = web.categorias();
    else if (op === "extract") out = web.extrair(name, new Uint8Array(data));
    else if (op === "build") out = web.montar(payload);
    else if (op === "reset") out = web.zerar();
    else throw new Error("operação desconhecida");
    self.postMessage({ id, json: out });
  } catch (e) {
    self.postMessage({ id, json: JSON.stringify({ error: "Falha no motor do navegador: " + (e && e.message || e) }) });
  }
};
