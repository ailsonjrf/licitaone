"""Corretor de texto para os dados do PNCP.

O PNCP entrega textos com quatro tipos de defeito, todos vindos dos sistemas de origem:

  1. Codificação trocada (UTF-8 lido como Latin-1): "FUNDAÃ‡ÃƒO"  -> "FUNDAÇÃO"
  2. Letras acentuadas apagadas:                    "ILUMINAO"    -> "ILUMINAÇÃO"
  3. Letra acentuada trocada por "?" ou "�":       "Á?GUA"        -> "ÁGUA"
  4. Texto inteiro sem acento:                      "FUNDACAO"     -> "FUNDAÇÃO"
  (+ erros de digitação claros:                     "CONTTRATACAO" -> "CONTRATAÇÃO")

O vocabulário é aprendido dos próprios dados: as palavras escritas corretamente (com
acento) nos milhares de licitações do banco. Só corrigimos quando há evidência forte;
palavras que existem com e sem acento ("SECRETARIA"/"SECRETÁRIA", "PARA"/"PARÁ") são
decididas pela palavra anterior ("DO PARA" -> "DO PARÁ"). O texto original continua
guardado no JSON bruto de cada contratação.
"""
import itertools
import json
import re
import unicodedata
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path

ARQ_VOCAB = Path(__file__).resolve().parent / "dados" / "vocabulario.json"
ARQ_DICIONARIO = Path(__file__).resolve().parent / "dados" / "dicionario_pt.txt"  # opcional, uma palavra por linha
PALAVRA = re.compile(r"[^\W\d_]+(?:[?�][^\W\d_]*)*|[?�][^\W\d_]+", re.UNICODE)
TEM_ACENTO = re.compile(r"[À-ÿ]")
MOJIBAKE = re.compile(r"[ÃÂ][\x80-\xbfŒœŠšŸŽžƒˆ˜–—‘-„†-•…‰‹›€™]")

MIN_FREQ = 3        # a forma correta precisa aparecer pelo menos isso
PREDOMINIO = 10     # forma acentuada 10x mais comum que a sem acento => a sem acento é erro
DOMINANCIA = 20     # no desempate pela palavra anterior, o par correto precisa ser 20x mais comum


def sem_acento(t):
    return "".join(c for c in unicodedata.normalize("NFD", t) if unicodedata.category(c) != "Mn")


# ---------------------------------------------------------------- 1. codificação
PERDIDO = re.compile(r"Ã(?=[B-DF-HJ-NP-RT-Zb-df-hj-np-rt-z])")  # "POLÃCIA": o 2º byte de "Í" se perdeu


def corrigir_codificacao(t):
    """Desfaz UTF-8 lido como cp1252/Latin-1. Bytes que se perderam viram '?' (o vocabulário completa)."""
    if not t:
        return t
    t = re.sub(r"([À-ÿ])[?�]+", r"\1", t)          # "Á?GUA" -> "ÁGUA"
    if not MOJIBAKE.search(t) and not PERDIDO.search(t):
        return t                                         # "FUNDAÇÃO" correto não é tocado
    try:
        return t.encode("cp1252").decode("utf-8")
    except UnicodeError:
        pass
    # Conserta par a par; o que não der vira '?' para a etapa do vocabulário completar.
    def troca(m):
        try:
            return m.group(0).encode("cp1252").decode("utf-8")
        except UnicodeError:
            return "?"
    t = MOJIBAKE.sub(troca, t)
    return PERDIDO.sub("?", t)


# ---------------------------------------------------------------- vocabulário
class Vocabulario:
    def __init__(self, freq=None, bigramas=None, total=None, protegidas=None):
        self.freq = Counter(freq or {})            # palavra (minúscula) -> contagem, só em textos acentuados
        self.bigramas = Counter(bigramas or {})    # "anterior palavra" -> contagem
        self.total = Counter(total or {})          # palavra -> contagem em TODOS os textos
        self.protegidas = set(protegidas or ())    # palavras de nomes de municípios (sem acento): nunca "corrigir digitação"
        # Dicionário de português (palavras sem acento, minúsculas). Sem ele, a correção de erros de
        # digitação fica desligada: só um dicionário distingue "CONCERTO" (palavra) de "SECREATRIA" (erro).
        self.dicionario = set()
        if ARQ_DICIONARIO.exists():
            self.dicionario = {sem_acento(l.strip().lower()) for l in
                               ARQ_DICIONARIO.read_text(encoding="utf-8").splitlines() if l.strip()}
        self._indexar()

    def _indexar(self):
        # variante "quebrada" -> {palavra correta: freq}
        self.variantes = defaultdict(Counter)
        self.por_esqueleto = defaultdict(Counter)  # forma sem acento -> palavras
        for w, n in self.freq.items():
            if n < MIN_FREQ or not TEM_ACENTO.search(w):
                continue
            base = sem_acento(w)
            self.por_esqueleto[base][w] += n
            pos = [i for i, c in enumerate(w) if c != sem_acento(c) or not c.isascii()]
            if len(pos) > 4:
                continue
            # Cada letra acentuada pode ter: perdido o acento, sumido, ou virado '?'.
            opcoes = [(sem_acento(w[i]), "", "?") for i in pos]
            for combo in itertools.product(*opcoes):
                v, ult = [], 0
                for i, rep in zip(pos, combo):
                    v.append(w[ult:i]); v.append(rep); ult = i + 1
                v.append(w[ult:])
                var = "".join(v)
                if var != w and len(var) >= 2:
                    self.variantes[var][w] += n

    @classmethod
    def construir(cls, textos, municipios=()):
        """Aprende com textos que usam acentuação (sinal de que o autor escreve corretamente).
        `municipios`: nomes oficiais (vêm corretos do PNCP/IBGE) — protegidos contra troca."""
        freq, big, total = Counter(), Counter(), Counter()
        for t in textos:
            if not t:
                continue
            t = corrigir_codificacao(t)
            palavras = [m.group(0).lower() for m in PALAVRA.finditer(t)]
            total.update(palavras)
            if not TEM_ACENTO.search(t) or "?" in t or "�" in t:
                continue
            freq.update(palavras)
            big.update(f"{a} {b}" for a, b in zip(palavras, palavras[1:]))
        protegidas = {sem_acento(p).lower() for m in municipios if m for p in PALAVRA.findall(m)}
        return cls(freq, big, total, protegidas)

    def salvar(self):
        ARQ_VOCAB.parent.mkdir(parents=True, exist_ok=True)
        dados = {"freq": {w: n for w, n in self.freq.items() if n >= 2},
                 "bigramas": {b: n for b, n in self.bigramas.items() if n >= 2},
                 "total": dict(self.total), "protegidas": sorted(self.protegidas)}
        ARQ_VOCAB.write_text(json.dumps(dados, ensure_ascii=False), encoding="utf-8")

    @classmethod
    def carregar(cls):
        if not ARQ_VOCAB.exists():
            return cls()
        d = json.loads(ARQ_VOCAB.read_text(encoding="utf-8"))
        return cls(d["freq"], d["bigramas"], d.get("total"), d.get("protegidas"))

    # ------------------------------------------------------------ decisão por palavra
    def melhor(self, p, anterior=None):
        """Forma correta de uma palavra (minúscula) ou None se não houver evidência suficiente."""
        if len(p) <= 2:
            return None  # siglas e palavras curtas ("PR", "AT", "E") nunca são mexidas
        cands = Counter()
        for w, n in self.variantes.get(p, {}).items():
            if len(w) > len(p.replace("?", "")) + p.count("?"):
                # A forma recebida perdeu letras ("ILUMINAO"). Só recompõe se ela NUNCA aparece
                # em texto bem escrito ("CAMINHO", "PREGO", "IMPRESSO" são palavras reais),
                # se é rara no banco todo ("RIBEIRO" é sobrenome comum) e tem tamanho razoável.
                if self.dicionario:
                    real = self.eh_palavra(p, usar_corpus=False)        # "caminho", "prego": palavras do dicionário
                else:
                    real = self.freq.get(p, 0) or self.freq.get(p + "s", 0) or self.freq.get(p + "es", 0)
                if len(p) < 5 or real or self.total.get(p, 0) * 10 > n:
                    continue
            cands[w] = n
        if (not cands and self.dicionario and len(p) >= 8 and p.isascii() and not self.eh_palavra(p)
                and self.total.get(p, 0) <= 6 and p not in self.protegidas):
            cands = self._digitacao(p)
        if not cands:
            return None
        w, n = cands.most_common(1)[0]
        if len(cands) > 1 and cands.most_common(2)[1][1] * 3 > n:
            return None  # ambíguo entre duas correções parecidas
        propria = self.freq.get(p, 0)
        if propria and n < propria * PREDOMINIO:
            # A forma recebida também é uma palavra válida (ex.: "para", "secretaria", "esta").
            # Só troca se o contexto (palavra anterior) apontar claramente para a outra.
            if not anterior:
                return None
            b_cand = self.bigramas.get(f"{anterior} {w}", 0)
            b_prop = self.bigramas.get(f"{anterior} {p}", 0)
            if b_cand >= MIN_FREQ and b_cand > b_prop * DOMINANCIA:
                return w
            return None
        return w

    def eh_palavra(self, p, usar_corpus=True):
        """A palavra existe em português? O dicionário guarda formas-base ("destilado", "retirar"),
        então testamos também as formas desflexionadas: plural, feminino e formas verbais."""
        p = sem_acento(p.lower())
        if p in self.dicionario or (usar_corpus and self.freq.get(p, 0) >= 2):
            return True
        formas = {p}
        for fim, troca in (("oes", "ao"), ("aes", "ao"), ("ais", "al"), ("eis", "el"), ("is", "il"), ("es", ""), ("s", "")):
            if p.endswith(fim):
                formas.add(p[: -len(fim)] + troca)
        for f in list(formas):
            if f.endswith("a"):
                formas |= {f[:-1] + "o", f + "r"}                          # destilada->destilado, contrata->contratar
            for fim, bases in (("ando", ("ar", "a")), ("endo", ("er",)), ("indo", ("ir",)), ("ado", ("ar", "ada", "a")),
                               ("ada", ("ar", "ado", "a")), ("ido", ("er", "ir", "ida")), ("ida", ("er", "ir", "ido")),
                               ("amento", ("ar", "a")), ("imento", ("er", "ir")), ("ora", ("or",)), ("eira", ("eiro",)), ("ou", ("ar",)),
                               ("am", ("ar",)), ("em", ("er", "ir")), ("ar", ("a", "o")), ("er", ("e", "o")), ("ir", ("e", "o"))):
                if f.endswith(fim) and len(f) > len(fim) + 2:
                    formas |= {f[: -len(fim)] + b for b in bases}
        return any(f in self.dicionario for f in formas)

    def _digitacao(self, p):
        """Erro de digitação de 1 letra (sobra, falta, troca, inversão) em palavra longa e rara.

        Conservador de propósito: não mexe nas 2 primeiras letras (evita "MARACAJU"->"ARACAJU"),
        não troca singular por plural ("BRINQUEDO"/"BRINQUEDOS" são ambos válidos) e exige que a
        palavra correta seja muito mais comum que a recebida.
        """
        letras = "abcdefghijklmnopqrstuvwxyz"
        div = [(p[:i], p[i:]) for i in range(2, len(p) + 1)]
        edicoes = {a + b[1:] for a, b in div if b}
        edicoes |= {a + b[1] + b[0] + b[2:] for a, b in div if len(b) > 1}
        edicoes |= {a + c + b[1:] for a, b in div if b for c in letras}
        edicoes |= {a + c + b for a, b in div for c in letras}
        minimo = max(50, self.total.get(p, 0) * 100)
        achados = Counter()
        for e in edicoes:
            if e == p or e.rstrip("s") == p.rstrip("s"):
                continue
            for w, n in self.por_esqueleto.get(e, {}).items():
                achados[w] += n
            if self.freq.get(e, 0) and not TEM_ACENTO.search(e):
                achados[e] += self.freq[e]
        return Counter({w: n for w, n in achados.items() if n >= minimo})


_vocab = None


def vocab():
    global _vocab
    if _vocab is None:
        _vocab = Vocabulario.carregar()
        _corrigir_palavra.cache_clear()
    return _vocab


def recarregar(v=None):
    global _vocab
    _vocab = v or Vocabulario.carregar()
    _corrigir_palavra.cache_clear()


def _no_mesmo_caso(modelo, w):
    if modelo.isupper():
        return w.upper()
    if modelo[:1].isupper():
        return w[:1].upper() + w[1:]
    return w


@lru_cache(maxsize=200_000)
def _corrigir_palavra(p, anterior):
    return vocab().melhor(p.lower().replace("�", "?"), anterior)


def corrigir(t):
    """Devolve o texto corrigido (ou o próprio texto, se não houver o que corrigir)."""
    if not t or not isinstance(t, str):
        return t
    t = corrigir_codificacao(t)
    saida, ult, anterior = [], 0, None
    for m in PALAVRA.finditer(t):
        p = m.group(0)
        w = _corrigir_palavra(p, anterior)
        saida.append(t[ult:m.start()])
        saida.append(_no_mesmo_caso(p, w) if w else p)
        anterior = (w or p).lower()
        ult = m.end()
    saida.append(t[ult:])
    return "".join(saida)


def titulo_arquivo(t):
    """Nome de arquivo legível: corrige as palavras e troca '_' por espaço."""
    if not t:
        return t
    base, ext = (t.rsplit(".", 1) + [""])[:2] if re.search(r"\.\w{2,4}$", t) else (t, "")
    base = re.sub(r"\s+", " ", base.replace("_", " ")).strip()
    return corrigir(base) + (f".{ext}" if ext else "")


# ---------------- caixa de frase (exibição) ----------------
UFS_SIGLAS = {"AC", "AL", "AM", "AP", "BA", "CE", "DF", "ES", "GO", "MA", "MG", "MS", "MT", "PA", "PB", "PE",
              "PI", "PR", "RJ", "RN", "RO", "RR", "RS", "SC", "SE", "SP", "TO"}
ROMANOS = re.compile(r"^(?=[IVXLC]+$)C{0,3}(XC|XL|L?X{0,3})(IX|IV|V?I{0,3})$")
VOGAL = re.compile(r"[AEIOUÁÉÍÓÚÂÊÔÃÕÀ]", re.I)
INICIO_FRASE = re.compile(r"(^|[.!?:;]\s+|\(\s*|\[\s*|-\s+)$")

def em_caixa_alta(t, limite=0.7):
    letras = [c for c in t if c.isalpha()]
    return len(letras) >= 12 and sum(c.isupper() for c in letras) >= limite * len(letras)

_caixa = {}   # palavra minúscula (com acento) -> (minúscula, Inicial, MAIÚSCULA) vistas em textos de caixa normal

def aprender_caixa(textos):
    """Aprende, dos textos que NÃO vêm em caixa alta, como cada palavra costuma ser escrita
    (ex.: "uso" minúsculo, "Paracatu" com inicial, "SAAE" em maiúsculas)."""
    cont = {}
    for t in textos:
        if not t or em_caixa_alta(t, 0.5):
            continue
        letras = [c for c in t if c.isalpha()]
        if sum(c.isupper() for c in letras) < 0.02 * len(letras):
            continue                                  # texto todo minúsculo também não ensina caixa
        for m in PALAVRA.finditer(t):
            p = m.group(0)
            if len(p) < 2 or INICIO_FRASE.search(t[:m.start()]):
                continue                              # início de frase sempre tem maiúscula: não conta
            k = p.lower()                             # com acento: "Pará" (estado) não é "para"
            c = cont.setdefault(k, [0, 0, 0])
            c[2 if p.isupper() else 1 if p[:1].isupper() else 0] += 1
    _caixa.clear(); _caixa.update(cont)
    caixa_frase.cache_clear(); caixa_nome.cache_clear()

def _caixa_aprendida(p):
    c = _caixa.get(p.lower())
    if not c or sum(c) < 3:
        return None
    i = max(range(3), key=lambda k: c[k])
    if c[i] < 0.7 * sum(c):
        return None
    return (p.lower(), p[:1] + p[1:].lower(), p)[i]

@lru_cache(maxsize=20_000)
def caixa_frase(t):
    """Texto TODO EM MAIÚSCULAS vira frase normal só para exibição: palavra do dicionário vai para
    minúscula, sigla (curta, sem vogal, UF, numeral romano) fica em maiúscula e nome próprio
    (palavra longa fora do dicionário) fica com inicial maiúscula. Texto em caixa normal não muda."""
    if not t or not isinstance(t, str) or not em_caixa_alta(t):
        return t
    v = vocab()
    saida, ult = [], 0
    for m in PALAVRA.finditer(t):
        p = m.group(0)
        antes = t[ult:m.start()]
        saida.append(antes)
        aprendida = _caixa_aprendida(p)
        if p in UFS_SIGLAS or ROMANOS.match(p) or not VOGAL.search(p):
            w = p
        elif aprendida:
            w = aprendida
        elif len(p) <= 2 or v.eh_palavra(p, usar_corpus=False):
            w = p.lower()
        elif len(p) <= 4:
            w = p                                   # SEMED, UBS, CRAS: sigla
        else:
            w = p[:1] + p[1:].lower()               # nome próprio: Joaquim, Funasa
        inicio = INICIO_FRASE.search("".join(saida))
        if inicio and w.islower():
            w = w[:1].upper() + w[1:]
        saida.append(w)
        ult = m.end()
    saida.append(t[ult:])
    return "".join(saida)

MINUSCULAS_NOME = {"de", "da", "do", "das", "dos", "e", "em", "na", "no", "nas", "nos", "para", "a", "o", "as", "os", "por", "com"}

@lru_cache(maxsize=20_000)
def caixa_nome(t):
    """Nome de órgão TODO EM MAIÚSCULAS vira nome próprio: "COMANDO DA AERONAUTICA" -> "Comando da Aeronáutica".
    Preposições em minúscula, siglas mantidas. Texto em caixa normal não muda."""
    if not t or not isinstance(t, str) or not em_caixa_alta(t, 0.8):
        return t
    saida, ult = [], 0
    for m in PALAVRA.finditer(t):
        p = m.group(0)
        saida.append(t[ult:m.start()])
        aprendida = _caixa_aprendida(p)
        if p.lower() in MINUSCULAS_NOME and saida != [""]:
            w = p.lower()
        elif p in UFS_SIGLAS or ROMANOS.match(p) or not VOGAL.search(p) or aprendida == p or (not aprendida and len(p) <= 6 and not vocab().eh_palavra(p, usar_corpus=False)):
            w = p
        else:
            w = p[:1] + p[1:].lower()
        saida.append(w)
        ult = m.end()
    saida.append(t[ult:])
    return "".join(saida)
