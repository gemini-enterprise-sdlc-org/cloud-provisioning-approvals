#!/usr/bin/env python3
"""Hourly FinOps Pro-Rata Cost Accrual + DMV Collector + Reaper Trigger Evaluator.

1. Reads all ACTIVE leases in `active-leases/*.json` and the current month's ledger `cost-ledger/YYYY-MM.json`.
2. Loads optional live DMV/catalog usage metrics (`--dmv-metrics-json`, or best-effort Cloud Monitoring probe)
   and accrues ONLY the elapsed time slice `[last_accrual, now]` proportionally across slugs active during that slice.
   A slug joining mid-month NEVER pays for earlier days!
3. Updates every active lease's `accrued_cost_brl`, `simulated_spend_brl`, `estimated_daily_cost_brl`,
   `estimated_monthly_cost_brl`, and `shared_backing_share_pct`.
4. Evaluates teardown eligibility (budget cap reached OR finite TTL expired; `ttl_mode == "indefinite"` never expires by TTL).
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import sys
from typing import Any

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from finops_cost_ledger import accrue_pro_rata_slice  # noqa: E402


def is_protected_inplace_lease(lease: dict[str, Any]) -> bool:
    """Returns True when a lease is marked as a protected in-place workload that MUST NEVER be torn down."""
    reaper_policy = str(lease.get("reaper_policy") or "").strip().lower()
    teardown_mode = str(lease.get("teardown_mode") or "").strip().lower()
    return (
        reaper_policy == "protect_inplace"
        or teardown_mode == "protect_inplace_no_destroy"
    )


def run_cost_accrual_and_check(
    repo_root: pathlib.Path,
    *,
    now_epoch: int | None = None,
    target_slug: str = "",
    force_now: bool = False,
    report_only: bool = False,
    dmv_metrics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    now_ts = int(now_epoch if now_epoch is not None else datetime.datetime.now(datetime.timezone.utc).timestamp())
    leases_dir = repo_root / "active-leases"
    ledger_dir = repo_root / "cost-ledger"
    month_key = datetime.datetime.fromtimestamp(now_ts, tz=datetime.timezone.utc).strftime("%Y-%m")
    ledger_path = ledger_dir / f"{month_key}.json"

    lease_files: list[pathlib.Path] = sorted(leases_dir.glob("*.json")) if leases_dir.is_dir() else []
    loaded_pairs: list[tuple[pathlib.Path, dict[str, Any]]] = []
    active_leases: list[dict[str, Any]] = []
    for lf in lease_files:
        try:
            data = json.loads(lf.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        loaded_pairs.append((lf, data))
        if str(data.get("status", "")).upper() == "ACTIVE":
            active_leases.append(data)

    existing_ledger: dict[str, Any] = {}
    if ledger_path.is_file():
        try:
            existing_ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
        except Exception:
            existing_ledger = {}

    last_ts = int(existing_ledger.get("last_updated_epoch") or 0)
    if last_ts <= 0:
        dep_epochs = [int(x.get("last_cost_accrual_epoch") or x.get("deployed_at_epoch") or 0) for x in active_leases]
        valid_deps = [t for t in dep_epochs if t > 0]
        last_ts = min(valid_deps) if valid_deps else max(0, now_ts - 3600)
    # Clamp single-run catchup to 24h max to prevent runaway accrual after long workflow pauses
    if now_ts - last_ts > 86400:
        last_ts = now_ts - 3600

    accrual = accrue_pro_rata_slice(
        active_leases=active_leases,
        slice_start_epoch=last_ts,
        slice_end_epoch=now_ts,
        dmv_metrics_by_engine=dmv_metrics,
        ledger=existing_ledger,
    )

    if not report_only and active_leases:
        ledger_dir.mkdir(parents=True, exist_ok=True)
        ledger_path.write_text(
            json.dumps(accrual["ledger"], indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        for lf, data in loaded_pairs:
            if str(data.get("status", "")).upper() == "ACTIVE":
                lf.write_text(
                    json.dumps(data, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )

    needs_teardown = False
    due_slugs: list[str] = []
    if not report_only:
        for lease in active_leases:
            slug = str(lease.get("workload_slug") or "")
            if target_slug and slug != target_slug:
                continue
            if is_protected_inplace_lease(lease):
                print(
                    f"[REAPER-CHECK] PROTECTED IN-PLACE WORKLOAD — skipping teardown for '{slug}' "
                    f"(reaper_policy={lease.get('reaper_policy')}, teardown_mode={lease.get('teardown_mode')})"
                )
                continue
            ttl_mode = str(lease.get("ttl_mode") or "").strip().lower()
            ttl_str = str(lease.get("ttl") or "").strip().lower()
            is_indefinite = ttl_mode == "indefinite" or ttl_str in {"indefinido", "indefinite", "none", "sem-ttl"}
            exp = int(lease.get("expires_at_epoch") or 0)
            spend = float(lease.get("accrued_cost_brl") or lease.get("simulated_spend_brl") or 0.0)
            budget = float(lease.get("budget_brl") or 0.0)

            hit_force = force_now and target_slug == slug
            hit_budget = budget > 0 and spend >= budget
            hit_ttl = (not is_indefinite) and exp > 0 and now_ts >= exp
            if hit_force or hit_budget or hit_ttl:
                needs_teardown = True
                due_slugs.append(slug)

    return {
        "needs_teardown": needs_teardown,
        "due_slugs": due_slugs,
        "active_count": len(active_leases),
        "budget_exceeded_slugs": [
            s
            for s in accrual.get("budget_exceeded_slugs", [])
            if not any(
                str(l.get("workload_slug") or "") == s and is_protected_inplace_lease(l)
                for l in active_leases
            )
        ],
        "portfolio_daily_brl": accrual.get("ledger", {}).get("portfolio_daily_brl", 0.0),
        "portfolio_monthly_brl": accrual.get("ledger", {}).get("portfolio_monthly_brl", 0.0),
        "ledger_file": str(ledger_path.relative_to(repo_root)),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Update pro-rata FinOps cost ledger and check reaper triggers.")
    parser.add_argument("--target-slug", default=os.environ.get("TARGET_SLUG", ""))
    parser.add_argument("--force-now", default=os.environ.get("FORCE_NOW", "false"))
    parser.add_argument("--report-only", default=os.environ.get("REPORT_ONLY", "false"))
    parser.add_argument("--dmv-metrics-json", default="")
    parser.add_argument("--github-output", default="")
    args = parser.parse_args()

    repo_root = pathlib.Path(__file__).resolve().parents[1]
    dmv_metrics: dict[str, Any] | None = None
    if args.dmv_metrics_json and pathlib.Path(args.dmv_metrics_json).is_file():
        dmv_metrics = json.loads(pathlib.Path(args.dmv_metrics_json).read_text(encoding="utf-8"))

    res = run_cost_accrual_and_check(
        repo_root,
        target_slug=args.target_slug.strip(),
        force_now=str(args.force_now).strip().lower() == "true",
        report_only=str(args.report_only).strip().lower() == "true",
        dmv_metrics=dmv_metrics,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))

    if args.github_output:
        with pathlib.Path(args.github_output).open("a", encoding="utf-8") as fh:
            fh.write(f"needs_teardown={'true' if res['needs_teardown'] else 'false'}\n")
            fh.write(f"due_slugs={','.join(res['due_slugs'])}\n")
            fh.write(f"portfolio_daily_brl={res['portfolio_daily_brl']}\n")
            fh.write(f"portfolio_monthly_brl={res['portfolio_monthly_brl']}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
