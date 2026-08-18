"""
linter_adapters.py

Cada linter suportado vira uma classe "adapter" com uma interface comum,
usada pelo run_linters.py generico. Pra adicionar um linter novo (pylint,
flake8, eslint, biome, pmd, spotbugs...):
  1. cria uma classe aqui implementando o contrato abaixo
  2. registra ela no dict ADAPTERS no final do arquivo
  3. nao precisa tocar em run_linters.py nem em common.py

Contrato que toda classe adapter precisa seguir:
  - atributos de classe: name (str), language (str, uma chave de
    common.LANGUAGE_EXTENSIONS)
  - add_cli_args(parser): classmethod, adiciona flags exclusivas desse
    linter ao subparser (ex: --checkstyle-jar)
  - __init__(self, args): recebe o namespace ja parseado do argparse
  - get_version(self) -> str
  - has_own_config(self, repo_dir: Path) -> bool
    checagem LOCAL (repo ja clonado), usada na etapa 3 por commit.
  - is_adopted_remote(cls, session, owner, repo, branch) -> bool
    classmethod, checagem REMOTA via API do GitHub (sem clonar), usada
    na etapa 1 pra pre-filtrar candidatos que nunca adotaram o linter.
    Mesma logica de deteccao de has_own_config, so que via API.
  - run(self, repo_dir: Path, files: list[str]) -> list[dict]
    cada dict ja normalizado, com estas chaves:
    file_path (RELATIVO ao repo_dir, use "/" como separador),
    line, column, rule_id, message, severity
"""

from __future__ import annotations

import base64
import json
import logging
import re
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Optional

import requests

from common import run_cmd

GITHUB_API = "https://api.github.com"


def _github_file_exists(session: requests.Session, owner: str, repo: str, path: str, branch: str) -> bool:
    """Checa via API (sem clonar) se um arquivo existe naquele caminho, no
    HEAD da branch informada. 404 = nao existe; 200 = existe."""
    response = session.get(f"{GITHUB_API}/repos/{owner}/{repo}/contents/{path}", params={"ref": branch})
    return response.status_code == 200


def _github_file_content(session: requests.Session, owner: str, repo: str, path: str, branch: str) -> Optional[str]:
    """Baixa o conteudo (decodificado) de um arquivo via API. None se nao existir."""
    response = session.get(f"{GITHUB_API}/repos/{owner}/{repo}/contents/{path}", params={"ref": branch})
    if response.status_code != 200:
        return None
    data = response.json()
    if data.get("encoding") != "base64":
        return None
    try:
        return base64.b64decode(data["content"]).decode("utf-8", errors="ignore")
    except (ValueError, KeyError):
        return None


class RuffAdapter:
    name = "ruff"
    language = "Python"

    RUFF_CONFIG_FILENAMES = ["ruff.toml", ".ruff.toml"]

    @classmethod
    def add_cli_args(cls, parser):
        parser.add_argument("--ruff-bin", default="ruff", help="Caminho/nome do executavel ruff")

    def __init__(self, args):
        self.ruff_bin = args.ruff_bin

    def get_version(self) -> str:
        result = subprocess.run(
            [self.ruff_bin, "--version"], capture_output=True, encoding="utf-8", errors="replace",
        )
        return result.stdout.strip() or "unknown"

    def has_own_config(self, repo_dir: Path) -> bool:
        for fname in self.RUFF_CONFIG_FILENAMES:
            if (repo_dir / fname).exists():
                return True
        pyproject = repo_dir / "pyproject.toml"
        if pyproject.exists():
            try:
                if "[tool.ruff" in pyproject.read_text(encoding="utf-8", errors="ignore"):
                    return True
            except OSError:
                pass
        return False

    @classmethod
    def is_adopted_remote(cls, session: requests.Session, owner: str, repo: str, branch: str) -> bool:
        """Mesma checagem de has_own_config, mas via API do GitHub, sem
        precisar clonar -- usado na etapa 1 pra pre-filtrar candidatos que
        nunca adotaram o ruff, antes de gastar clone/checkout com eles."""
        for fname in cls.RUFF_CONFIG_FILENAMES:
            if _github_file_exists(session, owner, repo, fname, branch):
                return True
        content = _github_file_content(session, owner, repo, "pyproject.toml", branch)
        return content is not None and "[tool.ruff" in content

    def run(self, repo_dir: Path, files: list[str]) -> list[dict]:
        if not files:
            return []
        # --exit-zero: garante codigo 0 mesmo com violacoes encontradas
        # (por padrao o ruff sai com 1 nesse caso).
        result = run_cmd(
            [self.ruff_bin, "check", "--output-format=json", "--exit-zero", *files],
            cwd=repo_dir,
        )
        if not result.stdout.strip():
            return []
        try:
            raw_list = json.loads(result.stdout)
        except json.JSONDecodeError:
            logging.error("Nao consegui parsear saida JSON do ruff em %s", repo_dir)
            return []
        return [self._normalize(raw, repo_dir) for raw in raw_list]

    def _normalize(self, raw: dict, repo_dir: Path) -> dict:
        # O ruff devolve `filename` como caminho ABSOLUTO -- reconvertemos
        # pra relativo ao repo (ver historico do bug do archive_file).
        location = raw.get("location") or {}
        filename_raw = raw.get("filename")
        file_path = None
        if filename_raw:
            try:
                file_path = str(Path(filename_raw).resolve().relative_to(repo_dir.resolve()))
            except ValueError:
                file_path = filename_raw
            file_path = file_path.replace("\\", "/")
        return {
            "file_path": file_path,
            "rule_id": raw.get("code") or raw.get("rule"),
            "line": location.get("row") or raw.get("row"),
            "column": location.get("column") or raw.get("column"),
            "message": raw.get("message"),
            "severity": raw.get("severity", "warning"),
        }


class CheckstyleAdapter:
    name = "checkstyle"
    language = "Java"

    OWN_CONFIG_CANDIDATES = [
        "checkstyle.xml",
        ".checkstyle.xml",
        "config/checkstyle/checkstyle.xml",
        "config/checkstyle/checkstyle_checks.xml",
        "checkstyle/checkstyle.xml",
    ]
    # Ruleset embutido no jar quando o repo nao tem config propria.
    # Alternativa: "/google_checks.xml" (tambem embutido no jar).
    DEFAULT_RULESET = "/sun_checks.xml"
    REPORT_FILENAME = "_checkstyle_report_tmp.xml"

    @classmethod
    def add_cli_args(cls, parser):
        parser.add_argument("--checkstyle-jar", required=True, help="Caminho para checkstyle-X.X.X-all.jar")
        parser.add_argument(
            "--checkstyle-version", default=None,
            help="Sobrescreve a deteccao automatica da versao (a partir do nome do jar)",
        )

    def __init__(self, args):
        self.jar_path = Path(args.checkstyle_jar)
        if not self.jar_path.exists():
            raise FileNotFoundError(
                f"Jar do checkstyle nao encontrado: {self.jar_path.resolve()} -- baixe em "
                "https://github.com/checkstyle/checkstyle/releases/latest"
            )
        self._version_override = args.checkstyle_version

    def get_version(self) -> str:
        if self._version_override:
            return self._version_override
        # Releases oficiais seguem o padrao checkstyle-X.Y.Z-all.jar. Se
        # o jar foi renomeado, use --checkstyle-version pra nao perder
        # essa informacao (importante pra reprodutibilidade).
        match = re.search(r"checkstyle-([\d.]+)-all\.jar", self.jar_path.name, re.IGNORECASE)
        return f"checkstyle {match.group(1)}" if match else "unknown"

    def has_own_config(self, repo_dir: Path) -> bool:
        return self._find_own_config(repo_dir) is not None

    def _find_own_config(self, repo_dir: Path) -> Optional[Path]:
        for rel in self.OWN_CONFIG_CANDIDATES:
            candidate = repo_dir / rel
            if candidate.exists():
                return candidate
        return None

    @classmethod
    def is_adopted_remote(cls, session: requests.Session, owner: str, repo: str, branch: str) -> bool:
        """Mesma checagem de has_own_config, mas via API do GitHub, sem
        precisar clonar -- usado na etapa 1 pra pre-filtrar candidatos que
        nunca adotaram o checkstyle, antes de gastar clone/checkout."""
        return any(
            _github_file_exists(session, owner, repo, path, branch)
            for path in cls.OWN_CONFIG_CANDIDATES
        )

    def run(self, repo_dir: Path, files: list[str]) -> list[dict]:
        if not files:
            return []
        own_config = self._find_own_config(repo_dir)
        config = str(own_config) if own_config else self.DEFAULT_RULESET

        report_path = repo_dir / self.REPORT_FILENAME
        args = ["java", "-jar", str(self.jar_path), "-c", config, "-f", "xml", "-o", str(report_path), *files]
        # Checkstyle sai com codigo != 0 quando ha violacoes de severidade
        # "error" (comportamento padrao) -- nao e falha de execucao, entao
        # nao exigimos codigo 0 aqui. So tratamos como erro real se o
        # relatorio nem foi gerado (crash de verdade).
        result = subprocess.run(args, cwd=repo_dir, capture_output=True, encoding="utf-8", errors="replace")
        if not report_path.exists():
            logging.error(
                "Checkstyle nao gerou relatorio em %s (returncode=%s)\nstderr: %s",
                repo_dir, result.returncode, result.stderr[:500],
            )
            return []

        violations = self._parse_xml(report_path, repo_dir)
        report_path.unlink(missing_ok=True)
        return violations

    def _parse_xml(self, report_path: Path, repo_dir: Path) -> list[dict]:
        try:
            root = ET.parse(report_path).getroot()
        except ET.ParseError:
            logging.error("Relatorio XML do checkstyle malformado: %s", report_path)
            return []

        violations = []
        for file_elem in root.findall("file"):
            filename_raw = file_elem.get("name")
            file_path = filename_raw
            if filename_raw:
                try:
                    file_path = str(Path(filename_raw).resolve().relative_to(repo_dir.resolve()))
                    file_path = file_path.replace("\\", "/")
                except ValueError:
                    pass

            for error_elem in file_elem.findall("error"):
                line_raw = error_elem.get("line")
                column_raw = error_elem.get("column")
                violations.append({
                    "file_path": file_path,
                    "line": int(line_raw) if line_raw else None,
                    "column": int(column_raw) if column_raw else None,
                    "rule_id": error_elem.get("source"),
                    "message": error_elem.get("message"),
                    "severity": error_elem.get("severity", "error"),
                })
        return violations


# Registro de linters suportados. Adicione a classe nova aqui quando
# implementar o proximo -- o run_linters.py descobre o subcomando sozinho.
ADAPTERS = {
    RuffAdapter.name: RuffAdapter,
    CheckstyleAdapter.name: CheckstyleAdapter,
}