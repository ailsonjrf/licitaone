"""Catálogo oficial de materiais (CATMAT) do Compras.gov.br: grupos > classes > PDM (tipo de item).

Serve para transformar um TEMA digitado ("informática", "papel", "merenda") na lista de tipos de item que ele
cobre. A API do catálogo não busca por texto, então baixamos o catálogo uma vez (uns 15 mil PDMs, ~40 s) e a busca
é feita aqui, sem acento e tolerante a plural.
"""
import json
import threading
import time
import urllib.error
import urllib.request

import db

BASE = "https://dadosabertos.compras.gov.br/modulo-material"
AGENTE = "LicitaOne/1.0 (catálogo)"
_estado = {"rodando": False, "erro": None, "etapa": "", "pronto_em": None}
_trava = threading.Lock()

_PARADAS = {"de", "da", "do", "das", "dos", "e", "em", "para", "com", "por", "a", "o", "as", "os", "no", "na", "uso",
            "tipo", "material", "materiais"}
# palavras do dia a dia -> palavras que o catálogo usa (qualquer uma serve)
SINONIMOS = {
    "ti": ["informatica"], "tecnologia": ["informatica"], "computador": ["computador", "informatica"],
    "merenda": ["subsistencia"], "alimento": ["subsistencia"], "alimentacao": ["subsistencia"],
    "comida": ["subsistencia"], "mantimento": ["subsistencia"], "remedio": ["medicamento", "droga"], "farmacia": ["medicamento", "droga"], "medicamento": ["medicamento", "droga"],
    "limpeza": ["limpeza", "higiene", "saneante"], "escritorio": ["escritorio", "expediente", "papelaria"],
    "papelaria": ["escritorio", "expediente", "papelaria"], "obra": ["construcao", "hidraulic", "eletric"],
    "obras": ["construcao", "hidraulic", "eletric"], "combustivel": ["combustivel", "gasolina", "diesel", "etanol"],
    "veiculo": ["veiculo", "automotiv"], "carro": ["veiculo", "automotiv"], "moveis": ["mobiliario", "movel"],
    "movel": ["mobiliario", "movel"], "uniforme": ["vestuario", "uniforme"], "roupa": ["vestuario"],
}


def estado():
    return dict(_estado)


def _get(caminho, **params):
    from urllib.parse import urlencode
    url = f"{BASE}/{caminho}?{urlencode(params)}"
    ultimo = None
    for i in range(4):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": AGENTE, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            ultimo = f"HTTP {e.code}"
            if e.code == 429:
                time.sleep(10 * (i + 1))
                continue
            if e.code < 500:
                return None
        except Exception as e:
            ultimo = type(e).__name__
        time.sleep(3)
    raise RuntimeError(f"Compras.gov.br não respondeu ({ultimo}).")


def _paginas(caminho, **params):
    pagina = 1
    while True:
        d = _get(caminho, pagina=pagina, **params)
        if not d or not d.get("resultado"):
            return
        yield from d["resultado"]
        if pagina >= (d.get("totalPaginas") or 1):
            return
        pagina += 1


def pronto(con):
    return con.execute("SELECT count(*) FROM cat_pdm").fetchone()[0] > 1000


def construir(log=print):
    """Baixa grupos, classes e PDMs ativos e grava no banco (substitui o que havia)."""
    con = db.conectar()
    try:
        _estado.update(etapa="grupos")
        grupos = {g["codigoGrupo"]: g["nomeGrupo"] for g in _paginas("1_consultarGrupoMaterial", statusGrupo="true", tamanhoPagina=500)}
        _estado.update(etapa="classes")
        classes = list(_paginas("2_consultarClasseMaterial", statusClasse="true", tamanhoPagina=500))
        _estado.update(etapa="tipos de item")
        pdms = list(_paginas("3_consultarPdmMaterial", statusPdm="true", tamanhoPagina=500))
        sa = db._sem_acento
        con.execute("DELETE FROM cat_grupo"); con.execute("DELETE FROM cat_classe"); con.execute("DELETE FROM cat_pdm")
        con.executemany("INSERT INTO cat_grupo VALUES (?,?,?)", [(c, n, sa(n).lower()) for c, n in grupos.items()])
        con.executemany("INSERT INTO cat_classe VALUES (?,?,?,?)",
                        [(c["codigoClasse"], c["nomeClasse"], sa(c["nomeClasse"]).lower(), c.get("codigoGrupo")) for c in classes])
        con.executemany("INSERT OR REPLACE INTO cat_pdm VALUES (?,?,?,?,?)",
                        [(p["codigoPdm"], p["nomePdm"], sa(p["nomePdm"]).lower(), p.get("codigoClasse"), p.get("codigoGrupo")) for p in pdms])
        con.commit()
        db.gravar_kv(con, "catalogo_em", time.strftime("%Y-%m-%dT%H:%M:%S"))
        log(f"Catálogo: {len(grupos)} grupos, {len(classes)} classes, {len(pdms)} tipos de item")
        _estado.update(etapa="pronto", erro=None, pronto_em=time.strftime("%Y-%m-%dT%H:%M:%S"))
    finally:
        con.close()


def garantir(log=print):
    """Constrói o catálogo em segundo plano, se ainda não existe. Devolve True se já está pronto."""
    con = db.conectar()
    try:
        if pronto(con):
            return True
    finally:
        con.close()
    with _trava:
        if _estado["rodando"]:
            return False
        _estado.update(rodando=True, erro=None, etapa="começando")

    def rodar():
        try:
            construir(log)
        except Exception as e:
            _estado["erro"] = str(e)
            log(f"Catálogo: {e}")
        finally:
            _estado["rodando"] = False
    threading.Thread(target=rodar, daemon=True).start()
    return False


# ---------------------------------------------------------------- interpretar o tema
def _radical(p):
    """Início da palavra (7 letras), para "combustível" achar "combustíveis" e "computador" achar "computadores"."""
    return p[:7]


def _tokens(texto):
    """[(palavra, alternativas)]: cada palavra digitada com os radicais aceitos no catálogo."""
    saida = []
    for p in db._sem_acento(texto or "").lower().replace("-", " ").replace(",", " ").split():
        if p in _PARADAS or len(p) < 2:
            continue
        alt = {_radical(p)}
        for s in SINONIMOS.get(p, []) + SINONIMOS.get(p.rstrip("s"), []):
            alt.add(_radical(s))
        saida.append((p, alt))
    return saida


def _palavras(nome_sa):
    return nome_sa.replace(",", " ").replace("-", " ").replace("/", " ").split()


def _casa(nome_sa, tokens, cabeca=False):
    """Todas as palavras do tema aparecem no nome. Com cabeca=True, a primeira tem de ser a primeira do nome
    ("PAPEL SULFITE" é papel; "MÁQUINA PARA PAPEL" não)."""
    palavras = _palavras(nome_sa)
    if not palavras or not all(any(w.startswith(a) for a in alt for w in palavras) for _, alt in tokens):
        return False
    return not cabeca or any(palavras[0].startswith(a) for a in tokens[0][1])


def _achar(con, tokens):
    """(nivel, cond, args) do primeiro nível do catálogo que casa com todas as palavras, ou None."""
    for cabeca in (True, False):
        grupos = [r["codigo"] for r in con.execute("SELECT codigo, nome_sa FROM cat_grupo") if _casa(r["nome_sa"], tokens, cabeca)]
        if grupos:
            return "grupo", f"grupo IN ({','.join('?' * len(grupos))})", grupos
        classes = [r["codigo"] for r in con.execute("SELECT codigo, nome_sa FROM cat_classe") if _casa(r["nome_sa"], tokens, cabeca)]
        if classes:
            return "classe", f"classe IN ({','.join('?' * len(classes))})", classes
        pdms = [r["codigo"] for r in con.execute("SELECT codigo, nome_sa FROM cat_pdm") if _casa(r["nome_sa"], tokens, cabeca)]
        if pdms:
            return "pdm", f"codigo IN ({','.join('?' * len(pdms))})", pdms
    return None


def interpretar(con, consulta):
    """O que o tema cobre no catálogo. nivel: grupo | classe | pdm | nenhum. `extra`: palavras que o catálogo não
    tem (ex.: "sulfite" em "papel sulfite"); servem para filtrar pela descrição do item."""
    todos = _tokens(consulta)
    vazio = {"nivel": "nenhum", "grupos": [], "classes": [], "pdms": [], "total_pdms": 0, "extra": []}
    achado, extra = None, []
    for k in range(len(todos), 0, -1):          # sem casar tudo, tira palavras do fim e usa como filtro de descrição
        achado = _achar(con, todos[:k])
        if achado:
            extra = [p for p, _ in todos[k:]]
            break
    if not achado:
        return vazio
    nivel, cond, args = achado
    sel_pdm = con.execute(f"SELECT codigo, classe, grupo FROM cat_pdm WHERE {cond}", args).fetchall()
    classe_ids = sorted({r["classe"] for r in sel_pdm})
    nomes_classe = {r["codigo"]: r["nome"] for r in con.execute(
        f"SELECT codigo, nome FROM cat_classe WHERE codigo IN ({','.join('?' * len(classe_ids))})", classe_ids)} if classe_ids else {}
    nomes_grupo = {r["codigo"]: r["nome"] for r in con.execute("SELECT codigo, nome FROM cat_grupo")}
    por_classe = {}
    for r in sel_pdm:
        por_classe[r["classe"]] = por_classe.get(r["classe"], 0) + 1
    return {
        "nivel": nivel,
        "grupos": [{"codigo": g, "nome": nomes_grupo.get(g)} for g in sorted({r["grupo"] for r in sel_pdm})],
        "classes": [{"codigo": c, "nome": nomes_classe.get(c) or "Outros itens", "tipos": por_classe[c]} for c in classe_ids],
        "pdms": [r["codigo"] for r in sel_pdm],
        "pdm_classe": {r["codigo"]: r["classe"] for r in sel_pdm},
        "total_pdms": len(sel_pdm), "extra": extra,
    }
