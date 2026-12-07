"""Ponte entre o Web Worker (JavaScript) e o motor em Python rodando no navegador (Pyodide)."""
import json

from anonymizer import CATEGORIES, clear_cache
from builder import build
from extractors import ExtractionError, extract


def _dump(obj):
    return json.dumps(obj, ensure_ascii=False)


def categorias():
    return _dump(CATEGORIES)


def extrair(nome, buf):
    try:
        return _dump(extract(nome, buf.to_bytes()))
    except ExtractionError as e:
        return _dump({"error": str(e)})
    except Exception as e:  # noqa: BLE001
        return _dump({"error": f"Erro ao processar: {type(e).__name__}: {e}"})


def montar(payload):
    try:
        return _dump(build(json.loads(payload)))
    except Exception as e:  # noqa: BLE001
        return _dump({"error": f"Erro ao processar: {type(e).__name__}: {e}"})


def zerar():
    clear_cache()
    return _dump({"ok": True})
