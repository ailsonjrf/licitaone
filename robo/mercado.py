"""Mercado: quem mais vence por tema e estado, e quanto se pagou por um item.

Fonte: "pesquisa de preço" do Compras.gov.br (dados abertos, sem chave): cada linha é um item de compra com o
fornecedor que ganhou, preço, quantidade, órgão, município e estado. A API só consulta por tipo de item do catálogo
(PDM), então:
  1. o tema digitado vira uma lista de PDMs (catalogo.py);
  2. os PDMs que ainda não foram coletados para o estado entram numa fila e um trabalhador em segundo plano os
     baixa (cerca de 1 s cada) para a tabela mercado_precos; o resultado vai aparecendo na tela;
  3. o Top de fornecedores é calculado localmente, na hora.
Só vencedores são conhecidos: o PNCP não publica quem perdeu. Fornecedor pessoa física não entra no ranking.
"""
import json
import statistics
import threading
import time
import urllib.parse
from datetime import date, datetime, timedelta

import catalogo
import coletor
import db
import empresa

PRECO = "https://dadosabertos.compras.gov.br/modulo-pesquisa-preco/1_consultarMaterial"
MESES = 12
FRESCO_DIAS = 30
MAX_PAGINAS = 20            # por tipo de item e estado (10 mil linhas)
TOP_MAXIMO = 10
POPULARES = ("informatica", "limpeza", "subsistencia", "escritorio", "medicamento", "combustivel", "uniforme", "mobiliario",
             "construcao")

_trava = threading.Lock()
_fio = None
_info = {"ativo": False, "pdm": None, "feitos": 0, "erro": None}


def estado_coleta():
    return dict(_info, ativo=bool(_fio and _fio.is_alive()))


def _fmt(d):
    return d.strftime("%Y-%m-%d")


# ---------------------------------------------------------------- coleta
def _linhas(pdm, uf, ini, fim):
    pagina = 0
    while pagina < MAX_PAGINAS:
        pagina += 1
        params = {"pagina": pagina, "tamanhoPagina": 500, "tipo": "codigoPdm", "codigo": pdm, "estado": uf,
                  "dataCompraInicio": ini, "dataCompraFim": fim}
        _, d = coletor.http_json(f"{PRECO}?{urllib.parse.urlencode(params)}", tentativas=3, timeout=90)
        rs = (d or {}).get("resultado") or []
        yield from rs
        if not rs or pagina >= ((d or {}).get("totalPaginas") or 1):
            return


def coletar_pdm(con, uf, pdm, classe_grupo):
    """Baixa os resultados de um tipo de item no estado e grava (substitui o que já havia da mesma linha)."""
    hoje = date.today()
    ini = hoje - timedelta(days=365)
    ult = con.execute("SELECT feito_em FROM mercado_pdm WHERE uf=? AND pdm=?", (uf, pdm)).fetchone()
    if ult:                                          # já coletado antes: só o que veio depois (com folga de 7 dias)
        ini = max(ini, date.fromisoformat(ult[0][:10]) - timedelta(days=7))
    sa = db._sem_acento
    n = 0
    lote = []
    for x in _linhas(pdm, uf, _fmt(ini), _fmt(hoje)):
        if x.get("estado") != uf or not x.get("idCompraItem"):
            continue
        desc = (x.get("descricaoItem") or "")[:400]
        lote.append((
            x["idCompraItem"], str(x.get("idCompra") or ""), (x.get("dataResultado") or "")[:10],
            "".join(ch for ch in (x.get("niFornecedor") or "") if ch.isdigit()), x.get("nomeFornecedor"),
            x.get("codigoItemCatalogo"), pdm, x.get("codigoClasse"), classe_grupo.get(x.get("codigoClasse")),
            desc, sa(desc).lower(), x.get("marca"), x.get("quantidade"), x.get("precoUnitario"),
            x.get("siglaUnidadeFornecimento"), x.get("codigoUasg"), x.get("nomeOrgao"), x.get("municipio"), uf,
            x.get("esfera")))
        n += 1
    con.executemany("INSERT OR REPLACE INTO mercado_precos (id_item, id_compra, data_resultado, ni, fornecedor, item, pdm, "
                    "classe, grupo, descricao, desc_sa, marca, qtd, preco, unidade, uasg, orgao, municipio, uf, esfera) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", lote)
    con.execute("INSERT OR REPLACE INTO mercado_pdm (uf, pdm, feito_em, linhas) VALUES (?,?,?,?)",
                (uf, pdm, datetime.now().isoformat(timespec="seconds"), n))
    con.execute("DELETE FROM mercado_fila WHERE uf=? AND pdm=?", (uf, pdm))
    con.commit()
    return n


def _limite_fresco():
    return (datetime.now() - timedelta(days=FRESCO_DIAS)).isoformat(timespec="seconds")


def _grupos_populares(con):
    grupos = []
    for tema in POPULARES:
        for g in catalogo.interpretar(con, tema)["grupos"]:
            if g["codigo"] not in grupos:
                grupos.append(g["codigo"])
    return grupos


def proximo(con, ufs, geral, populares):
    """O próximo tipo de item a coletar: primeiro os pedidos da tela, depois (se `geral`) o catálogo todo."""
    lim = _limite_fresco()
    for uf in ufs:
        r = con.execute("""SELECT f.pdm FROM mercado_fila f LEFT JOIN mercado_pdm m ON m.uf=f.uf AND m.pdm=f.pdm
                           WHERE f.uf=? AND (m.feito_em IS NULL OR m.feito_em < ?)
                           ORDER BY f.prioridade, f.pedido_em DESC LIMIT 1""", (uf, lim)).fetchone()
        if r:
            return uf, r[0]
    if geral:
        marcas = ",".join("?" * len(populares)) or "NULL"
        for uf in ufs:
            r = con.execute(f"""SELECT p.codigo FROM cat_pdm p LEFT JOIN mercado_pdm m ON m.uf=? AND m.pdm=p.codigo
                                WHERE m.feito_em IS NULL OR m.feito_em < ?
                                ORDER BY (p.grupo IN ({marcas})) DESC, p.codigo LIMIT 1""", [uf, lim] + list(populares)).fetchone()
            if r:
                return uf, r[0]
    return None


def _rotina(cfg, ocupado, geral, log):
    con = db.conectar()
    try:
        ufs = [u for u in ([(cfg.get("uf_foco") or "").upper()] + list(cfg.get("mercado_ufs") or [])) if u] or ["PA"]
        classe_grupo = {r["codigo"]: r["grupo"] for r in con.execute("SELECT codigo, grupo FROM cat_classe")}
        populares = _grupos_populares(con)
        vazios = 0
        while True:
            if geral and ocupado():
                time.sleep(30)
                continue
            prox = proximo(con, ufs, geral, populares)
            if not prox:
                if not geral:
                    return
                time.sleep(3600)                    # tudo em dia: confere de novo daqui a uma hora
                continue
            uf, pdm = prox
            _info.update(pdm=pdm, uf=uf)
            try:
                coletar_pdm(con, uf, pdm, classe_grupo)
                _info["feitos"] += 1
                _info["erro"] = None
            except Exception as e:
                _info["erro"] = str(e)
                log(f"Mercado: PDM {pdm} {uf}: {e}")
                vazios += 1
                if vazios > 5:
                    return                         # PNCP/Compras fora do ar: pára e tenta no próximo pedido
                time.sleep(30)
                continue
            vazios = 0
    finally:
        con.close()
        _info.update(pdm=None)


def garantir_thread(cfg, ocupado=lambda: False, geral=False, log=print):
    """Liga o trabalhador de coleta se ainda não está rodando (um só)."""
    global _fio
    with _trava:
        if _fio and _fio.is_alive():
            return False
        _fio = threading.Thread(target=_rotina, args=(cfg, ocupado, geral, log), daemon=True)
        _fio.start()
        return True


# ---------------------------------------------------------------- Top fornecedores
def _filtro(uf, pdms, extra, desde):
    onde = ["uf=?", "data_resultado>=?", "length(ni)=14", f"pdm IN ({','.join('?' * len(pdms))})"]
    args = [uf, desde] + list(pdms)
    for palavra in extra:
        onde.append("desc_sa LIKE ?")
        args.append(f"%{palavra}%")
    return " AND ".join(onde), args


def top(uf, consulta, classes=None, cfg=None, ocupado=lambda: False):
    uf = (uf or "PA").upper()
    con = db.conectar()
    try:
        if not catalogo.pronto(con):
            catalogo.garantir()
            return {"fase": "catalogo", "etapa": catalogo.estado().get("etapa"), "erro": catalogo.estado().get("erro")}
        interp = catalogo.interpretar(con, consulta)
        if interp["nivel"] == "nenhum":
            return {"fase": "sem_tema", "consulta": consulta}
        pdms = interp["pdms"]
        if classes:
            sel = {int(c) for c in classes}
            pdms = [p for p in pdms if interp["pdm_classe"][p] in sel]
        if not pdms:
            return {"fase": "sem_tema", "consulta": consulta}
        lim = _limite_fresco()
        frescos = {r[0] for r in con.execute("SELECT pdm FROM mercado_pdm WHERE uf=? AND feito_em>=?", (uf, lim))}
        faltam = [p for p in pdms if p not in frescos]
        if faltam:
            agora = datetime.now().isoformat(timespec="seconds")
            con.executemany("INSERT OR REPLACE INTO mercado_fila (uf, pdm, prioridade, pedido_em) VALUES (?,?,0,?)",
                            [(uf, p, agora) for p in faltam])
            con.commit()
            garantir_thread(cfg or {}, ocupado, geral=False)
        desde = _fmt(date.today() - timedelta(days=int(MESES * 30.5)))
        onde, args = _filtro(uf, pdms, interp["extra"], desde)
        resumo = con.execute(f"""SELECT count(DISTINCT id_compra) compras, count(*) itens, count(DISTINCT ni) fornecedores,
                                        coalesce(sum(coalesce(preco,0)*coalesce(qtd,0)),0) valor
                                 FROM mercado_precos WHERE {onde}""", args).fetchone()
        linhas = con.execute(f"""SELECT ni, max(fornecedor) nome, count(DISTINCT id_compra) compras, count(*) itens,
                                        coalesce(sum(coalesce(preco,0)*coalesce(qtd,0)),0) valor,
                                        count(DISTINCT uasg) orgaos, count(DISTINCT municipio) municipios,
                                        max(data_resultado) ultima
                                 FROM mercado_precos WHERE {onde}
                                 GROUP BY ni ORDER BY compras DESC, valor DESC LIMIT {TOP_MAXIMO}""", args).fetchall()
        ranking = []
        for r in linhas:
            d = dict(r)
            d["nome"] = empresa.nome_proprio(d["nome"] or "")
            ext, ext_args = onde + " AND ni=?", args + [r["ni"]]
            d["municipios_top"] = [x["municipio"] for x in con.execute(
                f"SELECT municipio, count(*) n FROM mercado_precos WHERE {ext} AND municipio IS NOT NULL "
                "GROUP BY municipio ORDER BY n DESC LIMIT 3", ext_args)]
            d["exemplos"] = [dict(x) for x in con.execute(
                f"SELECT descricao, preco, unidade, data_resultado FROM mercado_precos WHERE {ext} "
                "GROUP BY descricao ORDER BY max(data_resultado) DESC LIMIT 2", ext_args)]
            ranking.append(d)
        por_classe = {r["classe"]: r["n"] for r in con.execute(
            f"SELECT classe, count(DISTINCT id_compra) n FROM mercado_precos WHERE {onde} GROUP BY classe", args)}
        top3_valor = sum(r["valor"] for r in ranking[:3])
        top3_compras = sum(r["compras"] for r in ranking[:3])
        return {
            "fase": "ok", "uf": uf, "consulta": consulta, "meses": MESES, "desde": desde,
            "interpretacao": {"nivel": interp["nivel"], "grupos": [g["nome"] for g in interp["grupos"]],
                              "total_pdms": len(pdms), "extra": interp["extra"],
                              "classes": [dict(c, compras=por_classe.get(c["codigo"], 0)) for c in interp["classes"]]},
            "cobertura": {"total": len(pdms), "coletados": len(pdms) - len(faltam)},
            "coleta": estado_coleta(),
            "resumo": dict(resumo), "ranking": ranking,
            "participacao_top3": {"valor": (top3_valor / resumo["valor"]) if resumo["valor"] else None,
                                  "compras": (top3_compras / resumo["compras"]) if resumo["compras"] else None},
            "atualizado_em": con.execute("SELECT max(feito_em) FROM mercado_pdm WHERE uf=?", (uf,)).fetchone()[0],
        }
    finally:
        con.close()


def situacao(uf="PA"):
    con = db.conectar()
    try:
        return {"catalogo": catalogo.pronto(con),
                "tipos_coletados": con.execute("SELECT count(*) FROM mercado_pdm WHERE uf=?", (uf,)).fetchone()[0],
                "tipos_total": con.execute("SELECT count(*) FROM cat_pdm").fetchone()[0],
                "linhas": con.execute("SELECT count(*) FROM mercado_precos WHERE uf=?", (uf,)).fetchone()[0],
                "coleta": estado_coleta()}
    finally:
        con.close()


# ---------------------------------------------------------------- preços praticados de um item
CACHE_PRECOS_HORAS = 24


def _quartis(v):
    s = sorted(v)
    if len(s) < 4:
        return s[0], s[-1]
    q = statistics.quantiles(s, n=4)
    return q[0], q[2]


def precos_item(codigo, uf=None, atualizar=False, horas=CACHE_PRECOS_HORAS, prioridade=True):
    """Preços praticados do item de catálogo (últimos 24 meses): estatísticas, série por mês, mais baratos e fornecedores."""
    codigo = int(codigo)
    uf = (uf or "").upper() or None
    chave = f"precos:{codigo}"
    con = db.conectar()
    try:
        c = con.execute("SELECT json, buscado_em FROM cache_api WHERE chave=?", (chave,)).fetchone()
        linhas, buscado, velho = None, None, False
        if c and not atualizar and datetime.fromisoformat(c["buscado_em"]) > datetime.now() - timedelta(hours=horas):
            linhas, buscado = json.loads(c["json"]), c["buscado_em"]
        else:
            ini = _fmt(date.today() - timedelta(days=730))
            try:
                linhas = []
                for pg in range(1, 4):
                    params = {"pagina": pg, "tamanhoPagina": 500, "tipo": "codigoItemCatalogo", "codigo": codigo, "dataCompraInicio": ini}
                    _, d = coletor.http_json(f"{PRECO}?{urllib.parse.urlencode(params)}", tentativas=2, timeout=60, prioridade=prioridade)
                    rs = (d or {}).get("resultado") or []
                    linhas += [{k: x.get(k) for k in ("dataResultado", "precoUnitario", "quantidade", "niFornecedor", "nomeFornecedor", "estado",
                                                       "municipio", "nomeOrgao", "siglaUnidadeFornecimento", "capacidadeUnidadeFornecimento", "marca",
                                                       "esfera")} for x in rs]
                    if not rs or pg >= ((d or {}).get("totalPaginas") or 1):
                        break
                buscado = datetime.now().isoformat(timespec="seconds")
                con.execute("INSERT OR REPLACE INTO cache_api (chave, json, buscado_em) VALUES (?,?,?)",
                            (chave, json.dumps(linhas, ensure_ascii=False), buscado))
                con.commit()
            except RuntimeError as e:
                if not c:
                    raise
                linhas, buscado, velho = json.loads(c["json"]), c["buscado_em"], True
    finally:
        con.close()
    return _estatisticas(linhas, codigo, uf, buscado, velho)


def _estatisticas(linhas, codigo, uf, buscado, velho):
    validas = [x for x in linhas if (x.get("precoUnitario") or 0) > 0 and x.get("dataResultado")]
    if not validas:
        return {"codigo": codigo, "sem_dados": True, "buscado_em": buscado, "desatualizado": velho}
    # preços só se comparam na mesma unidade (caixa com 10 não é unidade)
    unidade = lambda x: (x.get("siglaUnidadeFornecimento") or "?", x.get("capacidadeUnidadeFornecimento") or 0)
    dom = statistics.mode([unidade(x) for x in validas])
    mesma = [x for x in validas if unidade(x) == dom]
    q1, q3 = _quartis([x["precoUnitario"] for x in mesma])
    amp = (q3 - q1) or 0
    lo, hi = (q1 - 3 * amp, q3 + 3 * amp) if amp else (0, float("inf"))
    uteis = [x for x in mesma if lo <= x["precoUnitario"] <= hi]
    precos = [x["precoUnitario"] for x in uteis]
    f = lambda v: {"n": len(v), "min": min(v), "mediana": statistics.median(v), "media": statistics.fmean(v), "max": max(v)} if v else None
    ano_atras = _fmt(date.today() - timedelta(days=365))
    por_mes = {}
    for x in uteis:
        por_mes.setdefault(x["dataResultado"][:7], []).append(x["precoUnitario"])
    serie = [{"mes": m, "mediana": statistics.median(v), "n": len(v)} for m, v in sorted(por_mes.items())][-18:]
    recentes = sorted([x for x in uteis if x["dataResultado"] >= ano_atras], key=lambda x: x["precoUnitario"])[:3]
    forn = {}
    for x in uteis:
        k = x.get("niFornecedor") or x.get("nomeFornecedor")
        e = forn.setdefault(k, {"ni": x.get("niFornecedor"), "nome": x.get("nomeFornecedor"), "n": 0, "soma": 0.0, "ultima": ""})
        e["n"] += 1; e["soma"] += x["precoUnitario"]; e["ultima"] = max(e["ultima"], x["dataResultado"])
    frequentes = sorted(forn.values(), key=lambda e: (-e["n"], -e["soma"]))[:3]
    return {
        "codigo": codigo, "buscado_em": buscado, "desatualizado": velho, "uf": uf,
        "unidade": {"sigla": dom[0], "capacidade": dom[1]}, "unidades_diferentes": len(validas) - len(mesma),
        "brasil": f(precos), "estado": f([x["precoUnitario"] for x in uteis if uf and x.get("estado") == uf]),
        "descartados_atipicos": len(mesma) - len(uteis), "serie": serie, "periodo": {"de": min(x["dataResultado"] for x in uteis), "ate": max(x["dataResultado"] for x in uteis)},
        "mais_baratos": [{"preco": x["precoUnitario"], "data": x["dataResultado"][:10], "fornecedor": empresa.nome_proprio(x.get("nomeFornecedor") or ""),
                          "ni": x.get("niFornecedor"), "municipio": x.get("municipio"), "uf": x.get("estado"), "orgao": x.get("nomeOrgao"),
                          "marca": x.get("marca")} for x in recentes],
        "fornecedores": [{"ni": e["ni"], "nome": empresa.nome_proprio(e["nome"] or ""), "vendas": e["n"], "preco_medio": e["soma"] / e["n"], "ultima": e["ultima"][:10]} for e in frequentes],
        "total_linhas": len(validas),
    }
