# api-cnpj-data-pipeline

API, painel web e sincronizações sobre os **dados abertos de CNPJ da Receita Federal**, a partir de um banco
PostgreSQL carregado pelo projeto **[caiopizzol/cnpj-data-pipeline](https://github.com/caiopizzol/cnpj-data-pipeline)**.

> **De onde vêm os dados.** Os dados cadastrais (empresas, estabelecimentos, sócios, Simples Nacional, CNAEs...)
> são publicados mensalmente pela Receita Federal no
> [Portal de Dados Abertos](https://dados.gov.br/dados/conjuntos-dados/cadastro-nacional-da-pessoa-juridica---cnpj).
> Quem baixa e carrega esses arquivos no PostgreSQL é o
> [cnpj-data-pipeline](https://github.com/caiopizzol/cnpj-data-pipeline). **Este repositório não baixa nada da
> Receita**: ele consome o banco que aquele projeto mantém. Instale e rode o cnpj-data-pipeline primeiro.

## O que este projeto faz

```
 Receita Federal ──► cnpj-data-pipeline ──► PostgreSQL (empresas, estabelecimentos, socios, ...)
                                                   │
                      ┌────────────────────────────┤
                      ▼                            ▼
              GET /empresa/{cnpj}         painel.cnpj_fornecedores ◄── sincronização diária
              (JSON de um CNPJ)            (CNPJs que você acompanha)   (lê CNPJs do seu banco)
                                                   │
                                                   ├── /painel (busca e filtros)
                                                   └── CNPJá (opcional, pago): opção IBS/CBS
```

1. **API de consulta** — `GET /empresa/{cnpj}` devolve um JSON completo (razão social, situação, endereço,
   CNAEs, sócios, Simples/MEI) montado a partir das tabelas da Receita. O formato está em [`app/query.py`](app/query.py).
2. **Sincronização diária** — lê uma lista de CNPJs do **seu** banco (por exemplo, fornecedores), consulta cada
   novo CNPJ na base da Receita e grava em `painel.cnpj_fornecedores`, sem repetir CNPJs.
3. **Painel** — `/painel`: busca por CNPJ ou razão social, filtros (situação, Simples, opção IBS/CBS) e JSON completo.
4. **Consulta mensal à CNPJá (opcional)** — para os optantes do Simples Nacional que não são MEI, busca na
   [CNPJá](https://cnpja.com) a opção de **IBS e CBS** (reforma tributária). Serviço de terceiros, **pago**.
   Este projeto não tem vínculo com a CNPJá nem com o cnpj-data-pipeline.

## Início rápido

Pré-requisitos: Docker, e o banco do [cnpj-data-pipeline](https://github.com/caiopizzol/cnpj-data-pipeline)
já carregado.

```bash
git clone https://github.com/<seu-usuario>/api-cnpj-data-pipeline.git
cd api-cnpj-data-pipeline
cp .env.example .env        # ajuste DATABASE_URL, API_TOKEN etc.
docker compose up -d --build
```

- API: `http://localhost:8080/empresa/<cnpj-14-digitos>` &nbsp;·&nbsp; docs interativas: `http://localhost:8080/docs`
- Painel: `http://localhost:8080/painel`

```bash
curl -H "Authorization: Bearer $API_TOKEN" http://localhost:8080/empresa/00000000000191
```

> Dentro do Docker, `localhost` é o próprio container. O compose acessa o PostgreSQL do host por
> `host.docker.internal`; para outro endereço, defina `DOCKER_DATABASE_URL` no `.env`.

### Sem Docker

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.server:app --port 8080
python -m app.sync.receita --once      # sincronização dos CNPJs
```

## Configuração

Tudo por variáveis de ambiente (veja [`.env.example`](.env.example), com todos os comentários).

| Variável | Para quê |
|---|---|
| `DATABASE_URL` | PostgreSQL com os dados da Receita |
| `API_AUTH_ENABLED`, `API_TOKEN` | Autenticação por `Authorization: Bearer` |
| `DW_HOST`, `DW_PORT`, `DW_USER`, `DW_PWD`, `DW_NAME` | Banco de onde vêm os CNPJs a acompanhar (**usuário somente leitura**) |
| `DW_CNPJ_QUERY` | `SELECT` que devolve uma coluna com os CNPJs, ex.: `SELECT DISTINCT cnpj FROM minha_tabela` |
| `SYNC_HOUR`, `SYNC_TZ` | Horário da sincronização diária (padrão 06:00, `America/Sao_Paulo`) |
| `CNPJA_API_KEY`, `CNPJA_RPM`, `CNPJA_WORKERS`, `CNPJA_MAX_AGE` | CNPJá (opcional): chave, limite por minuto, paralelismo e cache |

## Sincronizações

### Dados da Receita (`app.sync.receita`)
Todo dia lê os CNPJs de `DW_CNPJ_QUERY`, ignora os que não são CNPJs válidos (14 dígitos **e** dígitos
verificadores corretos) e consulta só os novos. CNPJs que ainda não estão na base da Receita são reconsultados
diariamente. A execução fica registrada em `painel.sync_execucoes`.

### CNPJá — opção IBS/CBS (`app.sync.cnpja`) — consome crédito
Consulta, **uma vez por mês**, os CNPJs ativos do Simples Nacional que não são MEI e grava o JSON em
`dados_cnpja`, mais `opcao_ibs` e `opcao_cbs` (texto de `simples.events`, ou `Não Existe` quando não há evento).

- **Não consulta nada ao subir.** A carga inicial é manual. Antes, veja o tamanho da fila:
  ```bash
  docker exec cnpja-sync python -m app.sync.cnpja --dry-run          # só conta
  docker exec cnpja-sync python -m app.sync.cnpja --once --limit 20  # teste pequeno
  docker exec -d cnpja-sync python -m app.sync.cnpja --once          # carga completa
  ```
- **Não repete consulta paga**: cada resultado é gravado na hora e um CNPJ só é consultado de novo em outro mês.
  Se a execução parar, a próxima continua do ponto onde parou.
- **Ritmo**: o limite por minuto depende do seu plano — ajuste `CNPJA_RPM`. Em caso de HTTP 429 todas as
  consultas pausam e o ritmo cai. Sem crédito (402) ou chave inválida (401/403), a execução é interrompida.
- **Cache**: com `CACHE_IF_FRESH` e `CNPJA_MAX_AGE`, dados em cache recente não gastam crédito.
- **CNPJs que a Receita ainda não tem** (empresas recém-abertas) são buscados na CNPJá e convertidos para o
  **mesmo formato JSON** da base da Receita (`app/sync/convert.py`); quando a Receita publicar o CNPJ, o sync
  diário substitui esses dados. CNPJs com dígito verificador inválido nunca são enviados à API.

### Ganchos (opcional)
Com `POST_SYNC_HOOKS=meu_modulo:minha_funcao`, a função é chamada sem argumentos ao fim da rotina diária e da
rotina da CNPJá (útil para exportar os dados para outro sistema). Uma falha no gancho é só registrada no log.
Veja [`app/sync/hooks.py`](app/sync/hooks.py).

## API

| Rota | Descrição |
|---|---|
| `GET /empresa/{cnpj}` | JSON completo de um CNPJ (14 dígitos) a partir da base da Receita |
| `GET /api/painel/resumo` | Totais e última sincronização |
| `GET /api/painel/cnpjs` | Lista paginada. Filtros: `q`, `situacao`, `simples` (`sim`/`nao`), `ibs` e `cbs` (`com`/`sem`/`pendente`), `page`, `size` |
| `GET /api/painel/cnpjs/{cnpj}` | Detalhe, com `dados_completos` e `dados_cnpja` |
| `GET /painel` | Página do painel |

Tabela e campos: [`docs/schema.md`](docs/schema.md).

## Estrutura

```
app/
  server.py        API FastAPI e rotas do painel
  query.py         SQL que monta o JSON de um CNPJ
  config.py, db.py configuração e conexão
  static/          painel.html
  sync/
    receita.py     sincronização diária (base da Receita)
    cnpja.py       consulta mensal à CNPJá
    convert.py     converte a resposta da CNPJá para o formato da Receita; valida CNPJ
docker/Dockerfile
docker-compose.yml
docs/schema.md
```

## Segurança

- **Nunca** versione o `.env` (já está no `.gitignore`). Use `API_AUTH_ENABLED=true` e um token forte.
- Use um usuário **somente leitura** em `DW_*`: a `DW_CNPJ_QUERY` é executada como está.
- Não exponha o PostgreSQL na internet; o exemplo usa credenciais padrão de desenvolvimento.
- Os dados da Receita são públicos, mas incluem nomes de sócios: respeite a LGPD ao usá-los.

## Licença

[MIT](LICENSE). Os dados são da Receita Federal do Brasil; o carregamento é do
[cnpj-data-pipeline](https://github.com/caiopizzol/cnpj-data-pipeline); a CNPJá é um serviço de terceiros.
