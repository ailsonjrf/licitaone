"""Banco SQLite local: contratações, busca textual (FTS5), filtros salvos e histórico de coletas."""
import json
import re
import sqlite3
import unicodedata
from pathlib import Path

import texto

BASE = Path(__file__).resolve().parent
DB_PATH = BASE / "dados" / "licitacoes.db"

MODALIDADES = {
    1: "Leilão - Eletrônico",
    2: "Diálogo Competitivo",
    3: "Concurso",
    4: "Concorrência - Eletrônica",
    5: "Concorrência - Presencial",
    6: "Pregão - Eletrônico",
    7: "Pregão - Presencial",
    8: "Dispensa",
    9: "Inexigibilidade",
    10: "Manifestação de Interesse",
    11: "Pré-qualificação",
    12: "Credenciamento",
    13: "Leilão - Presencial",
}

UFS = ["AC", "AL", "AM", "AP", "BA", "CE", "DF", "ES", "GO", "MA", "MG", "MS", "MT", "PA",
       "PB", "PE", "PI", "PR", "RJ", "RN", "RO", "RR", "RS", "SC", "SE", "SP", "TO"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS contratacoes (
    pncp_id        TEXT PRIMARY KEY,
    cnpj           TEXT, ano INTEGER, seq INTEGER,
    objeto         TEXT, orgao TEXT, unidade TEXT, municipio TEXT, uf TEXT,
    modalidade_id  INTEGER, modalidade TEXT, modo_disputa TEXT,
    valor_estimado REAL, srp INTEGER,
    abertura       TEXT, encerramento TEXT,
    situacao       TEXT, link_origem TEXT, amparo TEXT,
    publicacao     TEXT, atualizacao TEXT,
    primeiro_visto TEXT, ultimo_visto TEXT,
    raw            TEXT
);
CREATE INDEX IF NOT EXISTS ix_c_enc ON contratacoes(encerramento);
CREATE INDEX IF NOT EXISTS ix_c_uf ON contratacoes(uf);
CREATE INDEX IF NOT EXISTS ix_c_visto ON contratacoes(primeiro_visto);

CREATE VIRTUAL TABLE IF NOT EXISTS contratacoes_fts USING fts5(
    pncp_id UNINDEXED, objeto, orgao, unidade, municipio,
    tokenize = "unicode61 remove_diacritics 2"
);

CREATE TABLE IF NOT EXISTS filtros (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nome TEXT NOT NULL, termos TEXT, uf TEXT, modalidade_id INTEGER,
    valor_min REAL, valor_max REAL,
    criado_em TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%S','now','localtime')),
    visto_em  TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%S','now','localtime'))
);

CREATE TABLE IF NOT EXISTS coletas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    inicio TEXT, fim TEXT, novos INTEGER, atualizados INTEGER,
    consultas INTEGER, erros INTEGER, detalhe TEXT
);

CREATE TABLE IF NOT EXISTS meta_kv (chave TEXT PRIMARY KEY, valor TEXT);

CREATE TABLE IF NOT EXISTS cat_grupo (codigo INTEGER PRIMARY KEY, nome TEXT, nome_sa TEXT);
CREATE TABLE IF NOT EXISTS cat_classe (codigo INTEGER PRIMARY KEY, nome TEXT, nome_sa TEXT, grupo INTEGER);
CREATE TABLE IF NOT EXISTS cat_pdm (codigo INTEGER PRIMARY KEY, nome TEXT, nome_sa TEXT, classe INTEGER, grupo INTEGER);

-- Preços/resultados de itens (Compras.gov.br "pesquisa de preço"), por estado: base do Top fornecedores por tema.
CREATE TABLE IF NOT EXISTS mercado_precos (
    id_item TEXT PRIMARY KEY, id_compra TEXT, data_resultado TEXT, ni TEXT, fornecedor TEXT,
    item INTEGER, pdm INTEGER, classe INTEGER, grupo INTEGER, descricao TEXT, desc_sa TEXT, marca TEXT,
    qtd REAL, preco REAL, unidade TEXT, uasg TEXT, orgao TEXT, municipio TEXT, uf TEXT, esfera TEXT
);
CREATE INDEX IF NOT EXISTS ix_mp_uf_grupo ON mercado_precos(uf, grupo, data_resultado);
CREATE INDEX IF NOT EXISTS ix_mp_uf_classe ON mercado_precos(uf, classe, data_resultado);
CREATE INDEX IF NOT EXISTS ix_mp_uf_pdm ON mercado_precos(uf, pdm, data_resultado);
CREATE INDEX IF NOT EXISTS ix_mp_ni ON mercado_precos(ni);
CREATE TABLE IF NOT EXISTS mercado_pdm (uf TEXT, pdm INTEGER, feito_em TEXT, linhas INTEGER, PRIMARY KEY (uf, pdm));
CREATE TABLE IF NOT EXISTS mercado_fila (uf TEXT, pdm INTEGER, prioridade INTEGER, pedido_em TEXT, PRIMARY KEY (uf, pdm));
CREATE TABLE IF NOT EXISTS cache_api (chave TEXT PRIMARY KEY, json TEXT, buscado_em TEXT);

-- Central de Oportunidades (ver oportunidades.py): lida/não lida fica aqui, não no navegador
CREATE TABLE IF NOT EXISTS oportunidades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pncp_id TEXT, numero INTEGER, tipo TEXT,                 -- tipo: preco | fracasso
    codigo INTEGER, descricao TEXT, unidade TEXT, quantidade REAL, estimado REAL,
    ref_mediana REAL, ref_minimo REAL, ref_maximo REAL, ref_n INTEGER, ref_origem TEXT, ref_de TEXT, ref_ate TEXT, ref_unidade TEXT,
    desvio REAL, base TEXT, motivo TEXT, situacao_item TEXT,
    modalidade_id INTEGER, modalidade TEXT, uf TEXT, municipio TEXT, orgao TEXT, objeto TEXT, encerramento TEXT,
    reaberta TEXT, expira_em TEXT,
    detectado_em TEXT, atualizado_em TEXT, ativa INTEGER DEFAULT 1, lida INTEGER DEFAULT 0, lida_em TEXT,
    UNIQUE (pncp_id, numero, tipo)
);
CREATE INDEX IF NOT EXISTS ix_opo_estado ON oportunidades(ativa, lida);
CREATE TABLE IF NOT EXISTS opo_varridas (pncp_id TEXT, tipo TEXT, feito_em TEXT, PRIMARY KEY (pncp_id, tipo));

CREATE TABLE IF NOT EXISTS empresas_cache (
    cnpj TEXT PRIMARY KEY, json TEXT, buscado_em TEXT
);

CREATE TABLE IF NOT EXISTS cache_detalhe (
    pncp_id TEXT, tipo TEXT, json TEXT, buscado_em TEXT,
    PRIMARY KEY (pncp_id, tipo)
);
"""


def conectar(**kw):
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30, **kw)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    if "tipo" not in {r[1] for r in con.execute("PRAGMA table_info(coletas)")}:
        con.execute("ALTER TABLE coletas ADD COLUMN tipo TEXT DEFAULT 'completa'")
        con.commit()
    if "abrangencia" not in {r[1] for r in con.execute("PRAGMA table_info(coletas)")}:
        # 'nacional' = consultou todas as UFs; só uma varredura nacional sem erros vira linha de base.
        con.execute("ALTER TABLE coletas ADD COLUMN abrangencia TEXT")
        con.execute("UPDATE coletas SET abrangencia = CASE WHEN coalesce(tipo,'completa')='rapida' "
                    "OR consultas >= 200 THEN 'nacional' ELSE 'parcial' END")
        con.commit()
    if "municipio" not in {r[1] for r in con.execute("PRAGMA table_info(filtros)")}:
        con.execute("ALTER TABLE filtros ADD COLUMN municipio TEXT")
        con.commit()
    if "resultado" not in {r[1] for r in con.execute("PRAGMA table_info(filtros)")}:
        con.execute("ALTER TABLE filtros ADD COLUMN resultado TEXT")     # alerta de fracassadas/desertas
        con.commit()
    # Resultado da licitação, conferido nos itens do PNCP depois do encerramento (ver resultados.py).
    existentes = {r[1] for r in con.execute("PRAGMA table_info(contratacoes)")}
    for col, tipo in COLUNAS_RESULTADO.items():
        if col not in existentes:
            con.execute(f"ALTER TABLE contratacoes ADD COLUMN {col} {tipo}")
    if "desc_sa" not in {r[1] for r in con.execute("PRAGMA table_info(mercado_precos)")}:
        con.execute("ALTER TABLE mercado_precos ADD COLUMN desc_sa TEXT")
    con.executescript("CREATE INDEX IF NOT EXISTS ix_c_res ON contratacoes(res_status);"
                      "CREATE INDEX IF NOT EXISTS ix_c_cnpj ON contratacoes(cnpj);")
    con.commit()
    return con

COLUNAS_RESULTADO = {
    "res_status": "TEXT",          # fracassada | deserta | parcial | ok (vazio = ainda não conferida)
    "res_total": "INTEGER", "res_fracassados": "INTEGER", "res_desertos": "INTEGER",
    "res_cancelados": "INTEGER", "res_homologados": "INTEGER", "res_andamento": "INTEGER",
    "res_valor": "REAL",           # soma do valor dos itens fracassados/desertos
    "res_checagens": "INTEGER DEFAULT 0", "res_final": "INTEGER DEFAULT 0",
    "res_checado_em": "TEXT", "res_marcado_em": "TEXT",   # marcado_em = quando virou fracassada/deserta/parcial
}

def ler_kv(con, chave, padrao=None):
    r = con.execute("SELECT valor FROM meta_kv WHERE chave=?", (chave,)).fetchone()
    return r[0] if r else padrao

def gravar_kv(con, chave, valor):
    con.execute("INSERT OR REPLACE INTO meta_kv (chave, valor) VALUES (?,?)", (chave, str(valor)))
    con.commit()


# Situações em que a licitação não está recebendo propostas, mesmo com prazo futuro.
INATIVAS = ("Suspensa", "Revogada", "Anulada")

def sql_ativa(alias="c."):
    return f"coalesce({alias}situacao,'') NOT IN ({','.join(repr(x) for x in INATIVAS)})"

def linha_base(con):
    """Fim da primeira varredura nacional completa sem erros. Tudo que já existia até ali é a
    base inicial, não "novidade"; antes disso não há linha de base (None)."""
    return con.execute("SELECT min(fim) FROM coletas WHERE coalesce(tipo,'completa')='completa' "
                       "AND abrangencia='nacional' AND erros=0").fetchone()[0]

def _sem_acento(txt):
    return "".join(c for c in unicodedata.normalize("NFD", txt) if unicodedata.category(c) != "Mn")


STOPWORDS = {"a", "o", "as", "os", "e", "de", "da", "do", "das", "dos", "em", "no", "na", "nos", "nas",
             "para", "com", "por", "um", "uma", "ao", "aos"}


def radical(p):
    """Reduz plural/singular do português a um prefixo comum (passagem/passagens -> passage)."""
    if len(p) <= 4:
        return p
    regras = [("oes", 3), ("aes", 3), ("ao", 2), ("ens", 2), ("em", 1), ("ais", 3), ("eis", 3),
              ("al", 2), ("el", 2), ("res", 2), ("zes", 2), ("s", 1)]
    for fim, corte in regras:
        if p.endswith(fim) and len(p) - corte >= 4:
            return p[:-corte]
    return p


def montar_fts(termos):
    """Converte 'passagem aerea, locacao veiculo, -obra' em expressão FTS5.

    Vírgula separa alternativas (OU); palavras dentro de uma alternativa precisam
    aparecer todas (E), com busca por prefixo; termo iniciado por '-' exclui.
    Retorna None se não houver termo positivo.
    """
    if not termos:
        return None
    positivos, negativos = [], []
    for parte in termos.split(","):
        parte = parte.strip()
        if not parte:
            continue
        neg = parte.startswith("-")
        palavras = [p for p in re.findall(r"\w+", _sem_acento(parte.lstrip("-")).lower())
                    if p not in STOPWORDS]
        if not palavras:
            continue
        expr = " AND ".join(f'"{radical(p)}"*' for p in palavras)
        (negativos if neg else positivos).append(f"({expr})")
    if not positivos:
        return None
    q = "(" + " OR ".join(positivos) + ")"
    for n in negativos:
        q += f" NOT {n}"
    return q


# Filtro "Resultado": licitações que o PNCP mostra sem vencedor. "qualquer" junta as três.
RESULTADOS = {"fracassada": ("fracassada",), "deserta": ("deserta",), "parcial": ("parcial",),
              "qualquer": ("fracassada", "deserta", "parcial")}

def where_busca(termos=None, uf=None, modalidade_id=None, valor_min=None, valor_max=None,
                encerra_ate=None, incluir_encerradas=False, desde=None, municipio=None,
                incluir_inativas=False, resultado=None):
    """Monta cláusula WHERE + parâmetros reutilizada pela busca e pelos alertas."""
    sql, args = ["1=1"], []
    if resultado in RESULTADOS:
        sql.append(f"c.res_status IN ({','.join('?' * len(RESULTADOS[resultado]))})")
        args += RESULTADOS[resultado]
        incluir_encerradas = True      # licitação sem vencedor já encerrou, por definição
    fts = montar_fts(termos)
    if fts:
        sql.append("c.pncp_id IN (SELECT pncp_id FROM contratacoes_fts WHERE contratacoes_fts MATCH ?)")
        args.append(fts)
    if uf:
        ufs = [u.strip().upper() for u in str(uf).split(",") if u.strip()]
        sql.append(f"c.uf IN ({','.join('?' * len(ufs))})")
        args += ufs
    if municipio:
        sql.append("c.municipio = ?")
        args.append(municipio)
    if modalidade_id:
        sql.append("c.modalidade_id = ?")
        args.append(int(modalidade_id))
    if valor_min not in (None, ""):
        sql.append("c.valor_estimado >= ?")
        args.append(float(valor_min))
    if valor_max not in (None, ""):
        sql.append("c.valor_estimado <= ?")
        args.append(float(valor_max))
    if encerra_ate:
        sql.append("c.encerramento <= ?")
        args.append(encerra_ate + "T23:59:59")
    if not incluir_encerradas:
        sql.append("c.encerramento >= strftime('%Y-%m-%dT%H:%M:%S','now','localtime')")
    if not incluir_inativas:
        sql.append(sql_ativa())
    if desde:
        # nos alertas de resultado, "nova" é a que acabou de ser marcada, não a que acabou de ser vista
        sql.append("c.res_marcado_em > ?" if resultado in RESULTADOS else "c.primeiro_visto > ?")
        args.append(desde)
    return " AND ".join(sql), args


def where_filtro(f, desde=None):
    """WHERE de um alerta salvo (linha da tabela filtros)."""
    return where_busca(f["termos"], f["uf"], f["modalidade_id"], f["valor_min"], f["valor_max"],
                       desde=desde, municipio=f["municipio"],
                       resultado=f["resultado"] if "resultado" in f.keys() else None)


def _originais(raw):
    item = json.loads(raw)
    return ((item.get("objetoCompra") or "").strip(), (item.get("orgaoEntidade") or {}).get("razaoSocial"),
            (item.get("unidadeOrgao") or {}).get("nomeUnidade"), (item.get("unidadeOrgao") or {}).get("municipioNome"))


def atualizar_vocabulario(con, progresso=print):
    """Reaprende o vocabulário com os textos originais do banco e recorrige tudo que mudou.

    Roda após cada varredura completa (o vocabulário melhora com mais dados) e na
    primeira execução. Leva poucos segundos.
    """
    linhas = con.execute("SELECT pncp_id, objeto, orgao, unidade, municipio, raw FROM contratacoes").fetchall()
    textos, municipios, originais = [], set(), {}
    for r in linhas:
        o = _originais(r["raw"])
        originais[r["pncp_id"]] = o
        textos += o
        municipios.add(o[3])
    for (j,) in con.execute("SELECT json FROM cache_detalhe WHERE tipo='itens'"):
        textos += [i.get("descricao") for i in json.loads(j)]
    v = texto.Vocabulario.construir(textos, municipios)
    v.salvar()
    texto.recarregar(v)
    mudou = 0
    for r in linhas:
        obj, org, uni, mun = originais[r["pncp_id"]]
        novo = (texto.corrigir(obj), texto.corrigir(org), texto.corrigir(uni))
        if novo != (r["objeto"], r["orgao"], r["unidade"]):
            mudou += 1
            con.execute("UPDATE contratacoes SET objeto=?, orgao=?, unidade=? WHERE pncp_id=?", (*novo, r["pncp_id"]))
            con.execute("DELETE FROM contratacoes_fts WHERE pncp_id=?", (r["pncp_id"],))
            con.execute("INSERT INTO contratacoes_fts (pncp_id, objeto, orgao, unidade, municipio) VALUES (?,?,?,?,?)",
                        (r["pncp_id"], *novo, r["municipio"]))
    con.commit()
    progresso(f"Corretor de texto: vocabulário com {len(v.freq):,} palavras; {mudou:,} licitações com texto corrigido.")
    return mudou


def upsert(con, item, agora):
    """Grava uma contratação vinda do PNCP. Retorna 'novo', 'atualizado' ou 'igual'."""
    org = item.get("orgaoEntidade") or {}
    un = item.get("unidadeOrgao") or {}
    pid = item["numeroControlePNCP"]
    linha = con.execute("SELECT atualizacao FROM contratacoes WHERE pncp_id=?", (pid,)).fetchone()
    atual = item.get("dataAtualizacaoGlobal") or item.get("dataAtualizacao")
    if linha and linha["atualizacao"] == atual:
        con.execute("UPDATE contratacoes SET ultimo_visto=? WHERE pncp_id=?", (agora, pid))
        return "igual"
    dados = dict(
        pncp_id=pid, cnpj=org.get("cnpj"), ano=item.get("anoCompra"), seq=item.get("sequencialCompra"),
        # Textos corrigidos (acentos, codificação); o original fica em `raw`.
        objeto=texto.corrigir((item.get("objetoCompra") or "").strip()), orgao=texto.corrigir(org.get("razaoSocial")),
        unidade=texto.corrigir(un.get("nomeUnidade")), municipio=un.get("municipioNome"), uf=un.get("ufSigla"),
        modalidade_id=item.get("modalidadeId"), modalidade=item.get("modalidadeNome"),
        modo_disputa=item.get("modoDisputaNome"), valor_estimado=item.get("valorTotalEstimado") or None,  # 0 no PNCP = sigiloso ou não informado
        srp=1 if item.get("srp") else 0, abertura=item.get("dataAberturaProposta"),
        encerramento=item.get("dataEncerramentoProposta"), situacao=item.get("situacaoCompraNome"),
        link_origem=item.get("linkSistemaOrigem"), amparo=(item.get("amparoLegal") or {}).get("nome"),
        publicacao=item.get("dataPublicacaoPncp"), atualizacao=atual,
        ultimo_visto=agora, raw=json.dumps(item, ensure_ascii=False),
    )
    if linha:
        sets = ", ".join(f"{k}=:{k}" for k in dados if k != "pncp_id")
        con.execute(f"UPDATE contratacoes SET {sets} WHERE pncp_id=:pncp_id", dados)
        con.execute("DELETE FROM contratacoes_fts WHERE pncp_id=?", (pid,))
        status = "atualizado"
    else:
        dados["primeiro_visto"] = agora
        cols = ", ".join(dados)
        con.execute(f"INSERT INTO contratacoes ({cols}) VALUES ({', '.join(':' + k for k in dados)})", dados)
        status = "novo"
    con.execute(
        "INSERT INTO contratacoes_fts (pncp_id, objeto, orgao, unidade, municipio) VALUES (?,?,?,?,?)",
        (pid, dados["objeto"], dados["orgao"], dados["unidade"], dados["municipio"]),
    )
    return status


def carregar_config():
    return json.loads((BASE / "config.json").read_text(encoding="utf-8"))
