# babel-1.0
# Babel — Pipeline de Mineração de Violações de Linters

Pipeline em 3 etapas: seleciona repositórios no GitHub → extrai histórico de
commits relevantes → roda linters nos arquivos alterados e grava as
violações num dataset (`violations.jsonl` + arquivos arquivados em `Babel/`).

## Estrutura de arquivos

```
babel-mining/
  select_repositories.py
  extract_commit_history.py
  common.py
  linter_adapters.py
  run_linters.py
```

Os 5 arquivos `.py` devem estar **na mesma pasta** — `common.py` e
`linter_adapters.py` são importados por `run_linters.py`.

Gerados automaticamente pelo próprio pipeline (não precisa criar nada disso):

- `selected_repos.jsonl` — saída da etapa 1
- `commits.jsonl` — saída da etapa 2
- `violations.jsonl` — saída da etapa 3 (o dataset em si)
- `repos_cache/` — clones locais dos repositórios
- `Babel/` — cópia de cada arquivo que teve violação, organizada por
  `linguagem/linter/repo/branch/commit/`

## ⚠️ Antes de começar: onde rodar

**Não rode dentro de uma pasta sincronizada por OneDrive, Google Drive ou
Dropbox.** Clonar um repositório grande cria milhares de arquivos pequenos
muito rápido, e o sync tenta acompanhar tudo em tempo real — isso deixa o
clone extremamente lento e pode causar erros de "arquivo já existe"/travado
no meio do processo. Use uma pasta local comum, por exemplo `C:\dev\babel`.

## Pré-requisitos

- Python 3.10+
- Git
- Java, só se for rodar um linter Java (ex: checkstyle) — confira com
  `java -version`
- Token do GitHub, criado em https://github.com/settings/tokens (o escopo
  `public_repo` já basta). **Sem token, o rate limit da API cai pra 60
  requisições/hora**, inviável pra minerar vários repositórios.

## Etapa 1 — Selecionar repositórios

```powershell
pip install requests --break-system-packages
$env:GITHUB_TOKEN = "seu_token_aqui"

python select_repositories.py --language Python --target-per-bucket 1
```

- Troque `--language` pela linguagem que for minerar (`Python`, `Java`, ...).
  Roda uma vez pra cada linguagem — a saída é cumulativa (modo *append*),
  então rodar de novo com outra linguagem não apaga o que já tem.
- `--target-per-bucket N` = quantos repositórios escolher por faixa de
  tamanho (small/medium/large). `N=1` → até 3 repositórios por linguagem
  (uma versão "mini").
- Filtros já embutidos: sem fork, licença permissiva (MIT/Apache-2.0/BSD),
  atividade recente, contribuidores mínimos, nomes de "toy repo" excluídos.

**Saída:** `selected_repos.jsonl`

## Etapa 2 — Extrair histórico de commits

```powershell
python extract_commit_history.py `
    --input selected_repos.jsonl `
    --repos-dir C:\dev\babel\repos_cache `
    --max-commits-per-repo 50
```

- `--repos-dir`: pasta onde os clones ficam salvos. **Anote esse caminho —
  as etapas seguintes precisam apontar pro mesmo lugar**, senão os commits
  são pulados em silêncio por não achar o clone.
- `--max-commits-per-repo`: limita quantos commits recentes (por repo)
  entram na mineração, restritos aos que tocaram arquivo da linguagem alvo.
  Evita rodar o linter em milhares de commits de um projeto grande.
- Também cumulativo (append) em `commits.jsonl`.

**Saída:** `commits.jsonl` + clones em `repos_cache/`

## Etapa 3 — Rodar os linters

Cada linter é um **subcomando** de `run_linters.py` — o nome do linter vem
logo depois do nome do script, antes das outras flags.

### Python — ruff

```powershell
pip install ruff --break-system-packages

python run_linters.py ruff `
    --commits commits.jsonl `
    --repos-dir C:\dev\babel\repos_cache `
    --dataset-dir .\Babel `
    --output violations.jsonl
```

### Java — checkstyle

```powershell
# baixe manualmente o jar em:
# https://github.com/checkstyle/checkstyle/releases/latest
# (procure um arquivo tipo checkstyle-13.X.X-all.jar nos "Assets" do release)

python run_linters.py checkstyle `
    --commits commits.jsonl `
    --repos-dir C:\dev\babel\repos_cache `
    --dataset-dir .\Babel `
    --checkstyle-jar C:\dev\babel\checkstyle-13.X.X-all.jar `
    --output violations.jsonl
```

Pra ver todas as flags de um linter específico: `python run_linters.py <linter> --help`

**Saída:** `violations.jsonl` + arquivos arquivados em
`Babel\<linguagem>\<linter>\<repo>\<branch>\<commit>\<caminho_original>`

## ⚠️ Cuidado ao rerodar

`selected_repos.jsonl`, `commits.jsonl` e `violations.jsonl` são gravados em
modo **append** (soma ao que já existe, não substitui). Isso é o que permite
ir acumulando linguagens e linters diferentes num mesmo dataset — mas também
significa que rodar o **mesmo** comando duas vezes duplica os dados. Se
precisar rerodar algo do zero, apague o `.jsonl` correspondente antes (ou
filtre e remova só as linhas daquele linter/linguagem, já que cada linha tem
os campos `"linter"` e `"repo_full_name"`).

## Como as etapas se conectam

```
select_repositories.py   →  selected_repos.jsonl
                                      │
extract_commit_history.py →  commits.jsonl  (+ repos_cache/)
                                      │
run_linters.py <linter>  →  violations.jsonl  (+ Babel/)
```

## Adicionando um linter novo

Só mexe em `linter_adapters.py`: implementa uma classe nova seguindo a
mesma interface de `RuffAdapter`/`CheckstyleAdapter` (`get_version`,
`has_own_config`, `run`) e registra ela no dicionário `ADAPTERS` no final
do arquivo. `run_linters.py` descobre o subcomando novo automaticamente —
não precisa tocar nele.