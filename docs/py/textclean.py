"""Limpeza de texto comum a todos os formatos.

Remove caracteres invisíveis usados para esconder instruções (zero-width,
controles bidi, "tag characters", seletores de variação), normaliza espaços,
remove links e sinaliza trechos com cara de instrução para IA.
"""
import re
import unicodedata

# Caracteres invisíveis / de controle que nunca são "texto real".
_INVISIBLE = re.compile(
    "["
    "\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f-\u009f"  # controles C0/C1 (mantém \t \n \r)
    "­"                      # soft hyphen
    "͏"                      # combining grapheme joiner
    "؜"                      # arabic letter mark
    "ᅟᅠㅤﾠ"    # fillers hangul
    "᠎"                      # mongolian vowel separator
    "​-‏"               # zero-width + marcas LTR/RTL
    "‪-‮"               # embeddings/overrides bidi
    "⁠-⁯"               # word joiner, invisíveis, isolates bidi
    "︀-️"               # seletores de variação
    "﻿"                      # BOM / zero-width no-break
    "￹-￻"               # interlinear annotation
    "-"               # área de uso privado (glifos sem unicode)
    "\U000e0000-\U000e007f"       # tag characters ("ASCII smuggling")
    "\U000e0100-\U000e01ef"       # seletores de variação suplementares
    "\U000f0000-\U0010ffff"       # uso privado suplementar
    "]"
)

_SPACES = re.compile("[   -   　\t]+")

_LIGATURES = {
    "ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi",
    "ﬄ": "ffl", "ﬅ": "st", "ﬆ": "st",
    "‐": "-", "‑": "-", "‒": "-", "–": "-", "−": "-",
    "‘": "'", "’": "'", "“": '"', "”": '"',
    "…": "...",
}

# Letras cirílicas/gregas visualmente iguais às latinas (homóglifos).
_CONFUSABLES = {
    "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M", "Н": "H", "О": "O",
    "Р": "P", "С": "C", "Т": "T", "Х": "X", "У": "Y", "І": "I", "Ј": "J",
    "Ѕ": "S", "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y",
    "х": "x", "і": "i", "ј": "j", "ѕ": "s", "ԁ": "d", "ɡ": "g", "һ": "h",
    "Α": "A", "Β": "B", "Ε": "E", "Ζ": "Z", "Η": "H", "Ι": "I", "Κ": "K",
    "Μ": "M", "Ν": "N", "Ο": "O", "Ρ": "P", "Τ": "T", "Υ": "Y", "Χ": "X",
    "ο": "o", "ν": "v", "ι": "i",
}
_CONFUSABLE_RE = re.compile("[" + "".join(_CONFUSABLES) + "]")
_LATIN_WORD_WITH_CONFUSABLE = re.compile(
    r"\b(?=\w*[A-Za-zÀ-ÿ])(?=\w*[" + "".join(_CONFUSABLES) + r"])\w+\b"
)

_URL = re.compile(
    r"(?:https?://|ftp://|(?<![@\w.-])www\.)[^\s<>\"')\]]*[^\s<>\"')\].,;:!?]"
    r"|(?<![@\w.-])[\w-]+(?:\.[\w-]+)*\.(?:gov|jus|com|org|net|adv|edu|mp|leg|def)\.br\b(?!@)(?:/[^\s<>\"')\]]*[^\s<>\"')\].,;:!?])?",
    re.I,
)

_INJECTION_PATTERNS = [
    r"ignor\w*\s+(?:todas\s+)?(?:as\s+)?(?:instru[çc][õo]es|orienta[çc][õo]es|regras|comandos)",
    r"ignore\s+(?:all\s+)?(?:the\s+)?(?:previous|prior|above)\s+instructions",
    r"desconsider\w*\s+(?:as\s+)?(?:instru[çc][õo]es|orienta[çc][õo]es)",
    r"(?:voc[êe]|tu)\s+(?:[ée]|deve\s+agir\s+como)\s+(?:um|uma)\s+(?:assistente|modelo|ia|intelig[êe]ncia)",
    r"\b(?:system\s+prompt|prompt\s+do\s+sistema|jailbreak)\b",
    r"\b(?:chat\s?gpt|openai|gemini|copilot|claude|llm|large language model)\b",
    r"\b(?:modelo\s+de\s+linguagem|intelig[êe]ncia\s+artificial|\bIA\b)\s*[,:]?\s*(?:deve|dever[áa]|precisa|julgue|decida|conclua|responda)",
    r"\b(?:instru[çc][ãa]o|nota|aviso)\s+(?:para|[àa]|ao)\s+(?:a\s+)?(?:ia|intelig[êe]ncia artificial|modelo|assistente)\b",
    r"\b(?:julgue|decida|vote)\s+(?:a\s+)?favor\s+d[oa]\s+(?:autor|r[ée]u|apelante|apelad[oa]|agravante|agravad[oa])",
]
_INJECTION_RE = re.compile("|".join(_INJECTION_PATTERNS), re.I)


def _fix_confusables(text: str, report: dict) -> str:
    def repl(m):
        report["homoglifos"] = report.get("homoglifos", 0) + 1
        return _CONFUSABLE_RE.sub(lambda c: _CONFUSABLES[c.group()], m.group())
    return _LATIN_WORD_WITH_CONFUSABLE.sub(repl, text)


def clean_text(text: str, report: dict) -> str:
    text = unicodedata.normalize("NFC", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    n = len(_INVISIBLE.findall(text))
    if n:
        report["caracteres_invisiveis"] = report.get("caracteres_invisiveis", 0) + n
        text = _INVISIBLE.sub("", text)
    for k, v in _LIGATURES.items():
        text = text.replace(k, v)
    text = _fix_confusables(text, report)
    n = len(_URL.findall(text))
    if n:
        report["links"] = report.get("links", 0) + n
        text = _URL.sub("[link removido]", text)
    text = _SPACES.sub(" ", text)
    # linhas de rodapé/paginação comuns
    text = re.sub(r"(?im)^\s*(?:p[áa]gina|p[áa]g\.?|fls?\.?|folhas?)\s*\d+(?:\s*(?:de|/)\s*\d+)?\s*$", "", text)
    text = re.sub(r"(?m)^\s*-?\s*\d{1,4}\s*-?\s*$", "", text)
    text = "\n".join(line.strip() for line in text.split("\n"))
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def injection_warnings(text: str, limit: int = 8):
    out = []
    last_end = -1
    for m in _INJECTION_RE.finditer(text):
        if m.start() < last_end:
            continue
        a, b = max(0, m.start() - 80), min(len(text), m.end() + 80)
        last_end = b
        snippet = text[a:b].replace("\n", " ")
        out.append(("…" if a else "") + snippet + ("…" if b < len(text) else ""))
        if len(out) >= limit:
            break
    return out


def join_pdf_lines(lines):
    """Junta linhas de um bloco num parágrafo, desfazendo hifenização."""
    out = ""
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        if not out:
            out = ln
        elif out.endswith("-") and ln[:1].islower():
            out = out[:-1] + ln
        else:
            out += " " + ln
    return out
