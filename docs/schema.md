# Schema `painel.cnpj_fornecedores`

Criada automaticamente pelas sincronizações, no banco que contém os dados da Receita (schema `painel`,
separado do `public`, para a carga mensal do [cnpj-data-pipeline](https://github.com/caiopizzol/cnpj-data-pipeline)
não apagar nada).

| Campo | Tipo | Obrigatório | Descrição |
|---|---|---|---|
| `cnpj` | `char(14)` | sim (PK) | CNPJ só com números |
| `razao_social` | `text` | não | `company.name` |
| `matriz` | `boolean` | não | `head` |
| `dados_completos` | `jsonb` | não | JSON no formato de [`app/query.py`](../app/query.py) (base da Receita) |
| `situacao` | `text` | não | `status.text` (Ativa, Baixada, Inapta, Suspensa, Nula) |
| `simples_nacional` | `boolean` | não | `company.simples.optant` |
| `mei` | `boolean` | não | `company.simei.optant` |
| `encontrado` | `boolean` | sim (padrão `false`) | `true` quando há dados da Receita (ou da CNPJá, ver `origem_dados`) |
| `criado_em` | `timestamptz` | sim (padrão `now()`) | quando o CNPJ entrou na tabela |
| `consultado_em` | `timestamptz` | não | última consulta à base da Receita |
| `dados_cnpja` | `jsonb` | não | resposta completa da CNPJá |
| `opcao_ibs` | `text` | não | texto do evento IBS em `simples.events`, ou `Não Existe` |
| `opcao_cbs` | `text` | não | texto do evento CBS em `simples.events`, ou `Não Existe` |
| `cnpja_consultado_em` | `timestamptz` | não | última consulta paga à CNPJá (evita repetir no mesmo mês) |
| `cnpja_status` | `text` | não | `ok`, `nao_encontrado` ou `erro` |
| `cnpja_erro` | `text` | não | mensagem do último erro |
| `origem_dados` | `text` | não | `receita`, `cnpja` (preenchido pela CNPJá) ou `invalido` (dígito verificador inválido) |

```sql
CREATE TABLE painel.cnpj_fornecedores (
    cnpj                 char(14)    PRIMARY KEY,
    razao_social         text,
    matriz               boolean,
    dados_completos      jsonb,
    situacao             text,
    simples_nacional     boolean,
    mei                  boolean,
    encontrado           boolean     NOT NULL DEFAULT false,
    criado_em            timestamptz NOT NULL DEFAULT now(),
    consultado_em        timestamptz,
    dados_cnpja          jsonb,
    opcao_ibs            text,
    opcao_cbs            text,
    cnpja_consultado_em  timestamptz,
    cnpja_status         text,
    cnpja_erro           text,
    origem_dados         text
);
```

Também existem `painel.sync_execucoes` e `painel.cnpja_execucoes`, com o histórico de cada execução
(início, fim, status, contagens e mensagem de erro).
