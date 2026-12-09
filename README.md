# Contexto de Voto

Ferramenta para reunir os documentos de um processo e gerar um contexto limpo e anonimizado para colar
numa LLM. Os arquivos são processados no próprio computador: nada é enviado a servidor nenhum.

## Duas formas de usar

**Versão web** — <https://paulodavi.github.io/contexto-voto/>. Site estático: o mesmo motor em Python roda
dentro do navegador (WebAssembly, via [Pyodide](https://pyodide.org)). Não precisa instalar nada. Na primeira
visita baixa ~36 MB (fica em cache). Limitações: não faz OCR de páginas digitalizadas, não lê `.doc`/`.rtf`
(salve como `.docx` ou PDF) e é mais lenta em PDFs grandes.

**Versão instalada** — completa (OCR, `.doc`/`.rtf`, vários núcleos). Precisa de Python 3:

```bash
./iniciar.sh
```

Abre `http://127.0.0.1:8765` no navegador. Para encerrar, `Ctrl+C` no terminal.

A página é a mesma nas duas; ela usa o servidor local quando ele existe e, senão, o motor do navegador.

## Passo a passo

1. Arraste os arquivos (PDF, DOCX, DOC, ODT, RTF, TXT, HTML), use **+ Colar texto** ou simplesmente Ctrl+V na página.
2. Dê nome e, se quiser, descrição a cada documento; reordene com ↑ ↓.
3. Revise os avisos de cada documento e a lista **Dados encontrados** (desmarque falsos positivos).
4. Acrescente em **Termos extras** nomes que o detector não pegou (`Nome = RÓTULO` para escolher o marcador).
5. Opcional: escreva o **Pedido para a LLM** (vai no fim do contexto).
6. **Copiar contexto**. Depois, em **Restaurar dados na resposta**, cole a resposta da LLM para trocar os marcadores pelos nomes reais.
7. **Zerar tudo** para começar outro processo.

## Privacidade

- **Versão web**: o site só entrega os arquivos do programa (HTML, JS, Python, listas de nomes). Os documentos
  são lidos e processados dentro da aba, por um *worker* que tem o acesso à rede desligado assim que termina
  de carregar; a página só aceita conexões com a própria origem (CSP) e não usa cookies nem armazenamento.
  Tudo vem do próprio site, sem CDN nem serviço de terceiros.
- **Versão instalada**: o servidor escuta só em `127.0.0.1` e recusa outros hosts; a página não carrega nada de fora (CSP `default-src 'self'`).
- Nada é gravado: arquivos são processados em memória e o estado vive só na aba aberta. Fechar ou recarregar a aba apaga tudo.
- Exceção: `.doc`/`.rtf` são convertidos pelo LibreOffice numa pasta temporária apagada logo em seguida.
- Para não reprocessar textos grandes a cada ajuste na tela, o servidor mantém na memória (nunca em disco) o
  resultado da detecção dos documentos abertos. **Zerar tudo** ou encerrar o programa apaga esse cache.

## O que a limpeza remove

**PDF** (cada trecho de texto é conferido contra a página renderizada):
texto invisível (modo de renderização 3 ou transparente), texto da cor do fundo (branco no branco, cinza-claro),
texto coberto por retângulos ou por imagens desenhadas por cima, fonte menor que 4 pt, texto comprimido,
texto fora da página, texto em direção diferente da leitura da página (carimbos de assinatura na margem;
páginas inteiras "deitadas" são mantidas), cabeçalhos/rodapés repetidos em todas as páginas.
Camada de OCR invisível sobre página digitalizada é mantida. Páginas só com imagem passam por OCR se o
`tesseract` estiver instalado (instale o idioma `por` para acentos corretos).

**DOCX/ODT/RTF/DOC**: texto oculto (inclusive por estilo), cor igual ao fundo/sombreamento, fonte minúscula,
texto excluído em controle de alterações. Notas de rodapé do DOCX entram no fim do documento.

**HTML**: scripts, estilos e elementos ocultos por CSS (inline ou por classe/id em `<style>`).

**Todos**: caracteres invisíveis (zero-width, controles bidi, "tag characters" usados para esconder
instruções), letras disfarçadas (cirílico no meio de palavras), links/URLs. Trechos com cara de instrução para
IA ("ignore as instruções anteriores", "nota para a IA"…) são **sinalizados** como aviso, não removidos.

## Anonimização

Regex para CPF e CNPJ (com dígito verificador), RG, CNH/PIS/título/CTPS, OAB, e-mail, telefone, endereço, CEP,
dados bancários, cartão (Luhn), placa, data de nascimento, número CNJ do processo, matrícula, IP, empresas
(Ltda, S/A, ME…) e nomes de pessoas (heurística por sequência de palavras capitalizadas ou em caixa alta,
excluindo termos jurídicos e lugares comuns). O mesmo dado recebe o mesmo marcador em todos os documentos.

Nomes usam duas listas do IBGE guardadas em `docs/py/data/` (o programa não consulta nada online):

- `nomes_ibge.txt`: ~138 mil prenomes — Censo 2022 (API `servicodados.ibge.gov.br/api/v3/nomes/2022`) mais as
  grafias variantes do Censo 2010 (dataset [genero-nomes do Brasil.io](https://brasil.io/dataset/genero-nomes/),
  CC BY-SA 4.0);
- `sobrenomes_ibge.txt`: ~201 mil sobrenomes do Censo 2022 (mesma API).

Uma sequência de palavras capitalizadas vira `[PESSOA_n]` quando começa por um prenome da lista, ou quando é
formada só por sobrenomes comuns ("Souza Santos"). Palavras que são muito mais frequentes como sobrenome do
que como prenome (Duarte, Lima, Silva) contam como sobrenome. "João Silva e Maria Souza" vira duas pessoas;
"Costa e Silva" continua uma. Sobrenomes de uma pessoa já identificada e o prenome sozinho ("Maria"), quando
só uma pessoa tem aquele prenome, recebem o mesmo marcador. Sequências que não batem com as listas aparecem
como **possíveis nomes**, desmarcadas: marque as que forem nomes. A exigência pode ser desligada em
*Tipos de dado*.

**Magistrados não são anonimizados.** Nomes de ministros, desembargadores e juízes citados em jurisprudência
ficam no texto e aparecem na lista em *Magistrados (mantidos no texto)*; marque um deles para anonimizá-lo
mesmo assim, ou desligue a regra em *Tipos de dado*. Um nome é tratado como magistrado quando:

- vem logo depois de um título ("Rel. Min.", "Ministra", "Des.", "Desembargadora Federal", "Juiz de Direito",
  "Relator:") ou logo antes de "– Relator"; ou
- está em `docs/py/data/magistrados.txt` (662 nomes: ministros do STF, STJ e TST, das listas públicas da
  Wikipédia mais os nomes de uso, e os 37 desembargadores em atividade no TJMS, da lista de antiguidade do
  tribunal em dez/2026) **e** aparece em formato de citação (seguido de Turma, Seção, Câmara,
  Plenário, "julgado em", DJe). Só constar da base não basta, porque há ministros com nomes comuns
  (ex.: "Antonio Carlos Ferreira") que poderiam ser de uma parte.

Depois de reconhecido uma vez, o mesmo nome é mantido em todos os documentos. Para incluir desembargadores e
juízes do seu tribunal na base, acrescente uma linha por nome no arquivo (minúsculas, sem acento).

Telefones são reconhecidos com ou sem DDD e com qualquer separador (`67.3318-4700`, `(67) 3318 4700`,
`+55 67 99999-8888`, `3318-4700`, `0800 647 1234`). Endereços vão do logradouro até o CEP ou "Cidade (UF)"
quando vierem em seguida (`Av. Mato Grosso, 4.700. Carandá Bosque. CEP 79031-001. Campo Grande (MS)`).

A detecção de nomes é heurística: **sempre revise a lista e use os termos extras** para o que faltar.

## Formato e ChatGPT

O contexto usa tags no estilo XML (`<documentos>`, `<documento n="1">`, `<titulo>`, `<conteudo>`), formato
recomendado pela OpenAI para separar documentos em contextos longos. Quando há **Pedido**, ele vai no fim,
seguido de um lembrete curto (em contextos longos o modelo segue melhor a instrução que está no final).
Acima de ~100 mil tokens a tela avisa que o texto pode ser grande demais para colar de uma vez.

O tema (claro/escuro/automático) segue o sistema e não é salvo entre sessões.

## Desempenho

Medido com um PDF fictício de 1000 páginas (3,4 milhões de caracteres, 30 páginas digitalizadas), em máquina
de 16 núcleos:

| Etapa | Tempo |
|---|---|
| Leitura e limpeza das 970 páginas com texto | ~9 s |
| OCR das 30 páginas digitalizadas | ~16 s (≈0,5 s por página, em paralelo) |
| Primeira montagem do contexto anonimizado | ~5 s |
| Montagens seguintes (editar nome, desmarcar item…) | ~1 s |

Na versão web (um núcleo só, WebAssembly) as mesmas 1000 páginas com texto levam ~36 s e o motor demora
~6 s para carregar ao abrir a página. O resultado é idêntico ao da versão instalada.

Na versão instalada, PDFs com 40 páginas ou mais são divididos entre vários processos. O OCR usa o `tesseract` com o idioma `por`
(`por.traineddata` em `tessdata/`); sem ele, cai para inglês e perde os acentos.

## Estrutura

- `docs/` — o site (é o que o GitHub Pages publica): `index.html`, `app.js`, `style.css`, `worker.js`;
  `docs/py/` — o motor em Python (extração, limpeza, anonimização, montagem); `docs/pyodide/` — o Pyodide
  0.29.0 com os pacotes `numpy` e `pymupdf`, copiados da distribuição oficial.
- `app.py` — servidor local opcional, que usa o mesmo `docs/py/` com Python nativo.

## Componentes de terceiros

[Pyodide](https://github.com/pyodide/pyodide) (MPL-2.0), [NumPy](https://numpy.org) (BSD-3),
[PyMuPDF](https://github.com/pymupdf/PyMuPDF) (AGPL-3.0), listas de nomes do IBGE e do Brasil.io (CC BY-SA 4.0).
