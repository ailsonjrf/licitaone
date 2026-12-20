#!/usr/bin/env python3
"""Regra de guarda: tira do banco as licitações encerradas há mais de N dias (padrão 30) e o que depende delas.

Fica: a favorita ou lida de qualquer usuário, a que tem oportunidade ativa, a sem data de encerramento e tudo o que
encerrou há menos de N dias. Não mexe em preços do Mercado, contas, alertas nem nas marcações.

Roda no fim da coleta rápida das 21h (todos os dias, depois que o limite diário do banco zera). Com --so-noite, fora
da janela das 21h às 23h não faz nada; apagar "limpeza_encerradas_dias" do config.json desliga.

Uso:  python limpeza.py --alvo local|remote [--simular] [--so-noite]
"""

import argparse
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

import robo

DIAS = 30
MINIMO_DIAS = 30           # trava: configuração errada nunca apaga encerradas mais novas que isto
MAXIMO = 2500              # licitações por rodada (~25 mil gravações; o limite grátis é 100 mil por dia)
JANELA = (21, 22)          # horas de Brasília em que --so-noite age (a rápida das 23h30 fica de fora)


def selecao(corte, maximo):
    """As licitações que saem nesta rodada. A mesma subconsulta vale para todas as tabelas; a ordem é fixa e
    contratacoes é apagada por último, então o conjunto não muda no meio do caminho."""
    return ("SELECT pncp_id FROM contratacoes WHERE encerramento > '' AND encerramento < " + robo.q(corte) +
            " AND pncp_id NOT IN (SELECT pncp_id FROM marcacoes WHERE favorita=1 OR lida=1)"
            " AND pncp_id NOT IN (SELECT pncp_id FROM oportunidades WHERE ativa=1)"
            f" ORDER BY encerramento, pncp_id LIMIT {int(maximo)}")


def comandos(corte, maximo):
    s = selecao(corte, maximo)
    return [
        f"DELETE FROM contratacoes_fts WHERE pncp_id IN ({s});",
        f"DELETE FROM cache_detalhe WHERE pncp_id IN ({s});",
        f"DELETE FROM opo_varridas WHERE pncp_id IN ({s});",
        f"DELETE FROM opo_lidas WHERE oportunidade_id IN (SELECT id FROM oportunidades WHERE pncp_id IN ({s}));",
        f"DELETE FROM oportunidades WHERE ativa=0 AND pncp_id IN ({s});",
        f"DELETE FROM contratacoes WHERE pncp_id IN ({s});",
    ]


def limpar(d1, cfg=None, simular=False, agora=None, log=robo.log):
    cfg = cfg or {}
    dias = max(MINIMO_DIAS, int(cfg.get("limpeza_encerradas_dias") or DIAS))
    maximo = max(0, min(int(cfg.get("limpeza_maximo", MAXIMO)), MAXIMO))
    corte = robo.iso((agora or robo.agora_br()) - timedelta(days=dias))
    n = d1.consultar(f"SELECT COUNT(*) n FROM ({selecao(corte, maximo)})")[0]["n"]
    log(f"Limpeza: {n} licitações encerradas há mais de {dias} dias (antes de {corte}) saem nesta rodada.")
    if simular or not n:
        return {"licitacoes": n, "gravacoes": 0, "corte": corte}
    with tempfile.TemporaryDirectory() as tmp:
        arq = Path(tmp) / "limpeza.sql"
        arq.write_text("\n".join(comandos(corte, maximo)) + "\n", encoding="utf-8")
        gravacoes = d1.executar_arquivo(arq)
    # o resumo de resultados guardado pelo site contava as que saíram
    d1.executar_texto("DELETE FROM cache_api WHERE chave = 'resultados-resumo';\n")
    log(f"Limpeza: concluída, ~{gravacoes} gravações no D1.")
    return {"licitacoes": n, "gravacoes": gravacoes, "corte": corte}


if __name__ == "__main__":
    import db

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--alvo", choices=["remote", "local"], required=True)
    ap.add_argument("--simular", action="store_true", help="só conta o que sairia")
    ap.add_argument("--so-noite", action="store_true", help="só age entre 21h e 23h e com a regra ligada no config.json")
    ap.add_argument("--pasta-wrangler", default=str(robo.AQUI))
    ap.add_argument("--agora", help="só para teste local: data e hora de referência")
    a = ap.parse_args()
    if a.agora and a.alvo != "local":
        ap.error("--agora só vale em teste local")
    agora = datetime.fromisoformat(a.agora) if a.agora else robo.agora_br()
    cfg = db.carregar_config()
    if a.so_noite and (agora.hour not in JANELA or not cfg.get("limpeza_encerradas_dias")):
        robo.log("Limpeza: fora do horário (21h às 23h) ou desligada; nada a fazer.")
    else:
        limpar(robo.D1(a.alvo, a.pasta_wrangler), cfg, a.simular, agora)
