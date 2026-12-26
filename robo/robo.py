"""Robô de coleta do LicitaOne na nuvem.

Busca no PNCP as licitações com propostas abertas e grava só o que é novo ou mudou no banco D1.
Mesmas regras do coletor do Mac (coletor.py), com a trava de segurança contra falhas do PNCP.

Uso:
    python robo.py rapida   --alvo remote     # novidades desde a última coleta (poucos minutos)
    python robo.py completa --alvo remote     # varre todas as UFs e modalidades (cerca de 1 hora)
    --alvo local grava no banco de teste do computador (nunca na nuvem).
"""
import argparse
import json
import re
import unicodedata
import os
import subprocess
import ssl
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

AQUI = Path(__file__).resolve().parent
sys.path.insert(0, str(AQUI))
import texto  # corretor de textos do LicitaOne (usa dados/vocabulario.json)

# ---------------------------------------------------------------- configuração
BANCO = "licitaone-teste"
UFS = ["AC", "AL", "AM", "AP", "BA", "CE", "DF", "ES", "GO", "MA", "MG", "MS", "MT", "PA",
       "PB", "PE", "PI", "PR", "RJ", "RN", "RO", "RR", "RS", "SC", "SE", "SP", "TO"]
MODALIDADES = [6, 8, 4]
MODALIDADES_NOMES = {4: "Concorrência - Eletrônica", 6: "Pregão - Eletrônico", 8: "Dispensa"}
TAMANHO_PAGINA = 50
WORKERS = 3
DIAS_A_FRENTE = 365
LIMITE_LINHAS = 15000     # trava: se uma coleta quiser gravar mais que isso, algo está errado
URL_PROPOSTA = "https://pncp.gov.br/api/consulta/v1/contratacoes/proposta"
URL_ATUALIZACAO = "https://pncp.gov.br/api/consulta/v1/contratacoes/atualizacao"
USER_AGENT = "monitor-licitacoes/0.1"
WRANGLER = os.environ.get("WRANGLER", "npx --yes wrangler@4").split()


def agora_br():
    """Horário de Brasília (UTC-3), o mesmo usado no banco."""
    return (datetime.now(timezone.utc) - timedelta(hours=3)).replace(tzinfo=None)


def iso(d):
    return d.isoformat(timespec="seconds")


def log(msg):
    print(f"[{agora_br():%H:%M:%S}] {msg}", flush=True)


# ---------------------------------------------------------------- ritmo e PNCP
class Ritmo:
    """Ao primeiro 429 todas as threads param juntas (30s, 60s, 120s... até 5 min)."""
    INTERVALO, PAUSAS = 0.6, [30, 60, 120, 240, 300]

    def __init__(self):
        self.trava, self.ultima, self.pausa_ate, self.nivel = threading.Lock(), 0.0, 0.0, 0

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

    def sucesso(self):
        with self.trava:
            self.nivel = 0

    def bloqueado(self, retry_after=None):
        with self.trava:
            if time.monotonic() < self.pausa_ate:
                return
            pausa = retry_after or self.PAUSAS[min(self.nivel, len(self.PAUSAS) - 1)]
            self.nivel += 1
            self.pausa_ate = time.monotonic() + pausa
        log(f"PNCP pediu calma (HTTP 429): pausando todas as consultas por {pausa}s")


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


def http_json(url, tentativas=4, timeout=90, tentativas_429=8):
    espera, falhas, bloqueios, erro = 5, 0, 0, ""
    while True:
        ritmo.aguardar_vez()
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": USER_AGENT})
            with abrir_pncp(req, timeout) as r:
                corpo = r.read()
                ritmo.sucesso()
                return None if r.status == 204 or not corpo else json.loads(corpo.decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 429:
                bloqueios += 1
                if bloqueios > tentativas_429:
                    raise RuntimeError(f"PNCP seguiu bloqueando (429) após {tentativas_429} pausas")
                ra = e.headers.get("Retry-After", "")
                ritmo.bloqueado(int(ra) if ra.isdigit() else None)
                continue
            # As consultas daqui são listagens: sem resultado, o PNCP responde 204. Qualquer erro HTTP (403, 400, 500...)
            # é recusa ou falha dele; devolver "vazio" fazia a coleta terminar com zero licitações e zero erros.
            erro = f"HTTP {e.code}"
        except Exception as e:
            erro = type(e).__name__
        falhas += 1
        if falhas >= tentativas:
            raise RuntimeError(f"{erro} após {tentativas} tentativas")
        time.sleep(espera)
        espera = min(espera * 2, 60)


# ---------------------------------------------------------------- banco D1 (via wrangler)
class D1:
    def __init__(self, alvo, pasta):
        self.alvo, self.pasta = alvo, pasta

    def _rodar(self, extra):
        cmd = WRANGLER + ["d1", "execute", BANCO, "--remote" if self.alvo == "remote" else "--local",
                          "--yes", "--json"] + extra
        r = subprocess.run(cmd, cwd=self.pasta, capture_output=True, text=True, timeout=900)
        saida = r.stdout
        i = saida.find("[")
        if r.returncode != 0 or i < 0:
            raise RuntimeError(f"wrangler falhou ({r.returncode}): {(r.stderr or saida)[-600:]}")
        return json.loads(saida[i:])

    def consultar(self, sql):
        return self._rodar(["--command", sql])[0]["results"]

    def executar_texto(self, sql):
        with tempfile.TemporaryDirectory() as tmp:
            arq = Path(tmp) / "ddl.sql"
            arq.write_text(sql, encoding="utf-8")
            return self.executar_arquivo(arq)

    def executar_arquivo(self, caminho):
        res = self._rodar(["--file", str(caminho)])
        return sum((b.get("meta") or {}).get("rows_written", 0) for b in res)


COLUNAS_ESTADO = ("pncp_id, atualizacao, uf, modalidade_id, modalidade, valor_estimado, encerramento, situacao, orgao, "
                  "orgao_frase, primeiro_visto, srp, res_status, municipio, objeto, objeto_frase, dup, unidade")
LOTE_LEITURA = 5000   # o D1 recusa resposta acima de 50 MB; em lotes pequenos a tabela pode crescer


def ler_contratacoes(d1, lote=LOTE_LEITURA):
    """Lê o estado de contratacoes em lotes (pela chave pncp_id), em vez de uma resposta só."""
    todas, ultimo = {}, ""
    while True:
        chave = ultimo.replace("'", "''")
        linhas = d1.consultar(f"SELECT {COLUNAS_ESTADO} FROM contratacoes "
                              f"WHERE pncp_id > '{chave}' ORDER BY pncp_id LIMIT {int(lote)}")
        for r in linhas:
            todas[r["pncp_id"]] = r
        if len(linhas) < lote:
            return todas
        ultimo = linhas[-1]["pncp_id"]


DDL = """CREATE TABLE IF NOT EXISTS resumo (chave TEXT PRIMARY KEY, json TEXT, atualizado_em TEXT);
CREATE TABLE IF NOT EXISTS cache_api (chave TEXT PRIMARY KEY, json TEXT, buscado_em TEXT);
"""
FAIXAS = ["Não informado", "Até R$ 50 mil", "R$ 50–200 mil", "R$ 200 mil–1 mi", "R$ 1–5 mi", "Acima de R$ 5 mi"]
INATIVAS = ("Suspensa", "Revogada", "Anulada")
ATIPICO = 1e9      # edital acima de R$ 1 bilhão: quase sempre erro de digitação; distorce o total


def faixa(v):
    if v is None:
        return 0
    return 1 if v < 50000 else 2 if v < 200000 else 3 if v < 1000000 else 4 if v < 5000000 else 5


def _norm_objeto(t):
    """Objeto sem o que muda de um portal para outro: prefixo entre colchetes, 'registro de preços', 'contratação de empresa'."""
    t = re.sub(r"\[[^\]]*\]", " ", (t or "").lower())
    t = "".join(c for c in unicodedata.normalize("NFD", t) if unicodedata.category(c) != "Mn")
    t = re.sub(r"[^a-z0-9]+", " ", t)
    t = re.sub(r"\bregistro de precos?\b", " ", t)
    t = re.sub(r"^\s*(contratacao de empresa( especializada)?|empresa especializada)( para| em| na| no)?( a| o)?\b", " ", t)
    return re.sub(r"\s+", " ", t).strip()[:40]


def marcar_duplicadas(linhas, agora_s):
    """A mesma licitação publicada mais de uma vez (município, valor e começo do objeto iguais, mesmo por órgãos
    diferentes ou com prazo ajustado): fica visível só a de menor número, as outras recebem dup=1.
    Devolve o SQL das mudanças e já atualiza as linhas em memória (o resumo conta só dup=0)."""
    grupos = {}
    for r in linhas:
        v = r.get("valor_estimado")
        if not v or (r.get("encerramento") or "") < agora_s:
            continue
        chave = (r.get("municipio"), r.get("uf"), round(v, 2), _norm_objeto(r.get("objeto")))
        if len(chave[3]) < 15:
            continue
        grupos.setdefault(chave, []).append(r)
    quer = {}
    for rs in grupos.values():
        rs.sort(key=lambda r: r["pncp_id"])
        for i, r in enumerate(rs):
            quer[r["pncp_id"]] = 1 if i else 0
    mudar = {0: [], 1: []}
    for r in linhas:
        if (r.get("encerramento") or "") < agora_s:
            continue
        novo = quer.get(r["pncp_id"], 0)
        if (r.get("dup") or 0) != novo:
            mudar[novo].append(r["pncp_id"])
            r["dup"] = novo
    sql = []
    for valor, ids in mudar.items():
        for i in range(0, len(ids), 200):
            sql.append(f"UPDATE contratacoes SET dup = {valor} WHERE pncp_id IN ({','.join(q(x) for x in ids[i:i + 200])});")
    return "\n".join(sql) + ("\n" if sql else ""), len(mudar[1])


def calcular_resumo(linhas, agora_s, base):
    """Números da tela inicial (os mesmos do /api/meta e /api/painel sem filtro), calculados aqui uma vez
    por coleta, para o site não varrer a tabela inteira a cada visita."""
    ab = agora_br()
    em48 = iso(ab + timedelta(days=2))
    ate31 = (ab + timedelta(days=31)).strftime("%Y-%m-%d")
    ha1d = iso(ab - timedelta(days=1))
    abertas = [r for r in linhas if (r.get("encerramento") or "") >= agora_s and (r.get("situacao") or "") not in INATIVAS and not r.get("dup")]

    def soma(rs):
        return round(sum(r.get("valor_estimado") or 0 for r in rs), 2)

    def soma_sem_atipicos(rs):
        """Soma dos gráficos (estado, órgão, faixa, modalidade, prazo): sem os editais de R$ 1 bi ou mais,
        quase sempre erro de digitação (um só edital do AC de R$ 893 bi pintava o estado inteiro)."""
        return round(sum(r.get("valor_estimado") or 0 for r in rs if (r.get("valor_estimado") or 0) < ATIPICO), 2)

    def agrupar(rs, chave):
        g = {}
        for r in rs:
            g.setdefault(chave(r), []).append(r)
        return g

    ufs_meta = [{"uf": u, "n": len(rs)} for u, rs in sorted(agrupar(abertas, lambda r: r.get("uf")).items(), key=lambda t: str(t[0]))]
    mods = agrupar(abertas, lambda r: r.get("modalidade_id"))
    mods_meta = sorted(({"id": m, "nome": rs[0].get("modalidade"), "n": len(rs)} for m, rs in mods.items()), key=lambda d: -d["n"])
    prazos = agrupar([r for r in abertas if r["encerramento"] < ate31 and r["encerramento"] >= agora_s],
                     lambda r: r["encerramento"][:10])
    faixas = agrupar(abertas, lambda r: faixa(r.get("valor_estimado")))
    orgs = sorted(agrupar(abertas, lambda r: r.get("orgao")).items(), key=lambda t: (-len(t[1]), -soma_sem_atipicos(t[1])))[:8]
    painel = {
        "kpis": {"total": len(abertas), "valor": soma(abertas),
                 "urgentes": sum(1 for r in abertas if r["encerramento"] <= em48),
                 "novas": sum(1 for r in abertas if (r.get("primeiro_visto") or "") >= ha1d and (r.get("primeiro_visto") or "") > (base or "9999")),
                 "sigilosas": sum(1 for r in abertas if r.get("valor_estimado") is None),
                 "srp": sum(r.get("srp") or 0 for r in abertas),
                 "atipicas": sum(1 for r in abertas if (r.get("valor_estimado") or 0) >= ATIPICO),
                 "valor_atipicas": round(sum((r.get("valor_estimado") or 0) for r in abertas if (r.get("valor_estimado") or 0) >= ATIPICO), 2),
                 "fracassadas": sum(1 for r in abertas if r.get("res_status") == "fracassada"),
                 "desertas": sum(1 for r in abertas if r.get("res_status") == "deserta"),
                 "parciais": sum(1 for r in abertas if r.get("res_status") == "parcial")},
        "prazos": [{"dia": d, "n": len(rs), "valor": soma_sem_atipicos(rs)} for d, rs in sorted(prazos.items())],
        "modalidades": [{"id": m["id"], "nome": m["nome"], "n": m["n"], "valor": soma_sem_atipicos(mods[m["id"]])} for m in mods_meta],
        "faixas": [{"id": f, "nome": FAIXAS[f], "n": len(rs), "valor": soma_sem_atipicos(rs)} for f, rs in sorted(faixas.items())],
        "orgaos": [{"orgao": o, "uf": rs[0].get("uf"), "orgao_frase": rs[0].get("orgao_frase") or o, "n": len(rs), "valor": soma_sem_atipicos(rs)}
                   for o, rs in orgs],
        "ufs": [{"uf": u, "n": len(rs), "valor": soma_sem_atipicos(rs)} for u, rs in agrupar(abertas, lambda r: r.get("uf")).items()],
        "municipios": [],
    }
    return {"abertas": len(abertas), "ufs": ufs_meta, "modalidades": mods_meta}, painel


CAMPOS_FUNIL = ("pncp_id", "orgao", "orgao_frase", "objeto", "objeto_frase", "municipio", "uf", "valor_estimado", "encerramento", "modalidade")


def calcular_funil(linhas, agora_s):
    """Funil de prazos do painel, dia a dia nos próximos 32 dias: quantidade, valor sem os atípicos e as 3 maiores
    de cada dia, para o Brasil e para cada estado. O site junta os dias em faixas (hoje, amanhã, 2–6 dias…) na hora
    da visita, então o funil continua certo mesmo entre uma coleta e outra."""
    ate = (agora_br() + timedelta(days=32)).strftime("%Y-%m-%d")
    abertas = [r for r in linhas if agora_s <= (r.get("encerramento") or "") < ate
               and (r.get("situacao") or "") not in INATIVAS and not r.get("dup")]
    def por_dia(rs):
        dias = {}
        for r in rs:
            dias.setdefault(r["encerramento"][:10], []).append(r)
        saida = {}
        for d, grupo in sorted(dias.items()):
            normais = [r for r in grupo if (r.get("valor_estimado") or 0) < ATIPICO]
            top = sorted((r for r in normais if r.get("valor_estimado")), key=lambda r: -r["valor_estimado"])[:3]
            saida[d] = {"n": len(grupo), "valor": round(sum(r.get("valor_estimado") or 0 for r in normais), 2),
                        "itens": [{c: r.get(c) for c in CAMPOS_FUNIL} for r in top]}
        return saida
    por_uf = {}
    for r in abertas:
        por_uf.setdefault(r.get("uf") or "", []).append(r)
    return {"funil": por_dia(abertas), **{f"funil:{u}": por_dia(rs) for u, rs in por_uf.items() if u}}


def sql_resumo(meta_base, painel, agora_s, funil=None):
    pares = [("meta_base", meta_base), ("painel", painel)] + list((funil or {}).items())
    return "\n".join(
        f"INSERT OR REPLACE INTO resumo (chave, json, atualizado_em) VALUES ({q(k)},{q(json.dumps(v, ensure_ascii=False))},{q(agora_s)});"
        for k, v in pares) + "\n" + LIMPAR_CACHE


# Respostas guardadas que dependem das licitações saem a cada coleta. Ficam as de longa duração que não dependem
# delas: preços de item (24 h, consulta externa), interpretação do tema no catálogo (24 h) e as do Mercado
# (essas o robô diário apaga quando atualiza os preços do Mercado).
LIMPAR_CACHE = ("DELETE FROM cache_api WHERE chave NOT LIKE 'precos:%' AND chave NOT LIKE 'interp:%' "
                "AND chave NOT LIKE 'mercado:%' AND chave NOT LIKE 'mercado-status:%';\n")


def q(v):
    """Valor como literal SQL (texto entre aspas, dobradas por dentro)."""
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, (int, float)):
        return repr(v)
    return "'" + str(v).replace("\x00", "").replace("'", "''") + "'"


# ---------------------------------------------------------------- linha da licitação
COLUNAS = ["pncp_id", "cnpj", "ano", "seq", "objeto", "orgao", "unidade", "municipio", "uf", "modalidade_id",
           "modalidade", "modo_disputa", "valor_estimado", "srp", "abertura", "encerramento", "situacao",
           "link_origem", "amparo", "publicacao", "atualizacao", "objeto_frase", "orgao_frase", "unidade_frase"]


def montar_linha(item):
    org, un = item.get("orgaoEntidade") or {}, item.get("unidadeOrgao") or {}
    objeto = texto.corrigir((item.get("objetoCompra") or "").strip())
    orgao, unidade = texto.corrigir(org.get("razaoSocial")), texto.corrigir(un.get("nomeUnidade"))
    return {
        "pncp_id": item["numeroControlePNCP"], "cnpj": org.get("cnpj"), "ano": item.get("anoCompra"),
        "seq": item.get("sequencialCompra"), "objeto": objeto, "orgao": orgao, "unidade": unidade,
        "municipio": un.get("municipioNome"), "uf": un.get("ufSigla"), "modalidade_id": item.get("modalidadeId"),
        "modalidade": item.get("modalidadeNome"), "modo_disputa": item.get("modoDisputaNome"),
        "valor_estimado": item.get("valorTotalEstimado") or None,   # 0 no PNCP = sigiloso ou não informado
        "srp": 1 if item.get("srp") else 0, "abertura": item.get("dataAberturaProposta"),
        "encerramento": item.get("dataEncerramentoProposta"), "situacao": item.get("situacaoCompraNome"),
        "link_origem": item.get("linkSistemaOrigem"), "amparo": (item.get("amparoLegal") or {}).get("nome"),
        "publicacao": item.get("dataPublicacaoPncp"),
        "atualizacao": item.get("dataAtualizacaoGlobal") or item.get("dataAtualizacao"),
        "objeto_frase": texto.caixa_frase(objeto), "orgao_frase": texto.caixa_nome(orgao),
        "unidade_frase": texto.caixa_nome(unidade),
    }


TEXTOS_BUSCA = ("objeto", "orgao", "unidade", "municipio")


def comandos(linha, novo, agora, antigo=None):
    """SQL para gravar uma licitação: nova (insere) ou alterada (atualiza). Na alterada, o índice de busca só
    ganha uma cópia nova se algum texto da busca mudou (quase nunca: só a data ou a situação costumam mudar).
    A cópia antiga fica (apagar por pncp_id varreria o índice inteiro; a busca usa IN, então não repete resultado)."""
    fts = ("INSERT INTO contratacoes_fts (pncp_id, objeto, orgao, unidade, municipio) VALUES "
           f"({q(linha['pncp_id'])},{q(linha['objeto'])},{q(linha['orgao'])},{q(linha['unidade'])},{q(linha['municipio'])});")
    if novo:
        cols = COLUNAS + ["primeiro_visto", "ultimo_visto"]
        vals = [linha[c] for c in COLUNAS] + [agora, agora]
        return [f"INSERT OR IGNORE INTO contratacoes ({','.join(cols)}) VALUES ({','.join(q(v) for v in vals)});", fts]
    sets = ",".join(f"{c}={q(linha[c])}" for c in COLUNAS if c != "pncp_id")
    upd = f"UPDATE contratacoes SET {sets},ultimo_visto={q(agora)} WHERE pncp_id={q(linha['pncp_id'])};"
    if antigo is not None and all((antigo.get(c) or None) == (linha[c] or None) for c in TEXTOS_BUSCA):
        return [upd]
    return [upd, fts]


# ---------------------------------------------------------------- coleta
def baixar_combinacao(uf, modalidade, data_final, receber):
    pagina, consultas, total = 1, 0, 0
    while True:
        params = {"dataFinal": data_final, "codigoModalidadeContratacao": modalidade,
                  "pagina": pagina, "tamanhoPagina": TAMANHO_PAGINA, "uf": uf}
        try:
            dados = http_json(f"{URL_PROPOSTA}?{urllib.parse.urlencode(params)}")
        except RuntimeError as e:
            raise RuntimeError(f"página {pagina}: {e} ({total} registros já recebidos)") from None
        consultas += 1
        if not dados or not dados.get("data"):
            break
        receber(dados["data"])
        total += len(dados["data"])
        if dados.get("paginasRestantes", 0) <= 0:
            break
        pagina += 1
    return total, consultas


def coletar_completa(recebidos):
    data_final = (agora_br() + timedelta(days=DIAS_A_FRENTE)).strftime("%Y%m%d")
    combos = [(uf, m) for m in MODALIDADES for uf in UFS]
    trava, consultas, falhas = threading.Lock(), 0, []

    def receber(itens):
        with trava:
            for it in itens:
                recebidos[it["numeroControlePNCP"]] = it

    def rodada(lista, workers, rotulo):
        nonlocal consultas
        ruins = []
        log(f"{rotulo}: {len(lista)} combinações (UF × modalidade)...")
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futuros = {pool.submit(baixar_combinacao, uf, m, data_final, receber): (uf, m) for uf, m in lista}
            for i, fut in enumerate(as_completed(futuros), 1):
                uf, m = futuros[fut]
                try:
                    total, n = fut.result()
                    consultas += n
                    log(f"[{i}/{len(lista)}] {uf} {MODALIDADES_NOMES.get(m, m)}: {total} registros")
                except Exception as e:
                    ruins.append((uf, m, str(e)))
                    log(f"[{i}/{len(lista)}] {uf} {MODALIDADES_NOMES.get(m, m)}: ERRO {e}")
        return ruins

    ruins = rodada(combos, WORKERS, "Coleta")
    if ruins:
        log("Aguardando 60s antes da repescagem...")
        time.sleep(60)
        ruins = rodada([(uf, m) for uf, m, _ in ruins], 1, "Repescagem")
    falhas = [f"{uf}/{m}: {e}" for uf, m, e in ruins]
    return consultas, falhas, "nacional" if not falhas else "parcial"


def coletar_rapida(recebidos, estado, agora):
    ultima = estado["ultima"]
    hoje = agora_br()
    desde = max(datetime.fromisoformat(ultima), hoje - timedelta(days=7)) if ultima else hoje - timedelta(days=1)
    consultas, falhas = 0, []
    log(f"Busca de novidades desde {desde:%d/%m %H:%M}...")
    for m in MODALIDADES:
        pagina, vistos, aproveitados = 1, 0, 0
        try:
            while True:
                params = {"dataInicial": desde.strftime("%Y%m%d"), "dataFinal": hoje.strftime("%Y%m%d"),
                          "codigoModalidadeContratacao": m, "pagina": pagina, "tamanhoPagina": TAMANHO_PAGINA}
                dados = http_json(f"{URL_ATUALIZACAO}?{urllib.parse.urlencode(params)}")
                consultas += 1
                if not dados or not dados.get("data"):
                    break
                for it in dados["data"]:
                    vistos += 1
                    enc = it.get("dataEncerramentoProposta")
                    if (enc and enc >= agora) or it.get("numeroControlePNCP") in estado["ids"]:
                        recebidos[it["numeroControlePNCP"]] = it
                        aproveitados += 1
                if dados.get("paginasRestantes", 0) <= 0:
                    break
                pagina += 1
            log(f"{MODALIDADES_NOMES.get(m, m)}: {vistos} alteradas no PNCP, {aproveitados} aproveitadas")
        except Exception as e:
            falhas.append(f"{m}: {e}")
            log(f"{MODALIDADES_NOMES.get(m, m)}: ERRO {e}")
    return consultas, falhas, "nacional"


def principal():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("tipo", choices=["rapida", "completa"])
    ap.add_argument("--alvo", choices=["remote", "local"], required=True)
    ap.add_argument("--so-resumo", action="store_true", help="só recalcula o resumo da tela inicial (não consulta o PNCP)")
    ap.add_argument("--pasta-wrangler", default=str(AQUI), help="pasta com o wrangler.jsonc")
    a = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    caixa = AQUI / "dados" / "caixa.json"
    if caixa.exists():
        texto._caixa.update(json.loads(caixa.read_text(encoding="utf-8")))
    d1 = D1(a.alvo, a.pasta_wrangler)

    inicio = iso(agora_br())
    agora = inicio
    log(f"Lendo o estado atual do banco ({a.alvo})...")
    d1.executar_texto(DDL)
    todas = ler_contratacoes(d1)
    existentes = {k: v["atualizacao"] for k, v in todas.items()}
    ultima = (d1.consultar("SELECT max(inicio) m FROM coletas WHERE erros = 0") or [{}])[0].get("m")
    log(f"{len(existentes)} licitações no banco; última coleta: {ultima}")
    estado = {"ids": existentes, "ultima": ultima}

    if a.so_resumo:
        base = (d1.consultar("SELECT min(fim) f FROM coletas WHERE coalesce(tipo,'completa')='completa' AND abrangencia='nacional' AND erros=0") or [{}])[0].get("f")
        sql_dup, n_dup = marcar_duplicadas(list(todas.values()), agora)
        if sql_dup:
            d1.executar_texto(sql_dup)
        log(f"Duplicadas escondidas: {n_dup}.")
        meta_base, painel = calcular_resumo(list(todas.values()), agora, base)
        d1.executar_texto(sql_resumo(meta_base, painel, agora, calcular_funil(list(todas.values()), agora)))
        log(f"Resumo recalculado: {meta_base['abertas']} abertas.")
        return

    recebidos = {}
    if a.tipo == "completa":
        consultas, falhas, abrangencia = coletar_completa(recebidos)
    else:
        consultas, falhas, abrangencia = coletar_rapida(recebidos, estado, agora)
    log(f"Recebidas do PNCP: {len(recebidos)} licitações em {consultas} consultas, {len(falhas)} falhas.")

    # Trava de segurança: coleta que não trouxe nada e teve falha não grava nada. A completa pergunta por todas as
    # abertas do Brasil: zero licitações nela é sempre problema, mesmo sem nenhuma falha anotada.
    if not recebidos and (falhas or a.tipo == "completa"):
        log("O PNCP não respondeu. Nada foi gravado e o banco ficou como estava.")
        sys.exit(1)

    novos = alterados = 0
    stmts = []
    for pid, it in recebidos.items():
        linha = montar_linha(it)
        if pid not in existentes:
            novos += 1
            stmts += comandos(linha, True, agora)
        elif existentes[pid] != linha["atualizacao"]:
            alterados += 1
            stmts += comandos(linha, False, agora, todas[pid])
    log(f"Para gravar: {novos} novas, {alterados} alteradas.")
    if novos + alterados > LIMITE_LINHAS:
        log(f"Trava de segurança: {novos + alterados} linhas passam do limite de {LIMITE_LINHAS}. Nada foi gravado.")
        sys.exit(1)

    escritas = 0
    with tempfile.TemporaryDirectory() as tmp:
        for i in range(0, len(stmts), 4000):
            arq = Path(tmp) / f"lote_{i // 4000 + 1}.sql"
            arq.write_text("\n".join(stmts[i:i + 4000]) + "\n", encoding="utf-8")
            escritas += d1.executar_arquivo(arq)
            log(f"Lote {i // 4000 + 1} gravado.")
    fim = iso(agora_br())
    registro = ("INSERT INTO coletas (inicio, fim, novos, atualizados, consultas, erros, detalhe, tipo, abrangencia) VALUES "
                f"({q(inicio)},{q(fim)},{novos},{alterados},{consultas},{len(falhas)},{q(chr(10).join(falhas))},"
                f"{q('completa' if a.tipo == 'completa' else 'rapida')},{q(abrangencia)});")
    with tempfile.TemporaryDirectory() as tmp:
        arq = Path(tmp) / "coleta.sql"
        arq.write_text(registro + "\n", encoding="utf-8")
        escritas += d1.executar_arquivo(arq)
    # resumo da tela inicial com o que acabou de ser gravado (sem reler a tabela)
    for pid, it in recebidos.items():
        linha = montar_linha(it)
        atual = todas.get(pid) or {"pncp_id": pid, "primeiro_visto": agora, "res_status": None}
        atual.update(linha)
        todas[pid] = atual
    base = (d1.consultar("SELECT min(fim) f FROM coletas WHERE coalesce(tipo,'completa')='completa' AND abrangencia='nacional' AND erros=0") or [{}])[0].get("f")
    sql_dup, n_dup = marcar_duplicadas(list(todas.values()), iso(agora_br()))
    if sql_dup:
        d1.executar_texto(sql_dup)
    log(f"Duplicadas escondidas: {n_dup}.")
    meta_base, painel = calcular_resumo(list(todas.values()), agora_s=iso(agora_br()), base=base)
    d1.executar_texto(sql_resumo(meta_base, painel, iso(agora_br()), calcular_funil(list(todas.values()), iso(agora_br()))))
    log(f"Concluído: {novos} novas, {alterados} alteradas, {len(falhas)} falhas, ~{escritas} gravações no D1.")
    if a.tipo == "completa" and len(falhas) > 8:
        log("Muitas combinações falharam: marcando a execução como com problema.")
        sys.exit(2)


if __name__ == "__main__":
    principal()
