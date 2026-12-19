"""Resultado das licitações: quais fracassaram ou ficaram desertas.

O PNCP informa a situação de cada ITEM (Em andamento, Homologado, Fracassado, Deserto, ...). Depois que a
licitação encerra, este módulo:
  1. confere os itens em datas crescentes (1, 3, 7, 14 e 28 dias depois do encerramento) e etiqueta a
     licitação como fracassada, deserta ou parcial (só alguns itens sem vencedor);
  2. preenche o passado (licitações que encerraram antes do LicitaOne existir), começando pela UF de foco;
  3. procura se o órgão já publicou uma disputa parecida e ainda aberta (possível republicação).

Só marca o que o PNCP afirma: item "Em andamento" nunca vira fracasso por falta de notícia.
Tudo passa pelo ritmo compartilhado do coletor (pausa global em caso de 429).
"""
import json
import re
import time
import urllib.parse
from datetime import date, datetime, timedelta

import coletor
import db

MARCOS = (1, 3, 7, 14, 28)         # dias depois do encerramento em que os itens são conferidos
JANELA_DIAS = 62                   # licitações encerradas há mais que isso não são mais conferidas
PROBLEMAS = ("fracassada", "deserta", "parcial")
URL_PUBLICACAO = "https://pncp.gov.br/api/consulta/v1/contratacoes/publicacao"
URL_ITENS = coletor.URL_PNCP + "/orgaos/{cnpj}/compras/{ano}/{seq}/itens?pagina=1&tamanhoPagina=500"
ANCORA = date(2026, 1, 1)          # as janelas do passado são de 10 dias alinhadas a esta data (para retomar sem refazer)
DIAS_JANELA = 10


def agora_iso():
    return datetime.now().isoformat(timespec="seconds")


# ---------------------------------------------------------------- classificação
def classificar(itens):
    """Resumo de uma lista de itens do PNCP. status: fracassada (nenhum item vendido e algum fracassou),
    deserta (todos os itens desertos), parcial (alguns itens sem vencedor), ok (nenhum item sem vencedor)."""
    sit = [(i.get("situacaoCompraItemNome") or "").strip() for i in itens]
    n = len(sit)
    f = sum(s == "Fracassado" for s in sit)
    d = sum(s == "Deserto" for s in sit)
    canc = sum(any(t in s for t in ("Cancel", "Anul", "Revog")) for s in sit)
    homol = sum(s == "Homologado" for s in sit)
    andamento = sum(s == "Em andamento" for s in sit)
    valor = sum((i.get("valorTotal") or 0) for i, s in zip(itens, sit) if s in ("Fracassado", "Deserto"))
    if n and f + d == n:
        status = "deserta" if d == n else "fracassada"
    elif f + d:
        status = "parcial"
    else:
        status = "ok"
    return {"status": status, "total": n, "fracassados": f, "desertos": d, "cancelados": canc,
            "homologados": homol, "andamento": andamento, "valor": valor or None,
            "final": int(n > 0 and andamento == 0)}


def _gravar_resultado(con, pid, c, itens):
    agora = agora_iso()
    ant = con.execute("SELECT res_status, res_marcado_em FROM contratacoes WHERE pncp_id=?", (pid,)).fetchone()
    if c["status"] in PROBLEMAS:
        marcado = ant["res_marcado_em"] if ant and ant["res_status"] in PROBLEMAS and ant["res_marcado_em"] else agora
    else:
        marcado = None
    con.execute(
        """UPDATE contratacoes SET res_status=?, res_total=?, res_fracassados=?, res_desertos=?, res_cancelados=?,
           res_homologados=?, res_andamento=?, res_valor=?, res_final=?, res_checado_em=?, res_marcado_em=?,
           res_checagens=coalesce(res_checagens,0)+1 WHERE pncp_id=?""",
        (c["status"], c["total"], c["fracassados"], c["desertos"], c["cancelados"], c["homologados"],
         c["andamento"], c["valor"], c["final"], agora, marcado, pid))
    # o painel de detalhe aproveita estes itens e abre já com a situação de cada um
    con.execute("INSERT OR REPLACE INTO cache_detalhe (pncp_id, tipo, json, buscado_em) VALUES (?,?,?,?)",
                (pid, "itens", json.dumps(itens, ensure_ascii=False), agora))


# ---------------------------------------------------------------- conferência
def ufs_prioritarias(con, cfg):
    """UF de foco primeiro, depois as UFs dos alertas salvos."""
    ufs = []
    foco = (cfg.get("uf_foco") or "").upper()
    if foco:
        ufs.append(foco)
    for (u,) in con.execute("SELECT DISTINCT uf FROM filtros WHERE uf IS NOT NULL AND uf != ''"):
        for x in u.split(","):
            x = x.strip().upper()
            if x and x not in ufs:
                ufs.append(x)
    return ufs


def pendentes(con, limite, prio):
    """Licitações encerradas que já estão na hora de conferir de novo, as mais prioritárias primeiro.
    Está na vez quando passou um marco (1, 3, 7, 14 ou 28 dias depois do encerramento) depois da última conferência."""
    agora = datetime.now()
    fim = (agora - timedelta(hours=12)).isoformat(timespec="seconds")
    ini = (agora - timedelta(days=JANELA_DIAS)).isoformat(timespec="seconds")
    linhas = con.execute(
        """SELECT pncp_id, cnpj, ano, seq, uf, encerramento, res_checado_em FROM contratacoes
           WHERE encerramento BETWEEN ? AND ? AND coalesce(res_final,0)=0
             AND coalesce(situacao,'') NOT IN ('Revogada','Anulada')""", (ini, fim)).fetchall()
    devidas = []
    for r in linhas:
        try:
            enc = datetime.fromisoformat(r["encerramento"])
            ultima = datetime.fromisoformat(r["res_checado_em"]) if r["res_checado_em"] else None
        except (TypeError, ValueError):
            continue
        idade = (agora - enc).total_seconds() / 86400
        passados = [m for m in MARCOS if idade >= m]
        if not passados:
            continue                      # ainda não chegou o primeiro marco
        if ultima is None or ultima < enc + timedelta(days=passados[-1]):
            devidas.append((r, idade))
    # prioridade: UF de foco e dos alertas; nunca conferidas antes das reconferências; depois a mais antiga
    devidas.sort(key=lambda t: (prio.index(t[0]["uf"]) if t[0]["uf"] in prio else 99,
                                t[0]["res_checado_em"] is not None, -t[1]))
    return [r for r, _ in devidas[:limite]]


def conferir(limite=40, cfg=None, log=print, ocupado=lambda: False):
    """Reconsulta os itens das licitações que estão na vez. Para o lote ao primeiro bloqueio do PNCP."""
    con = db.conectar()
    feitas = 0
    try:
        for r in pendentes(con, limite, ufs_prioritarias(con, cfg or {})):
            if ocupado():
                break
            try:
                _, itens = coletor.http_json(URL_ITENS.format(cnpj=r["cnpj"], ano=r["ano"], seq=r["seq"]),
                                             tentativas=2, timeout=40)
            except RuntimeError as e:
                log(f"Conferência de resultados pausada: {e}")
                break
            if isinstance(itens, list) and itens:
                _gravar_resultado(con, r["pncp_id"], classificar(itens), itens)
            else:   # sem itens (ou licitação removida): conta a tentativa para não insistir
                con.execute("UPDATE contratacoes SET res_checagens=coalesce(res_checagens,0)+1, res_checado_em=? "
                            "WHERE pncp_id=?", (agora_iso(), r["pncp_id"]))
            con.commit()
            feitas += 1
    finally:
        con.close()
    return feitas


# ---------------------------------------------------------------- preencher o passado
def _janelas(uf, dias, mods, hoje=None):
    """(uf, modalidade, inicio, fim) em janelas fixas de 10 dias, da mais recente para a mais antiga."""
    hoje = hoje or date.today()
    inicio_total = hoje - timedelta(days=dias)
    k = (hoje - ANCORA).days // DIAS_JANELA
    while True:
        ini = ANCORA + timedelta(days=k * DIAS_JANELA)
        fim = ini + timedelta(days=DIAS_JANELA - 1)
        if fim < inicio_total:
            break
        for m in mods:
            yield uf, m, ini, fim
        k -= 1


def _chave(uf, m, ini):
    return f"passado:{uf}:{m}:{ini:%Y%m%d}"


def proxima_janela(con, cfg, hoje=None):
    """Próxima janela do passado ainda não preenchida: UF de foco inteira primeiro, depois as outras."""
    if cfg.get("passado_ligado", True) is False:
        return None
    hoje = hoje or date.today()
    foco = (cfg.get("uf_foco") or "").upper()
    mods = cfg.get("modalidades") or [6, 8, 4]
    ordem = ([foco] if foco else []) + [u for u in db.UFS if u != foco]
    if not cfg.get("passado_outros_estados", True):
        ordem = [foco] if foco else []
    for uf in ordem:
        dias = cfg.get("passado_dias_foco", 60) if uf == foco else cfg.get("passado_dias_outros", 30)
        for j in _janelas(uf, dias, mods, hoje):
            feito = db.ler_kv(con, _chave(j[0], j[1], j[2]))
            # a janela que contém hoje ainda recebe licitações: refaz no máximo uma vez por dia
            if feito is None or (j[3] >= hoje and feito != f"{hoje:%Y-%m-%d}"):
                return j
    return None


def preencher_janela(con, janela, log=print, hoje=None):
    """Baixa do PNCP as licitações publicadas na janela (já encerradas) e grava no banco."""
    uf, mod, ini, fim = janela
    hoje = hoje or date.today()
    agora = agora_iso()
    pagina, novos, vistos = 1, 0, 0
    while True:
        params = {"dataInicial": f"{ini:%Y%m%d}", "dataFinal": f"{fim:%Y%m%d}", "codigoModalidadeContratacao": mod,
                  "uf": uf, "pagina": pagina, "tamanhoPagina": 50}
        _, dados = coletor.http_json(f"{URL_PUBLICACAO}?{urllib.parse.urlencode(params)}", tentativas=3, timeout=60)
        lista = (dados or {}).get("data") or []
        for item in lista:
            vistos += 1
            enc = item.get("dataEncerramentoProposta") or ""
            if not enc or enc >= agora:      # ainda aberta (a coleta normal cuida) ou sem prazo
                continue
            if db.upsert(con, item, agora) == "novo":
                novos += 1
                # licitação do passado não é "nova" para o usuário: vale a data em que foi publicada
                con.execute("UPDATE contratacoes SET primeiro_visto=coalesce(publicacao, encerramento) WHERE pncp_id=?",
                            (item["numeroControlePNCP"],))
        con.commit()
        if not lista or (dados or {}).get("paginasRestantes", 0) <= 0:
            break
        pagina += 1
    db.gravar_kv(con, _chave(uf, mod, ini), f"{hoje:%Y-%m-%d}")
    log(f"Passado {uf} modalidade {mod} {ini:%d/%m}–{fim:%d/%m}: {vistos} licitações, {novos} novas no banco")
    return novos


# ---------------------------------------------------------------- republicação
_PARADAS = set("""para pelo pela pelos pelas desta deste dessa desse aquisicao aquisicoes contratacao contratacoes registro
precos preco empresa empresas especializada especializadas servico servicos fornecimento fornecimentos atender
necessidades necessidade municipal municipio secretaria secretarias prefeitura fundo fundos objeto conforme
eventual eventuais futura futuras demais diversos diversas visando atraves mediante edital anexo termo referencia
sistema unidade unidades estado forma tipo menor preco global item itens lote lotes ata atas portal compras publicas
processo pregao eletronico dispensa concorrencia""".split())


def _tokens(texto):
    t = db._sem_acento(texto or "").lower()
    return {p for p in re.findall(r"[a-z0-9]{4,}", t) if not p.isdigit() and p not in _PARADAS}


def parecidas(con, linha, maximo=2):
    """Licitações ABERTAS do mesmo órgão, publicadas depois, com objeto parecido: possível nova disputa."""
    base = _tokens(linha["objeto"])
    if len(base) < 2:
        return []
    achadas = []
    for c in con.execute(
            f"""SELECT pncp_id, objeto, encerramento, valor_estimado, modalidade, cnpj, ano, seq, publicacao
                FROM contratacoes c WHERE c.cnpj=? AND c.pncp_id != ? AND c.encerramento >= ? AND {db.sql_ativa()}
                  AND coalesce(c.publicacao,'') >= ?""",
            (linha["cnpj"], linha["pncp_id"], agora_iso(), linha["publicacao"] or "")):
        comum = base & _tokens(c["objeto"])
        cobertura = len(comum) / len(base)
        if len(comum) >= min(3, len(base)) and cobertura >= 0.5:
            achadas.append((cobertura, {"pncp_id": c["pncp_id"], "objeto": c["objeto"], "encerramento": c["encerramento"],
                                       "valor_estimado": c["valor_estimado"], "modalidade": c["modalidade"],
                                       "link_pncp": f"https://www.pncp.gov.br/app/editais/{c['cnpj']}/{c['ano']}/{c['seq']}"}))
    achadas.sort(key=lambda t: -t[0])
    return [a for _, a in achadas[:maximo]]


# ---------------------------------------------------------------- resumo e rotina em segundo plano
def resumo(con, cfg):
    por = {r[0] or "pendente": r[1] for r in con.execute(
        "SELECT res_status, count(*) FROM contratacoes WHERE encerramento < ? GROUP BY res_status", (agora_iso(),))}
    foco = (cfg.get("uf_foco") or "").upper()
    prox = proxima_janela(con, cfg)
    foco_pronto = bool(foco) and proxima_janela(con, {**cfg, "passado_outros_estados": False}) is None
    return {"conferidas": sum(v for k, v in por.items() if k != "pendente"), "por_status": por,
            "passado_completo": prox is None, "passado_em": prox[0] if prox else None, "foco": foco,
            "foco_pronto": foco_pronto}


def rotina(cfg, ocupado, parar=lambda: False, log=print):
    """Segundo plano: uma janela do passado e um lote de conferências por volta; espera a coleta acabar."""
    while not parar():
        if ocupado():
            time.sleep(30)
            continue
        trabalhou = False
        try:
            con = db.conectar()
            try:
                j = proxima_janela(con, cfg)
                if j:
                    preencher_janela(con, j, log)
                    trabalhou = True
            finally:
                con.close()
            if conferir(40, cfg, log, ocupado):
                trabalhou = True
        except Exception as e:
            log(f"Resultados: {e}")
            time.sleep(120)
        time.sleep(15 if trabalhou else 600)
