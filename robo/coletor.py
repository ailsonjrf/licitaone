"""Coletor: baixa do PNCP as contratações com propostas abertas e grava no banco local.

Uso:
    python coletor.py                 # usa ufs/modalidades do config.json
    python coletor.py --uf PE,PB      # restringe UFs nesta execução
    python coletor.py --modalidade 6  # restringe modalidades nesta execução
    python coletor.py --rapida        # só o que foi publicado/alterado desde a última coleta
    python coletor.py --recorrigir    # reaprende o corretor de texto e recorrige o banco
"""
import argparse
import json
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta

import db

URL_PROPOSTA = "https://pncp.gov.br/api/consulta/v1/contratacoes/proposta"
URL_ATUALIZACAO = "https://pncp.gov.br/api/consulta/v1/contratacoes/atualizacao"
URL_PNCP = "https://pncp.gov.br/api/pncp/v1"
USER_AGENT = "monitor-licitacoes/0.1"


class Ritmo:
    """Controle de ritmo compartilhado por todas as threads.

    O PNCP responde 429 quando recebe requisições demais. Ao primeiro 429, TODAS as
    threads param juntas (pausa global, que cresce a cada 429 seguido: 30s, 60s, 120s…
    até 5 min) e o ritmo volta ao normal no primeiro sucesso.
    """
    INTERVALO = 0.6     # segundos mínimos entre duas requisições quaisquer
    PAUSAS = [30, 60, 120, 240, 300]

    def __init__(self):
        self.trava = threading.Lock()
        self.ultima = 0.0
        self.pausa_ate = 0.0
        self.nivel = 0
        self.aviso = None  # função de log, definida pela coleta

    def aguardar_vez(self):
        while True:
            with self.trava:
                agora = time.monotonic()
                livre = max(self.pausa_ate, self.ultima + self.INTERVALO)
                if agora >= livre:
                    self.ultima = agora
                    return
                falta = livre - agora
            time.sleep(min(falta, 5))

    def so_intervalo(self):
        """Para consultas do usuário (detalhe): respeita só o intervalo mínimo, sem esperar a
        pausa global da varredura. Quem clicou não pode ficar minutos esperando."""
        while True:
            with self.trava:
                agora = time.monotonic()
                livre = self.ultima + self.INTERVALO
                if agora >= livre:
                    self.ultima = agora
                    return
                falta = livre - agora
            time.sleep(falta)

    def sucesso(self):
        with self.trava:
            self.nivel = 0

    def bloqueado(self, retry_after=None):
        with self.trava:
            if time.monotonic() < self.pausa_ate:  # outra thread já pausou todo mundo
                return
            pausa = retry_after or self.PAUSAS[min(self.nivel, len(self.PAUSAS) - 1)]
            self.nivel += 1
            self.pausa_ate = time.monotonic() + pausa
        if self.aviso:
            self.aviso(f"PNCP pediu calma (HTTP 429): pausando todas as consultas por {pausa}s")


ritmo = Ritmo()


# Portal PNCP: desde 19/12/2026 o certificado só vale para "www.pncp.gov.br". Cada execução começa pelo endereço
# oficial e só troca para o outro se o certificado for recusado; quando o portal corrigir, volta sozinho.
_PNCP = {"host": "pncp.gov.br"}


def abrir_pncp(req, timeout):
    def pedir():
        url = re.sub(r"//(www\.)?pncp\.gov\.br/", f"//{_PNCP['host']}/", req.full_url)
        return urllib.request.urlopen(urllib.request.Request(url, headers=dict(req.header_items())), timeout=timeout)
    try:
        return pedir()
    except urllib.error.URLError as e:
        if not isinstance(e.reason, ssl.SSLCertVerificationError):
            raise
        _PNCP["host"] = "pncp.gov.br" if _PNCP["host"].startswith("www.") else "www.pncp.gov.br"
        return pedir()


# Erros que falam só do registro pedido ("não cadastrada", "inválido"): quem chama trata como "sem dados".
# Os outros 4xx (401, 403, 408...) são a fonte recusando a consulta: viram falha, para não parecer que não há nada.
SEM_REGISTRO = (400, 404, 410, 422)


def http_json(url, tentativas=4, timeout=90, tentativas_429=8, prioridade=False):
    """GET respeitando o ritmo global. Retorna (status, json|None).

    429 não conta como tentativa comum: aciona a pausa global e tenta de novo
    (até `tentativas_429` vezes). Erros 5xx/timeout usam espera exponencial própria.
    """
    espera, falhas, bloqueios, erro = 5, 0, 0, ""
    while True:
        ritmo.so_intervalo() if prioridade else ritmo.aguardar_vez()
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": USER_AGENT})
            with abrir_pncp(req, timeout) as r:
                corpo = r.read()
                ritmo.sucesso()
                if r.status == 204 or not corpo:
                    return r.status, None
                return r.status, json.loads(corpo.decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 429:
                if prioridade:   # consulta do usuário: avisa na hora em vez de esperar a pausa
                    raise RuntimeError("PNCP limitando consultas (429)")
                bloqueios += 1
                if bloqueios > tentativas_429:
                    raise RuntimeError(f"PNCP seguiu bloqueando (429) após {tentativas_429} pausas")
                ra = e.headers.get("Retry-After", "")
                ritmo.bloqueado(int(ra) if ra.isdigit() else None)
                continue
            if e.code in SEM_REGISTRO:
                return e.code, None
            erro = f"HTTP {e.code}"
        except Exception as e:  # timeout, conexão
            erro = type(e).__name__
        falhas += 1
        if falhas >= tentativas:
            raise RuntimeError(f"{erro} após {tentativas} tentativas")
        time.sleep(espera)
        espera = min(espera * 2, 60)


def lista_json(url, **opcoes):
    """GET de listagem. Lista vazia vem como 200 ou 204, então qualquer 4xx aqui é falha, nunca "sem dados"."""
    status, dados = http_json(url, **opcoes)
    if status >= 400:
        raise RuntimeError(f"HTTP {status} na listagem")
    return dados


def baixar_combinacao(uf, modalidade, data_final, tamanho, ao_receber):
    """Percorre as páginas de uma combinação UF × modalidade, entregando cada página
    a `ao_receber` assim que chega (assim nada se perde se uma página posterior falhar)."""
    pagina, consultas, total = 1, 0, 0
    while True:
        params = {"dataFinal": data_final, "codigoModalidadeContratacao": modalidade,
                  "pagina": pagina, "tamanhoPagina": tamanho}
        if uf:
            params["uf"] = uf
        try:
            dados = lista_json(f"{URL_PROPOSTA}?{urllib.parse.urlencode(params)}")
        except RuntimeError as e:
            raise RuntimeError(f"página {pagina}: {e} ({total} registros já gravados)") from None
        consultas += 1
        if not dados or not dados.get("data"):
            break
        ao_receber(dados["data"])
        total += len(dados["data"])
        if dados.get("paginasRestantes", 0) <= 0:
            break
        pagina += 1
    return total, consultas


def notificar_telegram(cfg, texto):
    token, chat = cfg.get("telegram_token"), cfg.get("telegram_chat_id")
    if not token or not chat:
        return
    dados = urllib.parse.urlencode({"chat_id": chat, "text": texto[:4000]}).encode()
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", dados, timeout=30)
    except Exception as e:
        print(f"[aviso] Telegram falhou: {e}")


def alertas_novos(con, desde):
    """Para cada filtro salvo, conta as contratações que apareceram nesta coleta."""
    saida = []
    for f in con.execute("SELECT * FROM filtros").fetchall():
        where, args = db.where_filtro(f, desde=desde)
        linhas = con.execute(f"SELECT objeto, orgao, uf, valor_estimado, encerramento FROM contratacoes c "
                             f"WHERE {where} ORDER BY encerramento LIMIT 5", args).fetchall()
        total = con.execute(f"SELECT count(*) FROM contratacoes c WHERE {where}", args).fetchone()[0]
        if total:
            saida.append((f["nome"], total, linhas))
    return saida


def novo_andamento(total, ufs_total=None):
    """Andamento organizado da coleta, lido pela tela (o log fica para quem desenvolve)."""
    return {"total": total, "feitos": 0, "ufs": {u: [0, n] for u, n in (ufs_total or {}).items()},
            "uf": None, "mod": None, "novas": 0, "alteradas": 0, "chegaram": [], "ufs_novas": {},
            "inicio_ts": time.time()}

def _registrar(andamento, item, resultado):
    if andamento is None:
        return
    if resultado == "novo":
        andamento["novas"] += 1
        andamento["chegaram"] = ([item.get("numeroControlePNCP")] + andamento["chegaram"])[:10]
        uf = (item.get("unidadeOrgao") or {}).get("ufSigla")
        if uf:
            andamento["ufs_novas"][uf] = andamento["ufs_novas"].get(uf, 0) + 1
    elif resultado == "atualizado":
        andamento["alteradas"] += 1

def coletar(ufs=None, modalidades=None, progresso=print, andamento=None):
    cfg = db.carregar_config()
    ufs = ufs if ufs is not None else (cfg.get("ufs") or db.UFS)
    modalidades = modalidades or cfg.get("modalidades") or [6]
    data_final = (datetime.now() + timedelta(days=cfg.get("dias_a_frente", 365))).strftime("%Y%m%d")
    tamanho = cfg.get("tamanho_pagina", 50)
    # Antes de gravar, marca o instante: tudo com primeiro_visto > inicio é novo desta coleta.
    inicio = datetime.now().isoformat(timespec="seconds")
    time.sleep(1)
    agora = datetime.now().isoformat(timespec="seconds")

    # A UF de foco vai primeiro, para ficar disponível antes do resto do país.
    foco = (cfg.get("uf_foco") or "").upper()
    combos = sorted(((uf, m) for m in modalidades for uf in ufs), key=lambda c: c[0] != foco)
    if andamento is not None:
        andamento.update(novo_andamento(len(combos), {u: len(modalidades) for u in ufs}))
    con = db.conectar(check_same_thread=False)
    trava_db = threading.Lock()
    cont = {"novo": 0, "atualizado": 0, "igual": 0}
    consultas = 0
    ritmo.aviso = progresso

    def gravar(itens):
        with trava_db:
            for item in itens:
                r = db.upsert(con, item, agora)
                cont[r] += 1
                _registrar(andamento, item, r)
            con.commit()

    def rodada(lista, workers, rotulo):
        nonlocal consultas
        falhou = []
        progresso(f"{rotulo}: {len(lista)} combinações (UF × modalidade)...")
        with ThreadPoolExecutor(max_workers=workers) as pool:
            def baixar(uf, m):
                if andamento is not None:
                    andamento.update(uf=uf, mod=db.MODALIDADES.get(m, str(m)))
                return baixar_combinacao(uf, m, data_final, tamanho, gravar)
            futuros = {pool.submit(baixar, uf, m): (uf, m) for uf, m in lista}
            for i, fut in enumerate(as_completed(futuros), 1):
                uf, m = futuros[fut]
                nome = f"[{i}/{len(lista)}] {uf} {db.MODALIDADES.get(m, m)}"
                try:
                    total, n = fut.result()
                    consultas += n
                    progresso(f"{nome}: {total} registros")
                    if andamento is not None and rotulo == "Coleta":
                        andamento["feitos"] += 1
                        if uf in andamento["ufs"]:
                            andamento["ufs"][uf][0] += 1
                except Exception as e:
                    falhou.append((uf, m, str(e)))
                    progresso(f"{nome}: ERRO {e}")
                    if andamento is not None and rotulo == "Coleta":
                        andamento["feitos"] += 1   # conta como conferida; a repescagem tenta de novo
        return falhou

    falhas = rodada(combos, cfg.get("workers", 3), "Coleta")
    if falhas:
        # Repescagem: uma combinação por vez, depois de dar um respiro ao PNCP.
        progresso("Aguardando 60s antes da repescagem das combinações com erro...")
        time.sleep(60)
        falhas = rodada([(uf, m) for uf, m, _ in falhas], 1, "Repescagem")

    falhas = [f"{uf}/{m}: {e}" for uf, m, e in falhas]
    try:
        db.atualizar_vocabulario(con, progresso)  # reaprende a corrigir textos com os dados novos
    except Exception as e:
        progresso(f"[aviso] corretor de texto não atualizado: {e}")
    abr = "nacional" if set(db.UFS) <= {u.upper() for u in ufs} else "parcial"
    return finalizar(con, cfg, "completa", inicio, cont, consultas, falhas, progresso, abr)


def coletar_rapida(progresso=print, andamento=None):
    """Busca só o que foi publicado ou alterado no PNCP desde a última coleta.

    Usa /contratacoes/atualizacao em âmbito nacional (sem dividir por UF): poucas
    dezenas de requisições, em vez das ~560 da varredura completa. Pega licitações
    novas, retificações e mudanças de situação (suspensa, revogada…).
    """
    cfg = db.carregar_config()
    modalidades = cfg.get("modalidades") or [6]
    ufs = {u.upper() for u in cfg.get("ufs") or []}
    con = db.conectar()
    ultima = con.execute("SELECT max(inicio) FROM coletas WHERE erros = 0").fetchone()[0]
    hoje = datetime.now()
    # Começa no dia da última coleta bem-sucedida (cobre a virada da meia-noite), no máximo 7 dias atrás.
    desde = max(datetime.fromisoformat(ultima), hoje - timedelta(days=7)) if ultima else hoje - timedelta(days=1)
    inicio = hoje.isoformat(timespec="seconds")
    time.sleep(1)
    agora = datetime.now().isoformat(timespec="seconds")
    ritmo.aviso = progresso

    cont = {"novo": 0, "atualizado": 0, "igual": 0}
    consultas, falhas = 0, []
    if andamento is not None:
        andamento.update(novo_andamento(len(modalidades)))
    progresso(f"Busca de novidades desde {desde:%d/%m %H:%M}...")
    for m in modalidades:
        if andamento is not None:
            andamento.update(uf=None, mod=db.MODALIDADES.get(m, str(m)))
        pagina, vistos, aproveitados = 1, 0, 0
        try:
            while True:
                params = {"dataInicial": desde.strftime("%Y%m%d"), "dataFinal": hoje.strftime("%Y%m%d"),
                          "codigoModalidadeContratacao": m, "pagina": pagina,
                          "tamanhoPagina": cfg.get("tamanho_pagina", 50)}
                dados = lista_json(f"{URL_ATUALIZACAO}?{urllib.parse.urlencode(params)}")
                consultas += 1
                if not dados or not dados.get("data"):
                    break
                for item in dados["data"]:
                    vistos += 1
                    uf = (item.get("unidadeOrgao") or {}).get("ufSigla")
                    if ufs and uf not in ufs:
                        continue
                    enc = item.get("dataEncerramentoProposta")
                    aberta = enc and enc >= agora
                    ja_temos = con.execute("SELECT 1 FROM contratacoes WHERE pncp_id=?",
                                           (item.get("numeroControlePNCP"),)).fetchone()
                    if aberta or ja_temos:  # abertas, ou atualização de algo que já monitoramos
                        r = db.upsert(con, item, agora)
                        cont[r] += 1
                        _registrar(andamento, item, r)
                        aproveitados += 1
                con.commit()
                if dados.get("paginasRestantes", 0) <= 0:
                    break
                pagina += 1
            progresso(f"{db.MODALIDADES.get(m, m)}: {vistos} alteradas no PNCP, {aproveitados} com proposta aberta")
            if andamento is not None:
                andamento["feitos"] += 1
        except Exception as e:
            con.commit()
            falhas.append(f"{m}: {e}")
            progresso(f"{db.MODALIDADES.get(m, m)}: ERRO {e}")
    return finalizar(con, cfg, "rapida", inicio, cont, consultas, falhas, progresso)


def finalizar(con, cfg, tipo, inicio, cont, consultas, falhas, progresso, abrangencia="nacional"):
    """Registra a coleta, avisa os alertas (Telegram) e devolve o resumo."""
    novos, atualizados, erros = cont["novo"], cont["atualizado"], len(falhas)
    fim = datetime.now().isoformat(timespec="seconds")
    con.execute("INSERT INTO coletas (inicio, fim, novos, atualizados, consultas, erros, detalhe, tipo, "
                "abrangencia) VALUES (?,?,?,?,?,?,?,?,?)",
                (inicio, fim, novos, atualizados, consultas, erros, "\n".join(falhas), tipo, abrangencia))
    con.commit()

    alertas = alertas_novos(con, inicio)
    if alertas:
        partes = ["Novas licitações nos seus filtros:"]
        for nome, total, linhas in alertas:
            partes.append(f"\n▶ {nome}: {total} nova(s)")
            for l in linhas:
                valor = f"R$ {l['valor_estimado']:,.2f}" if l["valor_estimado"] else "valor sigiloso"
                partes.append(f"• [{l['uf']}] {l['objeto'][:140]} — {valor} — encerra {l['encerramento'][:10]}")
        notificar_telegram(cfg, "\n".join(partes))
    con.close()
    rotulo = "Varredura completa" if tipo == "completa" else "Busca de novidades"
    progresso(f"{rotulo} concluída: {novos} novas, {atualizados} atualizadas, {consultas} consultas, "
              f"{erros} com erro.")
    return {"tipo": tipo, "inicio": inicio, "fim": fim, "novos": novos, "atualizados": atualizados,
            "consultas": consultas, "erros": erros, "alertas": [(a[0], a[1]) for a in alertas]}


def detalhe_pncp(cnpj, ano, seq, tipo):
    """Busca itens ou arquivos de uma contratação direto no PNCP."""
    if tipo == "itens":
        url = f"{URL_PNCP}/orgaos/{cnpj}/compras/{ano}/{seq}/itens?pagina=1&tamanhoPagina=500"
    else:  # arquivos | historico
        url = f"{URL_PNCP}/orgaos/{cnpj}/compras/{ano}/{seq}/{tipo}"
    _, dados = http_json(url, tentativas=2, timeout=25, prioridade=True)
    return dados or []


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--uf", help="UFs separadas por vírgula (ex.: PE,PB)")
    ap.add_argument("--modalidade", help="códigos PNCP separados por vírgula (ex.: 6,8)")
    ap.add_argument("--rapida", action="store_true", help="só novidades desde a última coleta (segundos)")
    ap.add_argument("--recorrigir", action="store_true", help="reaprende o vocabulário e recorrige os textos do banco")
    a = ap.parse_args()
    if a.recorrigir:
        db.atualizar_vocabulario(db.conectar())
        sys.exit()
    if a.rapida:
        coletar_rapida()
        sys.exit()
    coletar(
        ufs=[u.strip().upper() for u in a.uf.split(",")] if a.uf else None,
        modalidades=[int(m) for m in a.modalidade.split(",")] if a.modalidade else None,
    )
