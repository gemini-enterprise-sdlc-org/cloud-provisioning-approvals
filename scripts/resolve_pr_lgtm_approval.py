#!/usr/bin/env python3
"""GitHub PR Approver Gate: enforces human `LGTM` + explicit TTL (`ttl=<dur>` or `ttl=indefinido`) + optional `budget=<valor>`.

Works in two modes:
  - `validate-pr`: reads comments/reviews on `--pr-number`, posts/updates a helpful FinOps + LGTM guidance comment,
    and writes structured outputs (`lgtm_approved`, `resolved_ttl`, `resolved_ttl_mode`, `resolved_ttl_minutes`,
    `resolved_budget_override_brl`, `approver`, `blocking_reason`) to `--github-output`.
  - `pre-deploy`: resolves the merged PR from `--commit-sha` (or `--pr-number`) and fails (non-zero exit or
    `lgtm_approved=false`) when NO human `LGTM` + explicit TTL (finite or `indefinido`) is found!
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import urllib.error
import urllib.request
from typing import Any

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from finops_cost_ledger import parse_pr_approval_directives  # noqa: E402


def _gh_api_request(
    url: str,
    token: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
) -> Any:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "sdlc-governance-bot/1.4",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read().decode("utf-8").strip()
        return json.loads(raw) if raw else {}


def resolve_pr_number_for_commit(repo: str, commit_sha: str, token: str) -> int:
    """Finds the merged Pull Request number associated with a commit SHA on `main`."""
    if not repo or not commit_sha:
        return 0
    url = f"https://api.github.com/repos/{repo}/commits/{commit_sha}/pulls"
    try:
        prs = _gh_api_request(url, token)
    except Exception:
        return 0
    if not isinstance(prs, list) or not prs:
        return 0
    for pr in prs:
        if isinstance(pr, dict) and pr.get("merged_at"):
            return int(pr.get("number") or 0)
    return int(prs[0].get("number") or 0) if isinstance(prs[0], dict) else 0


def fetch_pr_approval_events(repo: str, pr_number: int, token: str) -> list[dict[str, Any]]:
    """Collects chronological issue comments + PR reviews for a given Pull Request."""
    events: list[dict[str, Any]] = []
    if not repo or pr_number <= 0:
        return events

    comments_url = f"https://api.github.com/repos/{repo}/issues/{pr_number}/comments?per_page=100"
    reviews_url = f"https://api.github.com/repos/{repo}/pulls/{pr_number}/reviews?per_page=100"

    for url, kind in ((comments_url, "comment"), (reviews_url, "review")):
        try:
            items = _gh_api_request(url, token)
        except urllib.error.HTTPError as err:
            print(f"::warning::GitHub API HTTP {err.code} reading {kind}s for PR #{pr_number}", file=sys.stderr)
            continue
        except Exception as exc:
            print(f"::warning::GitHub API error reading {kind}s for PR #{pr_number}: {exc}", file=sys.stderr)
            continue
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            user = item.get("user") or {}
            login = str(user.get("login") or "").strip()
            utype = str(user.get("type") or "").strip().lower()
            ts = str(
                item.get("created_at")
                or item.get("submitted_at")
                or item.get("updated_at")
                or ""
            )
            events.append(
                {
                    "author": login,
                    "is_bot": utype == "bot" or login.lower().endswith("[bot]"),
                    "body": str(item.get("body") or ""),
                    "state": str(item.get("state") or "COMMENTED").upper(),
                    "url": str(item.get("html_url") or ""),
                    "timestamp": ts,
                    "kind": kind,
                }
            )
    events.sort(key=lambda e: e.get("timestamp", ""))
    return events


def post_or_update_pr_bot_comment(
    repo: str,
    pr_number: int,
    token: str,
    body_md: str,
) -> None:
    """Posts or updates a single idempotent governance bot comment on the PR."""
    if not repo or pr_number <= 0 or not token:
        return
    marker = "<!-- sdlc-governance-lgtm-ttl-bot -->"
    full_body = f"{marker}\n{body_md.strip()}\n"
    comments_url = f"https://api.github.com/repos/{repo}/issues/{pr_number}/comments?per_page=100"
    try:
        existing = _gh_api_request(comments_url, token)
        if isinstance(existing, list):
            for c in existing:
                if isinstance(c, dict) and marker in str(c.get("body") or ""):
                    cid = c.get("id")
                    if cid:
                        _gh_api_request(
                            f"https://api.github.com/repos/{repo}/issues/comments/{cid}",
                            token,
                            method="PATCH",
                            payload={"body": full_body},
                        )
                        return
        _gh_api_request(
            f"https://api.github.com/repos/{repo}/issues/{pr_number}/comments",
            token,
            method="POST",
            payload={"body": full_body},
        )
    except Exception as exc:
        print(f"::warning::Não foi possível comentar na PR #{pr_number}: {exc}", file=sys.stderr)


def main() -> int:
    parser = argparse.ArgumentParser(description="Resolve PR human LGTM + TTL directives.")
    parser.add_argument("--mode", choices=["validate-pr", "pre-deploy"], required=True)
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--pr-number", type=int, default=0)
    parser.add_argument("--commit-sha", default=os.environ.get("GITHUB_SHA", ""))
    parser.add_argument("--events-json", default="", help="Optional local JSON file of comments/reviews for offline testing")
    parser.add_argument("--manifest", default="", help="Optional path to approval-manifest.json for cost summary")
    parser.add_argument("--post-comment", action="store_true")
    parser.add_argument("--strict", action="store_true", help="Exit 1 if LGTM+TTL is missing")
    parser.add_argument("--github-output", default="")
    args = parser.parse_args()

    token = os.environ.get("GH_TOKEN", "").strip() or os.environ.get("GITHUB_TOKEN", "").strip()
    pr_number = args.pr_number
    if args.events_json:
        events = json.loads(pathlib.Path(args.events_json).read_text(encoding="utf-8"))
    else:
        if pr_number <= 0 and args.commit_sha and args.repo:
            pr_number = resolve_pr_number_for_commit(args.repo, args.commit_sha, token)
        events = fetch_pr_approval_events(args.repo, pr_number, token)

    verdict = parse_pr_approval_directives(events)

    est_daily = 0.0
    est_monthly = 0.0
    slug = ""
    deploy_target_mode = "cloud_run_sandbox_new"
    reaper_policy = "ephemeral_sandbox"
    code_pr_url = ""
    if args.manifest and pathlib.Path(args.manifest).is_file():
        mdata = json.loads(pathlib.Path(args.manifest).read_text(encoding="utf-8"))
        slug = str(mdata.get("workload_slug") or "")
        est_daily = float(mdata.get("estimated_daily_cost_brl") or 0.0)
        est_monthly = float(mdata.get("estimated_monthly_cost_brl") or 0.0)
        dt = mdata.get("deploy_target") if isinstance(mdata.get("deploy_target"), dict) else {}
        deploy_target_mode = str(dt.get("mode") or "cloud_run_sandbox_new")
        reaper_policy = str(dt.get("reaper_policy") or ("ephemeral_sandbox" if deploy_target_mode == "cloud_run_sandbox_new" else "protect_inplace"))
        code_pr_url = str(dt.get("code_pr_url") or mdata.get("code_pr_url") or "").strip()

    if args.post_comment and pr_number > 0 and args.repo:
        target_line = (
            f"- **Modo de Deploy**: `{deploy_target_mode}` (`reaper_policy={reaper_policy}`)"
            + (f" | **PR de Código**: {code_pr_url}" if code_pr_url else "")
            + "\n"
        )
        cost_line = target_line + (
            f"- **Custo estimado (`{slug}`)**: **R$ {est_daily:.2f}/dia** (~**R$ {est_monthly:.2f}/mês**, inclui rateio compartilhado)\n"
            if est_daily > 0
            else ""
        )
        if verdict["approved"]:
            ttl_desc = (
                "`indefinido` (sem expiração por TTL)"
                if verdict["ttl_mode"] == "indefinite"
                else f"`{verdict['ttl']}` ({verdict['ttl_minutes']} min)"
            )
            b_desc = (
                "sem teto (definido pelo aprovador)"
                if verdict["budget_explicit_none"]
                else (
                    f"R$ {verdict['budget_override_brl']:.2f} (definido pelo aprovador)"
                    if verdict["budget_override_brl"] is not None
                    else "mantém o valor do manifesto (ou opcional)"
                )
            )
            comment = (
                "### ✅ Governança Aprovada (`LGTM` + TTL detectados)\n\n"
                f"- **Aprovador**: `@{verdict['approver']}`\n"
                f"- **TTL definido**: {ttl_desc}\n"
                f"- **Teto de custo (`budget`)**: {b_desc}\n"
                f"{cost_line}\n"
                "Merge liberado para provisionamento automático em `ernani-demo-argolis`."
            )
        else:
            comment = (
                "### ⏳ Aguardando Aprovação Humana (`LGTM` + definição de TTL)\n\n"
                f"{verdict['blocking_reason']}\n\n"
                f"{cost_line}"
                "**Exemplos aceitos em um comentário na PR:**\n"
                "- `LGTM ttl=7d` (prazo finito de 7 dias)\n"
                "- `LGTM ttl=4h budget=150` (prazo finito + teto de custo R$ 150)\n"
                "- `LGTM ttl=indefinido` (aprova explicitamente sem expiração por TTL)\n"
            )
        post_or_update_pr_bot_comment(args.repo, pr_number, token, comment)

    out = {
        "pr_number": pr_number,
        "lgtm_approved": "true" if verdict["approved"] else "false",
        "resolved_ttl_mode": verdict["ttl_mode"],
        "resolved_ttl": verdict["ttl"],
        "resolved_ttl_minutes": verdict["ttl_minutes"],
        "resolved_budget_override_brl": (
            "" if verdict["budget_override_brl"] is None else f"{verdict['budget_override_brl']:.2f}"
        ),
        "resolved_budget_explicit_none": "true" if verdict["budget_explicit_none"] else "false",
        "approver": verdict["approver"],
        "blocking_reason": verdict["blocking_reason"].replace("\n", " "),
    }
    if args.github_output:
        with pathlib.Path(args.github_output).open("a", encoding="utf-8") as fh:
            for k, v in out.items():
                fh.write(f"{k}={v}\n")

    print(json.dumps(verdict, ensure_ascii=False, indent=2))
    if args.strict and not verdict["approved"]:
        print(f"::error::{verdict['blocking_reason']}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
