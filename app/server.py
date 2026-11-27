import logging
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.config import config
from app.db import Database
from app.query import EMPRESA

# Initialize security scheme if API authentication is enabled
security = None
if config.api_auth_enabled:
    security = HTTPBearer()

logger = logging.getLogger(__name__)

db = Database(config.database_url)


# Lifespan context manager to handle database connection lifecycle
@asynccontextmanager
async def lifespan(app: FastAPI):
    db.connect()
    yield
    db.disconnect()


app = FastAPI(lifespan=lifespan)


def _verify_token(credentials: HTTPAuthorizationCredentials = Depends(security)) -> None:
    """Verify API token from the Authorization header."""
    if credentials.credentials != config.api_token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token inválido.")


def _is_valid_cnpj(cnpj: str) -> bool:
    """Validate CNPJ format (14 numeric characters)."""
    return len(cnpj) == 14 and cnpj.isdigit()


def _fetch_empresa_data(cnpj: str) -> dict[str, Any]:
    """Fetch company JSON payload by CNPJ parts."""
    basico = str(cnpj[:8]).zfill(8)
    ordem = str(cnpj[8:12]).zfill(4)
    dv = str(cnpj[12:14]).zfill(2)

    with db.conn.cursor() as cur:
        cur.execute(EMPRESA, (basico, ordem, dv))
        row = cur.fetchone()

    return row[0] if row else {}


@app.get("/empresa/{cnpj}", dependencies=[] if not config.api_auth_enabled else [Depends(_verify_token)])
def get_empresa(cnpj: str) -> dict[str, Any]:
    """Return company data for a valid CNPJ."""
    if not _is_valid_cnpj(cnpj):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="CNPJ inválido. Informe 14 dígitos numéricos.",
        )

    try:
        data = _fetch_empresa_data(cnpj)
    except Exception:
        logger.exception("Erro ao consultar empresa para o CNPJ informado")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Erro interno ao consultar empresa.",
        )

    if not data:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="CNPJ não encontrado.",
        )
    return data


# ---------------------------------------------------------------------------
# Painel de CNPJs de fornecedores (alimentado por sync.py)
# ---------------------------------------------------------------------------
from pathlib import Path  # noqa: E402

from fastapi import Query  # noqa: E402
from fastapi.responses import HTMLResponse  # noqa: E402

_AUTH = [] if not config.api_auth_enabled else [Depends(_verify_token)]
_LIST_COLS = "cnpj, razao_social, matriz, situacao, simples_nacional, mei, encontrado, consultado_em, opcao_ibs, opcao_cbs, cnpja_consultado_em, cnpja_status"


def _query(sql: str, params: tuple = ()) -> list[tuple]:
    try:
        with db.conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
        db.conn.rollback()  # encerra a transação de leitura
        return rows
    except Exception:
        db.conn.rollback()
        raise


@app.get("/painel", response_class=HTMLResponse, include_in_schema=False)
def painel_page() -> str:
    return (Path(__file__).parent / "static" / "painel.html").read_text(encoding="utf-8")


@app.get("/api/painel/resumo", dependencies=_AUTH)
def painel_resumo() -> dict[str, Any]:
    total, achados, matrizes, simples, mei = _query(
        """SELECT count(*), count(*) FILTER (WHERE encontrado), count(*) FILTER (WHERE matriz),
                  count(*) FILTER (WHERE simples_nacional), count(*) FILTER (WHERE mei)
           FROM painel.cnpj_fornecedores"""
    )[0]
    situacoes = _query(
        "SELECT coalesce(situacao,'Não encontrado'), count(*) FROM painel.cnpj_fornecedores GROUP BY 1 ORDER BY 2 DESC"
    )
    ult = _query(
        """SELECT inicio, fim, status, cnpjs_dw, novos, nao_encontrados, erros, mensagem
           FROM painel.sync_execucoes ORDER BY id DESC LIMIT 1"""
    )
    keys = ["inicio", "fim", "status", "cnpjs_dw", "novos", "nao_encontrados", "erros", "mensagem"]
    return {
        "total": total, "encontrados": achados, "matrizes": matrizes,
        "simples_nacional": simples, "mei": mei,
        "situacoes": [{"situacao": s, "qtd": q} for s, q in situacoes],
        "ultima_sincronizacao": dict(zip(keys, ult[0])) if ult else None,
    }


@app.get("/api/painel/cnpjs", dependencies=_AUTH)
def painel_lista(
    q: str = "",
    situacao: str = "",
    simples: str = Query("", pattern="^(sim|nao)?$"),
    ibs: str = Query("", pattern="^(com|sem|pendente)?$"),
    cbs: str = Query("", pattern="^(com|sem|pendente)?$"),
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=200),
) -> dict[str, Any]:
    where, params = [], []
    term = q.strip()
    if term:
        digits = "".join(ch for ch in term if ch.isdigit())
        if digits and digits == "".join(ch for ch in term if ch not in ".-/ "):
            where.append("cnpj LIKE %s")
            params.append(f"%{digits}%")
        else:
            where.append("razao_social ILIKE %s")
            params.append(f"%{term}%")
    if situacao:
        if situacao == "Não encontrado":
            where.append("situacao IS NULL")
        else:
            where.append("situacao = %s")
            params.append(situacao)
    if simples:  # valores validados pelo pattern acima
        where.append("simples_nacional IS TRUE" if simples == "sim" else "simples_nacional IS NOT TRUE")
    for col, val in (("opcao_ibs", ibs), ("opcao_cbs", cbs)):
        if val == "com":
            where.append(f"{col} IS NOT NULL AND {col} <> 'Não Existe'")
        elif val == "sem":
            where.append(f"{col} = 'Não Existe'")
        elif val == "pendente":
            where.append(f"{col} IS NULL")
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    total = _query(f"SELECT count(*) FROM painel.cnpj_fornecedores {clause}", tuple(params))[0][0]
    rows = _query(
        f"SELECT {_LIST_COLS}, greatest(consultado_em, cnpja_consultado_em) FROM painel.cnpj_fornecedores {clause} ORDER BY razao_social NULLS LAST, cnpj LIMIT %s OFFSET %s",
        (*params, size, (page - 1) * size),
    )
    cols = [c.strip() for c in _LIST_COLS.split(",")] + ["atualizado_em"]
    return {"total": total, "page": page, "size": size, "items": [dict(zip(cols, r)) for r in rows]}


@app.get("/api/painel/cnpjs/{cnpj}", dependencies=_AUTH)
def painel_detalhe(cnpj: str) -> dict[str, Any]:
    cnpj = "".join(ch for ch in cnpj if ch.isdigit())
    if not _is_valid_cnpj(cnpj):
        raise HTTPException(status_code=400, detail="CNPJ inválido. Informe 14 dígitos numéricos.")
    rows = _query(f"SELECT {_LIST_COLS}, dados_completos, dados_cnpja FROM painel.cnpj_fornecedores WHERE cnpj = %s", (cnpj,))
    if not rows:
        raise HTTPException(status_code=404, detail="CNPJ não está na base do painel.")
    cols = [c.strip() for c in _LIST_COLS.split(",")] + ["dados_completos", "dados_cnpja"]
    return dict(zip(cols, rows[0]))
