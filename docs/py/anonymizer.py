"""Detecção e pseudonimização de dados pessoais em textos jurídicos (pt-BR).

Cada dado distinto recebe um marcador estável ([PESSOA_1], [CPF_2]…), igual em
todos os documentos, para que a LLM ainda consiga relacionar as partes.
"""
import bisect
import hashlib
import os
import re
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass, field
from functools import lru_cache

# --------------------------------------------------------------- categorias
CATEGORIES = {
    "PESSOA": "Nomes de pessoas",
    "EMPRESA": "Empresas (Ltda, S/A, ME…)",
    "CPF": "CPF",
    "CNPJ": "CNPJ",
    "RG": "RG / identidade",
    "DOCUMENTO": "Outros documentos (CNH, PIS, título, CTPS, passaporte)",
    "OAB": "Inscrição na OAB",
    "EMAIL": "E-mails",
    "TELEFONE": "Telefones",
    "ENDERECO": "Endereços",
    "CEP": "CEP",
    "CONTA": "Dados bancários e cartões",
    "PLACA": "Placas de veículos",
    "NASCIMENTO": "Datas de nascimento",
    "PROCESSO": "Números de processo (CNJ)",
    "MATRICULA": "Matrículas (imóvel, funcional)",
    "IP": "Endereços IP",
    "NOMES_IBGE": "Nomes: exigir prenome ou sobrenome das listas do IBGE",
    "MAGISTRADOS": "Nomes: não anonimizar magistrados (ministros, desembargadores, juízes)",
    "TERMO": "Termos adicionados manualmente",
}
DEFAULT_ON = {k: True for k in CATEGORIES}


@lru_cache(maxsize=200_000)
def strip_accents(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")


@lru_cache(maxsize=200_000)
def norm_key(s: str) -> str:
    return re.sub(r"\s+", " ", strip_accents(s).casefold()).strip()


def digits(s: str) -> str:
    return re.sub(r"\D", "", s)


# -------------------------------------------------------- validação números
def valid_cpf(d: str) -> bool:
    if len(d) != 11 or d == d[0] * 11:
        return False
    for n in (9, 10):
        s = sum(int(d[i]) * (n + 1 - i) for i in range(n))
        if (s * 10 % 11) % 10 != int(d[n]):
            return False
    return True


def valid_cnpj(d: str) -> bool:
    if len(d) != 14 or d == d[0] * 14:
        return False
    for n in (12, 13):
        w = [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2][13 - n:]
        s = sum(int(d[i]) * w[i] for i in range(n))
        r = s % 11
        if (0 if r < 2 else 11 - r) != int(d[n]):
            return False
    return True


def luhn(d: str) -> bool:
    tot, alt = 0, False
    for ch in reversed(d):
        x = int(ch)
        if alt:
            x *= 2
            x -= 9 if x > 9 else 0
        tot += x
        alt = not alt
    return tot % 10 == 0


# ------------------------------------------------------------------ regexes
NUM = r"(?:n[º°o.]*\s*|n[úu]mero\s*|:\s*)?"
RX = []  # (categoria, regex, grupo, validador opcional)


def _add(cat, pattern, group=0, check=None, flags=re.I):
    RX.append((cat, re.compile(pattern, flags), group, check))


_add("EMAIL", r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
_add("PROCESSO", r"\b\d{7}-?\d{2}\.?\d{4}\.?\d\.?\d{2}\.?\d{4}\b")
_add("CNPJ", r"\b\d{2}\.\d{3}\.\d{3}/\d{4}-\d{2}\b")
_add("CNPJ", r"\b[A-Z\d]{2}\.[A-Z\d]{3}\.[A-Z\d]{3}/[A-Z\d]{4}-\d{2}\b", flags=0)   # CNPJ alfanumérico (2026)
_add("CNPJ", r"(?<![\d.])\d{14}(?!\d|\.\d)", check=lambda m: valid_cnpj(digits(m)))
_add("CPF", r"\b\d{3}\.\d{3}\.\d{3}-\d{2}\b")
_add("CPF", r"(?<![\d.])\d{3}\.?\d{3}\.?\d{3}-?\d{2}(?!\d|\.\d)", check=lambda m: valid_cpf(digits(m)))
_add("CPF", r"\bCPF(?:/MF)?\s*" + NUM + r"(\d{3}[.\s]?\d{3}[.\s]?\d{3}[-\s]?\d{2})(?!\d)", group=1)
_add("CNPJ", r"\bCNPJ(?:/MF)?\s*" + NUM + r"(\d{2}[.\s]?\d{3}[.\s]?\d{3}[/\s]?\d{4}[-\s]?\d{2})(?!\d)", group=1)
_add("OAB", r"\bOAB\s*[/\-]?\s*[A-Z]{2}\s*" + NUM + r"\d[\d.]*(?:-?[A-Z])?\b")
_add("OAB", r"\bOAB\s*" + NUM + r"\d[\d.]*\s*(?:[/\-]\s*[A-Z]{2})?\b")
_add("RG", r"\b(?:RG|R\.G\.|C\.?I\.?|carteira de identidade|c[ée]dula de identidade|registro geral)"
           r"\s*" + NUM + r"([\dXx][\d.\-Xx]{4,14}[\dXx])(?:\s*[-/]?\s*(?:SSP|SESP|DETRAN|IFP|PC|SDS)\s*[/\-]?\s*[A-Z]{2})?",
     group=1)
_add("RG", r"\b\d{1,2}\.\d{3}\.\d{3}-[\dXx]\b")
_add("DOCUMENTO", r"\b(?:CNH|PIS|PASEP|NIT|PIS/PASEP|CTPS|t[íi]tulo de eleitor|passaporte|RENAVAM|NIS|CNS|cart[ãa]o SUS)"
                  r"\s*" + NUM + r"([A-Z]{0,2}[\d][\d.\-/\s]{4,20}\d)", group=1)
_add("TELEFONE", r"(?:\+?55\s?)?\(\d{2}\)\s?9?\s?\d{4}[-.\s]?\d{4}\b")
_add("TELEFONE", r"(?:\+55\s?)?\b\d{2}\s9\d{4}[-.\s]?\d{4}\b")
_add("TELEFONE", r"\b9\d{4}-\d{4}\b")
_DDD = r"[1-9][1-9]"
# DDD com qualquer separador: 67.3318-4700, 67 3318 4700, 67-99999-8888, 067 3318.4700, +55 67 3318-4700
_add("TELEFONE", r"(?<![\d.,/\-])(?:\+?55[\s.\-]?)?\(?0?(?:xx)?" + _DDD + r"\)?[\s.\-]\s?(?:9[\s.]?)?[2-9]\d{3}[\s.\-]\d{4}(?![\d/\-]|\.\d)")
_add("TELEFONE", r"(?<![\d.,/\-])(?:\+?55[\s.\-]?)?\(0?(?:xx)?" + _DDD + r"\)\s?9?\d{8}(?!\d)")
# fixo sem DDD (3318-4700); intervalos de anos (2019-2020) ficam de fora
_add("TELEFONE", r"(?<![\d.,/\-])[2-5]\d{3}-\d{4}(?![\d/\-]|\.\d)",
     check=lambda m: not re.fullmatch(r"(?:19|20)\d\d-(?:19|20)\d\d", m))
_add("TELEFONE", r"\b0[358]00[\s.\-]?\d{3}[\s.\-]?\d{4}\b")
_add("TELEFONE", r"\b(?:tel(?:efone)?s?|cel(?:ular)?|fones?|fax|whats(?:app)?|zap|contato|ramal)\.?\s*(?:/\s*fax\s*)?:?\s*"
                 r"((?:\+?55[\s.\-]?)?\(?0?" + _DDD + r"\)?[\s.\-]?\d{4,5}[-.\s]?\d{4}|\d{4,5}[-.\s]?\d{4})", group=1)
_add("TELEFONE", r"\b(?:tel(?:efone)?|cel(?:ular)?|fone|whats(?:app)?|contato)\.?\s*:?\s*((?:\+?55\s?)?\(?\d{2}\)?\s?\d{4,5}[-.\s]?\d{4})",
     group=1)
_add("CEP", r"\b\d{5}-\d{3}\b")
_add("CEP", r"\bCEP\s*:?\s*" + NUM + r"(\d{2}\.?\d{3}-?\d{3})\b", group=1)
# Endereço: logradouro + nome (começando por maiúscula ou número) + número.
# Palavra com ponto só se for abreviação curta ("Dr.", "Cel."), para não atravessar frases.
_ADDR_WORD = r"(?:[A-Za-zÀ-ÿ]{1,4}\.|[^\s,;.\n]+)"
_add("ENDERECO",
     r"\b(?:(?i:Rua|Avenida|Alameda|Travessa|Estrada|Rodovia|Pra[çc]a|Largo|Viela|Servid[ãa]o|Beco|Ladeira|Passagem|Via)"
     r"|R\.(?![^\S\n]+(?:Senten|Decis|Ac[óo]rd|Despacho|Ju[íi]z))|Av\.|Avda?\.|Al\.|Tv\.|Trav\.|Estr\.|Rod\.|P[çc]a\.)"
     r"[^\S\n]+(?:(?i:d[aeo]s?)[^\S\n]+)?(?=[A-ZÀ-Þ0-9])" + _ADDR_WORD + r"(?:[^\S\n]+" + _ADDR_WORD + r"){0,8}?"
     r"(?:,[^\S\n]*|[^\S\n]+)(?:(?i:n[º°o]\.?|n\.|n[úu]mero|km)[^\S\n]*)?(?:\d{1,3}\.\d{3}\b|\d+[A-Za-z]?\b|(?i:s/?n[º°]?)(?![\w]))"
     r"(?i:\s*[,\-–]\s*(?:apto?\.?|apartamento|bloco|bl\.?|casa|sala|conj(?:unto)?\.?|lote|quadra|fundos)\s*[\w\-]+(?:\.[\w\-]+)*)*",
     flags=0)
# Continuação do endereço: até 3 trechos (bairro, complemento) e, obrigatoriamente, um CEP ou "Cidade (UF)".
_UF = "AC|AL|AP|AM|BA|CE|DF|ES|GO|MA|MT|MS|MG|PA|PB|PR|PE|PI|RJ|RN|RS|RO|RR|SC|SP|SE|TO"
_A_SEP = r"[^\S\n]*[.,;\-–—/][^\S\n]*\n?[^\S\n]*"
_A_SEG = (r"(?:(?i:bairro|b\.|jd\.|vl\.|pq\.|res\.)[^\S\n]*:?[^\S\n]*)?[A-ZÀ-Þ0-9][\wÀ-ÿ'’]*"
          r"(?:[^\S\n]+(?:d[aeo]s?[^\S\n]+)?[A-ZÀ-Þ0-9][\wÀ-ÿ'’]*){0,4}")
_A_CEP = r"(?i:CEP)[^\S\n]*:?[^\S\n]*\d{2}\.?\d{3}-?\d{3}"
_A_CITY = _A_SEG + r"[^\S\n]*(?:\(|/|-|–|,)[^\S\n]*(?:" + _UF + r")\b\)?"
_ADDR_TAIL = re.compile(
    r"(?:" + _A_SEP + _A_SEG + r"){0,3}?"
    r"(?:" + _A_SEP + _A_CEP + r"(?:" + _A_SEP + _A_CITY + r")?"
    r"|" + _A_SEP + _A_CITY + r"(?:" + _A_SEP + _A_CEP + r")?)")
# "Campo Grande (MS)", "Campo Grande/MS" sozinhos não são dado pessoal: só entram como parte de um endereço.

_add("CONTA", r"\b(?:ag[êe]ncia|ag\.)\s*" + NUM + r"(\d{3,5}(?:-[\dXx])?)", group=1)
_add("CONTA", r"\b(?:conta(?:\s+corrente|\s+poupan[çc]a|\s+salário)?|c/c|c\.c\.|cc)\s*" + NUM + r"(\d[\d.\-]{3,15}[\dXx])",
     group=1)
_add("CONTA", r"\bchave\s+pix\s*:?\s*(\S+)", group=1)
_add("CONTA", r"\b(?:\d{4}[\s-]){3}\d{1,7}\b", check=lambda m: luhn(digits(m)))
_NOT_PLATE = set("""CPC CDC LEI ART CLT STJ STF CTN CPP ECA TST TRF TRT INC RES DEC SUM ADI ADC MPF OAB CEP CPF
FLS PEC LOA IRR AGR RMS REL PIS DOC SEI COD NBR ISO CFM CNJ ANO TJM TSE STM PJE EAD LGP MPE DPE PGE AGU""".split())
_add("PLACA", r"\b[A-Z]{3}-?\d[A-Z0-9]\d{2}\b", flags=0, check=lambda m: m[:3] not in _NOT_PLATE)
_add("NASCIMENTO", r"\b(?:nascid[oa]s?\s+(?:em|aos)|data\s+de\s+nascimento|nasc\.|D\.?N\.?)\s*:?\s*"
                   r"(\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4})", group=1)
_add("MATRICULA", r"\bmatr[íi]cula\s*(?:funcional|imobili[áa]ria|do\s+im[óo]vel)?\s*" + NUM + r"(\d[\d.\-/]{2,15})",
     group=1)
# IP: exige algum octeto > 31 para não confundir com numeração de cláusula ("3.1.2.1")
_add("IP", r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?!\d|\.\d)",
     check=lambda m: all(int(x) <= 255 for x in m.split(".")) and any(int(x) > 31 for x in m.split(".")))
_add("IP", r"\bIP\s*:?\s*((?:\d{1,3}\.){3}\d{1,3})\b", group=1)

# ------------------------------------------------------------------- nomes
CONNECTORS = {"de", "da", "do", "das", "dos", "e", "d'", "di", "del", "della", "van", "von", "der", "y"}

STOP = set("""
tribunal justica estado estados federal federais uniao republica federativa brasil brasileira brasileiro
ministerio publico publica publicas defensoria procuradoria procurador procuradora promotor promotora
promotoria juiz juiza juizo juizado desembargador desembargadora desembargadores relator relatora revisor
revisora vogal camara camaras turma turmas secao grupo vara varas comarca foro forum cartorio oficio
civel civil civeis criminal penal processo processos processual codigo lei leis decreto sumula sumulas
constituicao constitucional artigo artigos art arts inciso incisos paragrafo alinea recurso recursos
apelacao apelacoes apelante apelantes apelado apelada apelados apeladas agravo agravante agravantes
agravado agravada agravados interno regimental embargos embargante embargado embargada declaracao
mandado mandados seguranca habeas corpus data acao acoes autor autora autores autoras reu re reus res
requerente requerentes requerido requerida requeridos impetrante impetrado impetrada exequente
executado executada litisconsorte assistente terceiro interessado interessada sentenca acordao acordaos
voto votos decisao decisoes despacho peticao inicial contestacao replica superior supremo stj stf tst
tse tj tjsp tjrj tjmg tjrs tjpr tjsc tjba tjdft trf trt especial extraordinario regimento fazenda
municipal municipio municipios prefeitura secretaria secretario governo governador nacional instituto
seguro seguros social previdencia inss receita banco bancos central caixa economica conselho ordem
advogados advogado advogada documento documentos assinado assinada digitalmente pagina folha folhas
fls vistos relatorio fundamentacao fundamentos dispositivo ementa direito direitos consumidor trabalho
cpc cdc cc cf clt ctn cpp eca excelentissimo excelentissima excelencia senhor senhora senhores doutor
doutora egregio egregia colendo colenda ilustre meritissimo meritissima nobre douto douta digno digna
assinatura conforme considerando ante exposto isto posto nego dou provimento improvimento parcial total
custas honorarios sucumbencia janeiro fevereiro abril maio junho julho agosto setembro outubro
novembro dezembro segunda terca quarta quinta sexta sabado domingo feira unico primeiro primeira
segundo terceiro terceira quarto quinto sexto setimo oitavo nono decimo poder judiciario dano danos
moral morais material materiais indenizacao responsabilidade obrigacao fazer pagar cobranca execucao
cumprimento contrato contratos fatos fato merito preliminar preliminares pedido pedidos tutela urgencia
liminar antecipada provisoria evidencia prova provas pericia pericial laudo testemunha testemunhas
audiencia instrucao julgamento sessao pauta virtual presencial certidao certifico intimacao intimacoes
citacao mandamento termo termos juntada conclusao autos vista carga prazo prazos dias anos meses
valor valores real reais quantia montante juros correcao monetaria multa artigo nº no na nos nas em
o a os as ao aos um uma uns umas por pela pelo pelas pelos para com sem sob sobre entre ate apos desde
que se ja nao sim mas porem contudo todavia entretanto assim logo pois portanto como quando onde
este esta estes estas esse essa esses essas isso aquele aquela aquilo cada todo toda todos todas
ha foi ser sao era eram sera tem teve houve deve devem pode podem nesse nessa neste nesta desse dessa
deste desta seu sua seus suas meu minha nosso nossa ele ela eles elas voce voces eu nos lhe lhes
tal tais qual quais mesmo mesma outro outra outros outras diante perante face nesse sentido ainda
alem tambem apenas somente inclusive alias ademais outrossim igualmente sendo tendo vez caso
ii iii iv vi vii viii ix xi xii xiii xiv xv xvi xvii xviii xix xx lei estatuto resolucao portaria
provimento instrucao normativa enunciado tema repetitivo repercussao geral precedente precedentes
jurisprudencia doutrina sociedade empresa empresas ltda eireli epp me sa cia companhia associacao
fundacao cooperativa condominio sindicato partido igreja hospital escola universidade faculdade
policia militar delegacia delegado delegada detran cartorio tabeliao tabelionato registro registros
imoveis civil pessoas naturais juridicas fisica fisicas juridica cadastro cpf cnpj rg oab cep rua
avenida praca bairro centro cidade capital regiao norte sul leste oeste nordeste sudeste
centro-oeste interior zona rural urbana tabela anexo anexos item itens capitulo titulo livro parte
partes geral especial final finais transitorias disposicoes boa fe ma fe
ministro ministra presidente vice conselheiro conselheira perito perita gerente diretor diretora socio
socia engenheiro engenheira medico medica professor professora oficial escrevente escrivao escriva
servidor servidora vitima menor curador curadora inventariante espolio herdeiro herdeira herdeiros
credor credora devedor devedora fiador fiadora locador locadora locatario locataria comprador
compradora vendedor vendedora segurado segurada seguradora contratante contratada contratado
reclamante reclamado reclamada recorrente recorrentes recorrido recorrida recorridos suscitante
suscitado denunciado denunciada querelante querelado paciente coator coatora representante procurador
advogados defensor defensora dativo estagiario estagiaria analista tecnico assessor assessora chefe
gabinete magistrado magistrada excelentissimos senhoras cliente clientes consumidora usuario usuaria
titular beneficiario beneficiaria dependente conjuge companheiro companheira genitor genitora filho
filha filhos pai mae irmao irma esposa marido viuva viuvo falecido falecida "de cujus"
""".replace('"', "").split())

STOP_ACCENTED = {"março"}   # "Marco" (nome) ≠ "março" (mês)


def _load_freq(filename):
    """Lê 'nome;frequência' (lista do IBGE) -> {nome sem acento em minúsculas: frequência}."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", filename)
    out = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                if line.startswith("#"):
                    continue
                n, _, fr = line.strip().partition(";")
                n = n.lower()
                if len(n) >= 2 and n not in STOP and n not in CONNECTORS:
                    out[n] = max(out.get(n, 0), int(fr or 0))
    except FileNotFoundError:
        pass
    return out


FIRST_FREQ = _load_freq("nomes_ibge.txt")
SURNAME_FREQ = _load_freq("sobrenomes_ibge.txt")
FIRST_NAMES = FIRST_FREQ          # compatibilidade


def _load_names(filename):
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", filename)
    try:
        with open(path, encoding="utf-8") as f:
            return {" ".join(t for t in line.split() if t not in ("de", "da", "do", "das", "dos", "e"))
                    for line in (x.strip() for x in f) if line and not line.startswith("#")}
    except OSError:
        return set()


MAGISTRATES = _load_names("magistrados.txt")     # ministros do STF/STJ/TST (nomes completos e de uso)
SURNAME_MIN_FREQ = 1000           # sobrenome "comum o bastante" para valer sem prenome


@lru_cache(maxsize=200_000)
def _key(tok: str) -> str:
    return strip_accents(tok).casefold().strip(".,;:")


@lru_cache(maxsize=200_000)
def _is_first_name(tok: str) -> bool:
    """Prenome: está na lista e não é muito mais comum como sobrenome (ex.: Duarte, Lima)."""
    k = _key(tok)
    f = FIRST_FREQ.get(k, 0)
    return f >= 20 and f * 20 >= SURNAME_FREQ.get(k, 0)


def _is_surname(tok: str, min_freq: int = 20) -> bool:
    return SURNAME_FREQ.get(_key(tok), 0) >= min_freq


PLACES = [
    "São Paulo", "Rio de Janeiro", "Minas Gerais", "Rio Grande do Sul", "Rio Grande do Norte",
    "Santa Catarina", "Espírito Santo", "Mato Grosso do Sul", "Mato Grosso", "Belo Horizonte",
    "Porto Alegre", "Distrito Federal", "Campo Grande", "Mato Grosso", "Distrito Federal",
    "São Luís", "João Pessoa", "Porto Velho", "Boa Vista", "Rio Branco", "Santo André",
    "São Bernardo do Campo", "São Caetano do Sul", "São José dos Campos", "Ribeirão Preto",
    "São José do Rio Preto", "Juiz de Fora", "Foz do Iguaçu", "Feira de Santana", "Campos dos Goytacazes",
    "Vila Velha", "Nova Iguaçu", "Duque de Caxias", "Praia Grande", "Mogi das Cruzes",
    "Banco do Brasil", "Caixa Econômica Federal", "Banco Central", "Supremo Tribunal Federal",
    "Superior Tribunal de Justiça", "Tribunal de Justiça", "Ministério Público", "Defensoria Pública",
    "Código Civil", "Código de Processo Civil", "Código de Defesa do Consumidor", "Código Penal",
    "Diário Oficial", "Diário da Justiça", "Receita Federal", "Polícia Federal", "Polícia Civil",
    "Polícia Militar", "Justiça Gratuita", "Justiça Federal", "Justiça do Trabalho", "Boa-Fé",
    "Mercado Livre", "Nossa Senhora", "Santa Casa", "Jesus Cristo",
]
_PLACES_RE = re.compile(r"\b(?:" + "|".join(sorted({re.escape(p) for p in PLACES}, key=len, reverse=True)) + r")\b",
                        re.I)

UP = "A-ZÀ-ÖØ-Þ"
LO = "a-zß-öø-ÿ"
_TITLE_TOK = rf"[{UP}][{LO}]+(?:-[{UP}]?[{LO}]+)?|[{UP}]\.?"
_CAPS_TOK = rf"[{UP}]{{2,}}(?:-[{UP}]{{2,}})?"
_CONN = r"(?:d[aeo]s?|e|d'|di|del|van|von|der)"
_CONN_UP = r"(?:D[AEO]S?|E|D'|DI|DEL|VAN|VON)"
_SP = r"[^\S\n]+"      # espaço sem quebra de linha: nomes em linhas diferentes não se fundem
_TITLE_SEQ = re.compile(rf"(?<![\w{UP}])(?:{_TITLE_TOK})(?:{_SP}(?:{_CONN}{_SP})?(?:{_TITLE_TOK}))+")
_CAPS_SEQ = re.compile(rf"(?<![\w])(?:{_CAPS_TOK})(?:{_SP}(?:{_CONN_UP}{_SP})?(?:{_CAPS_TOK}))+(?![\w])")
_HONORIFIC = re.compile(
    rf"\b(?:Sr|Sra|Srta|Dr|Dra|Des|Desa|Exmo|Exma|Prof|Profa|Min)\.?(?:ª|º)?{_SP}(?:a{_SP})?"
    rf"([{UP}][{LO}]+(?:{_SP}(?:{_CONN}{_SP})?[{UP}][{LO}]+)*)")
# Título de magistrado logo antes do nome ("Rel. Min.", "Desembargadora", "Juiz Federal Convocado")
_MAG_BEFORE = re.compile(
    r"(?:\b(?:Min(?:istr[oa])?|Des(?:embargador(?:a)?|a)?|Ju[ií]z(?:a)?|Magistrad[oa]|Relator(?:a)?|Rel|Revisor(?:a)?)"
    r"(?:\.|ª|º|\s?\(a\))*"
    r"(?:\s+(?:Federal|de\s+Direito|do\s+Trabalho|Convocad[oa]|Substitut[oa]|Presidente|designad[oa]|p/\s*(?:o\s+)?ac[óo]rd[ãa]o|d[oa]\s+(?:processo|ac[óo]rd[ãa]o|feito|recurso|caso)|"
    r"para\s+(?:o\s+)?ac[óo]rd[ãa]o|Dr\.?|Dra\.?))*\s*[:,]?\s*)+$", re.I)
# Depois do nome: "– Relator", "(Relatora)" ou, para nomes da base, o órgão julgador / data do julgamento
_MAG_AFTER = re.compile(r"\s*[-–—,(]\s*(?:Relator(?:a)?|Revisor(?:a)?|Vogal|Presidente)\b(?!\s+(?:d[aeo]s?)\s)", re.I)
_CITE_AFTER = re.compile(
    r".{0,60}?\b(?:Turma|Se[çc][ãa]o|C[âa]mara|Plen[áa]rio|Tribunal\s+Pleno|Corte\s+Especial|julgad[oa]|j[.:]\s*(?:em\s*)?\d|DJe?\b)",
    re.I)


def _is_magistrate(text: str, s: int, e: int) -> bool:
    """O nome em text[s:e] aparece como magistrado? (título antes, função depois, ou nome da base em citação)"""
    if _MAG_BEFORE.search(text[max(0, s - 70):s]) or _MAG_AFTER.match(text, e):
        return True
    key = " ".join(t for t in norm_key(text[s:e]).split() if t not in CONNECTORS)
    return key in MAGISTRATES and bool(_CITE_AFTER.match(text[e:e + 100].split("\n")[0]))


_COMPANY = re.compile(
    rf"\b((?:[{UP}0-9][\w&'.\-]*{_SP}(?:(?:d[aeo]s?|e|&){_SP})?){{1,6}}"
    rf"(?:Ltda\.?|LTDA\.?|S/?A\.?|S\.A\.?|EIRELI|Eireli|ME|EPP|MEI|Cia\.?|S\.S\.?))(?![\w])")


@lru_cache(maxsize=200_000)
def _is_stop(tok: str) -> bool:
    raw = tok.lower().rstrip(".,;:")
    return raw in STOP_ACCENTED or strip_accents(raw) in STOP


def _name_segments(text: str, start: int, end: int, protected):
    """Divide uma sequência capitalizada em segmentos que parecem nomes.

    Retorna (início, fim, forte). Forte = começa por um prenome do IBGE, ou é formado
    só por sobrenomes comuns do IBGE ("Souza Santos").
    """
    tokens = [(m.start() + start, m.end() + start, m.group()) for m in re.finditer(r"\S+", text[start:end])]
    segs, cur = [], []

    def real(ts):
        return [t for t in ts if t[2].lower() not in CONNECTORS and len(t[2].rstrip(".")) > 1]

    def flush():
        while cur and cur[-1][2].lower() in CONNECTORS:
            cur.pop()
        while cur and cur[0][2].lower() in CONNECTORS:
            cur.pop(0)
        if len(real(cur)) >= 2:
            # descarta palavras soltas antes do prenome ("Imóvel Maria Silva" -> "Maria Silva"),
            # mas nunca um sobrenome conhecido
            i = next((i for i, t in enumerate(cur) if _is_first_name(t[2])), None)
            if i is not None and any(_is_surname(t[2]) for t in real(cur[:i])):
                segs.append((cur[0][0], cur[-1][1], True))
            elif i is not None and len(real(cur[i:])) >= 2:
                segs.append((cur[i][0], cur[-1][1], True))
            else:
                only_surnames = all(len(_key(t[2])) >= 3 and _is_surname(t[2], SURNAME_MIN_FREQ) for t in real(cur))
                segs.append((cur[0][0], cur[-1][1], only_surnames))
        cur.clear()

    p_starts, p_ends = protected

    def is_protected(pos):
        i = bisect.bisect_right(p_starts, pos) - 1
        return i >= 0 and pos < p_ends[i]

    for n, t in enumerate(tokens):
        if _is_stop(t[2]) or is_protected(t[0]):
            flush()
            continue
        # "João Silva e Maria Souza": o "e" seguido de prenome separa duas pessoas
        if t[2].lower() == "e" and cur and n + 1 < len(tokens) and _is_first_name(tokens[n + 1][2]):
            flush()
            continue
        cur.append(t)
    flush()
    return segs


@dataclass
class Span:
    start: int
    end: int
    cat: str
    text: str
    priority: int = 0
    alias: str = None
    weak: bool = False
    mag: bool = False


@dataclass
class Registry:
    """Mapa global dado → marcador, consistente entre documentos."""
    by_key: dict = field(default_factory=dict)       # (cat, key) -> placeholder
    counters: dict = field(default_factory=dict)
    info: dict = field(default_factory=dict)          # placeholder -> {cat, examples:set, count}
    name_tokens: list = field(default_factory=list)   # (set(tokens), placeholder)

    def key_for(self, cat, text):
        if cat in ("CPF", "CNPJ", "TELEFONE", "CEP", "PROCESSO", "RG", "OAB", "CONTA", "DOCUMENTO", "MATRICULA"):
            return digits(text) or norm_key(text)
        return norm_key(text)

    def placeholder(self, cat, text, alias=None):
        key = (cat, self.key_for(cat, text))
        if key in self.by_key:
            return self.by_key[key]
        ph = None
        if cat == "PESSOA":
            toks = {t for t in norm_key(text).split() if t not in CONNECTORS}
            for other, oph in self.name_tokens:
                if len(toks) >= 2 and (toks <= other or other <= toks):
                    ph = oph
                    break
            if ph is None and len(toks) == 1:
                # "Sra. Santos": liga ao único nome completo que tem esse sobrenome
                cands = {oph for other, oph in self.name_tokens if toks <= other}
                if len(cands) == 1:
                    ph = cands.pop()
            if ph is None:
                self.name_tokens.append((toks, None))
        if ph is None:
            if alias:
                ph = "[" + re.sub(r"[^\w]+", "_", strip_accents(alias).upper()).strip("_") + "]"
            else:
                self.counters[cat] = self.counters.get(cat, 0) + 1
                ph = f"[{cat}_{self.counters[cat]}]"
            if cat == "PESSOA" and self.name_tokens and self.name_tokens[-1][1] is None:
                self.name_tokens[-1] = (self.name_tokens[-1][0], ph)
        self.by_key[key] = ph
        return ph


# Cache da detecção por documento, só na memória do processo: evita reprocessar textos
# grandes a cada ajuste na tela. É esvaziado no "Zerar tudo" e ao encerrar o programa.
_DETECT_CACHE = OrderedDict()
_CACHE_MAX = 64


def clear_cache():
    _DETECT_CACHE.clear()


def detect(text: str, enabled: dict, custom_terms):
    if len(text) < 20_000:
        return _detect(text, enabled, custom_terms)
    key = (hashlib.sha256(text.encode("utf-8", "surrogatepass")).digest(),
           tuple(sorted(enabled.items())), tuple(custom_terms))
    hit = _DETECT_CACHE.get(key)
    if hit is None:
        hit = _detect(text, enabled, custom_terms)
        _DETECT_CACHE[key] = hit
        while len(_DETECT_CACHE) > _CACHE_MAX:
            _DETECT_CACHE.popitem(last=False)
    else:
        _DETECT_CACHE.move_to_end(key)
    return list(hit)


def _detect(text: str, enabled: dict, custom_terms):
    spans = []

    for term, alias in custom_terms:
        for m in re.finditer(r"(?<!\w)" + _flex(term) + r"(?!\w)", text, re.I):
            spans.append(Span(m.start(), m.end(), "TERMO", m.group(), 100, alias))

    for cat, rx, grp, check in RX:
        if not enabled.get(cat, True):
            continue
        for m in rx.finditer(text):
            s, e = m.span(grp)
            val = m.group(grp)
            if not val or not val.strip():
                continue
            if check and not check(val):
                continue
            if cat == "ENDERECO":        # estende até o CEP ou "Cidade (UF)", quando vierem em seguida
                t = _ADDR_TAIL.match(text, e)
                if t:
                    e, val = t.end(), text[s:t.end()]
            spans.append(Span(s, e, cat, val, 50))

    if enabled.get("EMPRESA", True):
        for m in _COMPANY.finditer(text):
            s, e = m.span(1)
            words = [w for w in re.findall(r"[\wÀ-ÿ]+", m.group(1)) if norm_key(w) not in STOP]
            if words:
                spans.append(Span(s, e, "EMPRESA", m.group(1), 40))

    if enabled.get("PESSOA", True):
        spans_p = [m.span() for m in _PLACES_RE.finditer(text)]      # já em ordem, sem sobreposição
        protected = ([a for a, _ in spans_p], [b for _, b in spans_p])
        for rx in (_TITLE_SEQ, _CAPS_SEQ):
            for m in rx.finditer(text):
                for s, e, strong in _name_segments(text, m.start(), m.end(), protected):
                    spans.append(Span(s, e, "PESSOA", text[s:e], 30, weak=not strong, mag=_is_magistrate(text, s, e)))
        for m in _HONORIFIC.finditer(text):
            s, e = m.span(1)
            if not _is_stop(text[s:e].split()[0]):
                spans.append(Span(s, e, "PESSOA", text[s:e], 35, mag=_is_magistrate(text, s, e)))
    # termo manual dentro de um nome detectado ("Ana Clara" em "Ana Clara Ribeiro"): cobre o nome inteiro
    for t in [x for x in spans if x.cat == "TERMO"]:
        for o in spans:
            if o.cat in ("PESSOA", "EMPRESA") and o.start <= t.start and t.end <= o.end:
                t.start, t.end, t.text = o.start, o.end, o.text
                break
    return spans


def _flex(term: str) -> str:
    """Regex tolerante a espaços múltiplos e quebras de linha no termo."""
    parts = [re.escape(p) for p in term.split()]
    return r"\s+".join(parts)


def resolve(spans):
    """Remove sobreposições: maior prioridade, depois maior extensão."""
    spans = sorted(spans, key=lambda s: (-s.priority, -(s.end - s.start), s.start))
    starts, ends, out = [], [], []          # intervalos aceitos, ordenados por início
    for sp in spans:
        if sp.end <= sp.start:
            continue
        i = bisect.bisect_left(starts, sp.start)
        if (i > 0 and ends[i - 1] > sp.start) or (i < len(starts) and starts[i] < sp.end):
            continue
        starts.insert(i, sp.start)
        ends.insert(i, sp.end)
        out.append(sp)
    out.sort(key=lambda s: s.start)
    return out


def parse_custom_terms(raw: str):
    out = []
    for line in (raw or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if "=" in line:
            t, a = line.split("=", 1)
            t, a = t.strip(), a.strip()
        else:
            t, a = line, None
        if len(t) >= 2:
            out.append((t, a or None))
    out.sort(key=lambda x: -len(x[0]))
    return out


def _name_toks(text):
    return {t for t in norm_key(text).split() if t not in CONNECTORS}


def anonymize_docs(docs, enabled=None, custom_raw="", ignored=(), included=()):
    """docs: lista de textos. Retorna (textos anonimizados, entidades, mapa).

    ignored: chaves que NÃO devem ser anonimizadas.
    included: possíveis nomes (sem prenome do IBGE) que o usuário mandou anonimizar.
    """
    enabled = {**DEFAULT_ON, **(enabled or {})}
    strict = enabled.get("NOMES_IBGE", True) and bool(FIRST_NAMES)
    ignored = {norm_key(x) for x in ignored}
    included = {norm_key(x) for x in included}
    custom = parse_custom_terms(custom_raw)
    aliases = {norm_key(t): a for t, a in custom}
    reg = Registry()

    # 1ª passada: detectar
    raw = [detect(t, enabled, custom) for t in docs]
    # magistrados (ministros, desembargadores, juízes): ficam no texto, só aparecem na lista
    mags = {}                 # chave -> texto
    mag_toks = []
    if enabled.get("MAGISTRADOS", True):
        for sp in raw:
            for s in sp:
                if s.cat == "PESSOA" and s.mag:
                    mags.setdefault(norm_key(s.text), re.sub(r"\s+", " ", s.text))
        mag_toks = [_name_toks(t) for t in mags]

    inc_toks = [_name_toks(k) for k in included]

    def is_mag(s):
        k = norm_key(s.text)
        toks = _name_toks(s.text)
        # o usuário mandou anonimizar este magistrado: vale também para pedaços do mesmo nome
        if k in included or any(toks <= o for o in inc_toks):
            return False
        if k in mags:
            return True
        # mesmo magistrado citado com menos sobrenomes ("Cármen Lúcia" depois de "Cármen Lúcia Antunes Rocha").
        # O contrário não vale: "Ana Lima Souza" pode ser uma parte, e não a juíza "Ana Lima".
        if len(toks) >= 2 and any(toks <= o for o in mag_toks):
            mags[k] = re.sub(r"\s+", " ", s.text)
            return True
        return False

    mag_count = {}
    strong_toks = [_name_toks(s.text) for sp in raw for s in sp
                   if s.cat == "PESSOA" and not s.weak and not (mags and is_mag(s))]
    suggestions = {}
    per_doc = []
    for sp in raw:
        keep, weak = [], []
        for s in sp:
            if s.cat == "PESSOA" and mags and is_mag(s):
                # continua na lista como trecho protegido: nada dentro dele é substituído
                keep.append(Span(s.start, s.end, "MAGISTRADO", s.text, 48))
                continue
            if s.cat == "PESSOA" and s.weak and strict:
                k = norm_key(s.text)
                toks = _name_toks(s.text)
                # sobrenomes de alguém já identificado ("Souza Santos") entram direto
                if not any(toks <= o for o in strong_toks) and k not in included:
                    weak.append(s)
                    continue
            keep.append(s)
        done = resolve(keep)
        per_doc.append(done)
        starts = [x.start for x in done]
        for s in weak:      # possível nome dentro de um endereço, empresa etc. já tratado não vira sugestão
            i = bisect.bisect_right(starts, s.start) - 1
            if (i >= 0 and done[i].end > s.start) or (i + 1 < len(done) and done[i + 1].start < s.end):
                continue
            suggestions.setdefault(norm_key(s.text), re.sub(r"\s+", " ", s.text))

    found_names = {}
    for sp in per_doc:
        for s in sp:
            if s.cat in ("PESSOA", "EMPRESA"):
                found_names.setdefault(norm_key(s.text), (s.cat, re.sub(r"\s+", " ", s.text)))
    for k in found_names:
        suggestions.pop(k, None)

    # registra antes os nomes completos, na ordem em que aparecem (numeração estável
    # e para ligar menções parciais ao nome certo)
    for sp in per_doc:
        for s in sp:
            k = norm_key(s.text)
            if s.cat == "PESSOA" and k not in ignored and len(_name_toks(s.text)) >= 2:
                reg.placeholder("PESSOA", s.text)

    # 2ª passada: nomes encontrados em qualquer documento são buscados em todos
    # (pega ocorrências em início de frase, em outra caixa etc.)
    extra = [(v[1], v[0]) for k, v in found_names.items() if k not in ignored]
    extra.sort(key=lambda x: -len(x[0]))

    extra_cat = {norm_key(name): cat for name, cat in extra}
    extra_rx = [re.compile(r"(?<!\w)(?:" + "|".join(_flex(n) for n, _ in extra[i:i + 400]) + r")(?!\w)", re.I)
                for i in range(0, len(extra), 400)]

    # prenome sozinho ("Maria disse…") quando só uma pessoa identificada tem esse prenome
    single = set()
    if enabled.get("PESSOA", True):
        for toks, ph in reg.name_tokens:
            for tok in toks:
                if len(tok) >= 3 and _is_first_name(tok) and tok not in ignored \
                        and sum(1 for o, _ in reg.name_tokens if tok in o) == 1:
                    single.add(tok)
    word_rx = re.compile(r"(?<![\w])[A-ZÀ-Þ][\wÀ-ÿ]+(?![\w])")

    results = []
    entities = {}
    for t, sp in zip(docs, per_doc):
        more = []
        for rx in extra_rx:
            for m in rx.finditer(t):
                cat = extra_cat.get(norm_key(m.group()))
                if cat:
                    more.append(Span(m.start(), m.end(), cat, m.group(), 45))
        if single:
            for m in word_rx.finditer(t):
                w = m.group()
                if (w[1:].islower() or w.isupper()) and strip_accents(w).casefold() in single:
                    more.append(Span(m.start(), m.end(), "PESSOA", w, 25))
        spans = resolve(sp + more)
        out, pos = [], 0
        for s in spans:
            k = norm_key(s.text)
            if s.cat == "MAGISTRADO":
                mag_count[k] = mag_count.get(k, 0) + 1
                mags.setdefault(k, re.sub(r"\s+", " ", s.text))
                continue
            if k in ignored:
                continue
            alias = (s.alias or aliases.get(k)) if s.cat == "TERMO" else None
            ph = reg.placeholder(s.cat, s.text, alias)
            out.append(t[pos:s.start])
            out.append(ph)
            pos = s.end
            ent = entities.setdefault(k, {"key": k, "cat": s.cat, "label": CATEGORIES.get(s.cat, s.cat),
                                         "placeholder": ph, "text": re.sub(r"\s+", " ", s.text), "count": 0})
            ent["count"] += 1
        out.append(t[pos:])
        results.append("".join(out))

    # entidades ignoradas continuam listadas para poder reativar
    for k in ignored:
        if k not in entities and k in found_names:
            cat, txt = found_names[k]
            entities[k] = {"key": k, "cat": cat, "label": CATEGORIES[cat], "placeholder": "",
                           "text": txt, "count": 0}
    for k, ent in entities.items():
        ent["ignored"] = k in ignored
        ent["suggested"] = k in included
    for k, n in mag_count.items():
        if k not in entities:
            entities[k] = {"key": k, "cat": "PESSOA", "label": "Magistrados (mantidos no texto, sem anonimizar)",
                           "placeholder": "", "text": mags[k], "count": n, "ignored": True, "suggested": True,
                           "magistrado": True}
    for k, txt in suggestions.items():
        if k not in entities:
            entities[k] = {"key": k, "cat": "PESSOA", "label": "Possíveis nomes (fora das listas do IBGE)",
                           "placeholder": "", "text": txt, "count": 0, "ignored": True, "suggested": True}

    mapping = {}
    for e in entities.values():      # para restaurar, usa a forma mais completa do dado
        if e["placeholder"] and len(e["text"]) > len(mapping.get(e["placeholder"], "")):
            mapping[e["placeholder"]] = e["text"]
    order = list(CATEGORIES)
    ents = sorted(entities.values(), key=lambda e: (order.index(e["cat"]), e.get("suggested") and e["ignored"], not e.get("magistrado", False),
                                                    e["placeholder"] or "~", e["text"]))
    return results, ents, mapping
