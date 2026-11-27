"""Sincronização mensal com a CNPJá: opção IBS/CBS dos CNPJs ativos do Simples Nacional (não MEI).

Cada consulta consome crédito, então:
  * um CNPJ só é consultado de novo em um mês diferente do da última consulta (cnpja_consultado_em);
  * a execução é retomável: se parar no meio, a próxima só continua com os que faltam;
  * erro de crédito (402) ou de chave (401/403) interrompe a execução na hora.

Uso:
    python -m app.sync.cnpja --dry-run        # só conta quantos seriam consultados
    python -m app.sync.cnpja --once --limit 5 # consulta no máximo 5 (teste)
    python -m app.sync.cnpja --once           # processa toda a fila
    python -m app.sync.cnpja                  # serviço: confere todo dia às 07:00 e roda 1x por mês
"""

import argparse
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg2
import requests
from psycopg2.extras import Json

from app.config import config
from app.sync.convert import Lookups, cnpj_valido, to_pipeline_format
from app.sync.hooks import run_post_sync_hooks
from app.sync.receita import ensure_schema

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("cnpja")

TZ = ZoneInfo(os.getenv("SYNC_TZ", "America/Sao_Paulo"))
BASE_URL = os.getenv("CNPJA_BASE_URL", "https://api.cnpja.com").rstrip("/")
API_KEY = os.getenv("CNPJA_API_KEY", "")
RPM = float(os.getenv("CNPJA_RPM", "100"))            # requisições por minuto (ajuste ao seu plano)
WORKERS = int(os.getenv("CNPJA_WORKERS", "8"))       # consultas simultâneas (o ritmo global segue limitado pelo RPM)
STRATEGY = os.getenv("CNPJA_STRATEGY", "CACHE_IF_FRESH")
MAX_AGE = os.getenv("CNPJA_MAX_AGE", "30")           # dias; cache mais novo que isso não gasta crédito
MAX_PER_RUN = int(os.getenv("CNPJA_MAX_PER_RUN", "0"))  # 0 = sem teto
RUN_HOUR = int(os.getenv("CNPJA_HOUR", "7"))
NAO_EXISTE = "Não Existe"

ELEGIVEIS = """
    FROM painel.cnpj_fornecedores
    WHERE encontrado AND situacao = 'Ativa' AND simples_nacional IS TRUE AND mei IS NOT TRUE
      AND (cnpja_consultado_em IS NULL
           OR cnpja_consultado_em < date_trunc('month', now() AT TIME ZONE %s) AT TIME ZONE %s)
"""


class FatalApiError(Exception):
    """Erro que não adianta tentar de novo (chave inválida, sem crédito)."""


class Limiter:
    """Limitador de ritmo global, seguro para várias threads."""

    def __init__(self, rpm: float):
        self.interval = 60.0 / rpm
        self.next_slot = 0.0
        self.last_penalty = 0.0
        self.lock = threading.Lock()

    def wait(self) -> None:
        with self.lock:
            now = time.monotonic()
            slot = max(now, self.next_slot)
            self.next_slot = slot + self.interval
        if slot > now:
            time.sleep(slot - now)

    def penalize(self, wait: float) -> None:
        """429: pausa TODAS as threads por `wait` s e reduz o ritmo (no máx. 1x a cada 30 s)."""
        with self.lock:
            now = time.monotonic()
            self.next_slot = max(self.next_slot, now + wait)
            if now - self.last_penalty > 30:
                self.last_penalty = now
                self.interval *= 1.25
                log.warning("429: pausa de %.0fs e ritmo reduzido para %.0f req/min", wait, 60 / self.interval)


def extract_options(data: dict) -> tuple[str, str]:
    """Pega o texto do evento mais recente de cada regime (IBS/CBS) em simples.events."""
    simples = (data.get("company") or {}).get("simples") or data.get("simples") or {}
    result = {"IBS": NAO_EXISTE, "CBS": NAO_EXISTE}
    for ev in sorted(simples.get("events") or [], key=lambda e: e.get("from") or ""):
        regime = (ev.get("regime") or "").upper()
        if regime in result and ev.get("text"):
            result[regime] = ev["text"]
    return result["IBS"], result["CBS"]


def fetch(session: requests.Session, limiter: Limiter, cnpj: str, first: list) -> dict | None:
    """Consulta um CNPJ. Retorna o JSON, ou None se 404. Levanta FatalApiError quando deve parar."""
    params = {"simples": "true", "simplesHistory": "true", "strategy": STRATEGY, "maxAge": MAX_AGE}
    for attempt in range(1, 6):
        limiter.wait()
        try:
            r = session.get(f"{BASE_URL}/office/{cnpj}", params=params, timeout=30)
        except requests.RequestException as e:
            log.warning("%s: falha de rede (%s), tentativa %d", cnpj, e, attempt)
            time.sleep(2 ** attempt)
            continue
        if first:
            first.clear()
            hdr = {k: v for k, v in r.headers.items() if "limit" in k.lower() or "credit" in k.lower() or "cache" in k.lower()}
            log.info("Primeira resposta HTTP %s; headers úteis: %s", r.status_code, hdr)
        if r.status_code == 200:
            return r.json()
        if r.status_code == 404:
            return None
        if r.status_code == 429:
            wait = float(r.headers.get("Retry-After") or 60)
            limiter.penalize(wait)
            continue
        if r.status_code in (401, 403):
            raise FatalApiError(f"HTTP {r.status_code}: chave inválida ou sem permissão")
        if r.status_code == 402:
            raise FatalApiError("HTTP 402: sem créditos")
        log.warning("%s: HTTP %s %s, tentativa %d", cnpj, r.status_code, r.text[:120], attempt)
        time.sleep(2 ** attempt)
    raise RuntimeError("falhou após 5 tentativas")


def run(limit: int = 0, dry_run: bool = False) -> str:
    conn = psycopg2.connect(config.database_url)
    try:
        ensure_schema(conn)
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) " + ELEGIVEIS, (TZ.key, TZ.key))
            pend = cur.fetchone()[0]
        teto = limit or MAX_PER_RUN
        log.info("Fila: %d CNPJs elegíveis%s", pend, f" (teto desta execução: {teto})" if teto else "")
        if dry_run:
            log.info("Dry-run: nada foi consultado. Máx. ~%d créditos (menos se houver cache).", min(pend, teto or pend))
            return "dry-run"
        if not API_KEY:
            raise SystemExit("CNPJA_API_KEY não definida.")

        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(727002)")
            if not cur.fetchone()[0]:
                log.warning("Outra execução da CNPJá em andamento; saindo.")
                return "ocupado"
            cur.execute("INSERT INTO painel.cnpja_execucoes DEFAULT VALUES RETURNING id")
            run_id = cur.fetchone()[0]
            cur.execute("SELECT cnpj " + ELEGIVEIS + " ORDER BY cnpj" + (" LIMIT %s" if teto else ""),
                        (TZ.key, TZ.key) + ((teto,) if teto else ()))
            fila = [r[0].strip() for r in cur.fetchall()]
        conn.commit()

        limiter, first = Limiter(RPM), [True]
        stop = threading.Event()
        local = threading.local()
        log.info("Iniciando: %d consultas simultâneas, teto de %.0f req/min", WORKERS, RPM)

        def session():
            if not hasattr(local, "s"):
                local.s = requests.Session()
                local.s.headers["Authorization"] = API_KEY
            return local.s

        def work(cnpj: str):
            if stop.is_set():
                return cnpj, "skip", None
            try:
                return cnpj, "ok", fetch(session(), limiter, cnpj, first)
            except FatalApiError as e:
                stop.set()
                return cnpj, "fatal", e
            except Exception as e:
                return cnpj, "erro", e

        ok = nf = err = done = 0
        status, msg = "ok", None
        with ThreadPoolExecutor(max_workers=WORKERS) as ex:
            for start in range(0, len(fila), 200):  # lotes pequenos: parada rápida e pouca memória
                futures = [ex.submit(work, c) for c in fila[start:start + 200]]
                for f in as_completed(futures):
                    cnpj, kind, res = f.result()
                    if kind == "skip":
                        continue
                    if kind == "fatal":
                        status, msg = "interrompido", str(res)
                        log.error("Execução interrompida: %s", res)
                        continue
                    with conn.cursor() as cur:
                        if kind == "erro":
                            err += 1  # sem consultado_em: será tentado de novo na próxima execução
                            cur.execute("UPDATE painel.cnpj_fornecedores SET cnpja_status='erro', cnpja_erro=%s WHERE cnpj=%s",
                                        (str(res)[:300], cnpj))
                        elif res is None:
                            nf += 1
                            cur.execute("""UPDATE painel.cnpj_fornecedores SET cnpja_status='nao_encontrado',
                                           cnpja_erro=NULL, cnpja_consultado_em=now() WHERE cnpj=%s""", (cnpj,))
                        else:
                            ok += 1
                            ibs, cbs = extract_options(res)
                            cur.execute("""UPDATE painel.cnpj_fornecedores SET dados_cnpja=%s, opcao_ibs=%s, opcao_cbs=%s,
                                           cnpja_status='ok', cnpja_erro=NULL, cnpja_consultado_em=now() WHERE cnpj=%s""",
                                        (Json(res), ibs, cbs, cnpj))
                    conn.commit()  # a cada CNPJ: nunca perde (nem repete) uma consulta paga
                    done += 1
                    if done % 100 == 0:
                        log.info("Progresso: %d/%d (ok=%d, não encontrados=%d, erros=%d)", done, len(fila), ok, nf, err)
                if stop.is_set():
                    break
        if status == "ok" and (pend > len(fila) or err):
            status = "parcial"
        with conn.cursor() as cur:
            cur.execute("""UPDATE painel.cnpja_execucoes SET fim=now(), status=%s, mensagem=%s, fila=%s,
                           consultados=%s, nao_encontrados=%s, erros=%s WHERE id=%s""",
                        (status, msg, len(fila), ok, nf, err, run_id))
        conn.commit()
        log.info("Fim (%s): ok=%d, não encontrados=%d, erros=%d", status, ok, nf, err)
        return status
    finally:
        conn.close()


def fill_missing(dry_run: bool = False) -> int:
    """CNPJs válidos que não estão na base da Receita: busca na CNPJá e grava no MESMO formato da Receita.

    CNPJs com dígito verificador inválido nunca são consultados (não existem; só gastariam crédito) e ficam
    marcados como origem_dados='invalido'. Cada CNPJ é consultado no máximo 1x por mês. Quando a base da
    Receita passar a ter o CNPJ, o sync diário substitui estes dados (origem 'cnpja' -> 'receita').
    """
    conn = psycopg2.connect(config.database_url)
    try:
        ensure_schema(conn)
        with conn.cursor() as cur:
            cur.execute("SELECT cnpj FROM painel.cnpj_fornecedores WHERE NOT encontrado "
                        "AND coalesce(origem_dados,'') <> 'invalido'")
            faltantes = [r[0].strip() for r in cur.fetchall()]
            invalidos = [c for c in faltantes if not cnpj_valido(c)]
            if invalidos and not dry_run:
                cur.execute("UPDATE painel.cnpj_fornecedores SET origem_dados='invalido' WHERE cnpj = ANY(%s)", (invalidos,))
            validos = [c for c in faltantes if cnpj_valido(c)]
            cur.execute("SELECT cnpj FROM painel.cnpj_fornecedores WHERE cnpj = ANY(%s) AND cnpja_consultado_em >= "
                        "date_trunc('month', now() AT TIME ZONE %s) AT TIME ZONE %s", (validos, TZ.key, TZ.key))
            ja = {r[0].strip() for r in cur.fetchall()}
            fila = [c for c in validos if c not in ja]
        conn.commit()
        log.info("Sem dados da Receita: %d | inválidos (dígito verificador, não consultados): %d | a consultar na CNPJá: %d",
                 len(faltantes), len(invalidos), len(fila))
        if dry_run or not fila:
            return 0
        if not API_KEY:
            raise SystemExit("CNPJA_API_KEY não definida.")
        with conn.cursor() as cur:
            lk = Lookups(cur)
        limiter, session, first, n = Limiter(RPM), requests.Session(), [True], 0
        session.headers["Authorization"] = API_KEY
        for cnpj in fila:
            try:
                data = fetch(session, limiter, cnpj, first)
            except FatalApiError as e:
                log.error("Interrompido: %s", e)
                break
            except Exception as e:
                log.warning("%s: %s", cnpj, e)
                continue
            with conn.cursor() as cur:
                if data is None:
                    cur.execute("UPDATE painel.cnpj_fornecedores SET cnpja_status='nao_encontrado', "
                                "cnpja_consultado_em=now() WHERE cnpj=%s", (cnpj,))
                else:
                    pipe = to_pipeline_format(data, lk)
                    ibs, cbs = extract_options(data)
                    comp = pipe["company"]
                    cur.execute(
                        """UPDATE painel.cnpj_fornecedores SET razao_social=%s, matriz=%s, dados_completos=%s,
                               situacao=%s, simples_nacional=%s, mei=%s, encontrado=true, consultado_em=now(),
                               origem_dados='cnpja', dados_cnpja=%s, opcao_ibs=%s, opcao_cbs=%s,
                               cnpja_status='ok', cnpja_erro=NULL, cnpja_consultado_em=now() WHERE cnpj=%s""",
                        (comp["name"], pipe["head"], Json(pipe), pipe["status"]["text"], comp["simples"]["optant"],
                         comp["simei"]["optant"], Json(data), ibs, cbs, cnpj))
                    n += 1
            conn.commit()
        log.info("Preenchidos pela CNPJá: %d", n)
        return n
    finally:
        conn.close()


def already_done_this_month() -> bool:
    conn = psycopg2.connect(config.database_url)
    try:
        ensure_schema(conn)
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM painel.cnpja_execucoes WHERE status='ok' "
                        "AND inicio >= date_trunc('month', now() AT TIME ZONE %s) AT TIME ZONE %s", (TZ.key, TZ.key))
            return cur.fetchone()[0] > 0
    finally:
        conn.close()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--fill-missing", action="store_true", help="preenche CNPJs que não estão na base da Receita")
    args = ap.parse_args()
    if args.fill_missing:
        fill_missing(args.dry_run)
        if not args.dry_run:
            run_post_sync_hooks()
        return
    if args.once or args.dry_run:
        run(args.limit, args.dry_run)
        if not args.dry_run:
            run_post_sync_hooks()
        return
    # Serviço: não consulta nada ao subir. Todo dia às RUN_HOUR confere se este mês já foi concluído;
    # se não (ou se ficou parcial/interrompido), roda de novo — só com os CNPJs que faltam.
    while True:
        now = datetime.now(TZ)
        nxt = now.replace(hour=RUN_HOUR, minute=0, second=0, microsecond=0)
        if nxt <= now:
            nxt += timedelta(days=1)
        log.info("Próxima verificação em %.1f h", (nxt - now).total_seconds() / 3600)
        time.sleep((nxt - now).total_seconds())
        try:
            fill_missing()  # diário e barato: só CNPJs válidos ainda sem dados da Receita
            if not already_done_this_month():
                run()
        except BaseException:
            log.exception("Execução da CNPJá abortada")
        run_post_sync_hooks()  # ganchos opcionais (POST_SYNC_HOOKS)


if __name__ == "__main__":
    main()
