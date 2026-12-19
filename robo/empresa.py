"""Consulta de empresas por CNPJ (BrasilAPI, gratuita, sem chave) com cache local.

A BrasilAPI repassa os dados abertos da Receita Federal. Só o CNPJ digitado sai da máquina.
Os dados ficam guardados por CACHE_DIAS dias (tabela empresas_cache); se a BrasilAPI estiver fora do ar,
a consulta usa a cópia guardada, de qualquer idade, e avisa que está desatualizada.
"""
import json
import re
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta

import db

URL = "https://brasilapi.com.br/api/cnpj/v1/{}"
CACHE_DIAS = 7
AGENTE = "LicitaOne/1.0 (consulta de CNPJ)"


class ErroConsulta(Exception):
    def __init__(self, mensagem, status=502):
        super().__init__(mensagem)
        self.status = status


def so_digitos(txt):
    return re.sub(r"\D", "", txt or "")


def cnpj_valido(cnpj):
    """14 dígitos, não todos iguais, com os dois dígitos verificadores corretos."""
    c = so_digitos(cnpj)
    if len(c) != 14 or len(set(c)) == 1:
        return False
    def dv(base, pesos):
        s = sum(int(a) * b for a, b in zip(base, pesos))
        r = s % 11
        return "0" if r < 2 else str(11 - r)
    d1 = dv(c[:12], [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2])
    d2 = dv(c[:12] + d1, [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2])
    return c[12:] == d1 + d2


def formatar(cnpj):
    c = so_digitos(cnpj).zfill(14)
    return f"{c[:2]}.{c[2:5]}.{c[5:8]}/{c[8:12]}-{c[12:]}"


# ---------- nomes legíveis (a Receita manda tudo em maiúsculas e sem acento) ----------
_MINUSCULAS = {"de", "da", "do", "das", "dos", "e", "em", "a", "o", "para", "por", "com", "no", "na", "nos", "nas"}
_SIGLAS = {"SA", "S/A", "LTDA", "ME", "EPP", "EIRELI", "MEI", "SLU", "CNPJ", "CPF", "DF", "SP", "RJ", "MG", "PA", "BA",
           "PR", "RS", "SC", "GO", "PE", "CE", "MA", "AM", "ES", "MT", "MS", "PB", "RN", "AL", "SE", "PI", "RO", "TO",
           "AC", "AP", "RR", "II", "III", "IV", "VI", "VII", "VIII", "IX", "XI", "XII", "TI", "ONG", "BR", "SN"}


def nome_proprio(t):
    """MAIÚSCULAS -> Inicial Maiúscula, mantendo siglas e preposições. Texto que já tem minúsculas não muda."""
    if not t or t != t.upper():
        return t
    palavras = t.split(" ")
    saida = []
    for i, p in enumerate(palavras):
        base = p.strip(",.;()")
        vizinhos_longos = 0 < i < len(palavras) - 1 and len(palavras[i - 1].strip(",.;()")) > 1 and len(palavras[i + 1].strip(",.;()")) > 1
        if base == "E" and vizinhos_longos:          # "Produtos e Serviços", mas "N C Distribuidora" (iniciais) fica em maiúscula
            saida.append("e")
        elif (base in _SIGLAS or any(ch in "0123456789&" for ch in base) or re.fullmatch(r"[IVXL]+", base)
                or len(base) == 1 or (len(base) == 2 and base.lower() not in _MINUSCULAS)):
            saida.append(p)
        elif i > 0 and base.lower() in _MINUSCULAS:
            saida.append(p.lower())
        else:
            saida.append("-".join(x[:1] + x[1:].lower() for x in p.split("-")))
    return " ".join(saida)


# ---------- consulta ----------
def _baixar(cnpj):
    req = urllib.request.Request(URL.format(cnpj), headers={"User-Agent": AGENTE, "Accept": "application/json"})
    ultimo = None
    for _ in range(2):
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (400, 404):
                raise ErroConsulta("Esse CNPJ não foi encontrado na base da Receita Federal.", 404)
            ultimo = f"HTTP {e.code}"
            if e.code == 429:
                break
        except Exception as e:           # sem internet, tempo esgotado, resposta quebrada
            ultimo = str(e) or e.__class__.__name__
    raise ErroConsulta(f"A BrasilAPI não respondeu agora ({ultimo}).", 502)


def bruto(cnpj, atualizar=False):
    """Devolve (json_da_BrasilAPI, buscado_em, desatualizado)."""
    con = db.conectar()
    try:
        c = con.execute("SELECT json, buscado_em FROM empresas_cache WHERE cnpj=?", (cnpj,)).fetchone()
        limite = (datetime.now() - timedelta(days=CACHE_DIAS)).isoformat(timespec="seconds")
        if c and not atualizar and c["buscado_em"] > limite:
            return json.loads(c["json"]), c["buscado_em"], False
        try:
            dados = _baixar(cnpj)
        except ErroConsulta as e:
            if e.status == 502 and c:    # fora do ar: melhor uma cópia antiga do que nada
                return json.loads(c["json"]), c["buscado_em"], True
            raise
        agora = datetime.now().isoformat(timespec="seconds")
        con.execute("INSERT OR REPLACE INTO empresas_cache (cnpj, json, buscado_em) VALUES (?,?,?)",
                    (cnpj, json.dumps(dados, ensure_ascii=False), agora))
        con.commit()
        return dados, agora, False
    finally:
        con.close()


def _data(s):
    try:
        return date.fromisoformat((s or "")[:10])
    except ValueError:
        return None


def _anos_desde(d):
    if not d:
        return None
    h = date.today()
    return h.year - d.year - ((h.month, h.day) < (d.month, d.day))


def _fone(ddd_num):
    n = so_digitos(ddd_num)
    if len(n) < 10:
        return None
    ddd, resto = n[:2], n[2:]
    return f"({ddd}) {resto[:-4]}-{resto[-4:]}"


def _regime(d):
    """Forma de tributação mais recente declarada (Lucro Real/Presumido/Simples...)."""
    itens = [r for r in (d.get("regime_tributario") or []) if r.get("ano")]
    if not itens:
        return None
    ano = max(r["ano"] for r in itens)
    return {"ano": ano, "formas": sorted({r.get("forma_de_tributacao") for r in itens if r["ano"] == ano and r.get("forma_de_tributacao")})}


def _simples(d, chave, chave_data, chave_saida):
    optante = bool(d.get(chave))
    desde, saiu = _data(d.get(chave_data)), _data(d.get(chave_saida))
    if optante:
        return {"optante": True, "texto": "Optante" + (f" desde {desde.strftime('%d/%m/%Y')}" if desde else "")}
    if saiu:
        return {"optante": False, "texto": f"Excluída em {saiu.strftime('%d/%m/%Y')}"}
    return {"optante": False, "texto": "Não optante"}


def ficha(cnpj_txt, atualizar=False):
    """Dados da empresa já arrumados para a tela."""
    cnpj = so_digitos(cnpj_txt)
    if not cnpj_valido(cnpj):
        raise ErroConsulta("CNPJ inválido: confira os 14 dígitos.", 400)
    d, buscado_em, velho = bruto(cnpj, atualizar)
    abertura = _data(d.get("data_inicio_atividade"))
    ender = [nome_proprio(x) for x in (d.get("descricao_tipo_de_logradouro"), d.get("logradouro")) if x]
    # a Receita repete o tipo ("QUADRA") dentro do logradouro às vezes; evita "Quadra Quadra 5"
    logr = " ".join(ender)
    if len(ender) == 2 and ender[0].lower() in ender[1].lower():
        logr = ender[1]
    cep = so_digitos(d.get("cep"))
    socios = []
    for s in d.get("qsa") or []:
        socios.append({
            "nome": nome_proprio(s.get("nome_socio") or ""),
            "qualificacao": nome_proprio(s.get("qualificacao_socio") or ""),
            "entrada": s.get("data_entrada_sociedade"),
            "faixa_etaria": s.get("faixa_etaria") or None,
            "documento": s.get("cnpj_cpf_do_socio") or None,   # a Receita já manda mascarado (***123456**)
        })
    return {
        "cnpj": cnpj, "cnpj_fmt": formatar(cnpj),
        "razao_social": nome_proprio(d.get("razao_social")), "razao_social_original": d.get("razao_social"),
        "nome_fantasia": nome_proprio(d.get("nome_fantasia") or "") or None,
        "tipo": nome_proprio(d.get("descricao_identificador_matriz_filial") or ""),
        "situacao": nome_proprio(d.get("descricao_situacao_cadastral") or "") or "Não informada",
        "situacao_ativa": (d.get("descricao_situacao_cadastral") or "").upper() == "ATIVA",
        "situacao_desde": d.get("data_situacao_cadastral"),
        "motivo": nome_proprio(d.get("descricao_motivo_situacao_cadastral") or "") or None,
        "abertura": d.get("data_inicio_atividade"), "anos_atividade": _anos_desde(abertura),
        "porte": nome_proprio(d.get("porte") or "") or None,
        "natureza": d.get("natureza_juridica"),
        "capital_social": d.get("capital_social"),
        "cnae": {"codigo": d.get("cnae_fiscal"), "descricao": d.get("cnae_fiscal_descricao")},
        "cnaes_secundarios": [{"codigo": c.get("codigo"), "descricao": c.get("descricao")}
                              for c in (d.get("cnaes_secundarios") or []) if c.get("codigo")],
        "simples": _simples(d, "opcao_pelo_simples", "data_opcao_pelo_simples", "data_exclusao_do_simples"),
        "mei": _simples(d, "opcao_pelo_mei", "data_opcao_pelo_mei", "data_exclusao_do_mei") if d.get("opcao_pelo_mei") else None,
        "regime": _regime(d),
        "endereco": {
            "logradouro": logr, "numero": d.get("numero"), "complemento": nome_proprio(d.get("complemento") or "") or None,
            "bairro": nome_proprio(d.get("bairro") or ""), "municipio": nome_proprio(d.get("municipio") or ""),
            "uf": d.get("uf"), "cep": f"{cep[:5]}-{cep[5:]}" if len(cep) == 8 else None,
        },
        "telefones": [t for t in (_fone(d.get("ddd_telefone_1")), _fone(d.get("ddd_telefone_2"))) if t],
        "email": (d.get("email") or "").lower() or None,
        "socios": socios,
        "buscado_em": buscado_em, "desatualizado": velho,
    }


def licitacoes_do_orgao(cnpj, limite=6):
    """Se o CNPJ for de um órgão comprador que aparece na base, as licitações dele ainda abertas."""
    con = db.conectar()
    try:
        agora = datetime.now().isoformat(timespec="seconds")
        base = f"FROM contratacoes c WHERE c.cnpj=? AND c.encerramento >= ? AND {db.sql_ativa()}"
        total = con.execute(f"SELECT COUNT(*) {base}", (cnpj, agora)).fetchone()[0]
        total_geral = con.execute("SELECT COUNT(*) FROM contratacoes WHERE cnpj=?", (cnpj,)).fetchone()[0]
        itens = [dict(r) for r in con.execute(
            f"SELECT c.pncp_id, c.objeto, c.encerramento, c.valor_estimado, c.modalidade, c.ano, c.seq {base} "
            "ORDER BY c.encerramento LIMIT ?", (cnpj, agora, limite))]
        for i in itens:
            i["link_pncp"] = f"https://www.pncp.gov.br/app/editais/{cnpj}/{i.pop('ano')}/{i.pop('seq')}"
        return {"abertas": total, "ja_vistas": total_geral, "proximas": itens}
    finally:
        con.close()
