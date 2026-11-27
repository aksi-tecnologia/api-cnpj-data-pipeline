"""Ganchos opcionais executados ao fim das sincronizações.

Defina POST_SYNC_HOOKS com uma lista separada por vírgula de "modulo:funcao". Cada função é chamada sem
argumentos, depois da rotina diária (app.sync.receita) e depois da rotina da CNPJá (app.sync.cnpja).
Um gancho que falha é registrado no log e nunca derruba a sincronização.

Exemplo:  POST_SYNC_HOOKS=meu_pacote.exportar:run
"""

import importlib
import logging
import os

log = logging.getLogger("hooks")


def run_post_sync_hooks() -> None:
    for spec in filter(None, (s.strip() for s in os.getenv("POST_SYNC_HOOKS", "").split(","))):
        try:
            module, _, func = spec.partition(":")
            getattr(importlib.import_module(module), func or "run")()
        except BaseException:  # noqa: BLE001 - o gancho nunca pode quebrar a sincronização
            log.exception("Gancho %s falhou", spec)
