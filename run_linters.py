"""
run_linters.py

Etapa 3 do pipeline de mineracao de violacoes de linters (dataset "Babel")
-- versao unificada. Um so script pra todos os linters: cada um e um
"adapter" registrado em linter_adapters.py, e o loop principal (checkout
do commit, git diff-tree, arquivamento em Babel/, estatisticas) roda uma
unica vez aqui, independente de qual linter foi escolhido.

Uso:
    python run_linters.py ruff \
        --commits commits.jsonl --repos-dir C:\\dev\\babel\\repos_cache \
        --dataset-dir .\\Babel --output violations.jsonl

    python run_linters.py checkstyle \
        --commits commits.jsonl --repos-dir C:\\dev\\babel\\repos_cache \
        --dataset-dir .\\Babel --checkstyle-jar C:\\dev\\babel\\checkstyle-13.8.0-all.jar \
        --output violations.jsonl

Pra adicionar um linter novo (pylint, flake8, eslint, biome, pmd,
spotbugs...): implemente um adapter em linter_adapters.py e registre em
ADAPTERS -- nao precisa tocar neste arquivo.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from common import LANGUAGE_EXTENSIONS, archive_file, checkout_commit, get_changed_files
from linter_adapters import ADAPTERS


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Roda um linter nos commits minerados e grava as violacoes")
    subparsers = parser.add_subparsers(dest="linter", required=True, help="Qual linter rodar")

    for name, adapter_cls in ADAPTERS.items():
        sub = subparsers.add_parser(name, help=f"Roda o {name}")
        sub.add_argument("--commits", default="commits.jsonl")
        sub.add_argument("--repos-dir", default="repos_cache")
        sub.add_argument("--dataset-dir", default="Babel")
        sub.add_argument("--output", default="violations.jsonl")
        adapter_cls.add_cli_args(sub)

    return parser


def run_pipeline(adapter, args: argparse.Namespace) -> None:
    repos_dir = Path(args.repos_dir)
    dataset_dir = Path(args.dataset_dir)
    output_path = Path(args.output)

    if not repos_dir.exists():
        logging.error(
            "Pasta de clones nao encontrada: %s -- confere se --repos-dir aponta pro MESMO lugar "
            "usado na etapa 2 (extract_commit_history.py).",
            repos_dir.resolve(),
        )
        sys.exit(1)

    version = adapter.get_version()
    logging.info("Usando %s versao: %s", adapter.name, version)

    extensions = LANGUAGE_EXTENSIONS[adapter.language]
    stats = {
        "commits_lidos": 0,
        "pulados_sem_clone": 0,
        "pulados_sem_arquivo_mudado": 0,
        "commits_com_violacao": 0,
    }
    total_violations = 0

    with open(args.commits, encoding="utf-8") as f, output_path.open("a", encoding="utf-8") as out:
        for line in f:
            commit = json.loads(line)
            stats["commits_lidos"] += 1

            repo_dir = repos_dir / f'{commit["owner"]}__{commit["name"]}'
            if not repo_dir.exists():
                logging.warning("Clone nao encontrado, pulando: %s", repo_dir)
                stats["pulados_sem_clone"] += 1
                continue

            checkout_commit(repo_dir, commit["commit_hash"])
            changed_files = get_changed_files(repo_dir, commit["commit_hash"], extensions)
            if not changed_files:
                stats["pulados_sem_arquivo_mudado"] += 1
                continue

            own_config = adapter.has_own_config(repo_dir)
            raw_violations = adapter.run(repo_dir, changed_files)

            archived_files: dict[str, str] = {}
            for v in raw_violations:
                if v["file_path"] is None:
                    continue

                if v["file_path"] not in archived_files:
                    archived_files[v["file_path"]] = archive_file(
                        repo_dir, dataset_dir, adapter.language, adapter.name,
                        commit["repo_full_name"], commit["branch"], commit["commit_hash"],
                        v["file_path"],
                    )

                record = {
                    "repo_full_name": commit["repo_full_name"],
                    "owner": commit["owner"],
                    "branch": commit["branch"],
                    "commit_hash": commit["commit_hash"],
                    "repo_url": f'https://github.com/{commit["repo_full_name"]}',
                    "linter": adapter.name,
                    "linter_version": version,
                    "has_own_config": own_config,
                    "file_path": v["file_path"],
                    "archived_file_path": archived_files[v["file_path"]],
                    "line": v["line"],
                    "column": v["column"],
                    "rule_id": v["rule_id"],
                    "message": v["message"],
                    "severity": v["severity"],
                }
                out.write(json.dumps(record, ensure_ascii=False) + "\n")
                total_violations += 1

            if raw_violations:
                stats["commits_com_violacao"] += 1

            logging.info(
                "%s@%s: %d arquivo(s) mudado(s), %d violacao(oes)",
                commit["repo_full_name"], commit["commit_hash"][:8],
                len(changed_files), len(raw_violations),
            )

    logging.info(
        "RESUMO -- linter: %s | commits lidos: %d | sem clone: %d | sem arquivo mudado: %d | "
        "com violacao: %d | total de violacoes: %d | saida: %s",
        adapter.name, stats["commits_lidos"], stats["pulados_sem_clone"],
        stats["pulados_sem_arquivo_mudado"], stats["commits_com_violacao"],
        total_violations, output_path.resolve(),
    )


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    adapter_cls = ADAPTERS[args.linter]
    try:
        adapter = adapter_cls(args)
    except FileNotFoundError as e:
        logging.error(str(e))
        sys.exit(1)

    run_pipeline(adapter, args)


if __name__ == "__main__":
    main()