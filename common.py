"""
common.py

Funcoes compartilhadas entre os scripts de linter da etapa 3 do pipeline
"Babel" (run_linters_ruff.py, run_linters_checkstyle.py, e os que vierem
depois). Extraido do run_linters.py original quando o Java/checkstyle
entrou no projeto -- ver conversa do dia da etapa 3 do Python.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

# Extensoes de arquivo por linguagem, usadas para filtrar quais arquivos
# de um commit interessam a cada linter (estilo sufixo, ex: ".py", nao
# glob -- diferente do pathspec do git log usado na etapa 2).
LANGUAGE_EXTENSIONS = {
    "Python": [".py"],
    "Java": [".java"],
}


def run_cmd(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    """Roda um comando exigindo codigo de saida 0. Para ferramentas cujo
    exit code nao-zero e esperado (ex: linter que encontrou violacoes),
    NAO use esta funcao -- rode subprocess.run diretamente (ver run_ruff
    com --exit-zero e run_checkstyle, que tratam isso explicitamente).

    encoding="utf-8" + errors="replace" em vez de text=True puro: no
    Windows, text=True usa a codificacao padrao do console (geralmente
    cp1252 em maquinas em portugues), que quebra com caractere nao-ASCII
    na saida do git/java (nome de arquivo acentuado, etc.) e derruba a
    thread interna do subprocess com UnicodeDecodeError."""
    result = subprocess.run(args, cwd=cwd, capture_output=True, encoding="utf-8", errors="replace")
    if result.returncode != 0:
        raise RuntimeError(f"{' '.join(args)} falhou em {cwd}:\n{result.stderr}")
    return result


def checkout_commit(repo_dir: Path, commit_hash: str) -> None:
    run_cmd(["git", "checkout", "--force", "--detach", commit_hash], cwd=repo_dir)


def get_changed_files(repo_dir: Path, commit_hash: str, extensions: list[str]) -> list[str]:
    """Arquivos adicionados/modificados neste commit especifico (exclui removidos),
    restritos as extensoes da linguagem alvo.

    Limitacao conhecida: commits de merge tendem a nao aparecer aqui sem
    parents explicitos, entao sao pulados silenciosamente (contam como
    "0 arquivos mudados"). Para a versao mini isso e aceitavel."""
    result = run_cmd(
        ["git", "diff-tree", "--no-commit-id", "--name-only", "-r",
         "--diff-filter=AM", commit_hash],
        cwd=repo_dir,
    )
    all_files = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    return [f for f in all_files if any(f.endswith(ext) for ext in extensions)]


def _win_long_path(path: Path) -> str:
    """No Windows, contorna o limite classico de 260 caracteres do MAX_PATH
    prefixando o caminho absoluto com \\\\?\\ (extended-length path) -- isso
    faz o Windows ignorar o limite pra chamadas de arquivo. Sem efeito em
    outros SOs (Linux/Mac nao tem esse limite)."""
    if os.name != "nt":
        return str(path)
    resolved = str(path.resolve())
    if resolved.startswith("\\\\?\\"):
        return resolved
    return "\\\\?\\" + resolved


def archive_file(
    repo_dir: Path, dataset_dir: Path, language: str, linter: str,
    repo_full_name: str, branch: str, commit_hash: str, file_rel_path: str,
) -> str:
    """Copia o arquivo flagrado do working tree (checkout atual) pra
    arvore do dataset: Babel/<lang>/<linter>/<repo>/<branch>/<commit>/<path>.

    IMPORTANTE: file_rel_path precisa ser relativo ao repo_dir -- se vier
    absoluto (ex: alguns linters devolvem o path assim na saida deles),
    juntar com pathlib faz o prefixo do dataset_dir ser descartado e
    src/dest colapsam no mesmo arquivo. Relativize antes de chamar isso.

    Duas mitigacoes pro limite de 260 caracteres do Windows (MAX_PATH),
    que estoura facil aqui por causa da profundidade real: dataset_dir +
    linguagem + linter + repo + branch + commit (40 chars em hash cheio)
    + a arvore de pacotes original do projeto (Java em particular tende
    a ser fundo, tipo com/empresa/modulo/sub/Classe.java):
      1. usa so os 12 primeiros caracteres do commit_hash no nome da
         pasta local (o registro em violations.jsonl continua com o
         hash INTEIRO -- isso so afeta onde o arquivo fica salvo em disco,
         12 caracteres de hash ja sao unicos o suficiente pra esse volume
         de commits).
      2. usa o prefixo de extended-length path (\\\\?\\) do Windows nas
         chamadas de mkdir/copy, que ignora o limite de 260 caracteres.
    """
    short_hash = commit_hash[:12]
    src = repo_dir / file_rel_path
    dest = (
        dataset_dir / language / linter / repo_full_name.replace("/", "__")
        / branch / short_hash / file_rel_path
    )
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        os.makedirs(_win_long_path(dest.parent), exist_ok=True)

    if not src.exists():
        return str(dest)
    try:
        shutil.copy2(src, dest)
    except OSError:
        # Fallback pro extended-length path do Windows (MAX_PATH) -- so
        # tenta de novo se a copia direta falhou por causa disso.
        shutil.copy2(_win_long_path(src), _win_long_path(dest))
    return str(dest)