"""Converte a resposta da CNPJá para o mesmo formato JSON produzido por query.py (base da Receita).

O formato da Receita é: textos em MAIÚSCULAS sem acento, ids como string (natureza, CNAE),
município no código da Receita (não IBGE), sócios só com {name, since}, e simples/simei só com {optant, since, to}.
Descrições de CNAE/natureza/município vêm das mesmas tabelas public.* usadas por query.py.
"""

import unicodedata

STATUS_TEXT = {1: "Nula", 2: "Ativa", 3: "Suspensa", 4: "Inapta", 8: "Baixada"}


def cnpj_valido(c: str) -> bool:
    """Valida os dígitos verificadores (CNPJ numérico de 14 posições)."""
    if len(c) != 14 or not c.isdigit() or c == c[0] * 14:
        return False

    def dv(base: str, pesos: list[int]) -> int:
        r = sum(int(x) * p for x, p in zip(base, pesos)) % 11
        return 0 if r < 2 else 11 - r

    p1 = [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
    d1 = dv(c[:12], p1)
    d2 = dv(c[:12] + str(d1), [6] + p1)
    return c[12:] == f"{d1}{d2}"


def up(s):
    """MAIÚSCULAS sem acento, como na base da Receita."""
    if s is None:
        return None
    return "".join(ch for ch in unicodedata.normalize("NFD", str(s)) if unicodedata.category(ch) != "Mn").upper()


class Lookups:
    """Tabelas de apoio do banco do pipeline (descrições e código de município da Receita)."""

    def __init__(self, cur):
        cur.execute("SELECT codigo, descricao FROM public.cnaes")
        self.cnae = {c: d for c, d in cur.fetchall()}
        cur.execute("SELECT codigo, descricao FROM public.naturezas_juridicas")
        self.natureza = {c: d for c, d in cur.fetchall()}
        cur.execute("SELECT codigo, descricao FROM public.municipios")
        self.mun_por_nome: dict[str, list[str]] = {}
        for cod, desc in cur.fetchall():
            self.mun_por_nome.setdefault(up(desc), []).append(cod)
        # IBGE -> código da Receita, aprendido dos CNPJs que já temos nas duas fontes
        cur.execute(
            """SELECT dados_cnpja->'address'->>'municipality', dados_completos->'address'->>'municipality', count(*)
               FROM painel.cnpj_fornecedores
               WHERE dados_cnpja IS NOT NULL AND dados_completos IS NOT NULL
               GROUP BY 1, 2 ORDER BY 3"""
        )
        self.ibge_para_receita = {}
        for ibge, rf, _ in cur.fetchall():  # ordem crescente: o mais frequente vence
            if ibge and rf:
                self.ibge_para_receita[ibge] = rf

    def municipio(self, ibge, cidade) -> str | None:
        if str(ibge) in self.ibge_para_receita:
            return self.ibge_para_receita[str(ibge)]
        cands = self.mun_por_nome.get(up(cidade)) or []
        return cands[0] if len(cands) == 1 else None  # ambíguo/ausente: melhor nulo que errado


def _periodo_simples(bloco: dict) -> dict:
    """Optante: desde `since`, sem saída. Não optante: o último período do histórico
    (from = data da opção, until = data da exclusão), como na base da Receita."""
    optant = bool(bloco.get("optant"))
    hist = bloco.get("history") or []
    if optant or not hist:
        return {"optant": optant, "since": bloco.get("since"), "to": None}
    last = hist[-1]
    return {"optant": False, "since": bloco.get("since") or last.get("from"), "to": last.get("until")}


def to_pipeline_format(d: dict, lk: Lookups) -> dict:
    comp = d.get("company") or {}
    addr = d.get("address") or {}
    simei = _periodo_simples(comp.get("simei") or {})
    simples = _periodo_simples(comp.get("simples") or {})
    size = comp.get("size") or {}
    size_id = size.get("id")
    if simei["optant"]:
        acronym, size_text = "MEI", "Microempreendedor Individual"
    elif size_id == 1:
        acronym, size_text = "ME", "Microempresa"
    elif size_id == 3:
        acronym, size_text = "EPP", "Empresa de Pequeno Porte"
    else:
        acronym, size_text = "OUT", "Empresas de Médio e Grande Porte"

    nat = comp.get("nature") or {}
    nat_id = str(nat["id"]) if nat.get("id") is not None else None
    main = d.get("mainActivity") or {}
    main_id = str(main["id"]).zfill(7) if main.get("id") is not None else None
    status = d.get("status") or {}
    st_id = status.get("id")

    return {
        "taxId": d.get("taxId"),
        "alias": up(d.get("alias")),
        "founded": d.get("founded"),
        "head": d.get("head"),
        "company": {
            "id": comp.get("id"),
            "name": comp.get("name"),
            "equity": comp.get("equity"),
            "members": [
                {"since": m.get("since"), "name": up((m.get("person") or {}).get("name"))}
                for m in comp.get("members") or []
            ],
            "nature": {"id": nat_id, "text": lk.natureza.get(nat_id) or up(nat.get("text"))},
            "size": {"id": size_id, "acronym": acronym, "text": size_text},
            "simples": simples,
            "simei": simei,
        },
        "statusDate": d.get("statusDate"),
        "status": {"id": st_id, "text": STATUS_TEXT.get(st_id)},
        "address": {
            "municipality": lk.municipio(addr.get("municipality"), addr.get("city")),
            "street": up(addr.get("street")),
            "number": up(addr.get("number")),
            "district": up(addr.get("district")),
            "city": up(addr.get("city")),
            "state": addr.get("state"),
            "details": up(addr.get("details")),
            "zip": addr.get("zip"),
        },
        "mainActivity": {"id": main_id, "text": lk.cnae.get(main_id) or main.get("text")},
        "sideActivities": [
            {"id": str(a["id"]).zfill(7), "text": lk.cnae.get(str(a["id"]).zfill(7)) or a.get("text")}
            for a in d.get("sideActivities") or []
        ],
    }
