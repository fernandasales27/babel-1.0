"""
select_repositories.py

Etapa 1 do pipeline de mineracao de violacoes de linters (dataset "Babel").

Busca repositorios candidatos no GitHub via API de busca, aplica os
criterios de selecao definidos (sem fork, licenca permissiva, nome sem
padroes de "toy repo", contribuidores minimos, atividade recente) e faz
uma amostragem estratificada por tamanho para gerar a lista de
repositorios a serem minerados.

Uso:
    export GITHUB_TOKEN="ghp_xxx"
    python select_repositories.py --language Python --target-per-bucket 1
    python select_repositories.py --language Java --target-per-bucket 1

Saida:
    selected_repos.jsonl  (um objeto JSON por repositorio selecionado,
    ja no formato da tabela `repositories` do schema do dataset).
    Rodar para linguagens diferentes acumula no mesmo arquivo (modo append).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import random
import re
import time
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Optional

import requests

GITHUB_API = "https://api.github.com"

# ---------------------------------------------------------------------------
# Criterios de selecao (ver plano de mineracao do dataset "Babel")
# ---------------------------------------------------------------------------

MIN_STARS = 100
MIN_CONTRIBUTORS = 3
PUSHED_WITHIN_DAYS = 730  # ~2 anos: garante manutencao ativa

# Licencas permissivas aceitas (campo license.spdx_id retornado pela API)
PERMISSIVE_LICENSES = {"MIT", "Apache-2.0", "BSD-2-Clause", "BSD-3-Clause"}

# Padroes de nome que indicam repositorio "de brinquedo" / didatico,
# nao software real em producao
EXCLUDE_NAME_PATTERNS = [
    re.compile(p, re.IGNORECASE)
    for p in [r"awesome-", r"tutorial", r"example", r"learning-", r"-course", r"cookbook"]
]

# Faixas de tamanho (KB, campo `size` da API do GitHub) para amostragem estratificada
SIZE_BUCKETS = [
    ("small", 0, 5_000),
    ("medium", 5_000, 50_000),
    ("large", 50_000, float("inf")),
]

RESULTS_PER_PAGE = 100
MAX_PAGES = 5  # limite de seguranca (busca do GitHub so cobre ate 1000 resultados)


@dataclass
class CandidateRepo:
    name: str
    owner: str
    full_name: str
    url: str
    language_primary: str
    default_branch: str
    stars: int
    size_kb: int
    license_spdx: str
    pushed_at: str
    size_bucket: str
    contributors_count: Optional[int] = None


def build_session(token: Optional[str]) -> requests.Session:
    session = requests.Session()
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    session.headers.update(headers)
    return session


def _request_with_retry(
    session: requests.Session, url: str, params: Optional[dict] = None, max_retries: int = 3
) -> requests.Response:
    """GET com espera automatica quando o rate limit da API do GitHub e atingido."""
    for _ in range(max_retries):
        response = session.get(url, params=params, timeout=30)
        if response.status_code == 403 and "rate limit" in response.text.lower():
            reset_at = int(response.headers.get("X-RateLimit-Reset", time.time() + 60))
            wait_seconds = max(reset_at - int(time.time()), 1)
            logging.warning("Rate limit atingido. Aguardando %ss...", wait_seconds)
            time.sleep(wait_seconds + 1)
            continue
        response.raise_for_status()
        return response
    raise RuntimeError(f"Falha ao acessar {url} apos {max_retries} tentativas")


def search_candidates(session: requests.Session, language: str) -> list[dict]:
    """Busca repositorios candidatos via GitHub Search API."""
    pushed_after = (datetime.now(timezone.utc) - timedelta(days=PUSHED_WITHIN_DAYS)).strftime("%Y-%m-%d")
    query = f"language:{language} stars:>={MIN_STARS} fork:false pushed:>{pushed_after}"

    items: list[dict] = []
    for page in range(1, MAX_PAGES + 1):
        response = _request_with_retry(
            session,
            f"{GITHUB_API}/search/repositories",
            params={
                "q": query,
                "sort": "stars",
                "order": "desc",
                "per_page": RESULTS_PER_PAGE,
                "page": page,
            },
        )
        payload = response.json()
        batch = payload.get("items", [])
        items.extend(batch)
        logging.info("language=%s page=%d -> %d repositorios", language, page, len(batch))
        if len(batch) < RESULTS_PER_PAGE:
            break
    return items


def passes_name_filter(name: str) -> bool:
    return not any(pattern.search(name) for pattern in EXCLUDE_NAME_PATTERNS)


def passes_license_filter(repo_item: dict) -> bool:
    license_info = repo_item.get("license") or {}
    return license_info.get("spdx_id") in PERMISSIVE_LICENSES


def get_contributors_count(session: requests.Session, full_name: str) -> int:
    """
    Estima o numero de contribuidores usando o header `Link` da paginacao
    (per_page=1 + numero da ultima pagina == contagem total), evitando
    baixar a lista inteira de contribuidores.
    """
    response = _request_with_retry(
        session,
        f"{GITHUB_API}/repos/{full_name}/contributors",
        params={"per_page": 1, "anon": "false"},
    )
    link_header = response.headers.get("Link", "")
    match = re.search(r'page=(\d+)>; rel="last"', link_header)
    if match:
        return int(match.group(1))
    # Sem header Link: so existe 1 pagina (0 ou 1 contribuidor)
    return len(response.json())


def size_bucket_for(size_kb: int) -> str:
    for label, low, high in SIZE_BUCKETS:
        if low <= size_kb < high:
            return label
    return SIZE_BUCKETS[-1][0]


def build_candidate(
    session: requests.Session, repo_item: dict, language: str, fetch_contributors: bool
) -> CandidateRepo:
    contributors_count = None
    if fetch_contributors:
        contributors_count = get_contributors_count(session, repo_item["full_name"])

    return CandidateRepo(
        name=repo_item["name"],
        owner=repo_item["owner"]["login"],
        full_name=repo_item["full_name"],
        url=repo_item["html_url"],
        language_primary=language,
        default_branch=repo_item["default_branch"],
        stars=repo_item["stargazers_count"],
        size_kb=repo_item["size"],
        license_spdx=(repo_item.get("license") or {}).get("spdx_id", ""),
        pushed_at=repo_item["pushed_at"],
        size_bucket=size_bucket_for(repo_item["size"]),
        contributors_count=contributors_count,
    )


def filter_and_enrich(
    session: requests.Session, raw_items: Iterable[dict], language: str, check_contributors: bool
) -> list[CandidateRepo]:
    filtered: list[CandidateRepo] = []
    for item in raw_items:
        if not passes_name_filter(item["name"]):
            continue
        if not passes_license_filter(item):
            continue

        candidate = build_candidate(session, item, language, fetch_contributors=check_contributors)

        if check_contributors and (candidate.contributors_count or 0) < MIN_CONTRIBUTORS:
            continue

        filtered.append(candidate)
    return filtered


def stratified_sample(
    candidates: list[CandidateRepo], target_per_bucket: int, seed: int = 42
) -> list[CandidateRepo]:
    rng = random.Random(seed)
    selected: list[CandidateRepo] = []
    for label, _low, _high in SIZE_BUCKETS:
        bucket_items = [c for c in candidates if c.size_bucket == label]
        rng.shuffle(bucket_items)
        chosen = bucket_items[:target_per_bucket]
        if len(chosen) < target_per_bucket:
            logging.warning(
                "Faixa '%s': so %d candidato(s) disponivel(is) de %d pedido(s)",
                label, len(chosen), target_per_bucket,
            )
        selected.extend(chosen)
    return selected


def main() -> None:
    parser = argparse.ArgumentParser(description="Seleciona repositorios candidatos para o dataset Babel")
    parser.add_argument("--language", required=True, help="Linguagem do GitHub (ex: Python, Java)")
    parser.add_argument("--target-per-bucket", type=int, default=1, help="Quantos repos selecionar por faixa de tamanho")
    parser.add_argument(
        "--skip-contributors-check",
        action="store_true",
        help="Pula a checagem de contribuidores minimos (mais rapido, gasta menos rate limit)",
    )
    parser.add_argument("--output", default="selected_repos.jsonl", help="Arquivo de saida (JSON Lines, modo append)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        logging.warning("GITHUB_TOKEN nao definido: limite de requisicoes muito mais baixo (60/h).")

    session = build_session(token)

    raw_items = search_candidates(session, args.language)
    logging.info("Total de candidatos brutos: %d", len(raw_items))

    candidates = filter_and_enrich(
        session, raw_items, args.language, check_contributors=not args.skip_contributors_check
    )
    logging.info("Candidatos apos filtros (nome/licenca/contribuidores): %d", len(candidates))

    selected = stratified_sample(candidates, args.target_per_bucket)
    logging.info("Repositorios selecionados: %d", len(selected))

    output_path = Path(args.output)
    with output_path.open("a", encoding="utf-8") as f:
        for repo in selected:
            f.write(json.dumps(asdict(repo), ensure_ascii=False) + "\n")

    logging.info("Gravado em %s", output_path.resolve())
    for repo in selected:
        print(f"  [{repo.size_bucket:>6}] {repo.full_name}  (stars={repo.stars}, license={repo.license_spdx})")


if __name__ == "__main__":
    main()