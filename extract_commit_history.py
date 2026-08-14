"""
extract_commit_history.py

Etapa 2 do pipeline de mineracao de violacoes de linters (dataset "Babel").

Le a lista de repositorios selecionados (saida da etapa 1) e, para cada
um, faz um clone parcial (partial clone) local e extrai o historico de
commits da branch principal que tocaram arquivos da linguagem alvo.

Nao faz checkout de working tree aqui -- isso fica pra etapa 3, quando
o linter de fato precisa da arvore de arquivos/config no disco pra
rodar. Aqui so enumeramos QUAIS commits sao candidatos a mineracao.

Uso:
    python extract_commit_history.py \
        --input selected_repos.jsonl \
        --repos-dir ./repos_cache \
        --max-commits-per-repo 50 \
        --output commits.jsonl
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import stat
import subprocess
from pathlib import Path

LANGUAGE_EXTENSIONS = {
    "Python": ["*.py"],
    "Java": ["*.java"],
    "JavaScript": ["*.js", "*.jsx"],
    "C": ["*.c", "*.h"],
    "C++": ["*.cpp", "*.hpp", "*.cc", "*.cxx"],
}


def run_git(args: list[str], cwd: Path) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} falhou em {cwd}:\n{result.stderr}")
    return result.stdout


def _force_remove_readonly(func, path, exc_info):
    """Callback para shutil.rmtree: no Windows, arquivos dentro de .git
    costumam ficar marcados como somente-leitura e o rmtree falha sem isto."""
    os.chmod(path, stat.S_IWRITE)
    func(path)


def is_valid_git_repo(path: Path) -> bool:
    return (path / ".git").exists()


def clone_repo(url: str, dest: Path) -> None:
    if dest.exists():
        if is_valid_git_repo(dest):
            logging.info("Ja clonado, atualizando: %s", dest)
            run_git(["fetch", "origin"], cwd=dest)
            return
        # Pasta existe mas nao e um clone git valido -- sobra de uma
        # tentativa anterior interrompida (Ctrl+C, erro de rede, etc).
        # Remove e clona do zero em vez de falhar.
        logging.warning("Pasta incompleta/invalida encontrada, removendo antes de reclonar: %s", dest)
        shutil.rmtree(dest, onerror=_force_remove_readonly)

    dest.parent.mkdir(parents=True, exist_ok=True)
    logging.info("Clonando (partial clone) %s -> %s", url, dest)
    # --filter=blob:none: baixa toda a arvore de commits/metadados do
    # historico completo, mas adia o download do CONTEUDO dos arquivos
    # (blobs) ate serem de fato necessarios -- crucial pra repo grande.
    # --no-checkout: nao materializa a working tree agora; isso
    # acontece sob demanda na etapa 3, so para os commits selecionados.
    run_git(
        ["clone", "--filter=blob:none", "--no-checkout", url, str(dest)],
        cwd=dest.parent,
    )


def relevant_commits(
    repo_dir: Path, default_branch: str, extensions: list[str], max_commits: int
) -> list[dict]:
    args = [
        "log",
        f"origin/{default_branch}",
        f"--max-count={max_commits}",
        "--pretty=format:%H|%cI",
        "--",
        *extensions,
    ]
    output = run_git(args, cwd=repo_dir)
    commits = []
    for line in output.splitlines():
        if not line.strip():
            continue
        commit_hash, commit_date = line.split("|", 1)
        commits.append({"commit_hash": commit_hash, "commit_date": commit_date})
    return commits


def main() -> None:
    parser = argparse.ArgumentParser(description="Extrai historico de commits relevantes por repositorio")
    parser.add_argument("--input", default="selected_repos.jsonl", help="Saida da etapa 1 (selecao de repos)")
    parser.add_argument("--repos-dir", default="repos_cache", help="Onde ficam os clones locais")
    parser.add_argument(
        "--max-commits-per-repo",
        type=int,
        default=50,
        help="Limite de commits relevantes por repo (versao mini)",
    )
    parser.add_argument("--output", default="commits.jsonl", help="Arquivo de saida (JSON Lines, modo append)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    repos_dir = Path(args.repos_dir)
    output_path = Path(args.output)

    with open(args.input, encoding="utf-8") as f, output_path.open("a", encoding="utf-8") as out:
        for line in f:
            repo = json.loads(line)
            extensions = LANGUAGE_EXTENSIONS.get(repo["language_primary"])
            if not extensions:
                logging.warning(
                    "Linguagem sem extensoes mapeadas: %s (repo %s)",
                    repo["language_primary"], repo["full_name"],
                )
                continue

            repo_dir = repos_dir / repo["full_name"].replace("/", "__")
            clone_repo(repo["url"], repo_dir)

            commits = relevant_commits(repo_dir, repo["default_branch"], extensions, args.max_commits_per_repo)
            logging.info("%s: %d commits relevantes encontrados", repo["full_name"], len(commits))

            for commit in commits:
                out.write(json.dumps({
                    "repo_full_name": repo["full_name"],
                    "owner": repo["owner"],
                    "name": repo["name"],
                    "branch": repo["default_branch"],
                    "commit_hash": commit["commit_hash"],
                    "commit_date": commit["commit_date"],
                }, ensure_ascii=False) + "\n")

    logging.info("Gravado em %s", output_path.resolve())


if __name__ == "__main__":
    main()