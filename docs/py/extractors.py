"""Extração de texto "real" (visível) de PDF, DOCX, ODT, HTML, RTF, DOC e TXT.

Tudo acontece em memória; arquivos temporários só existem durante a conversão
de .doc/.rtf pelo LibreOffice e são apagados em seguida.
"""
import io
import multiprocessing
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import zipfile
import xml.etree.ElementTree as ET
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser

import numpy as np
import pymupdf

from textclean import clean_text, injection_warnings, join_pdf_lines

MIN_FONT_PT = 4.0          # texto menor que isso é considerado "minúsculo"
COLOR_TOL = 90             # distância RGB (soma dos canais) para considerar duas cores "iguais"
RENDER_ZOOM = 1.5
IN_BROWSER = sys.platform == "emscripten"   # versão web (Pyodide): sem processos, sem OCR
PARALLEL_MIN_PAGES = 40    # a partir daqui o PDF é dividido entre vários processos

LABELS = {
    "invisivel": "texto invisível (modo de renderização oculto ou transparente)",
    "baixo_contraste": "texto da mesma cor do fundo (ex.: branco no branco)",
    "coberto": "texto coberto por imagem/forma",
    "minusculo": "texto com fonte minúscula",
    "comprimido": "texto comprimido/esmagado",
    "fora_da_pagina": "texto fora da área da página",
    "rotacionado": "texto rotacionado (carimbos de margem)",
    "repetido": "cabeçalhos/rodapés repetidos",
    "oculto_docx": "texto marcado como oculto",
    "excluido_docx": "texto excluído (controle de alterações)",
    "oculto_html": "elementos ocultos por estilo",
    "caracteres_invisiveis": "caracteres invisíveis (zero-width, bidi, tags)",
    "homoglifos": "palavras com letras disfarçadas (homóglifos)",
    "links": "links/URLs",
    "ocr_paginas": "páginas lidas por OCR",
}


class ExtractionError(Exception):
    pass


def extract(filename: str, data: bytes) -> dict:
    ext = os.path.splitext(filename.lower())[1]
    report: dict = {}
    warnings: list = []
    if ext == ".pdf" or data[:5] == b"%PDF-":
        kind, raw = "pdf", _pdf(data, report, warnings)
    elif ext in (".docx", ".docm", ".dotx"):
        kind, raw = "docx", _docx(data, report, warnings)
    elif ext == ".odt":
        kind, raw = "odt", _odt(data, report, warnings)
    elif ext in (".html", ".htm", ".xhtml"):
        kind, raw = "html", _html(_decode(data), report)
    elif ext in (".doc", ".rtf", ".wpd", ".pages"):
        kind, raw = ext[1:], _via_libreoffice(data, ext, report, warnings)
    elif ext in (".txt", ".md", ".csv", ".json", ".xml", ".log", "") or _looks_text(data):
        kind, raw = "texto", _decode(data)
    else:
        raise ExtractionError(f"Formato não suportado: {ext or 'desconhecido'}")

    text = clean_text(raw, report)
    if not text:
        warnings.append("Nenhum texto aproveitável foi encontrado neste arquivo.")
    warnings += [f"Trecho com cara de instrução para IA: “{s}”" for s in injection_warnings(text)]
    removed = [{"key": k, "label": LABELS.get(k, k), "count": v} for k, v in report.items() if v]
    return {"kind": kind, "text": text, "removed": removed, "warnings": warnings}


# ---------------------------------------------------------------- utilitários
def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16") if data[:2] in (b"\xff\xfe", b"\xfe\xff") else ("utf-8-sig",):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            pass
    return data.decode("cp1252", errors="replace")


def _looks_text(data: bytes) -> bool:
    return b"\x00" not in data[:4096]


def _bump(report, key, n=1):
    report[key] = report.get(key, 0) + n


def _rgb_int(c: int):
    return np.array([(c >> 16) & 255, (c >> 8) & 255, c & 255], dtype=np.int16)


# ------------------------------------------------------------------------ PDF
FLAG_FILLED, FLAG_STROKED = 16, 32


def _pdf(data: bytes, report, warnings) -> str:
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as e:  # noqa: BLE001
        raise ExtractionError(f"PDF inválido ou corrompido: {e}")
    if doc.needs_pass:
        raise ExtractionError("PDF protegido por senha.")

    n_pages = doc.page_count
    workers = 1 if IN_BROWSER else max(1, min(12, (os.cpu_count() or 2) - 1, n_pages // 20))
    if n_pages >= PARALLEL_MIN_PAGES and workers > 1:
        # PDF grande: divide as páginas entre processos (cada um abre sua cópia do arquivo)
        doc.close()
        chunks = [list(range(i, min(i + 25, n_pages))) for i in range(0, n_pages, 25)]
        pages_paras = [None] * n_pages
        scanned_no_text = 0
        ctx = _mp_context()
        with ctx.Pool(workers, initializer=_worker_init, initargs=(data,)) as pool:
            need_ocr = []
            for idxs, paras_list, rep, scanned in pool.imap_unordered(_worker_chunk, chunks):
                for i, paras in zip(idxs, paras_list):
                    pages_paras[i] = paras
                for k, v in rep.items():
                    _bump(report, k, v)
                need_ocr += scanned
        # OCR das páginas digitalizadas: aqui, com todos os núcleos de uma vez
        if need_ocr:
            ocr = _OcrPool()
            doc = pymupdf.open(stream=data, filetype="pdf")
            try:
                if ocr.available:
                    futs = {i: ocr.submit(doc[i]) for i in sorted(need_ocr)}
                    for i, fut in futs.items():
                        txt = fut.result()
                        if txt:
                            _bump(report, "ocr_paginas")
                            pages_paras[i] = [(txt, False)]
                        else:
                            scanned_no_text += 1
                else:
                    scanned_no_text += len(need_ocr)
            finally:
                ocr.close()
                doc.close()
    else:
        try:
            pages_paras, scanned_no_text = _process_pages(doc, range(n_pages), report, _OcrPool())
        finally:
            doc.close()

    if scanned_no_text:
        warnings.append(
            f"{scanned_no_text} página(s) parecem digitalizadas (imagem) e não tinham texto; "
            "o conteúdo delas não entrou no contexto."
            + (" A versão web não faz OCR; use a versão instalada no computador para ler essas páginas."
               if IN_BROWSER else "")
        )
    if report.get("ocr_paginas"):
        warnings.append("Algumas páginas foram lidas por OCR; revise o texto, pode haver erros de leitura.")

    _drop_repeated(pages_paras, report)
    return "\n\n".join("\n\n".join(t for t, _ in p) for p in pages_paras if p)


def _process_pages(doc, indexes, report, ocr):
    """Extrai as páginas indicadas; devolve (lista de parágrafos por página, páginas sem texto)."""
    out, pending, scanned = [], {}, 0
    try:
        for pos, i in enumerate(indexes):
            page = doc[i]
            paras = _pdf_page(page, report)
            if not paras and page.get_images():
                if ocr.available:
                    pending[pos] = ocr.submit(page)
                else:
                    scanned += 1
            out.append(paras)
        for pos, fut in pending.items():
            txt = fut.result()
            if txt:
                _bump(report, "ocr_paginas")
                out[pos] = [(txt, False)]
            else:
                scanned += 1
    finally:
        ocr.close()
    return out, scanned


_MP_CTX = None


def _mp_context():
    """forkserver: um processo-modelo já com as bibliotecas carregadas, do qual os demais nascem rápido.
    Onde não existe (Windows), cai no spawn."""
    global _MP_CTX
    if _MP_CTX is None:
        try:
            ctx = multiprocessing.get_context("forkserver")
            ctx.set_forkserver_preload(["extractors"])
        except ValueError:
            ctx = multiprocessing.get_context("spawn")
        _MP_CTX = ctx
    return _MP_CTX


_WORKER_DOC = None


def _worker_init(data):
    global _WORKER_DOC
    _WORKER_DOC = pymupdf.open(stream=data, filetype="pdf")


def _worker_chunk(indexes):
    """Só texto nativo; devolve também as páginas que precisam de OCR (feito depois, no processo principal)."""
    rep, paras, need_ocr = {}, [], []
    for i in indexes:
        page = _WORKER_DOC[i]
        pp = _pdf_page(page, rep)
        if not pp and page.get_images():
            need_ocr.append(i)
        paras.append(pp)
    return indexes, paras, rep, need_ocr


def _pdf_page(page, report):
    if page.rotation:
        # get_text devolve coordenadas da página sem rotação; normaliza para bater com a renderização
        try:
            page.remove_rotation()
        except Exception:  # noqa: BLE001
            pass
    prect = page.rect
    tp = page.get_text(
        "dict",
        flags=pymupdf.TEXT_PRESERVE_WHITESPACE | pymupdf.TEXT_MEDIABOX_CLIP,
        sort=True,
    )
    blocks = [b for b in tp["blocks"] if b.get("type") == 0]
    if not blocks:
        return []

    pix = page.get_pixmap(matrix=pymupdf.Matrix(RENDER_ZOOM, RENDER_ZOOM), alpha=False)
    img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.h, pix.w, pix.n)[:, :, :3].astype(np.int16)
    image_rects = [pymupdf.Rect(i["bbox"]) for i in page.get_image_info()]
    covers = _image_covers(page) if image_rects else None

    # Direção de leitura dominante da página (páginas em paisagem podem vir "deitadas").
    # Só o texto em outra direção é tratado como carimbo de margem.
    def direction(line):
        dx, dy = line["dir"]
        return (round(dx), round(dy))

    weight = Counter()
    for b in blocks:
        for line in b["lines"]:
            weight[direction(line)] += sum(len(s["text"].strip()) for s in line["spans"])
    main_dir = max(weight, key=lambda k: (weight[k], k == (1, 0))) if weight else (1, 0)

    paras = []
    for b in blocks:
        lines_txt = []
        for line in b["lines"]:
            dx, dy = line["dir"]
            if direction(line) != main_dir or abs(dx * main_dir[0] + dy * main_dir[1]) < 0.995:
                n = sum(len(s["text"].strip()) for s in line["spans"])
                if n:
                    _bump(report, "rotacionado")
                continue
            parts = []
            for s in line["spans"]:
                t = s["text"]
                if not t.strip():
                    parts.append(t)
                    continue
                why = _span_problem(s, prect, img, image_rects, covers, vertical=main_dir[0] == 0)
                if why:
                    _bump(report, why)
                    continue
                parts.append(t)
            lt = "".join(parts).strip()
            if lt:
                lines_txt.append(lt)
        para = join_pdf_lines(lines_txt)
        if para:
            y0, y1 = b["bbox"][1], b["bbox"][3]
            margin = y1 < prect.y0 + prect.height * 0.10 or y0 > prect.y1 - prect.height * 0.10
            paras.append((para, margin))
    return paras


def _image_covers(page):
    """Devolve função que diz se uma imagem opaca foi desenhada por cima de um retângulo de texto."""
    try:
        opaque = [pymupdf.Rect(i["bbox"]) for i in page.get_image_info() if not i.get("has-mask")]
        log = page.get_bboxlog()
        images = [(i, pymupdf.Rect(r)) for i, (kind, r) in enumerate(log) if kind == "fill-image"
                  and any((pymupdf.Rect(r) & o).get_area() > 0.9 * pymupdf.Rect(r).get_area() for o in opaque)]
        if not images:
            return None
        texts = [(t["seqno"], pymupdf.Rect(t["bbox"])) for t in page.get_texttrace()]
    except Exception:  # noqa: BLE001
        return None

    def covered(bbox):
        area = bbox.get_area()
        best, seq = 0.0, None
        for sq, r in texts:
            ov = (r & bbox).get_area()
            if ov > best:
                best, seq = ov, sq
        if seq is None or best < 0.5 * area:
            return False
        return any(i > seq and (r & bbox).get_area() > 0.8 * area for i, r in images)

    return covered


def _span_problem(s, prect, img, image_rects, covers, vertical=False):
    bbox = pymupdf.Rect(s["bbox"])
    if bbox.is_empty or not bbox.intersects(prect):
        return "fora_da_pagina"
    inside = pymupdf.Rect(bbox) & prect
    if inside.get_area() < 0.5 * bbox.get_area():
        return "fora_da_pagina"
    along, across = (bbox.height, bbox.width) if vertical else (bbox.width, bbox.height)
    if s["size"] < MIN_FONT_PT or across < MIN_FONT_PT * 0.6:
        return "minusculo"
    nchars = len(s["text"].strip())
    if nchars > 3 and along / nchars < s["size"] * 0.12:
        return "comprimido"

    flags = s.get("char_flags", FLAG_FILLED)
    painted = flags & (FLAG_FILLED | FLAG_STROKED)
    alpha = s.get("alpha", 255)

    if not painted or alpha < 25:
        # Camada de OCR de documento digitalizado: texto invisível sobre imagem.
        if any((bbox & r).get_area() > 0.8 * bbox.get_area() for r in image_rects):
            return None
        return "invisivel"

    if covers and covers(bbox):
        return "coberto"
    if nchars <= 2:
        return None                 # pontuação solta: pouca tinta para medir, e inofensiva

    # Verificação pela página renderizada: a tinta do texto aparece mesmo?
    x0, y0 = int(inside.x0 * RENDER_ZOOM), int(inside.y0 * RENDER_ZOOM)
    x1, y1 = int(inside.x1 * RENDER_ZOOM) + 1, int(inside.y1 * RENDER_ZOOM) + 1
    region = img[max(0, y0):y1, max(0, x0):x1]
    if region.shape[0] * region.shape[1] > 4000:      # amostragem para regiões grandes
        region = region[::2, ::2]
    region = region.reshape(-1, 3)
    if region.size == 0:
        return "fora_da_pagina"
    # distância de cada pixel à cor do texto
    dist = np.abs(region - _rgb_int(s["color"])).sum(axis=1)
    med = float(np.median(dist))
    near = float(np.percentile(dist, 2))
    if med < 90:
        return "baixo_contraste"    # a região é quase toda da cor do texto: texto ≈ fundo
    if near > 0.75 * med:
        return "coberto"            # nenhum pixel se aproxima da cor do texto: algo está por cima
    return None


def _drop_repeated(pages_paras, report):
    """Remove parágrafos de margem (topo/rodapé) que se repetem na maioria das páginas."""
    n = len(pages_paras)
    if n < 3:
        return
    norm = lambda p: re.sub(r"\d+", "#", p.lower())[:200]  # noqa: E731
    cnt = Counter()
    for paras in pages_paras:
        for key in {norm(t) for t, m in paras if m}:
            cnt[key] += 1
    rep = {k for k, c in cnt.items() if c >= max(3, n * 0.5) and len(k) < 400}
    if not rep:
        return
    for i, paras in enumerate(pages_paras):
        keep = [(t, m) for t, m in paras if not (m and norm(t) in rep)]
        _bump(report, "repetido", len(paras) - len(keep))
        pages_paras[i] = keep


class _OcrPool:
    """OCR de páginas digitalizadas com o tesseract, várias páginas em paralelo."""
    _lang = None

    def __init__(self, workers=None):
        self.exe = None if IN_BROWSER else shutil.which("tesseract")
        self.available = bool(self.exe)
        self.workers = workers or max(1, (os.cpu_count() or 2) - 1)
        self.pool = None
        self.slots = threading.Semaphore(self.workers * 2)    # limita imagens em memória

    def _language(self):
        if _OcrPool._lang is None:
            try:
                langs = subprocess.run([self.exe, "--list-langs"], capture_output=True, text=True,
                                       timeout=10).stdout.split()
            except Exception:  # noqa: BLE001
                langs = []
            _OcrPool._lang = "por" if "por" in langs else "eng"
        return _OcrPool._lang

    def submit(self, page):
        if self.pool is None:
            self.pool = ThreadPoolExecutor(self.workers)
        lang = self._language()
        self.slots.acquire()
        # a página é renderizada aqui (o PyMuPDF não é thread-safe); só o tesseract roda em paralelo
        png = page.get_pixmap(dpi=300, colorspace=pymupdf.csGRAY).tobytes("pgm")   # sem compressão: rápido
        return self.pool.submit(self._run, png, lang)

    def _run(self, png, lang):
        try:
            out = subprocess.run([self.exe, "stdin", "stdout", "-l", lang], input=png, capture_output=True,
                                 timeout=180, env={**os.environ, "OMP_THREAD_LIMIT": "1"}).stdout
            txt = out.decode("utf-8", errors="replace")
            paras = [join_pdf_lines(p.split("\n")) for p in re.split(r"\n\s*\n", txt)]
            return "\n\n".join(p for p in paras if p)
        except Exception:  # noqa: BLE001
            return ""
        finally:
            self.slots.release()

    def close(self):
        if self.pool is not None:
            self.pool.shutdown(wait=False, cancel_futures=True)


# ----------------------------------------------------------------------- DOCX
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_LIGHT_THEME = {"background1", "bg1", "light1", "lt1"}


def _hex_rgb(v):
    if not v or v.lower() == "auto" or not re.fullmatch(r"[0-9a-fA-F]{6}", v):
        return None
    return (int(v[0:2], 16), int(v[2:4], 16), int(v[4:6], 16))


def _close(a, b):
    return a is not None and b is not None and sum(abs(x - y) for x, y in zip(a, b)) < COLOR_TOL


class _DocxStyles:
    def __init__(self, z):
        self.styles = {}
        self.default_rpr = {}
        try:
            root = ET.fromstring(z.read("word/styles.xml"))
        except KeyError:
            return
        d = root.find(f"{W}docDefaults/{W}rPrDefault/{W}rPr")
        if d is not None:
            self.default_rpr = _rpr_props(d)
        for st in root.findall(f"{W}style"):
            sid = st.get(f"{W}styleId")
            based = st.find(f"{W}basedOn")
            rpr = st.find(f"{W}rPr")
            self.styles[sid] = (based.get(f"{W}val") if based is not None else None,
                                _rpr_props(rpr) if rpr is not None else {})

    def resolve(self, sid, depth=0):
        if not sid or sid not in self.styles or depth > 15:
            return {}
        based, props = self.styles[sid]
        out = dict(self.resolve(based, depth + 1))
        out.update(props)
        return out


def _onoff(el):
    if el is None:
        return None
    return el.get(f"{W}val", "true").lower() not in ("0", "false", "off")


def _rpr_props(rpr):
    p = {}
    if rpr is None:
        return p
    for tag in ("vanish", "specVanish", "webHidden"):
        v = _onoff(rpr.find(f"{W}{tag}"))
        if v is not None:
            p["hidden"] = p.get("hidden", False) or v
    c = rpr.find(f"{W}color")
    if c is not None:
        theme = (c.get(f"{W}themeColor") or "").lower()
        p["color"] = (255, 255, 255) if theme in _LIGHT_THEME else _hex_rgb(c.get(f"{W}val"))
    sz = rpr.find(f"{W}sz")
    if sz is not None and (sz.get(f"{W}val") or "").isdigit():
        p["size"] = int(sz.get(f"{W}val")) / 2
    shd = rpr.find(f"{W}shd")
    if shd is not None:
        f = _hex_rgb(shd.get(f"{W}fill"))
        if f:
            p["bg"] = f
    hl = rpr.find(f"{W}highlight")
    if hl is not None and hl.get(f"{W}val") not in (None, "none"):
        p["bg"] = {"white": (255, 255, 255), "black": (0, 0, 0)}.get(hl.get(f"{W}val"), (200, 200, 0))
    rs = rpr.find(f"{W}rStyle")
    if rs is not None:
        p["rStyle"] = rs.get(f"{W}val")
    return p


def _docx(data, report, warnings):
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        root = ET.fromstring(z.read("word/document.xml"))
    except Exception as e:  # noqa: BLE001
        raise ExtractionError(f"DOCX inválido: {e}")
    styles = _DocxStyles(z)
    page_bg = (255, 255, 255)
    bgel = root.find(f"{W}background")
    if bgel is not None and _hex_rgb(bgel.get(f"{W}color")):
        page_bg = _hex_rgb(bgel.get(f"{W}color"))
    body = root.find(f"{W}body")
    out = []
    _docx_walk(body, styles, page_bg, report, out, cell_bg=None)
    for part, title in (("word/footnotes.xml", "Notas de rodapé"), ("word/endnotes.xml", "Notas de fim")):
        try:
            notes_root = ET.fromstring(z.read(part))
        except KeyError:
            continue
        notes = []
        for n in notes_root:
            if n.get(f"{W}type") in ("separator", "continuationSeparator", "continuationNotice"):
                continue
            sub = []
            _docx_walk(n, styles, page_bg, report, sub, cell_bg=None)
            txt = " ".join(x.strip() for x in sub if x.strip())
            if txt:
                notes.append(f"[{len(notes) + 1}] {txt}")
        if notes:
            out.append(title + ":\n" + "\n".join(notes))
    return "\n\n".join(p for p in out if p.strip())


def _docx_walk(el, styles, page_bg, report, out, cell_bg):
    for child in el:
        tag = child.tag
        if tag == f"{W}p":
            out.append(_docx_par(child, styles, page_bg, report, cell_bg))
        elif tag == f"{W}tbl":
            for tr in child.iter(f"{W}tr"):
                cells = []
                for tc in tr.findall(f"{W}tc"):
                    shd = tc.find(f"{W}tcPr/{W}shd")
                    bg = _hex_rgb(shd.get(f"{W}fill")) if shd is not None else None
                    sub = []
                    _docx_walk(tc, styles, page_bg, report, sub, bg or cell_bg)
                    cells.append(" ".join(s for s in sub if s.strip()))
                if any(c.strip() for c in cells):
                    out.append(" | ".join(cells))
        elif tag in (f"{W}sdt", f"{W}sdtContent", f"{W}customXml", f"{W}ins", f"{W}smartTag"):
            _docx_walk(child, styles, page_bg, report, out, cell_bg)
        elif tag == f"{W}del":
            n = sum(len(t.text or "") for t in child.iter(f"{W}delText"))
            if n:
                _bump(report, "excluido_docx")


def _docx_par(p, styles, page_bg, report, cell_bg):
    ppr = p.find(f"{W}pPr")
    pstyle_id = None
    par_bg = None
    par_mark_hidden = False
    if ppr is not None:
        ps = ppr.find(f"{W}pStyle")
        pstyle_id = ps.get(f"{W}val") if ps is not None else None
        shd = ppr.find(f"{W}shd")
        par_bg = _hex_rgb(shd.get(f"{W}fill")) if shd is not None else None
        par_mark_hidden = bool(_rpr_props(ppr.find(f"{W}rPr")).get("hidden"))
    base = dict(styles.default_rpr)
    base.update(styles.resolve(pstyle_id))
    parts = []
    removed_any = False

    def runs(node):
        for ch in node:
            if ch.tag == f"{W}r":
                yield ch
            elif ch.tag == f"{W}del":
                if any((t.text or "").strip() for t in ch.iter(f"{W}delText")):
                    _bump(report, "excluido_docx")
            elif ch.tag in (f"{W}hyperlink", f"{W}ins", f"{W}smartTag", f"{W}customXml",
                            f"{W}sdt", f"{W}sdtContent", f"{W}fldSimple", f"{W}moveTo"):
                yield from runs(ch)

    for r in runs(p):
        direct = _rpr_props(r.find(f"{W}rPr"))
        props = dict(base)
        props.update(styles.resolve(direct.get("rStyle")))
        props.update(direct)
        txt = ""
        for t in r:
            if t.tag == f"{W}t":
                txt += t.text or ""
            elif t.tag == f"{W}tab":
                txt += " "
            elif t.tag in (f"{W}br", f"{W}cr"):
                txt += "\n"
            elif t.tag == f"{W}noBreakHyphen":
                txt += "-"
        # caixas de texto dentro do run
        seen_boxes = set()
        for tb in r.iter(f"{W}txbxContent"):
            sub = []
            _docx_walk(tb, styles, page_bg, report, sub, None)
            box = " ".join(x for x in sub if x.strip())
            if box and box not in seen_boxes:     # AlternateContent repete a mesma caixa
                seen_boxes.add(box)
                txt += " " + box
        if not txt.strip():
            parts.append(txt)
            continue
        bg = props.get("bg") or par_bg or cell_bg or page_bg
        why = None
        if props.get("hidden"):
            why = "oculto_docx"
        elif props.get("size") is not None and props["size"] < MIN_FONT_PT:
            why = "minusculo"
        elif _close(props.get("color"), bg):
            why = "baixo_contraste"
        if why:
            _bump(report, why)
            removed_any = True
            continue
        parts.append(txt)
    text = "".join(parts).strip()
    if par_mark_hidden and not text:
        return ""
    return text if text or not removed_any else ""


# ------------------------------------------------------------------------ ODT
ODT_NS = {
    "text": "urn:oasis:names:tc:opendocument:xmlns:text:1.0",
    "style": "urn:oasis:names:tc:opendocument:xmlns:style:1.0",
    "fo": "urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0",
    "table": "urn:oasis:names:tc:opendocument:xmlns:table:1.0",
}
_T = "{%s}" % ODT_NS["text"]
_S = "{%s}" % ODT_NS["style"]
_FO = "{%s}" % ODT_NS["fo"]


def _odt(data, report, warnings):
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        root = ET.fromstring(z.read("content.xml"))
    except Exception as e:  # noqa: BLE001
        raise ExtractionError(f"ODT inválido: {e}")
    TBL = "{%s}" % ODT_NS["table"]
    raw = {}       # nome do estilo -> (pai, props)
    sources = [root]
    try:
        sources.append(ET.fromstring(z.read("styles.xml")))
    except KeyError:
        pass
    for src in sources:
        for st in src.iter(f"{_S}style"):
            props = {}
            tp = st.find(f"{_S}text-properties")
            if tp is not None:
                if tp.get(f"{_T}display") == "none":
                    props["hidden"] = True
                c = _hex_rgb((tp.get(f"{_FO}color") or "").lstrip("#"))
                if c:
                    props["color"] = c
                bg = _hex_rgb((tp.get(f"{_FO}background-color") or "").lstrip("#"))
                if bg:
                    props["bg"] = bg
                size = tp.get(f"{_FO}font-size") or ""
                if size.endswith("pt"):
                    props["size"] = _num(size[:-2])
            for tag in ("table-cell-properties", "paragraph-properties"):
                cp = st.find(f"{_S}{tag}")
                if cp is not None:
                    bg = _hex_rgb((cp.get(f"{_FO}background-color") or "").lstrip("#"))
                    if bg:
                        props["area_bg"] = bg
            raw[st.get(f"{_S}name")] = (st.get(f"{_S}parent-style-name"), props)

    def style(name, depth=0):
        if not name or name not in raw or depth > 15:
            return {}
        parent, props = raw[name]
        out = dict(style(parent, depth + 1))
        out.update(props)
        return out

    def problem(props, bg):
        if props.get("hidden"):
            return "oculto_docx"
        if props.get("size") is not None and props["size"] < MIN_FONT_PT:
            return "minusculo"
        if _close(props.get("color"), props.get("bg") or bg):
            return "baixo_contraste"
        return None

    out = []
    skip_tags = {f"{_T}tracked-changes", f"{_T}hidden-text", f"{_T}hidden-paragraph"}

    def inner(el, props, bg):
        """Texto do conteúdo de el (sem o tail do próprio el)."""
        s = el.text or ""
        for ch in el:
            if ch.tag in skip_tags:
                _bump(report, "oculto_docx")
            elif ch.tag == f"{_T}note":
                pass                                  # o corpo da nota é lido como parágrafo próprio
            elif ch.tag == f"{_T}s":
                s += " " * int(ch.get(f"{_T}c", "1"))
            elif ch.tag == f"{_T}tab":
                s += " "
            elif ch.tag == f"{_T}line-break":
                s += "\n"
            else:
                sub = {**props, **style(ch.get(f"{_T}style-name"))}
                why = problem(sub, bg) if ch.tag == f"{_T}span" else None
                if why:
                    _bump(report, why)
                else:
                    s += inner(ch, sub, bg)
            s += ch.tail or ""
        return s

    def walk(el, bg):
        for ch in el:
            if ch.tag in skip_tags:
                if ch.tag == f"{_T}tracked-changes":
                    _bump(report, "excluido_docx")
                continue
            sub_bg = bg
            if ch.tag == f"{TBL}table-cell":
                sub_bg = style(ch.get(f"{TBL}style-name")).get("area_bg") or bg
            if ch.tag in (f"{_T}p", f"{_T}h"):
                props = style(ch.get(f"{_T}style-name"))
                par_bg = props.get("area_bg") or bg
                why = problem(props, par_bg)
                if why:
                    _bump(report, why)
                else:
                    t = inner(ch, props, par_bg).strip()
                    if t:
                        out.append(t)
            walk(ch, sub_bg)        # parágrafos aninhados (tabelas, quadros, notas)

    walk(root, (255, 255, 255))
    return "\n\n".join(out)


def _num(s):
    try:
        return float(s)
    except ValueError:
        return 99.0


# ----------------------------------------------------------------------- HTML
_BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section",
          "article", "blockquote", "pre", "table", "ul", "ol", "header", "footer", "td", "th"}
_SKIP = {"script", "style", "head", "noscript", "template", "svg", "iframe", "object", "title", "meta"}
_VOID = {"br", "img", "hr", "input", "meta", "link", "wbr", "col", "area", "base", "source"}


_HIDE_CSS = (r"display:none|visibility:hidden|opacity:0(?:\.0+)?(?:;|$|!)|font-size:0|"
             r"font-size:[0-3](?:\.\d+)?(?:px|pt)|color:(?:#fff(?:fff)?|white|rgb\(255,255,255\))"
             r"|left:-\d{3,}|text-indent:-\d{3,}|clip:rect\(0")


def _hidden_selectors(html: str):
    """Classes, ids e tags escondidos por regras em blocos <style>."""
    classes, ids, tags = set(), set(), set()
    for css in re.findall(r"<style[^>]*>(.*?)</style>", html, re.S | re.I):
        css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
        for sel, decl in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
            if not re.search(_HIDE_CSS, decl.lower().replace(" ", "")):
                continue
            for one in sel.split(","):
                last = one.strip().split()[-1] if one.strip() else ""
                classes.update(re.findall(r"\.([\w-]+)", last))
                ids.update(re.findall(r"#([\w-]+)", last))
                if re.fullmatch(r"[a-zA-Z][\w-]*", last):
                    tags.add(last.lower())
    return classes, ids, tags


class _HTMLText(HTMLParser):
    def __init__(self, report, hidden_sel=(set(), set(), set())):
        self.hid_classes, self.hid_ids, self.hid_tags = hidden_sel
        super().__init__(convert_charrefs=True)
        self.stack = []   # (tag, hidden)
        self.out = []
        self.report = report

    def _hidden_now(self):
        return any(h for _, h in self.stack)

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        style = a.get("style", "").lower().replace(" ", "")
        hidden = (
            tag in _SKIP or "hidden" in a or a.get("aria-hidden") == "true"
            or re.search(_HIDE_CSS, style) is not None
            or tag in self.hid_tags or a.get("id") in self.hid_ids
            or any(c in self.hid_classes for c in a.get("class", "").split())
        )
        if hidden and tag not in _SKIP and not self._hidden_now():
            _bump(self.report, "oculto_html")
        if tag in _BLOCK:
            self.out.append("\n")
        if tag not in _VOID:
            self.stack.append((tag, hidden))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break
        if tag in _BLOCK:
            self.out.append("\n")

    def handle_data(self, d):
        if not self._hidden_now():
            self.out.append(d)


def _html(s, report):
    p = _HTMLText(report, _hidden_selectors(s))
    p.feed(s)
    txt = "".join(p.out)
    txt = re.sub(r"[ \t]+", " ", txt)
    return re.sub(r"\n\s*\n+", "\n\n", txt)


# --------------------------------------------------- DOC / RTF via LibreOffice
def _via_libreoffice(data, ext, report, warnings):
    if IN_BROWSER:
        raise ExtractionError(f"A versão web não lê {ext}. Abra o arquivo no Word/LibreOffice e salve como "
                              ".docx ou PDF.")
    exe = shutil.which("soffice") or shutil.which("libreoffice")
    if not exe:
        raise ExtractionError(f"Para ler {ext} é preciso ter o LibreOffice instalado (ou salve como .docx).")
    with tempfile.TemporaryDirectory(prefix="ctxvoto-") as td:
        src = os.path.join(td, "entrada" + ext)
        with open(src, "wb") as f:
            f.write(data)
        profile = "file://" + os.path.join(td, "perfil")
        try:
            subprocess.run(
                [exe, f"-env:UserInstallation={profile}", "--headless", "--norestore",
                 "--convert-to", "docx", "--outdir", td, src],
                capture_output=True, timeout=120, check=False,
            )
        except subprocess.TimeoutExpired:
            raise ExtractionError("LibreOffice demorou demais para converter o arquivo.")
        dst = os.path.join(td, "entrada.docx")
        if not os.path.exists(dst):
            raise ExtractionError(f"Não foi possível converter {ext}.")
        with open(dst, "rb") as f:
            converted = f.read()
    return _docx(converted, report, warnings)
