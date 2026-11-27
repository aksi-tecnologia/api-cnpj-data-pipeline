"""Sincronização diária: CNPJs do seu banco de origem (DW_CNPJ_QUERY) -> painel.cnpj_fornecedores,
com os dados da base da Receita Federal (carregada pelo cnpj-data-pipeline).

Uso:
    python -m app.sync.receita --once   # roda uma vez e sai
    python -m app.sync.receita          # roda ao subir e depois todo dia às SYNC_HOUR (padrão 06:00)
"""

import argparse
import logging
import os
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg2
from psycopg2.extras import Json

from app.config import config
from app.query import EMPRESA
from app.sync.convert import cnpj_valido
from app.sync.hooks import run_post_sync_hooks

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("sync")

TZ = ZoneInfo(os.getenv("SYNC_TZ", "America/Sao_Paulo"))
SYNC_HOUR = int(os.getenv("SYNC_HOUR", "6"))
BATCH = 500

SCHEMA_SQL = """
CREATE SCHEMA IF NOT EXISTS painel;

CREATE TABLE IF NOT EXISTS painel.cnpj_fornecedores (
    cnpj             char(14) PRIMARY KEY,
    razao_social     text,
    matriz           boolean,
    dados_completos  jsonb,
    situacao         text,
    simples_nacional boolean,
    mei              boolean,
    encontrado       boolean NOT NULL DEFAULT false,
    criado_em        timestamptz NOT NULL DEFAULT now(),
    consultado_em    timestamptz
);
ALTER TABLE painel.cnpj_fornecedores
    ADD COLUMN IF NOT EXISTS dados_cnpja         jsonb,
    ADD COLUMN IF NOT EXISTS opcao_ibs           text,
    ADD COLUMN IF NOT EXISTS opcao_cbs           text,
    ADD COLUMN IF NOT EXISTS cnpja_consultado_em timestamptz,
    ADD COLUMN IF NOT EXISTS cnpja_status        text,
    ADD COLUMN IF NOT EXISTS cnpja_erro          text,
    ADD COLUMN IF NOT EXISTS origem_dados        text;  -- receita | cnpja | invalido

CREATE INDEX IF NOT EXISTS ix_cnpj_forn_razao ON painel.cnpj_fornecedores (lower(razao_social));

CREATE TABLE IF NOT EXISTS painel.cnpja_execucoes (
    id               serial PRIMARY KEY,
    inicio           timestamptz NOT NULL DEFAULT now(),
    fim              timestamptz,
    status           text NOT NULL DEFAULT 'rodando',
    fila             integer,
    consultados      integer,
    nao_encontrados  integer,
    erros            integer,
    mensagem         text
);

CREATE TABLE IF NOT EXISTS painel.sync_execucoes (
    id               serial PRIMARY KEY,
    inicio           timestamptz NOT NULL DEFAULT now(),
    fim              timestamptz,
    status           text NOT NULL DEFAULT 'rodando',
    cnpjs_dw         integer,
    novos            integer,
    encontrados      integer,
    nao_encontrados  integer,
    erros            integer,
    ignorados        integer,
    mensagem         text
);
"""


def ensure_schema(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(SCHEMA_SQL)
    conn.commit()


def fetch_dw_cnpjs() -> tuple[set[str], int]:
    """Lê os CNPJs distintos do DW (somente leitura). Retorna (válidos, ignorados)."""
    query = os.environ.get("DW_CNPJ_QUERY", "").strip()
    if not query:
        raise SystemExit("Defina DW_CNPJ_QUERY: um SELECT que retorne uma coluna com os CNPJs (veja .env.example).")
    conn = psycopg2.connect(
        host=os.environ["DW_HOST"],
        port=int(os.environ.get("DW_PORT", "5432")),
        user=os.environ["DW_USER"],
        password=os.environ["DW_PWD"],
        dbname=os.getenv("DW_NAME", "dw"),
        connect_timeout=15,
        options="-c default_transaction_read_only=on -c statement_timeout=120000",
    )
    try:
        with conn.cursor() as cur:
            cur.execute(query)
            raw = [r[0].strip() for r in cur.fetchall()]
    finally:
        conn.close()
    validos = {c for c in raw if cnpj_valido(c)}  # 14 dígitos com dígitos verificadores corretos
    return validos, len(set(raw)) - len(validos)


def lookup(cur, cnpj: str) -> dict | None:
    cur.execute(EMPRESA, (cnpj[:8], cnpj[8:12], cnpj[12:14]))
    row = cur.fetchone()
    return row[0] if row else None


def save(cur, cnpj: str, data: dict | None) -> None:
    if data is None:
        cur.execute(
            """INSERT INTO painel.cnpj_fornecedores (cnpj, encontrado, consultado_em)
               VALUES (%s, false, now())
               ON CONFLICT (cnpj) DO UPDATE SET consultado_em = now()""",
            (cnpj,),
        )
        return
    company = data.get("company") or {}
    cur.execute(
        """INSERT INTO painel.cnpj_fornecedores
               (cnpj, razao_social, matriz, dados_completos, situacao,
                simples_nacional, mei, encontrado, consultado_em, origem_dados)
           VALUES (%s, %s, %s, %s, %s, %s, %s, true, now(), 'receita')
           ON CONFLICT (cnpj) DO UPDATE SET
               razao_social = EXCLUDED.razao_social, matriz = EXCLUDED.matriz,
               dados_completos = EXCLUDED.dados_completos, situacao = EXCLUDED.situacao,
               simples_nacional = EXCLUDED.simples_nacional, mei = EXCLUDED.mei,
               encontrado = true, consultado_em = now(), origem_dados = 'receita'""",
        (
            cnpj,
            company.get("name"),
            data.get("head"),
            Json(data),
            (data.get("status") or {}).get("text"),
            (company.get("simples") or {}).get("optant"),
            (company.get("simei") or {}).get("optant"),
        ),
    )


def run_sync() -> None:
    conn = psycopg2.connect(config.database_url)
    try:
        ensure_schema(conn)
        with conn.cursor() as cur:
            # evita duas execuções simultâneas
            cur.execute("SELECT pg_try_advisory_lock(727001)")
            if not cur.fetchone()[0]:
                log.warning("Outra sincronização já está em andamento; saindo.")
                return
            cur.execute("INSERT INTO painel.sync_execucoes DEFAULT VALUES RETURNING id")
            run_id = cur.fetchone()[0]
        conn.commit()

        stats = dict(cnpjs_dw=0, novos=0, encontrados=0, nao_encontrados=0, erros=0, ignorados=0)
        status, msg = "ok", None
        try:
            dw, stats["ignorados"] = fetch_dw_cnpjs()
            stats["cnpjs_dw"] = len(dw)
            with conn.cursor() as cur:
                cur.execute("SELECT cnpj, encontrado, origem_dados FROM painel.cnpj_fornecedores")
                rows_db = cur.fetchall()
            existentes = {r[0]: r[1] for r in rows_db}
            # sem dados da Receita, ou preenchidos pela CNPJá: tenta a base da Receita de novo
            sem_receita = {r[0] for r in rows_db if r[1] is False or r[2] == "cnpja"}
            novos = sorted(dw - existentes.keys())
            retry = sorted(c for c in dw if c in sem_receita)
            stats["novos"] = len(novos)
            fila = novos + retry
            log.info("DW: %d CNPJs | novos: %d | reconsultar: %d | ignorados: %d",
                     len(dw), len(novos), len(retry), stats["ignorados"])

            for i, cnpj in enumerate(fila, 1):
                try:
                    with conn.cursor() as cur:
                        data = lookup(cur, cnpj)
                        save(cur, cnpj, data)
                    stats["encontrados" if data else "nao_encontrados"] += 1
                except Exception:
                    conn.rollback()
                    stats["erros"] += 1
                    log.exception("Erro no CNPJ %s", cnpj)
                if i % BATCH == 0:
                    conn.commit()
                    log.info("Progresso: %d/%d", i, len(fila))
            conn.commit()
        except Exception as e:
            conn.rollback()
            status, msg = "erro", str(e)[:500]
            log.exception("Falha na sincronização")

        with conn.cursor() as cur:
            cur.execute(
                """UPDATE painel.sync_execucoes SET fim = now(), status = %s, mensagem = %s,
                       cnpjs_dw = %s, novos = %s, encontrados = %s, nao_encontrados = %s,
                       erros = %s, ignorados = %s WHERE id = %s""",
                (status, msg, stats["cnpjs_dw"], stats["novos"], stats["encontrados"],
                 stats["nao_encontrados"], stats["erros"], stats["ignorados"], run_id),
            )
        conn.commit()
        log.info("Fim (%s): %s", status, stats)
    finally:
        conn.close()


def seconds_until_next_run() -> float:
    now = datetime.now(TZ)
    nxt = now.replace(hour=SYNC_HOUR, minute=0, second=0, microsecond=0)
    if nxt <= now:
        nxt += timedelta(days=1)
    return (nxt - now).total_seconds()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()

    def safe_run():
        try:
            run_sync()
        except Exception:
            log.exception("Sincronização abortada")
        run_post_sync_hooks()  # ganchos opcionais (POST_SYNC_HOOKS)

    safe_run()
    if args.once:
        return
    while True:
        wait = seconds_until_next_run()
        log.info("Próxima sincronização em %.1f h", wait / 3600)
        time.sleep(wait)
        safe_run()


if __name__ == "__main__":
    main()
