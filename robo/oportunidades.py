"""Central de Oportunidades: itens de licitações abertas cujo preço estimado está bem acima do que o mercado
já pagou, e itens de licitações que deram deserta/fracassada (a administração ainda precisa comprar).

Como funciona
  - Percorre as licitações abertas dos estados configurados e olha os itens de MATERIAL em andamento.
  - Item com código de catálogo (CATMAT): busca no Compras.gov.br os preços já praticados no Brasil (cache de
    7 dias) e compara o valor estimado com a mediana. Acima do limiar (padrão 20%) vira oportunidade.
  - Item deserto/fracassado COM preço de comparação: entra com o motivo provável (preço estimado baixo demais ou
    outro) e, se existe outra licitação do mesmo órgão parecida, com o aviso de que talvez já tenha sido reaberta.
    Sem preço de comparação não entra.
  - Cada oportunidade tem lida/não lida (como e-mail), guardada no banco: sobrevive a fechar a ferramenta.

Limites: só materiais; só itens com código de catálogo têm preço de comparação (sem ele o item não aparece);
o PNCP não diz o motivo da falha, é uma estimativa.
"""
import json
import re
import threading
import time
from datetime import datetime, timedelta

import coletor
import db
import mercado
import resultados
import texto

LIMIAR_PADRAO = 20          # % acima da mediana para contar como oportunidade
LIMIAR_MIN = 10             # guarda a partir daqui, para o usuário poder baixar o corte na tela
MAX_RAZAO = 4.0             # estimado > 4x (ou < 1/4) da mediana: quase sempre unidade diferente; descartado
MIN_PRECOS = 3              # menos que isso não é base para comparar
BOA_BASE = 8                # a partir daqui a base é "boa"
MIN_PRECOS_ESTADO = 5
RESCAN_HORAS = 24
FRACASSO_DIAS = 45          # quanto tempo uma licitação deserta/fracassada fica na Central
PRECO_CACHE_HORAS = 24 * 7
POR_PAGINA = 40
TIPOS = ("preco", "fracasso")

_info = {"rodando": False, "feitas": 0, "ultima": None, "erro": None}
_trava = threading.Lock()
_fio = None


def agora():
    return datetime.now().isoformat(timespec="seconds")


def _depois(dias):
    return (datetime.now() + timedelta(days=dias)).isoformat(timespec="seconds")


# ---------------------------------------------------------------- configuração (guardada no banco)
def limiar(con):
    try:
        return max(LIMIAR_MIN, min(int(db.ler_kv(con, "opo_limiar", LIMIAR_PADRAO)), 300))
    except (TypeError, ValueError):
        return LIMIAR_PADRAO


def definir_limiar(valor):
    v = max(LIMIAR_MIN, min(int(valor), 300))
    con = db.conectar()
    try:
        db.gravar_kv(con, "opo_limiar", v)
    finally:
        con.close()
    return v


def _ufs(cfg):
    ufs = cfg.get("oportunidades_ufs") or [cfg.get("uf_foco") or "PA"]
    return [u.upper() for u in ufs if u]


# ---------------------------------------------------------------- referência de preço
def _limpa(desc):
    """O PNCP às vezes repete a descrição duas vezes seguidas; fica uma só."""
    d = texto.corrigir((desc or "").strip())
    meio = len(d) // 2
    if len(d) > 20 and d[:meio].strip() == d[meio:].strip():
        d = d[:meio].strip()
    return d


def _referencia(codigo, uf, memoria):
    """Preço de comparação do item de catálogo: mediana do estado (se há 5+ preços) ou do Brasil (3+). None se sem base."""
    if codigo in memoria:
        return memoria[codigo]
    e = mercado.precos_item(codigo, uf, horas=PRECO_CACHE_HORAS, prioridade=False)
    ref = None
    if not e.get("sem_dados"):
        est, br = e.get("estado"), e.get("brasil")
        if est and est["n"] >= MIN_PRECOS_ESTADO:
            ref, origem = est, "estado"
        elif br and br["n"] >= MIN_PRECOS:
            ref, origem = br, "brasil"
        if ref:
            ref = {"mediana": ref["mediana"], "minimo": ref["min"], "maximo": ref["max"], "n": ref["n"], "origem": origem,
                   "de": (e.get("periodo") or {}).get("de"), "ate": (e.get("periodo") or {}).get("ate"),
                   "unidade": (e.get("unidade") or {}).get("sigla")}
    memoria[codigo] = ref
    return ref


# sigla de unidade do Compras.gov.br -> palavra com que o PNCP escreve a mesma unidade ("UN" = "Unidade", "FR" = "Frasco ML")
SIGLAS = {"UN": "unidade", "UND": "unidade", "UNID": "unidade", "L": "litro", "LT": "litro", "ML": "mililitro", "FR": "frasco",
          "FRASCO": "frasco", "CJ": "conjunto", "EMB": "embalagem", "SER": "seringa", "KG": "quilograma", "G": "grama",
          "M": "metro", "M2": "metro quadrado", "M3": "metro cubico", "CX": "caixa", "PCT": "pacote", "PC": "peca",
          "RS": "resma", "RL": "rolo", "TB": "tubo", "AMP": "ampola", "FR-AM": "frasco-ampola", "CP": "comprimido",
          "BD": "balde", "GL": "galao", "SC": "saco", "PAR": "par", "TESTE": "teste", "DZ": "duzia", "LATA": "lata",
          "BL": "bloco", "KIT": "kit", "FD": "fardo", "GR": "garrafa", "T": "tonelada"}


def _compativel(unidade_item, sigla):
    """A unidade do item (PNCP) e a do preço de comparação (Compras.gov.br) são a mesma? Se não dá para afirmar, não."""
    a = db._sem_acento(unidade_item or "").lower().strip()
    palavra = SIGLAS.get((sigla or "").upper().strip())
    if not a or not palavra:
        return False
    return a == palavra or a.startswith(palavra + " ") or a.startswith(palavra + "-") or (palavra == "unidade" and a.startswith("embalagem un"))


def _util(ref, est, unidade_item):
    """Só compara quando a unidade é a mesma e a diferença não é absurda (caixa x unidade costuma dar 10x ou mais)."""
    if not ref or not ref["mediana"] or not est or est <= 0:
        return None
    razao = est / ref["mediana"]
    if not _compativel(unidade_item, ref.get("unidade")) or razao > MAX_RAZAO or razao < 1 / MAX_RAZAO:
        return None
    return ref


def _itens(c):
    url = resultados.URL_ITENS.format(cnpj=c["cnpj"], ano=c["ano"], seq=c["seq"])
    _, d = coletor.http_json(url, tentativas=2, timeout=25)
    if isinstance(d, dict):
        d = d.get("data") or d.get("resultado") or []
    return [i for i in (d or []) if isinstance(i, dict)]


def _eh_material(i):
    return "material" in (i.get("materialOuServicoNome") or "").lower()


# ---------------------------------------------------------------- gravação
CAMPOS = ("codigo", "descricao", "unidade", "quantidade", "estimado", "ref_mediana", "ref_minimo", "ref_maximo", "ref_n",
          "ref_origem", "ref_de", "ref_ate", "ref_unidade", "desvio", "base", "motivo", "situacao_item", "modalidade_id",
          "modalidade", "uf", "municipio", "orgao", "objeto", "encerramento", "reaberta", "expira_em")


def _gravar(con, c, numero, tipo, i, ref, desvio, motivo, expira, reaberta=None):
    est = i.get("valorUnitarioEstimado")
    cod = i.get("catalogoCodigoItem")
    valores = {
        "codigo": int(cod) if cod else None, "descricao": _limpa(i.get("descricao"))[:600],
        "unidade": i.get("unidadeMedida"), "quantidade": i.get("quantidade"), "estimado": est,
        "ref_mediana": ref and ref["mediana"], "ref_minimo": ref and ref["minimo"], "ref_maximo": ref and ref["maximo"],
        "ref_n": ref and ref["n"], "ref_origem": ref and ref["origem"], "ref_de": ref and ref["de"],
        "ref_ate": ref and ref["ate"], "ref_unidade": ref and ref["unidade"], "desvio": desvio,
        "base": None if not ref else ("boa" if ref["n"] >= BOA_BASE else "pouca"), "motivo": motivo,
        "situacao_item": i.get("situacaoCompraItemNome"), "modalidade_id": c["modalidade_id"], "modalidade": c["modalidade"],
        "uf": c["uf"], "municipio": c["municipio"], "orgao": c["orgao"], "objeto": c["objeto"],
        "encerramento": c["encerramento"], "reaberta": reaberta, "expira_em": expira,
    }
    t = agora()
    cols = ", ".join(CAMPOS)
    marcas = ", ".join("?" * len(CAMPOS))
    atualiza = ", ".join(f"{k}=excluded.{k}" for k in CAMPOS)
    con.execute(f"INSERT INTO oportunidades (pncp_id, numero, tipo, {cols}, detectado_em, atualizado_em, ativa) "
                f"VALUES (?,?,?,{marcas},?,?,1) ON CONFLICT(pncp_id, numero, tipo) DO UPDATE SET {atualiza}, "
                f"atualizado_em=excluded.atualizado_em, ativa=1",
                [c["pncp_id"], numero, tipo] + [valores[k] for k in CAMPOS] + [t, t])
    con.commit()        # sem escrita pendente ao buscar o próximo preço (que grava o próprio cache em outra conexão)


def _desativar_ausentes(con, pid, tipo, mantidos):
    if mantidos:
        con.execute(f"UPDATE oportunidades SET ativa=0 WHERE pncp_id=? AND tipo=? AND ativa=1 "
                    f"AND numero NOT IN ({','.join('?' * len(mantidos))})", [pid, tipo] + list(mantidos))
    else:
        con.execute("UPDATE oportunidades SET ativa=0 WHERE pncp_id=? AND tipo=? AND ativa=1", (pid, tipo))
    con.commit()


# ---------------------------------------------------------------- varredura
def _licitacao_preco(con, c, memoria):
    """Itens de uma licitação aberta com estimado acima do mercado. Levanta RuntimeError se algo precisou de rede e falhou."""
    mantidos = []
    for i in _itens(c):
        est, cod, num = i.get("valorUnitarioEstimado"), i.get("catalogoCodigoItem"), i.get("numeroItem")
        if (i.get("situacaoCompraItemNome") or "") != "Em andamento" or not _eh_material(i) or not cod or not est or est <= 0 or not num:
            continue
        ref = _util(_referencia(int(cod), c["uf"], memoria), est, i.get("unidadeMedida"))
        if not ref:
            continue
        desvio = (est / ref["mediana"] - 1) * 100
        if desvio < LIMIAR_MIN:
            continue
        _gravar(con, c, num, "preco", i, ref, desvio, None, c["encerramento"])
        mantidos.append(num)
    _desativar_ausentes(con, c["pncp_id"], "preco", mantidos)


def _licitacao_fracasso(con, c, memoria):
    """Itens fracassados/desertos de uma licitação que deu problema, com o motivo provável."""
    mantidos = []
    reaberta = None
    nova = resultados.parecidas(con, c, 1)
    if nova:
        reaberta = nova[0]["pncp_id"]
    expira = (datetime.fromisoformat(c["res_marcado_em"]) + timedelta(days=FRACASSO_DIAS)).isoformat(timespec="seconds") \
        if c["res_marcado_em"] else _depois(FRACASSO_DIAS)
    for i in _itens(c):
        num = i.get("numeroItem")
        if (i.get("situacaoCompraItemNome") or "") not in ("Fracassado", "Deserto") or not _eh_material(i) or not num:
            continue
        est, cod = i.get("valorUnitarioEstimado"), i.get("catalogoCodigoItem")
        ref = _util(_referencia(int(cod), c["uf"], memoria), est, i.get("unidadeMedida")) if cod else None
        if not ref:
            continue                       # sem preço de comparação não há o que mostrar: fica de fora
        desvio = (est / ref["mediana"] - 1) * 100
        motivo = "preco_baixo" if est < ref["mediana"] * 0.9 else "outro"
        _gravar(con, c, num, "fracasso", i, ref, desvio, motivo, expira, reaberta)
        mantidos.append(num)
    _desativar_ausentes(con, c["pncp_id"], "fracasso", mantidos)


def _limpar(con):
    t = agora()
    con.execute("UPDATE oportunidades SET ativa=0 WHERE ativa=1 AND expira_em < ?", (t,))
    con.execute("UPDATE oportunidades SET ativa=0 WHERE ativa=1 AND tipo='fracasso' AND (motivo IS NULL OR motivo='sem_base')")
    inativas = ",".join(repr(x) for x in db.INATIVAS)
    con.execute(f"UPDATE oportunidades SET ativa=0 WHERE ativa=1 AND pncp_id IN "
                f"(SELECT pncp_id FROM contratacoes WHERE situacao IN ({inativas}))")
    con.commit()


def _candidatas(con, cfg, limite):
    ufs = _ufs(cfg)
    m = ",".join("?" * len(ufs))
    lim_rescan = (datetime.now() - timedelta(hours=RESCAN_HORAS)).isoformat(timespec="seconds")
    prec = con.execute(
        f"""SELECT c.*, 'preco' AS _tipo FROM contratacoes c
            LEFT JOIN opo_varridas v ON v.pncp_id=c.pncp_id AND v.tipo='preco'
            WHERE c.uf IN ({m}) AND c.encerramento >= ? AND {db.sql_ativa()} AND (v.feito_em IS NULL OR v.feito_em < ?)
            ORDER BY coalesce(v.feito_em,''), c.encerramento LIMIT ?""", ufs + [agora(), lim_rescan, limite]).fetchall()
    corte = (datetime.now() - timedelta(days=FRACASSO_DIAS)).isoformat(timespec="seconds")
    frac = con.execute(
        f"""SELECT c.*, 'fracasso' AS _tipo FROM contratacoes c
            LEFT JOIN opo_varridas v ON v.pncp_id=c.pncp_id AND v.tipo='fracasso'
            WHERE c.uf IN ({m}) AND c.res_status IN ('fracassada','deserta','parcial') AND coalesce(c.res_marcado_em,'') >= ?
              AND (v.feito_em IS NULL OR v.feito_em < ?)
            ORDER BY coalesce(v.feito_em,''), c.res_marcado_em DESC LIMIT ?""", ufs + [corte, lim_rescan, limite]).fetchall()
    return list(prec) + list(frac)


def varrer(cfg, limite=20, log=print):
    """Confere até `limite` licitações de cada tipo. Devolve quantas conferiu (0 = tudo em dia)."""
    con = db.conectar()
    feitas = 0
    memoria = {}
    erros = 0
    try:
        _info.update(rodando=True)
        _limpar(con)
        for c in _candidatas(con, cfg, limite):
            try:
                (_licitacao_preco if c["_tipo"] == "preco" else _licitacao_fracasso)(con, c, memoria)
            except RuntimeError as e:        # PNCP/Compras fora do ar ou limitando: tenta de novo no próximo ciclo
                erros += 1
                _info["erro"] = str(e)
                log(f"Oportunidades: {c['pncp_id']}: {e}")
                con.rollback()
                if erros >= 4:
                    break
                continue
            con.execute("INSERT OR REPLACE INTO opo_varridas (pncp_id, tipo, feito_em) VALUES (?,?,?)",
                        (c["pncp_id"], c["_tipo"], agora()))
            con.commit()
            feitas += 1
            erros = 0
            _info["erro"] = None
        _info.update(feitas=_info["feitas"] + feitas, ultima=agora())
        return feitas
    finally:
        _info.update(rodando=False)
        con.close()


def rotina(cfg, ocupado=lambda: False, log=print):
    time.sleep(20)
    while True:
        if ocupado():
            time.sleep(30)
            continue
        try:
            feitas = varrer(cfg, 20, log)
        except Exception as e:
            _info["erro"] = str(e)
            log(f"Oportunidades: {e}")
            time.sleep(120)
            continue
        time.sleep(3 if feitas else 900)


def garantir_thread(cfg, ocupado=lambda: False, log=print):
    global _fio
    with _trava:
        if _fio and _fio.is_alive():
            return False
        _fio = threading.Thread(target=rotina, args=(cfg, ocupado, log), daemon=True)
        _fio.start()
        return True


# ---------------------------------------------------------------- consultas para a tela
def _viva(alias="o."):
    return f"{alias}ativa=1 AND {alias}expira_em >= ?"


def _onde(con, tipo=None, modalidade=None, uf=None, lida=None, lim=None):
    lim = lim if lim is not None else limiar(con)
    onde, args = [_viva()], [agora()]
    # preço acima do normal só conta acima do limiar escolhido; deserta/fracassada entra sempre
    onde.append("((o.tipo='fracasso' AND o.motivo IN ('preco_baixo','outro')) OR (o.tipo='preco' AND o.desvio >= ?))")
    args.append(lim)
    if tipo in TIPOS:
        onde.append("o.tipo=?"); args.append(tipo)
    if modalidade:
        onde.append("o.modalidade_id=?"); args.append(int(modalidade))
    if uf:
        onde.append("o.uf=?"); args.append(uf.upper())
    if lida in ("0", "1", 0, 1):
        onde.append("o.lida=?"); args.append(int(lida))
    return " AND ".join(onde), args


def contagem():
    con = db.conectar()
    try:
        onde, args = _onde(con, lida=0)
        n = con.execute(f"SELECT COUNT(*) FROM oportunidades o WHERE {onde}", args).fetchone()[0]
        return {"nao_lidas": n, "limiar": limiar(con)}
    finally:
        con.close()


ORDENS = {
    "desvio": "o.desvio IS NULL, o.desvio DESC",
    "folga": "(o.estimado - o.ref_mediana) * coalesce(o.quantidade,1) IS NULL, (o.estimado - o.ref_mediana) * coalesce(o.quantidade,1) DESC",
    "encerramento": "o.encerramento",
    "recentes": "o.detectado_em DESC",
}


def _fmt(r):
    d = {k: r[k] for k in r.keys()}
    d["objeto"] = texto.caixa_frase(d["objeto"] or "")
    d["orgao"] = texto.caixa_nome(d["orgao"] or "")
    d["modalidade"] = db.MODALIDADES.get(d["modalidade_id"]) or d["modalidade"]
    m = re.fullmatch(r"(\d{14})-\d+-(\d+)/(\d{4})", d.get("reaberta") or "")
    d["reaberta_link"] = f"https://www.pncp.gov.br/app/editais/{m.group(1)}/{m.group(3)}/{int(m.group(2))}" if m else None
    est, med, qtd = d["estimado"], d["ref_mediana"], d["quantidade"]
    d["folga_unit"] = (est - med) if est and med else None
    d["folga_total"] = (est - med) * qtd if est and med and qtd else None
    d["total_estimado"] = est * qtd if est and qtd else None
    return d


def listar(tipo=None, modalidade=None, uf=None, lida=None, ordem="desvio", agrupar=False, pagina=1):
    con = db.conectar()
    try:
        lim = limiar(con)
        onde, args = _onde(con, tipo, modalidade, uf, lida, lim)
        ord_sql = ORDENS.get(ordem, ORDENS["desvio"])
        if agrupar:
            ord_sql = f"o.modalidade_id, {ord_sql}"
        pagina = max(1, int(pagina))
        total = con.execute(f"SELECT COUNT(*) FROM oportunidades o WHERE {onde}", args).fetchone()[0]
        linhas = con.execute(
            f"""SELECT o.*, c.cnpj, c.ano, c.seq FROM oportunidades o LEFT JOIN contratacoes c ON c.pncp_id=o.pncp_id
                WHERE {onde} ORDER BY {ord_sql}, o.id LIMIT ? OFFSET ?""", args + [POR_PAGINA, (pagina - 1) * POR_PAGINA]).fetchall()
        itens = []
        for r in linhas:
            d = _fmt(r)
            d["link_pncp"] = f"https://www.pncp.gov.br/app/editais/{r['cnpj']}/{r['ano']}/{r['seq']}" if r["cnpj"] else None
            for k in ("cnpj", "ano", "seq"):
                d.pop(k, None)
            itens.append(d)
        # contagens para os filtros: modalidades e tipos, respeitando os outros filtros
        o2, a2 = _onde(con, tipo, None, uf, lida, lim)
        mods = [{"id": m["modalidade_id"], "nome": db.MODALIDADES.get(m["modalidade_id"]) or m["modalidade"], "n": m["n"], "nao_lidas": m["nl"]}
                for m in con.execute(f"SELECT o.modalidade_id, o.modalidade, COUNT(*) n, SUM(o.lida=0) nl FROM oportunidades o "
                                     f"WHERE {o2} GROUP BY o.modalidade_id ORDER BY n DESC", a2)]
        o3, a3 = _onde(con, None, modalidade, uf, lida, lim)
        tipos = {m["tipo"]: {"n": m["n"], "nao_lidas": m["nl"]} for m in con.execute(
            f"SELECT o.tipo, COUNT(*) n, SUM(o.lida=0) nl FROM oportunidades o WHERE {o3} GROUP BY o.tipo", a3)}
        o4, a4 = _onde(con, lida=0, lim=lim)
        nao_lidas = con.execute(f"SELECT COUNT(*) FROM oportunidades o WHERE {o4}", a4).fetchone()[0]
        return {"itens": itens, "total": total, "pagina": pagina, "por_pagina": POR_PAGINA, "nao_lidas": nao_lidas,
                "modalidades": mods, "tipos": tipos, "limiar": lim, "varredura": situacao(con, cfg=None)}
    finally:
        con.close()


def marcar(ids=None, lida=True, todas=False, tipo=None, modalidade=None, uf=None):
    """Marca como lida/não lida: os ids dados, ou (todas=True) tudo que o filtro atual mostra."""
    con = db.conectar()
    try:
        t = agora() if lida else None
        if todas:
            onde, args = _onde(con, tipo, modalidade, uf, 0 if lida else 1)
            cur = con.execute(f"UPDATE oportunidades SET lida=?, lida_em=? WHERE id IN (SELECT o.id FROM oportunidades o WHERE {onde})",
                              [1 if lida else 0, t] + args)
        else:
            ids = [int(i) for i in (ids or [])][:500]
            if not ids:
                return {"alteradas": 0, **contagem()}
            cur = con.execute(f"UPDATE oportunidades SET lida=?, lida_em=? WHERE id IN ({','.join('?' * len(ids))})",
                              [1 if lida else 0, t] + ids)
        con.commit()
        n = cur.rowcount
    finally:
        con.close()
    return {"alteradas": n, **contagem()}


def situacao(con=None, cfg=None):
    fechar = con is None
    con = con or db.conectar()
    try:
        cfg = cfg or db.carregar_config()
        ufs = _ufs(cfg)
        m = ",".join("?" * len(ufs))
        lim_rescan = (datetime.now() - timedelta(hours=RESCAN_HORAS)).isoformat(timespec="seconds")
        abertas = con.execute(f"SELECT COUNT(*) FROM contratacoes c WHERE c.uf IN ({m}) AND c.encerramento >= ? AND {db.sql_ativa()}",
                              ufs + [agora()]).fetchone()[0]
        conferidas = con.execute(
            f"""SELECT COUNT(*) FROM contratacoes c JOIN opo_varridas v ON v.pncp_id=c.pncp_id AND v.tipo='preco'
                WHERE c.uf IN ({m}) AND c.encerramento >= ? AND {db.sql_ativa()} AND v.feito_em >= ?""",
            ufs + [agora(), lim_rescan]).fetchone()[0]
        return {"ufs": ufs, "abertas": abertas, "conferidas": conferidas, "rodando": _info["rodando"],
                "ultima": _info["ultima"], "erro": _info["erro"]}
    finally:
        if fechar:
            con.close()
