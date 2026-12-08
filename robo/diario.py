"""Robô diário do LicitaOne na nuvem: Mercado (preços novos), Oportunidades e Resultados.

Usa a MESMA lógica do LicitaOne do Mac (mercado.py, oportunidades.py, resultados.py), rodando sobre uma cópia
temporária dos dados, e grava de volta no D1 só o que mudou. Por isso nada do Mac precisa ser reescrito.

Uso:  python diario.py --alvo remote --minutos 150
"""
import argparse
import sys
import tempfile
import time
from pathlib import Path

AQUI = Path(__file__).resolve().parent
sys.path.insert(0, str(AQUI))
import robo                      # D1, q(), log(), agora_br()
import db                        # noqa: E402  (módulos do LicitaOne)
import mercado, oportunidades, resultados  # noqa: E402

LIMITE_MUDANCAS = 5000           # trava padrão (cada linha mudada custa 2 a 4 gravações no D1; roda 2x por dia)
TAM = 5000

# tabela -> colunas que identificam a linha (para ler em ordem, de pouco em pouco)
TABELAS = {
    "contratacoes": ["pncp_id"], "mercado_precos": ["id_item"], "mercado_pdm": ["uf", "pdm"], "mercado_fila": ["uf", "pdm"],
    "cat_grupo": ["codigo"], "cat_classe": ["codigo"], "cat_pdm": ["codigo"], "oportunidades": ["id"],
    "opo_varridas": ["pncp_id", "tipo"], "meta_kv": ["chave"], "filtros": ["id"],
}
RES = ["res_status", "res_total", "res_fracassados", "res_desertos", "res_cancelados", "res_homologados", "res_andamento",
       "res_valor", "res_checagens", "res_final", "res_checado_em", "res_marcado_em"]


def copiar(d1, con, tabela, chaves):
    cols = [c[1] for c in con.execute(f"pragma table_info({tabela})") if c[1] != "raw"]
    ultimo, total = None, 0
    ordem = ",".join(chaves)
    while True:
        filtro = ""
        if ultimo is not None:
            filtro = f"WHERE ({ordem}) > ({','.join(robo.q(v) for v in ultimo)}) "
        linhas = d1.consultar(f"SELECT {','.join(cols)} FROM {tabela} {filtro}ORDER BY {ordem} LIMIT {TAM}")
        if not linhas:
            break
        con.executemany(f"INSERT OR REPLACE INTO {tabela} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                        [[l.get(c) for c in cols] for l in linhas])
        con.commit()
        total += len(linhas)
        ultimo = [linhas[-1][k] for k in chaves]
        if len(linhas) < TAM:
            break
    robo.log(f"  {tabela}: {total} linhas")


GATILHOS = """
CREATE TABLE IF NOT EXISTS _mud (tab TEXT, chave TEXT, op TEXT);
CREATE TRIGGER g_mp_i AFTER INSERT ON mercado_precos BEGIN INSERT INTO _mud VALUES ('mercado_precos', NEW.id_item, 'U'); END;
CREATE TRIGGER g_mpdm_i AFTER INSERT ON mercado_pdm BEGIN INSERT INTO _mud VALUES ('mercado_pdm', NEW.uf || '|' || NEW.pdm, 'U'); END;
CREATE TRIGGER g_mf_d AFTER DELETE ON mercado_fila BEGIN INSERT INTO _mud VALUES ('mercado_fila', OLD.uf || '|' || OLD.pdm, 'D'); END;
CREATE TRIGGER g_o_i AFTER INSERT ON oportunidades BEGIN INSERT INTO _mud VALUES ('oportunidades', NEW.id, 'U'); END;
CREATE TRIGGER g_o_u AFTER UPDATE ON oportunidades BEGIN INSERT INTO _mud VALUES ('oportunidades', NEW.id, 'U'); END;
CREATE TRIGGER g_o_d AFTER DELETE ON oportunidades BEGIN INSERT INTO _mud VALUES ('oportunidades', OLD.id, 'D'); END;
CREATE TRIGGER g_v_i AFTER INSERT ON opo_varridas BEGIN INSERT INTO _mud VALUES ('opo_varridas', NEW.pncp_id || '|' || NEW.tipo, 'U'); END;
CREATE TRIGGER g_c_u AFTER UPDATE OF res_status, res_checado_em, res_checagens, res_final ON contratacoes
  BEGIN INSERT INTO _mud VALUES ('contratacoes', NEW.pncp_id, 'U'); END;
"""


def contar_mudancas(con):
    return con.execute("SELECT count(*) FROM (SELECT DISTINCT tab, chave FROM _mud)").fetchone()[0]


def linha(con, tabela, cols, cond, args):
    return con.execute(f"SELECT {','.join(cols)} FROM {tabela} WHERE {cond}", args).fetchone()


def montar_sql(con):
    """SQL para o D1 com o que mudou na cópia."""
    q = robo.q
    cmds = []
    for tab, chave, op in con.execute("SELECT DISTINCT tab, chave, op FROM _mud ORDER BY tab").fetchall():
        if tab == "mercado_precos":
            cols = [c[1] for c in con.execute("pragma table_info(mercado_precos)")]
            r = linha(con, tab, cols, "id_item=?", (chave,))
            if r:
                cmds.append(f"INSERT OR REPLACE INTO mercado_precos ({','.join(cols)}) VALUES ({','.join(q(v) for v in r)});")
        elif tab == "mercado_pdm":
            uf, pdm = chave.split("|")
            r = linha(con, tab, ["uf", "pdm", "feito_em", "linhas"], "uf=? AND pdm=?", (uf, int(pdm)))
            if r:
                cmds.append(f"INSERT OR REPLACE INTO mercado_pdm (uf, pdm, feito_em, linhas) VALUES ({','.join(q(v) for v in r)});")
        elif tab == "mercado_fila":
            uf, pdm = chave.split("|")
            cmds.append(f"DELETE FROM mercado_fila WHERE uf={q(uf)} AND pdm={int(pdm)};")
        elif tab == "oportunidades":
            if op == "D":
                cmds.append(f"DELETE FROM oportunidades WHERE id={int(chave)};")
                continue
            cols = [c[1] for c in con.execute("pragma table_info(oportunidades)")]
            r = linha(con, tab, cols, "id=?", (int(chave),))
            if not r:
                continue
            # lida / lida_em são do usuário: a nuvem manda; o robô nunca sobrescreve
            sets = ",".join(f"{c}=excluded.{c}" for c in cols if c not in ("id", "lida", "lida_em"))
            cmds.append(f"INSERT INTO oportunidades ({','.join(cols)}) VALUES ({','.join(q(v) for v in r)}) "
                        f"ON CONFLICT(id) DO UPDATE SET {sets};")
        elif tab == "opo_varridas":
            pid, tipo = chave.rsplit("|", 1)
            r = linha(con, tab, ["pncp_id", "tipo", "feito_em"], "pncp_id=? AND tipo=?", (pid, tipo))
            if r:
                cmds.append(f"INSERT OR REPLACE INTO opo_varridas (pncp_id, tipo, feito_em) VALUES ({','.join(q(v) for v in r)});")
        elif tab == "contratacoes":
            r = linha(con, tab, RES, "pncp_id=?", (chave,))
            if r:
                cmds.append(f"UPDATE contratacoes SET {','.join(f'{c}={q(v)}' for c, v in zip(RES, r))} WHERE pncp_id={q(chave)};")
    return cmds


def sql_contagem_central(agora):
    """Selo da Central de Oportunidades (resumo 'opo_contagem'): quantas não lidas vencem em cada data.
    Calculado dentro do D1, depois de gravar, para contar também o que alguém marcou como lida enquanto o robô
    rodava. Mesma regra de lib/oportunidades.js (função onde): ativa, não vencida, fracasso por preço baixo/outro
    ou preço com desvio >= limiar. O site soma só as datas que ainda não venceram."""
    a = robo.q(agora)
    limiar = ("(SELECT max(10, min(300, coalesce((SELECT CAST(valor AS INTEGER) FROM meta_kv WHERE chave='opo_limiar' "
              "AND (valor GLOB '[0-9]*' OR valor GLOB '-[0-9]*')), 20))) v)")
    return ("INSERT OR REPLACE INTO resumo (chave, json, atualizado_em) "
            f"SELECT 'opo_contagem', json_object('limiar', l.v, 'expira', json((SELECT coalesce(json_group_object(e, n), '{{}}') FROM "
            f"(SELECT o.expira_em e, count(*) n FROM oportunidades o WHERE o.ativa=1 AND o.lida=0 AND o.expira_em >= {a} "
            "AND ((o.tipo='fracasso' AND o.motivo IN ('preco_baixo','outro')) OR (o.tipo='preco' AND o.desvio >= l.v)) "
            f"GROUP BY o.expira_em))), 'calculado_em', {a}), {a} FROM {limiar} l;")


def principal():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--alvo", choices=["remote", "local"], required=True)
    ap.add_argument("--minutos", type=float, default=150, help="tempo total de trabalho (sem contar a cópia e a gravação)")
    ap.add_argument("--limite", type=int, default=LIMITE_MUDANCAS, help="máximo de linhas mudadas por rodada")
    ap.add_argument("--pasta-wrangler", default=str(AQUI))
    ap.add_argument("--so-copiar", action="store_true", help="só copia os dados e mostra as contagens (teste)")
    a = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    caixa = AQUI / "dados" / "caixa.json"
    if caixa.exists():
        import json
        import texto
        texto._caixa.update(json.loads(caixa.read_text(encoding="utf-8")))

    d1 = robo.D1(a.alvo, a.pasta_wrangler)
    tmp = tempfile.TemporaryDirectory()
    db.DB_PATH = Path(tmp.name) / "licitacoes.db"
    con = db.conectar()
    robo.log(f"Copiando os dados da nuvem ({a.alvo}) para uma cópia de trabalho...")
    for tabela, chaves in TABELAS.items():
        copiar(d1, con, tabela, chaves)
    con.executescript(GATILHOS)
    con.commit()
    if a.so_copiar:
        return

    cfg = db.carregar_config()
    fim = time.monotonic() + a.minutos * 60
    restante = lambda: fim - time.monotonic()
    cheio = lambda: contar_mudancas(con) >= a.limite

    # 1) Mercado: pedidos da tela primeiro, depois os tipos de item mais antigos (renova o que tem mais de 30 dias)
    robo.log("Mercado: coletando preços novos...")
    classe_grupo = {r["codigo"]: r["grupo"] for r in con.execute("SELECT codigo, grupo FROM cat_classe")}
    populares = mercado._grupos_populares(con)
    feitos, erros = 0, 0
    ufs = [u for u in ([(cfg.get("uf_foco") or "").upper()] + list(cfg.get("mercado_ufs") or [])) if u] or ["PA"]
    while restante() > a.minutos * 60 * 0.45 and not cheio():
        prox = mercado.proximo(con, ufs, True, populares)
        if not prox:
            break
        try:
            mercado.coletar_pdm(con, prox[0], prox[1], classe_grupo)
            feitos += 1
            erros = 0
        except Exception as e:
            erros += 1
            robo.log(f"  Mercado: PDM {prox[1]}: {e}")
            if erros > 5:
                break
            time.sleep(30)
        if feitos and feitos % 100 == 0:
            robo.log(f"  Mercado: {feitos} tipos de item atualizados ({contar_mudancas(con)} linhas mudadas)")
    robo.log(f"Mercado: {feitos} tipos de item atualizados.")

    # 2) Oportunidades: confere licitações abertas e as que fracassaram
    robo.log("Oportunidades: conferindo licitações...")
    total = 0
    while restante() > a.minutos * 60 * 0.15 and not cheio():
        n = oportunidades.varrer(cfg, 20, robo.log)
        total += n
        if not n:
            break
    robo.log(f"Oportunidades: {total} licitações conferidas.")

    # 3) Resultados: reconfere as licitações encerradas que estão na vez
    robo.log("Resultados: conferindo licitações encerradas...")
    conf = 0
    while restante() > 0 and not cheio():
        n = resultados.conferir(40, cfg, robo.log)
        conf += n
        if not n:
            break
    robo.log(f"Resultados: {conf} licitações conferidas.")

    # 4) Gravar no D1 só o que mudou
    robo.log("Gravando na nuvem o que mudou...")
    cmds = montar_sql(con)
    robo.log(f"  {len(cmds)} comandos ({contar_mudancas(con)} linhas mudadas).")
    ultima = robo.iso(robo.agora_br())
    cmds.append(f"INSERT OR REPLACE INTO meta_kv (chave, valor) VALUES ('opo_ultima', {robo.q(ultima)});")
    cmds.append(sql_contagem_central(ultima))   # por último: o selo já conta o que acabou de ser gravado
    escritas = 0
    with tempfile.TemporaryDirectory() as t:
        for i in range(0, len(cmds), 4000):
            arq = Path(t) / f"lote_{i // 4000 + 1}.sql"
            arq.write_text("\n".join(cmds[i:i + 4000]) + "\n", encoding="utf-8")
            escritas += d1.executar_arquivo(arq)
            robo.log(f"  lote {i // 4000 + 1} gravado.")
    # limpa o cache de respostas guardadas (os dados mudaram)
    d1.executar_texto("DELETE FROM cache_api WHERE chave LIKE 'mercado:%' OR chave LIKE 'mercado-status:%' OR chave LIKE 'opo-situacao' OR chave LIKE 'resultados-resumo';\n")
    robo.log(f"Concluído: ~{escritas} gravações no D1.")


if __name__ == "__main__":
    principal()
