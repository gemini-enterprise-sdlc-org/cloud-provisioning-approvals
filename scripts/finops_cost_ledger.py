# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Deterministic FinOps Cost Forecast, Pro-Rata Mid-Month + DMV Ledger & PR Approval Directive Parser.

Pure Python standard-library module designed to run identically inside both:
  1. `governed-agentic-software-factory` (ADK agent tools & Approval PR generation)
  2. `cloud-provisioning-approvals/scripts/` (GitHub Actions validation, provisioning & hourly FinOps reaper)

Key guarantees:
  - Always calculates daily (`R$/dia`) and monthly (`R$/mês`) cost forecasts for BOTH the proposed
    workload AND every active workload in `active-leases/*.json`, breaking down dedicated vs. shared
    infrastructure (Cloud SQL PGSQL/MySQL/SQL Server, Memorystore Redis/Valkey, Shared GCLB).
  - Fair time-windowed pro-rata accrual (`accrue_pro_rata_slice`): a workload joining mid-month
    (e.g., day 20) NEVER pays retroactively for days 1..19; each slice divides shared server cost
    exclusively among slugs active during that slice, weighted by live DMV/catalog usage metrics
    (`pg_stat_database` + `pg_database_size`, MySQL `performance_schema`, SQL Server
    `sys.dm_exec_query_stats` + `sys.master_files`, Redis/Valkey `INFO keyspace` + `MEMORY USAGE`),
    with equal active-time pro-rata fallback when idle or unreachable.
  - Parses GitHub PR human approval comments/reviews for `LGTM` + explicit TTL (`ttl=7d`, `ttl=4h`,
    `ttl=indefinido` / `ttl=none`) and optional `budget=<valor>`.
"""

from __future__ import annotations

import datetime
import os
import re
from typing import Any

HOURS_PER_DAY = 24.0
DAYS_PER_MONTH = 30.0
HOURS_PER_MONTH = HOURS_PER_DAY * DAYS_PER_MONTH  # 720h standard cloud billing month

# Conservative São Paulo (`southamerica-east1`) reference unit rates in BRL/month (720h).
# Includes ~R$ 5.80/USD FX buffer so forecasts never under-estimate Sandbox FinOps exposure.
FX_USD_TO_BRL = float(os.environ.get("SDLC_FX_USD_TO_BRL", "5.80") or 5.80)

# Shared singleton server monthly baseline costs in USD (southamerica-east1 list estimates):
_SHARED_SQL_MONTHLY_USD: dict[str, dict[str, float]] = {
    "postgresql": {
        "db-custom-2-7680": 118.0,
        "db-custom-4-15360": 236.0,
        "db-custom-8-30720": 472.0,
    },
    "mysql": {
        "db-custom-2-7680": 118.0,
        "db-custom-4-15360": 236.0,
        "db-custom-8-30720": 472.0,
    },
    "sqlserver": {
        # Express edition carries zero SQL Server license surcharge; compute/RAM + SSD only
        "db-custom-2-7680": 135.0,
        "db-custom-4-15360": 270.0,
        "db-custom-8-30720": 540.0,
    },
}
_SHARED_REDIS_VALKEY_MONTHLY_USD = 78.0  # Memorystore Redis/Valkey 2 GB Basic M1 (southamerica-east1)
_SHARED_GCLB_MONTHLY_USD = 24.0  # 2 forwarding rules + static IP + cert map + fallback GCS

# Dedicated per-workload monthly baseline estimates in USD (scale-to-zero sandbox profile):
_DEDICATED_API_CLOUD_RUN_MONTHLY_USD = 6.50
_DEDICATED_BFF_CLOUD_RUN_MONTHLY_USD = 5.50
_DEDICATED_SPA_GCS_CDN_MONTHLY_USD = 1.50
_DEDICATED_PUBSUB_OBS_MONTHLY_USD = 1.00
_DEDICATED_FUNCTIONS_MONTHLY_USD = 2.00

_INDEFINITE_TTL_TOKENS: frozenset[str] = frozenset(
    {
        "indefinido",
        "indefinite",
        "none",
        "sem-ttl",
        "sem_ttl",
        "unlimited",
        "infinito",
        "no-ttl",
        "no_ttl",
        "0",
    }
)
_FINITE_TTL_RE = re.compile(
    r"^\s*(\d+)\s*(m|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days)\s*$",
    re.IGNORECASE,
)
_LGTM_RE = re.compile(r"(?<![A-Za-z0-9_])LGTM(?![A-Za-z0-9_])", re.IGNORECASE)
_TTL_DIRECTIVE_RE = re.compile(
    r"(?<![A-Za-z0-9_])ttl\s*[:=]\s*([A-Za-z0-9_-]+)",
    re.IGNORECASE,
)
_TTL_PHRASE_INDEF_RE = re.compile(
    r"(?:sem\s+ttl|ttl\s+indefinid[oa]|no\s+ttl|without\s+ttl)",
    re.IGNORECASE,
)
_BUDGET_DIRECTIVE_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:budget|orcamento|orçamento)\s*[:=]\s*(?:R\$\s*)?([A-Za-z0-9_.,-]+)",
    re.IGNORECASE,
)


def _round2(val: float) -> float:
    return round(float(val), 2)


def _round4(val: float) -> float:
    return round(float(val), 4)


def normalize_ttl_value(raw_ttl: str | None) -> tuple[str, str, int]:
    """Normalizes any TTL token into `(ttl_mode, normalized_label, ttl_minutes)`.

    Modes:
      - `"pending_approver"`: caller omitted TTL (`""` / `"pending_approver"` / `"auto"`).
      - `"indefinite"`: explicit indefinite / no-TTL approval (`ttl_minutes = 0`).
      - `"finite"`: explicit finite duration (`5m` .. `90d`).
    """
    cleaned = (raw_ttl or "").strip().lower()
    if cleaned in {"", "pending_approver", "pending", "auto", "tbd", "definir_no_pr"}:
        return "pending_approver", "pending_approver", 0
    if cleaned in _INDEFINITE_TTL_TOKENS:
        return "indefinite", "indefinido", 0

    m = _FINITE_TTL_RE.fullmatch(cleaned)
    if not m:
        raise ValueError(
            f"Formato de TTL inválido ('{raw_ttl}'). Use minutos ('30m'), horas ('4h'), dias ('7d') ou 'indefinido'."
        )
    amount = int(m.group(1))
    unit = m.group(2).lower()
    if unit.startswith("m"):
        minutes, norm = amount, f"{amount}m"
    elif unit.startswith("h"):
        minutes, norm = amount * 60, f"{amount}h"
    else:
        minutes, norm = amount * 1440, f"{amount}d"

    if minutes < 5 or minutes > 90 * 1440:
        raise ValueError(
            f"TTL '{norm}' ({minutes} min) fora do intervalo permitido [5m .. 90d] (ou use 'indefinido')."
        )
    return "finite", norm, minutes


def parse_pr_approval_directives(
    events: list[dict[str, Any]],
    *,
    authorized_approvers: set[str] | None = None,
) -> dict[str, Any]:
    """Parses GitHub PR comments & reviews for human `LGTM` + explicit TTL (finite or `indefinido`) + optional budget.

    Each item in `events` should look like:
      `{"author": "alice", "body": "LGTM ttl=7d budget=200", "state": "APPROVED"|"COMMENTED", "is_bot": False, "url": "..."}`
    Latest matching LGTM comment/review overrides earlier ones.
    """
    auth_lower = {a.strip().lower() for a in (authorized_approvers or set()) if a.strip()}
    has_lgtm = False
    lgtm_author = ""
    lgtm_url = ""
    best_match: dict[str, Any] | None = None
    parse_errors: list[str] = []

    for item in events or []:
        if not isinstance(item, dict):
            continue
        author = str(item.get("author") or "").strip()
        if not author:
            continue
        if bool(item.get("is_bot")) or author.lower().endswith("[bot]") or author.lower() == "github-actions":
            continue
        if auth_lower and author.lower() not in auth_lower:
            continue
        body = str(item.get("body") or "")
        if not _LGTM_RE.search(body):
            continue

        has_lgtm = True
        lgtm_author = author
        lgtm_url = str(item.get("url") or "")

        ttl_token = ""
        m_ttl = _TTL_DIRECTIVE_RE.search(body)
        if m_ttl:
            ttl_token = m_ttl.group(1).strip()
        elif _TTL_PHRASE_INDEF_RE.search(body):
            ttl_token = "indefinido"

        if not ttl_token:
            continue

        try:
            ttl_mode, ttl_norm, ttl_minutes = normalize_ttl_value(ttl_token)
        except ValueError as exc:
            parse_errors.append(f"{author}: {exc}")
            continue
        if ttl_mode not in {"finite", "indefinite"}:
            continue

        budget_override: float | None = None
        budget_explicit_none = False
        m_budget = _BUDGET_DIRECTIVE_RE.search(body)
        if m_budget:
            raw_b = m_budget.group(1).strip().lower()
            if raw_b in {"none", "sem-teto", "sem_teto", "indefinido", "unlimited", "0"}:
                budget_override = 0.0
                budget_explicit_none = True
            else:
                try:
                    num_b = float(raw_b.replace(",", "."))
                    if num_b > 0:
                        budget_override = _round2(num_b)
                except ValueError:
                    parse_errors.append(f"{author}: budget inválido ('{raw_b}')")

        best_match = {
            "approved": True,
            "has_lgtm": True,
            "has_ttl_directive": True,
            "ttl_mode": ttl_mode,
            "ttl": ttl_norm,
            "ttl_minutes": ttl_minutes,
            "budget_override_brl": budget_override,
            "budget_explicit_none": budget_explicit_none,
            "approver": author,
            "comment_url": lgtm_url,
            "parse_errors": parse_errors,
            "blocking_reason": "",
        }

    if best_match is not None:
        return best_match

    if not has_lgtm:
        reason = (
            "Aguardando aprovação humana na PR: comente `LGTM ttl=7d` (ou `LGTM ttl=4h`) para prazo definido, "
            "ou `LGTM ttl=indefinido` para aprovar sem expiração por TTL (opcional: `budget=200`)."
        )
    else:
        reason = (
            f"Detectado `LGTM` de @{lgtm_author}, mas falta a definição explícita de TTL na PR. "
            "Comente `LGTM ttl=7d` (prazo finito) ou `LGTM ttl=indefinido` (sem expiração por TTL) para liberar o deploy."
        )
    return {
        "approved": False,
        "has_lgtm": has_lgtm,
        "has_ttl_directive": False,
        "ttl_mode": "missing",
        "ttl": "pending_approver",
        "ttl_minutes": 0,
        "budget_override_brl": None,
        "budget_explicit_none": False,
        "approver": lgtm_author,
        "comment_url": lgtm_url,
        "parse_errors": parse_errors,
        "blocking_reason": reason,
    }


def shared_engine_monthly_brl(
    engine_key: str,
    *,
    sql_tier: str = "db-custom-2-7680",
    fx_rate: float = FX_USD_TO_BRL,
) -> float:
    """Returns estimated monthly cost (BRL, 720h) of a shared singleton backing resource."""
    key = (engine_key or "").strip().lower()
    if key in _SHARED_SQL_MONTHLY_USD:
        tier_map = _SHARED_SQL_MONTHLY_USD[key]
        usd = tier_map.get(sql_tier, tier_map["db-custom-2-7680"])
        return _round2(usd * fx_rate)
    if key in {"redis", "valkey", "memorystore"}:
        return _round2(_SHARED_REDIS_VALKEY_MONTHLY_USD * fx_rate)
    if key == "gclb":
        return _round2(_SHARED_GCLB_MONTHLY_USD * fx_rate)
    return 0.0


def dedicated_workload_monthly_brl(
    *,
    has_api: bool = True,
    has_separate_bff: bool = False,
    has_frontend: bool = True,
    enable_cloud_functions: bool = False,
    fx_rate: float = FX_USD_TO_BRL,
) -> float:
    """Returns estimated monthly dedicated cost (BRL) for a single sandbox workload."""
    usd = _DEDICATED_PUBSUB_OBS_MONTHLY_USD
    if has_frontend:
        usd += _DEDICATED_SPA_GCS_CDN_MONTHLY_USD
    if has_api:
        usd += _DEDICATED_API_CLOUD_RUN_MONTHLY_USD
    if has_separate_bff:
        usd += _DEDICATED_BFF_CLOUD_RUN_MONTHLY_USD
    if enable_cloud_functions:
        usd += _DEDICATED_FUNCTIONS_MONTHLY_USD
    return _round2(usd * fx_rate)


def compute_weighted_shares(
    active_slugs: list[str],
    engine_dmv_metrics: dict[str, dict[str, float]] | None = None,
) -> dict[str, float]:
    """Computes normalized cost-split weights (sum=1.0) across active slugs using DMV/catalog metrics or equal fallback.

    Supported per-slug DMV metric keys:
      - Compute/activity: `activity_score`, `cpu_ms`, `worker_time_ms`, `xact_total`, `io_wait_ms`, `keys`
      - Storage/memory: `storage_bytes`, `memory_bytes`, `db_size_bytes`
    Formula when DMV metrics exist: `0.70 * compute_share + 0.30 * storage_share` (or 100% of whichever is non-zero).
    Fallback when idle/unavailable: equal `1.0 / len(active_slugs)`.
    """
    unique_slugs = list(dict.fromkeys(s.strip() for s in active_slugs if s and s.strip()))
    if not unique_slugs:
        return {}
    if len(unique_slugs) == 1:
        return {unique_slugs[0]: 1.0}

    metrics = engine_dmv_metrics if isinstance(engine_dmv_metrics, dict) else {}
    compute_raw: dict[str, float] = {}
    storage_raw: dict[str, float] = {}

    for slug in unique_slugs:
        m = metrics.get(slug) if isinstance(metrics.get(slug), dict) else {}
        c_val = float(
            m.get("activity_score")
            or m.get("cpu_ms")
            or m.get("worker_time_ms")
            or m.get("xact_total")
            or m.get("io_wait_ms")
            or m.get("keys")
            or 0.0
        )
        s_val = float(
            m.get("storage_bytes")
            or m.get("db_size_bytes")
            or m.get("memory_bytes")
            or 0.0
        )
        compute_raw[slug] = max(0.0, c_val)
        storage_raw[slug] = max(0.0, s_val)

    c_total = sum(compute_raw.values())
    s_total = sum(storage_raw.values())

    if c_total <= 0.0 and s_total <= 0.0:
        eq = 1.0 / len(unique_slugs)
        return {slug: eq for slug in unique_slugs}

    weights: dict[str, float] = {}
    for slug in unique_slugs:
        if c_total > 0.0 and s_total > 0.0:
            w = 0.70 * (compute_raw[slug] / c_total) + 0.30 * (storage_raw[slug] / s_total)
        elif c_total > 0.0:
            w = compute_raw[slug] / c_total
        else:
            w = storage_raw[slug] / s_total
        weights[slug] = w

    # Ensure strictly positive minimum floor (5% of equal share) so an active provisioned DB never gets 0% of fixed server reservation
    floor_w = 0.05 / len(unique_slugs)
    adjusted = {s: max(weights[s], floor_w) for s in unique_slugs}
    total_w = sum(adjusted.values())
    return {s: adjusted[s] / total_w for s in unique_slugs}


def _normalize_lease_for_cost(item: dict[str, Any]) -> dict[str, Any]:
    slug = str(item.get("workload_slug") or item.get("slug") or "").strip()
    db_type = str(item.get("database_type") or "none").strip().lower()
    if db_type in {"pg", "pgsql", "postgres"}:
        db_type = "postgresql"
    elif db_type in {"mssql", "sql-server", "sql_server"}:
        db_type = "sqlserver"
    elif db_type not in {"postgresql", "mysql", "sqlserver", "none"}:
        db_type = "none"
    return {
        "workload_slug": slug,
        "status": str(item.get("status") or "ACTIVE").strip().upper(),
        "database_type": db_type,
        "enable_redis": bool(item.get("enable_redis") or item.get("shared_redis_instance")),
        "has_api": bool(item.get("has_api", True)),
        "has_separate_bff": bool(item.get("has_separate_bff") or item.get("bff_url")),
        "has_frontend": bool(item.get("has_frontend", True)),
        "enable_cloud_functions": bool(item.get("enable_cloud_functions", False)),
        "sql_tier": str(item.get("sql_tier") or "db-custom-2-7680"),
        "budget_brl": float(item.get("budget_brl") or 0.0),
        "accrued_cost_brl": float(
            item.get("accrued_cost_brl")
            if item.get("accrued_cost_brl") is not None
            else (item.get("simulated_spend_brl") or 0.0)
        ),
        "ttl": str(item.get("ttl") or "pending_approver"),
        "ttl_mode": str(item.get("ttl_mode") or ""),
        "deployed_at_epoch": int(item.get("deployed_at_epoch") or 0),
    }


def estimate_workload_and_portfolio_costs(
    *,
    proposed_workload: dict[str, Any] | None = None,
    active_leases: list[dict[str, Any]] | None = None,
    dmv_metrics_by_engine: dict[str, dict[str, dict[str, float]]] | None = None,
    fx_rate: float = FX_USD_TO_BRL,
) -> dict[str, Any]:
    """Estimates daily (`R$/dia`) and monthly (`R$/mês`) costs for ALL active leases + the proposed workload.

    Accounts for shared Cloud SQL (PostgreSQL/MySQL/SQL Server), Memorystore Redis/Valkey, and Shared GCLB
    split proportionally across slugs sharing each resource.
    """
    dmv = dmv_metrics_by_engine if isinstance(dmv_metrics_by_engine, dict) else {}
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()

    for raw in active_leases or []:
        if not isinstance(raw, dict):
            continue
        norm = _normalize_lease_for_cost(raw)
        if not norm["workload_slug"] or norm["status"] != "ACTIVE":
            continue
        norm["is_proposed"] = False
        entries.append(norm)
        seen.add(norm["workload_slug"])

    proposed_slug = ""
    if isinstance(proposed_workload, dict):
        norm_p = _normalize_lease_for_cost(proposed_workload)
        proposed_slug = norm_p["workload_slug"]
        if proposed_slug:
            norm_p["is_proposed"] = True
            if proposed_slug in seen:
                entries = [e for e in entries if e["workload_slug"] != proposed_slug]
            entries.append(norm_p)

    # Group slugs by shared resource
    gclb_slugs = [e["workload_slug"] for e in entries]
    redis_slugs = [e["workload_slug"] for e in entries if e["enable_redis"]]
    sql_by_engine: dict[str, list[str]] = {"postgresql": [], "mysql": [], "sqlserver": []}
    sql_tier_by_engine: dict[str, str] = {}
    for e in entries:
        db = e["database_type"]
        if db in sql_by_engine:
            sql_by_engine[db].append(e["workload_slug"])
            sql_tier_by_engine.setdefault(db, e["sql_tier"])

    # Compute pool costs & per-slug shares
    shared_pools: dict[str, dict[str, Any]] = {}
    slug_shared_monthly: dict[str, dict[str, float]] = {e["workload_slug"]: {} for e in entries}
    slug_share_pct: dict[str, dict[str, float]] = {e["workload_slug"]: {} for e in entries}

    if gclb_slugs:
        pool_m = shared_engine_monthly_brl("gclb", fx_rate=fx_rate)
        shares = compute_weighted_shares(gclb_slugs, dmv.get("gclb"))
        shared_pools["gclb"] = {
            "resource": "sdlc-shared-gclb",
            "active_slugs": len(gclb_slugs),
            "monthly_brl": pool_m,
            "daily_brl": _round2(pool_m / DAYS_PER_MONTH),
        }
        for s, w in shares.items():
            slug_shared_monthly[s]["gclb"] = _round2(pool_m * w)
            slug_share_pct[s]["gclb"] = _round2(w * 100.0)

    if redis_slugs:
        pool_m = shared_engine_monthly_brl("redis", fx_rate=fx_rate)
        shares = compute_weighted_shares(redis_slugs, dmv.get("redis"))
        shared_pools["redis"] = {
            "resource": "sdlc-shared-redis",
            "active_slugs": len(redis_slugs),
            "monthly_brl": pool_m,
            "daily_brl": _round2(pool_m / DAYS_PER_MONTH),
        }
        for s, w in shares.items():
            slug_shared_monthly[s]["redis"] = _round2(pool_m * w)
            slug_share_pct[s]["redis"] = _round2(w * 100.0)

    for eng, eng_slugs in sql_by_engine.items():
        if not eng_slugs:
            continue
        tier = sql_tier_by_engine.get(eng, "db-custom-2-7680")
        pool_m = shared_engine_monthly_brl(eng, sql_tier=tier, fx_rate=fx_rate)
        shares = compute_weighted_shares(eng_slugs, dmv.get(eng))
        shared_pools[eng] = {
            "resource": f"sdlc-shared-{'pgsql' if eng == 'postgresql' else eng}",
            "tier": tier,
            "active_slugs": len(eng_slugs),
            "monthly_brl": pool_m,
            "daily_brl": _round2(pool_m / DAYS_PER_MONTH),
        }
        for s, w in shares.items():
            slug_shared_monthly[s][eng] = _round2(pool_m * w)
            slug_share_pct[s][eng] = _round2(w * 100.0)

    portfolio_rows: list[dict[str, Any]] = []
    proposed_summary: dict[str, Any] = {}
    total_portfolio_monthly = 0.0

    for e in entries:
        s = e["workload_slug"]
        ded_m = dedicated_workload_monthly_brl(
            has_api=e["has_api"],
            has_separate_bff=e["has_separate_bff"],
            has_frontend=e["has_frontend"],
            enable_cloud_functions=e["enable_cloud_functions"],
            fx_rate=fx_rate,
        )
        sh_breakdown = slug_shared_monthly.get(s, {})
        sh_m = _round2(sum(sh_breakdown.values()))
        tot_m = _round2(ded_m + sh_m)
        tot_d = _round2(tot_m / DAYS_PER_MONTH)
        total_portfolio_monthly += tot_m
        budget = e["budget_brl"]
        days_to_cap = (
            _round2(max(0.0, budget - e["accrued_cost_brl"]) / tot_d)
            if (budget > 0 and tot_d > 0)
            else None
        )
        row = {
            "workload_slug": s,
            "is_proposed": e["is_proposed"],
            "database_type": e["database_type"],
            "enable_redis": e["enable_redis"],
            "has_separate_bff": e["has_separate_bff"],
            "dedicated_monthly_brl": ded_m,
            "dedicated_daily_brl": _round2(ded_m / DAYS_PER_MONTH),
            "shared_monthly_brl": sh_m,
            "shared_daily_brl": _round2(sh_m / DAYS_PER_MONTH),
            "shared_breakdown_monthly_brl": sh_breakdown,
            "shared_share_pct": slug_share_pct.get(s, {}),
            "estimated_daily_cost_brl": tot_d,
            "estimated_monthly_cost_brl": tot_m,
            "accrued_cost_brl": _round2(e["accrued_cost_brl"]),
            "budget_brl": _round2(budget) if budget > 0 else None,
            "estimated_days_until_budget_cap": days_to_cap,
            "ttl": e["ttl"],
        }
        portfolio_rows.append(row)
        if s == proposed_slug:
            proposed_summary = row

    total_portfolio_monthly = _round2(total_portfolio_monthly)
    total_portfolio_daily = _round2(total_portfolio_monthly / DAYS_PER_MONTH)

    md_lines = [
        "| Workload (`slug`) | Status | Banco / Cache | Dedicado (R$/dia) | Rateio Compartilhado (R$/dia) | Total Diário (R$/dia) | Projeção Mensal (R$/mês) | Teto (`budget_brl`) |",
        "| :--- | :---: | :--- | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in portfolio_rows:
        tag = "**NOVO (PR)**" if r["is_proposed"] else "ATIVO"
        infra_lbl = r["database_type"] + (" + Redis/Valkey" if r["enable_redis"] else "")
        if r["has_separate_bff"]:
            infra_lbl += " + BFF"
        b_lbl = (
            f"R$ {r['budget_brl']:.2f} (~{r['estimated_days_until_budget_cap']}d)"
            if r["budget_brl"]
            else "Opcional / Aprovador"
        )
        md_lines.append(
            f"| `{r['workload_slug']}` | {tag} | `{infra_lbl}` | R$ {r['dedicated_daily_brl']:.2f} | "
            f"R$ {r['shared_daily_brl']:.2f} | **R$ {r['estimated_daily_cost_brl']:.2f}** | "
            f"**R$ {r['estimated_monthly_cost_brl']:.2f}** | {b_lbl} |"
        )
    md_lines.append(
        f"| **TOTAL PORTFÓLIO ({len(portfolio_rows)} workloads)** | — | Recursos consolidados | — | — | **R$ {total_portfolio_daily:.2f}/dia** | **R$ {total_portfolio_monthly:.2f}/mês** | Rateio pro-rata + DMVs |"
    )

    return {
        "currency": "BRL",
        "fx_usd_to_brl": fx_rate,
        "region": "southamerica-east1",
        "proposed_workload": proposed_summary,
        "shared_pools": shared_pools,
        "portfolio_workloads": portfolio_rows,
        "portfolio_total_daily_brl": total_portfolio_daily,
        "portfolio_total_monthly_brl": total_portfolio_monthly,
        "rateio_methodology": (
            "Rateio temporal pro-rata (fatia horária/diária dividida apenas entre slugs ativos naquele período; "
            "novo slug entrando no meio do mês nunca herda custo de dias anteriores) ponderado por DMVs/catálogos "
            "(pg_stat_database/pg_database_size, performance_schema, sys.dm_exec_query_stats/sys.master_files, "
            "Redis/Valkey INFO keyspace/MEMORY USAGE)."
        ),
        "markdown_table": "\n".join(md_lines),
    }


def accrue_pro_rata_slice(
    *,
    active_leases: list[dict[str, Any]],
    slice_start_epoch: int,
    slice_end_epoch: int,
    dmv_metrics_by_engine: dict[str, dict[str, dict[str, float]]] | None = None,
    ledger: dict[str, Any] | None = None,
    fx_rate: float = FX_USD_TO_BRL,
) -> dict[str, Any]:
    """Accrues fair pro-rata costs for a time slice `[slice_start_epoch, slice_end_epoch]` across active leases.

    Crucial mid-month fairness rule:
      - If a workload was deployed at `deployed_at_epoch > slice_start_epoch`, it ONLY pays for its
        overlapping fraction `(slice_end_epoch - max(slice_start_epoch, deployed_at_epoch))`!
      - Past slices already recorded for earlier days/hours are untouched; a new workload joining mid-month
        only shares costs from the moment it becomes active onward.
    """
    start_ts = int(slice_start_epoch)
    end_ts = int(slice_end_epoch)
    if end_ts <= start_ts:
        return {
            "slice_hours": 0.0,
            "updated_leases": active_leases,
            "budget_exceeded_slugs": [],
            "ledger": ledger or {"slices": [], "totals_by_slug": {}},
        }

    slice_seconds = float(end_ts - start_ts)
    slice_hours = slice_seconds / 3600.0
    dmv = dmv_metrics_by_engine if isinstance(dmv_metrics_by_engine, dict) else {}

    # Determine each active lease's exact overlap with this slice
    active_overlaps: dict[str, float] = {}
    norm_by_slug: dict[str, dict[str, Any]] = {}
    lease_ref_by_slug: dict[str, dict[str, Any]] = {}

    for lease in active_leases:
        if not isinstance(lease, dict):
            continue
        if str(lease.get("status", "")).upper() != "ACTIVE":
            continue
        norm = _normalize_lease_for_cost(lease)
        slug = norm["workload_slug"]
        if not slug:
            continue
        dep_ts = int(lease.get("deployed_at_epoch") or 0)
        if dep_ts <= 0:
            dep_str = str(lease.get("deployed_at_utc") or "").strip()
            if dep_str:
                try:
                    dep_ts = int(
                        datetime.datetime.fromisoformat(
                            dep_str.replace("Z", "+00:00")
                        ).timestamp()
                    )
                except ValueError:
                    dep_ts = 0
        eff_start = max(start_ts, dep_ts) if dep_ts > 0 else start_ts
        if eff_start >= end_ts:
            continue
        overlap_hours = (end_ts - eff_start) / 3600.0
        active_overlaps[slug] = overlap_hours
        norm_by_slug[slug] = norm
        lease_ref_by_slug[slug] = lease

    active_slugs = list(active_overlaps.keys())
    if not active_slugs:
        return {
            "slice_hours": _round4(slice_hours),
            "updated_leases": active_leases,
            "budget_exceeded_slugs": [],
            "ledger": ledger or {"slices": [], "totals_by_slug": {}},
        }

    # Combine DMV weights with exact active-time fraction within this slice
    def _time_adjusted_weights(pool_slugs: list[str], engine_key: str) -> dict[str, float]:
        base_w = compute_weighted_shares(pool_slugs, dmv.get(engine_key))
        raw = {s: base_w[s] * active_overlaps[s] for s in pool_slugs}
        tot = sum(raw.values())
        if tot <= 0:
            eq = 1.0 / len(pool_slugs)
            return {s: eq for s in pool_slugs}
        return {s: raw[s] / tot for s in pool_slugs}

    slice_cost_by_slug: dict[str, float] = {s: 0.0 for s in active_slugs}
    share_pct_by_slug: dict[str, dict[str, float]] = {s: {} for s in active_slugs}

    # 1. Dedicated per-slug cost proportional to active overlap hours
    for s in active_slugs:
        n = norm_by_slug[s]
        ded_hr = dedicated_workload_monthly_brl(
            has_api=n["has_api"],
            has_separate_bff=n["has_separate_bff"],
            has_frontend=n["has_frontend"],
            enable_cloud_functions=n["enable_cloud_functions"],
            fx_rate=fx_rate,
        ) / HOURS_PER_MONTH
        slice_cost_by_slug[s] += ded_hr * active_overlaps[s]

    # 2. Shared GCLB slice cost
    gclb_slice_total = (shared_engine_monthly_brl("gclb", fx_rate=fx_rate) / HOURS_PER_MONTH) * slice_hours
    gclb_w = _time_adjusted_weights(active_slugs, "gclb")
    for s, w in gclb_w.items():
        slice_cost_by_slug[s] += gclb_slice_total * w
        share_pct_by_slug[s]["gclb"] = _round2(w * 100.0)

    # 3. Shared Redis/Valkey slice cost
    redis_slugs = [s for s in active_slugs if norm_by_slug[s]["enable_redis"]]
    if redis_slugs:
        redis_slice_total = (
            shared_engine_monthly_brl("redis", fx_rate=fx_rate) / HOURS_PER_MONTH
        ) * slice_hours
        redis_w = _time_adjusted_weights(redis_slugs, "redis")
        for s, w in redis_w.items():
            slice_cost_by_slug[s] += redis_slice_total * w
            share_pct_by_slug[s]["redis"] = _round2(w * 100.0)

    # 4. Shared Cloud SQL slice costs per engine
    for eng in ("postgresql", "mysql", "sqlserver"):
        eng_slugs = [s for s in active_slugs if norm_by_slug[s]["database_type"] == eng]
        if not eng_slugs:
            continue
        tier = norm_by_slug[eng_slugs[0]]["sql_tier"]
        eng_slice_total = (
            shared_engine_monthly_brl(eng, sql_tier=tier, fx_rate=fx_rate) / HOURS_PER_MONTH
        ) * slice_hours
        eng_w = _time_adjusted_weights(eng_slugs, eng)
        for s, w in eng_w.items():
            slice_cost_by_slug[s] += eng_slice_total * w
            share_pct_by_slug[s][eng] = _round2(w * 100.0)

    # Refresh portfolio daily/monthly projections & update each lease record
    forecast = estimate_workload_and_portfolio_costs(
        active_leases=active_leases,
        dmv_metrics_by_engine=dmv,
        fx_rate=fx_rate,
    )
    forecast_by_slug = {
        row["workload_slug"]: row for row in forecast.get("portfolio_workloads", [])
    }

    out_ledger: dict[str, Any] = dict(ledger) if isinstance(ledger, dict) else {}
    slices_log: list[dict[str, Any]] = list(out_ledger.get("slices") or [])
    totals_by_slug: dict[str, float] = {
        k: float(v) for k, v in (out_ledger.get("totals_by_slug") or {}).items()
    }

    budget_exceeded: list[str] = []
    slice_record_costs: dict[str, float] = {}
    for s in active_slugs:
        delta = _round4(slice_cost_by_slug[s])
        slice_record_costs[s] = delta
        lease = lease_ref_by_slug[s]
        prev_accrued = float(
            lease.get("accrued_cost_brl")
            if lease.get("accrued_cost_brl") is not None
            else (lease.get("simulated_spend_brl") or 0.0)
        )
        new_accrued = _round4(prev_accrued + delta)
        lease["accrued_cost_brl"] = _round2(new_accrued)
        lease["simulated_spend_brl"] = _round2(new_accrued)
        lease["last_cost_accrual_epoch"] = end_ts
        lease["shared_backing_share_pct"] = share_pct_by_slug[s]
        f_row = forecast_by_slug.get(s)
        if f_row:
            lease["estimated_daily_cost_brl"] = f_row["estimated_daily_cost_brl"]
            lease["estimated_monthly_cost_brl"] = f_row["estimated_monthly_cost_brl"]
        totals_by_slug[s] = _round2(totals_by_slug.get(s, 0.0) + delta)

        b_cap = float(lease.get("budget_brl") or 0.0)
        if b_cap > 0 and new_accrued >= b_cap:
            budget_exceeded.append(s)

    slices_log.append(
        {
            "slice_start_epoch": start_ts,
            "slice_end_epoch": end_ts,
            "slice_hours": _round4(slice_hours),
            "active_slugs": active_slugs,
            "costs_brl": slice_record_costs,
            "dmv_weighted": bool(dmv),
        }
    )
    # Keep up to 744 hourly slices (~31 days) per monthly ledger file
    out_ledger["slices"] = slices_log[-744:]
    out_ledger["totals_by_slug"] = totals_by_slug
    out_ledger["last_updated_epoch"] = end_ts
    out_ledger["portfolio_daily_brl"] = forecast["portfolio_total_daily_brl"]
    out_ledger["portfolio_monthly_brl"] = forecast["portfolio_total_monthly_brl"]

    return {
        "slice_hours": _round4(slice_hours),
        "slice_costs_brl": slice_record_costs,
        "updated_leases": active_leases,
        "budget_exceeded_slugs": budget_exceeded,
        "forecast": forecast,
        "ledger": out_ledger,
    }
