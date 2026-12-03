#!/usr/bin/env python3
"""Deterministic FinOps, Target-Aware Deploy, Shared Singleton DB, SRE Alerting, LGTM+TTL & Tag Lock Gatekeeper.

Enforces:
  1. Optional requester `budget_brl` (validated when > 0; may be overridden or cleared by approver `LGTM budget=...`).
  2. Optional requester `ttl` at PR opening (`pending_approver`, finite `5m..90d`, or `indefinido`).
     At `pre-deploy`, requires an explicit resolved TTL (finite OR `indefinido`) from the human approver!
  3. Target-aware `deploy_target` block (backward-compatible default: `cloud_run_sandbox_new` / `ephemeral_sandbox`):
     - `cloud_run_sandbox_new`: ephemeral sandbox provisioning (`teardown_mode == "terraform_destroy_workload_only"`).
     - `vertex_agent_engine_inplace_update`: requires `existing_target.reasoning_engine_id` & `existing_target.region`,
       strict `reaper_policy == "protect_inplace"`, and `teardown_mode in {"terraform_destroy_workload_only", "protect_inplace_no_destroy"}`.
     - `cloud_run_inplace_update`: requires `existing_target.cloud_run_service` & `existing_target.cloud_run_region`,
       strict `reaper_policy == "protect_inplace"`, and `teardown_mode in {"terraform_destroy_workload_only", "protect_inplace_no_destroy"}`.
  4. Mandatory `observability_sre.alert_emails` (>= 1 valid recipient e-mail for Cloud Monitoring alerts).
  5. Valid singleton `database_type` ('postgresql', 'mysql', 'sqlserver', or 'none').
  6. Dual-pinning on `GCP_DEPLOYED_VERSION` tag + immutable `expected_commit_sha` (anti-TOCTOU) + Anti-Drift HMAC seal.
  7. Required `PRD.md` (greenfield) or `ARCHITECTURE_REVIEW.md` (brownfield) + `APPROVAL_REQUEST.md`.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import hmac
import json
import os
import pathlib
import re
import sys
from typing import Any

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from finops_cost_ledger import normalize_ttl_value  # noqa: E402

_SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{1,40}[a-z0-9]$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{2,80}$")
_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
_REGION_RE = re.compile(r"^[a-z]+-[a-z]+\d+$")
_CLOUD_RUN_SERVICE_RE = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
_REASONING_ENGINE_ID_RE = re.compile(
    r"^(?:\d{5,30}|projects/[A-Za-z0-9-]+/locations/[a-z]+-[a-z]+\d+/reasoningEngines/\d{5,30})$"
)
_COMPANION_SOURCE_DIR_RE = re.compile(r"^[A-Za-z0-9_./-]+$")

VALID_DEPLOY_TARGET_MODES: frozenset[str] = frozenset(
    {
        "cloud_run_sandbox_new",
        "cloud_run_inplace_update",
        "vertex_agent_engine_inplace_update",
    }
)
VALID_REAPER_POLICIES: frozenset[str] = frozenset(
    {
        "ephemeral_sandbox",
        "protect_inplace",
    }
)
INPLACE_TEARDOWN_MODES: frozenset[str] = frozenset(
    {
        "terraform_destroy_workload_only",
        "protect_inplace_no_destroy",
    }
)


def load_policy(repo_root: pathlib.Path) -> dict[str, Any]:
    policy_path = repo_root / "policies" / "governance-policy.json"
    if not policy_path.is_file():
        raise FileNotFoundError(f"Arquivo de política ausente: {policy_path}")
    return json.loads(policy_path.read_text(encoding="utf-8"))


def _validate_companion_services(raw_companions: Any, errors: list[str]) -> list[dict[str, Any]]:
    """Validates optional companion Cloud Run MCP service specs."""
    if raw_companions is None or raw_companions == []:
        return []
    if not isinstance(raw_companions, list):
        errors.append("deploy_target.companion_cloud_run_services deve ser uma lista JSON.")
        return []
    normalized: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_companions):
        if not isinstance(item, dict):
            errors.append(f"deploy_target.companion_cloud_run_services[{idx}] deve ser um objeto JSON.")
            continue
        svc = str(item.get("service") or "").strip()
        reg = str(item.get("region") or "").strip()
        sdir = str(item.get("source_dir") or "").strip()
        if not _CLOUD_RUN_SERVICE_RE.fullmatch(svc):
            errors.append(f"companion_cloud_run_services[{idx}].service inválido: '{svc}'.")
            continue
        if not _REGION_RE.fullmatch(reg):
            errors.append(f"companion_cloud_run_services[{idx}].region inválida: '{reg}'.")
            continue
        if (
            not sdir
            or sdir.startswith("/")
            or ".." in pathlib.PurePosixPath(sdir).parts
            or not _COMPANION_SOURCE_DIR_RE.fullmatch(sdir)
        ):
            errors.append(f"companion_cloud_run_services[{idx}].source_dir inválido: '{sdir}'.")
            continue
        entry: dict[str, Any] = {"service": svc, "region": reg, "source_dir": sdir}
        if item.get("force_deploy") is True:
            entry["force_deploy"] = True
        normalized.append(entry)
    return normalized


def validate_manifest(
    manifest_path: pathlib.Path,
    policy: dict[str, Any],
    *,
    mode: str = "validate-pr",
    approver_ttl_override: str = "",
    approver_budget_override: str = "",
    approver_budget_explicit_none: bool = False,
    lgtm_approved: bool | None = None,
) -> dict[str, Any]:
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Manifesto de aprovação não encontrado: {manifest_path}")

    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    errors: list[str] = []
    req_dir = manifest_path.parent

    workload_slug = str(data.get("workload_slug", "")).strip()
    if not _SLUG_RE.fullmatch(workload_slug):
        errors.append(f"workload_slug inválido: '{workload_slug}'.")

    request_type = str(data.get("request_type", "")).strip()
    if request_type not in {"greenfield_new_project", "brownfield_repo_review"}:
        errors.append(
            f"request_type inválido '{request_type}'. Esperado 'greenfield_new_project' ou 'brownfield_repo_review'."
        )

    approval_doc = req_dir / "APPROVAL_REQUEST.md"
    if not approval_doc.is_file() or len(approval_doc.read_text(encoding="utf-8").strip()) < 80:
        errors.append(f"Documento obrigatório APPROVAL_REQUEST.md ausente ou incompleto em {req_dir}.")

    if request_type == "greenfield_new_project":
        prd_doc = req_dir / "PRD.md"
        if not prd_doc.is_file() or len(prd_doc.read_text(encoding="utf-8").strip()) < 80:
            errors.append(f"Documento obrigatório PRD.md ausente ou incompleto para novo projeto em {req_dir}.")
    elif request_type == "brownfield_repo_review":
        rev_doc = req_dir / "ARCHITECTURE_REVIEW.md"
        if not rev_doc.is_file() or len(rev_doc.read_text(encoding="utf-8").strip()) < 80:
            errors.append(
                f"Documento obrigatório ARCHITECTURE_REVIEW.md ausente ou incompleto para revisão de repo existente em {req_dir}."
            )

    # Target-aware deploy_target validation (backward-compatible default: cloud_run_sandbox_new / ephemeral_sandbox)
    raw_deploy_target = data.get("deploy_target")
    allowed_deploy_modes = set(
        policy.get("allowed_deploy_target_modes", sorted(VALID_DEPLOY_TARGET_MODES))
    )
    allowed_reaper_policies = set(
        policy.get("allowed_reaper_policies", sorted(VALID_REAPER_POLICIES))
    )
    deploy_target_mode = "cloud_run_sandbox_new"
    reaper_policy = "ephemeral_sandbox"
    code_pr_url = str(data.get("code_pr_url") or "").strip()
    existing_reasoning_engine_id = ""
    existing_region = ""
    existing_cloud_run_service = ""
    existing_cloud_run_region = ""
    companion_cloud_run_services: list[dict[str, Any]] = []

    if raw_deploy_target is not None:
        if not isinstance(raw_deploy_target, dict):
            errors.append("deploy_target deve ser um objeto JSON válido.")
        else:
            deploy_target_mode = str(raw_deploy_target.get("mode") or "cloud_run_sandbox_new").strip()
            if deploy_target_mode not in allowed_deploy_modes:
                errors.append(
                    f"deploy_target.mode inválido '{deploy_target_mode}'. Permitidos: {sorted(allowed_deploy_modes)}."
                )

            default_rp = "ephemeral_sandbox" if deploy_target_mode == "cloud_run_sandbox_new" else ""
            reaper_policy = str(raw_deploy_target.get("reaper_policy") or default_rp).strip()
            if reaper_policy not in allowed_reaper_policies:
                errors.append(
                    f"deploy_target.reaper_policy inválido '{reaper_policy}'. Permitidos: {sorted(allowed_reaper_policies)}."
                )

            dt_pr_url = str(raw_deploy_target.get("code_pr_url") or "").strip()
            if dt_pr_url:
                code_pr_url = dt_pr_url

            existing_target = raw_deploy_target.get("existing_target")
            if existing_target is not None and not isinstance(existing_target, dict):
                errors.append("deploy_target.existing_target deve ser um objeto JSON.")
                existing_target = {}
            existing_target = existing_target or {}

            raw_companions = (
                raw_deploy_target.get("companion_cloud_run_services")
                if "companion_cloud_run_services" in raw_deploy_target
                else existing_target.get("companion_cloud_run_services")
            )
            companion_cloud_run_services = _validate_companion_services(raw_companions, errors)

            if deploy_target_mode == "vertex_agent_engine_inplace_update":
                existing_reasoning_engine_id = str(
                    existing_target.get("reasoning_engine_id") or ""
                ).strip()
                existing_region = str(existing_target.get("region") or "").strip()
                if not _REASONING_ENGINE_ID_RE.fullmatch(existing_reasoning_engine_id):
                    errors.append(
                        f"deploy_target.existing_target.reasoning_engine_id inválido ou ausente ('{existing_reasoning_engine_id}') para vertex_agent_engine_inplace_update."
                    )
                if not _REGION_RE.fullmatch(existing_region):
                    errors.append(
                        f"deploy_target.existing_target.region inválida ou ausente ('{existing_region}') para vertex_agent_engine_inplace_update."
                    )
                if reaper_policy != "protect_inplace":
                    errors.append(
                        f"deploy_target.reaper_policy deve ser estritamente 'protect_inplace' para '{deploy_target_mode}' (recebido: '{reaper_policy}')."
                    )
            elif deploy_target_mode == "cloud_run_inplace_update":
                existing_cloud_run_service = str(
                    existing_target.get("cloud_run_service") or ""
                ).strip()
                existing_cloud_run_region = str(
                    existing_target.get("cloud_run_region") or ""
                ).strip()
                if not _CLOUD_RUN_SERVICE_RE.fullmatch(existing_cloud_run_service):
                    errors.append(
                        f"deploy_target.existing_target.cloud_run_service inválido ou ausente ('{existing_cloud_run_service}') para cloud_run_inplace_update."
                    )
                if not _REGION_RE.fullmatch(existing_cloud_run_region):
                    errors.append(
                        f"deploy_target.existing_target.cloud_run_region inválida ou ausente ('{existing_cloud_run_region}') para cloud_run_inplace_update."
                    )
                if reaper_policy != "protect_inplace":
                    errors.append(
                        f"deploy_target.reaper_policy deve ser estritamente 'protect_inplace' para '{deploy_target_mode}' (recebido: '{reaper_policy}')."
                    )

    if code_pr_url and (not code_pr_url.startswith("https://github.com/") or any(ch.isspace() for ch in code_pr_url)):
        errors.append(f"code_pr_url inválido: '{code_pr_url}' (esperado URL https://github.com/...).")

    # Budget is OPTIONAL when omitted/0; validated against [min_budget_brl, max_sandbox_budget_brl] when > 0
    raw_budget = data.get("budget_brl")
    budget_brl = 0.0
    if raw_budget is not None and str(raw_budget).strip() != "":
        try:
            budget_brl = float(raw_budget)
            min_b = float(policy.get("min_budget_brl", 10.0))
            max_b = float(policy.get("max_sandbox_budget_brl", 10000.0))
            if budget_brl < 0:
                errors.append(f"budget_brl não pode ser negativo ({budget_brl:.2f}).")
            elif budget_brl > 0 and (budget_brl < min_b or budget_brl > max_b):
                errors.append(
                    f"budget_brl ({budget_brl:.2f}) fora da faixa permitida [{min_b:.2f}, {max_b:.2f}] BRL."
                )
        except (TypeError, ValueError):
            errors.append(f"budget_brl inválido: '{raw_budget}'.")

    # Apply approver budget override if supplied via LGTM comment
    if approver_budget_explicit_none:
        budget_brl = 0.0
    elif approver_budget_override.strip():
        try:
            ov_b = float(approver_budget_override.strip())
            min_b = float(policy.get("min_budget_brl", 10.0))
            max_b = float(policy.get("max_sandbox_budget_brl", 10000.0))
            if ov_b == 0:
                budget_brl = 0.0
            elif min_b <= ov_b <= max_b:
                budget_brl = ov_b
            else:
                errors.append(f"budget do aprovador ({ov_b:.2f}) fora da faixa [{min_b:.2f}, {max_b:.2f}].")
        except ValueError:
            errors.append(f"budget do aprovador inválido: '{approver_budget_override}'.")

    # TTL: optional at PR open (`pending_approver`), resolved by approver LGTM directive (`finite` or `indefinite`) at pre-deploy
    raw_ttl = approver_ttl_override.strip() or str(data.get("ttl", "")).strip()
    ttl_mode = "pending_approver"
    norm_ttl = "pending_approver"
    ttl_minutes = 0
    try:
        ttl_mode, norm_ttl, ttl_minutes = normalize_ttl_value(raw_ttl)
    except ValueError as exc:
        errors.append(str(exc))

    if mode == "pre-deploy":
        if lgtm_approved is False:
            errors.append(
                "APROVAÇÃO HUMANA AUSENTE: O deploy foi bloqueado porque não foi detectado comentário humano de `LGTM` + definição de TTL (`ttl=<dur>` ou `ttl=indefinido`) na PR."
            )
        if ttl_mode == "pending_approver":
            errors.append(
                "TTL NÃO DEFINIDO PELO APROVADOR: Antes do deploy, o aprovador deve comentar `LGTM ttl=7d` (prazo finito) ou `LGTM ttl=indefinido` (sem expiração por TTL)."
            )

    database_type = str(data.get("database_type", "postgresql")).strip().lower()
    allowed_dbs = set(policy.get("allowed_database_types", ["postgresql", "mysql", "sqlserver", "none"]))
    if database_type not in allowed_dbs:
        errors.append(f"database_type inválido '{database_type}'. Permitidos: {sorted(allowed_dbs)}.")

    enable_redis = bool(data.get("enable_redis", False))
    obs = data.get("observability_sre") or {}
    raw_emails = obs.get("alert_emails") if isinstance(obs, dict) else []
    alert_emails = [str(e).strip().lower() for e in (raw_emails or []) if str(e).strip()]
    if policy.get("require_alert_emails", True) and not alert_emails:
        errors.append("observability_sre.alert_emails obrigatório (>= 1 e-mail de alerta Cloud Monitoring).")
    for em in alert_emails:
        if not _EMAIL_RE.fullmatch(em):
            errors.append(f"E-mail de alerta inválido em observability_sre.alert_emails: '{em}'.")
    slo_avail = float(obs.get("slo_availability_goal", 0.995) if isinstance(obs, dict) else 0.995)
    slo_lat_ms = int(obs.get("slo_latency_p95_ms", 1500) if isinstance(obs, dict) else 1500)

    target_project = str(data.get("target_gcp_project", "")).strip()
    allowed_projects = set(policy.get("allowed_gcp_projects", ["ernani-demo-argolis"]))
    if target_project not in allowed_projects:
        errors.append(
            f"target_gcp_project '{target_project}' não autorizado. Permitidos: {sorted(allowed_projects)}."
        )

    sa_email = str(data.get("provisioner_service_account", "")).strip()
    expected_sa = str(policy.get("provisioner_service_account", "")).strip()
    if sa_email != expected_sa:
        errors.append(
            f"provisioner_service_account inválida ('{sa_email}'). Obrigatório usar '{expected_sa}'."
        )

    teardown_mode = str(data.get("teardown_mode", "")).strip()
    if deploy_target_mode in {"vertex_agent_engine_inplace_update", "cloud_run_inplace_update"}:
        allowed_tm = set(policy.get("allowed_inplace_teardown_modes", sorted(INPLACE_TEARDOWN_MODES)))
        if teardown_mode not in allowed_tm:
            errors.append(
                f"teardown_mode inválido '{teardown_mode}' para '{deploy_target_mode}'. Permitidos: {sorted(allowed_tm)}."
            )
    else:
        if teardown_mode != "terraform_destroy_workload_only":
            errors.append("teardown_mode deve ser estritamente 'terraform_destroy_workload_only'.")

    github_org = str(data.get("github_org", "")).strip()
    if github_org != str(policy.get("allowed_github_org", "gemini-enterprise-sdlc-org")):
        errors.append(f"github_org inválida '{github_org}'.")

    solution_repo = str(data.get("solution_repo", "")).strip()
    reserved_repos = set(
        policy.get(
            "reserved_protected_repos",
            ["cloud-provisioning-approvals", "sdlc-platform-skills"],
        )
    )
    if not _REPO_RE.fullmatch(solution_repo) or solution_repo in reserved_repos:
        errors.append(
            f"solution_repo inválido ou reservado '{solution_repo}': proibido usar repositórios de governança ({sorted(reserved_repos)})."
        )

    required_tag = str(policy.get("required_git_tag", "GCP_DEPLOYED_VERSION")).strip()
    git_tag = str(data.get("git_tag", "")).strip()
    if git_tag != required_tag:
        errors.append(
            f"git_tag inválida '{git_tag}': obrigatório apontar o deployment para a tag '{required_tag}'."
        )

    expected_sha = str(
        data.get("expected_commit_sha") or data.get("source_commit_sha") or ""
    ).strip()
    if not _SHA_RE.fullmatch(expected_sha):
        errors.append(
            f"expected_commit_sha inválido '{expected_sha}' (exigido hash hexadecimal Git para trava anti-tampering)."
        )

    if str(data.get("sarif_security_verdict", "")).strip().upper() != "PASS":
        errors.append("sarif_security_verdict deve ser 'PASS' antes de aprovar provisionamento.")

    approval_status = str(data.get("approval_status", "")).strip().upper()
    if approval_status not in {
        "PENDING_LGTM_AND_TTL",
        "PENDING_APPROVAL",
        "APPROVED_ON_MERGE",
        "APPROVED",
        "REJECTED",
    }:
        errors.append(f"approval_status inválido '{approval_status}'.")

    seal = data.get("integrity_seal")
    if not isinstance(seal, dict):
        errors.append(
            "VIOLAÇÃO DE INTEGRIDADE (ANTI-DRIFT): Bloco obrigatório 'integrity_seal' ausente em approval-manifest.json."
        )
    else:
        seal_fields = seal.get("canonical_fields") or [
            "schema_version", "workload_slug", "request_type", "github_org", "solution_repo",
            "git_branch", "git_tag", "expected_commit_sha", "target_gcp_project", "region",
            "provisioner_service_account", "budget_brl", "ttl", "ttl_minutes", "database_type",
            "enable_redis", "observability_sre", "teardown_mode", "sarif_security_verdict",
        ]
        if raw_deploy_target is not None and "deploy_target" not in seal_fields:
            errors.append(
                "VIOLAÇÃO DE INTEGRIDADE (ANTI-DRIFT): Bloco 'deploy_target' presente no manifesto mas ausente em 'integrity_seal.canonical_fields'."
            )
        canonical_payload = json.dumps(
            {k: data.get(k) for k in seal_fields},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        computed_canonical_sha = hashlib.sha256(canonical_payload.encode("utf-8")).hexdigest()
        sealed_canonical_sha = str(seal.get("canonical_payload_sha256") or "")
        if computed_canonical_sha != sealed_canonical_sha:
            errors.append(
                f"VIOLAÇÃO DE INTEGRIDADE (ANTI-DRIFT): Parâmetros em approval-manifest.json (sha256={computed_canonical_sha[:12]}) divergem do selo original ({sealed_canonical_sha[:12]})."
            )
        comp_doc_name = "PRD.md" if request_type == "greenfield_new_project" else "ARCHITECTURE_REVIEW.md"
        comp_doc = req_dir / comp_doc_name
        if comp_doc.is_file() and approval_doc.is_file():
            computed_docs_sha = hashlib.sha256(
                (comp_doc.read_text(encoding="utf-8").strip() + "\n---\n" + approval_doc.read_text(encoding="utf-8").strip()).encode("utf-8")
            ).hexdigest()
            if seal.get("companion_docs_sha256") and computed_docs_sha != seal.get("companion_docs_sha256"):
                errors.append(
                    "VIOLAÇÃO DE INTEGRIDADE (ANTI-DRIFT): Documentos APPROVAL_REQUEST.md / PRD.md / ARCHITECTURE_REVIEW.md foram modificados fora do Agente."
                )
        env_hmac_key = os.environ.get("MANIFEST_HMAC_SECRET", "").strip()
        if env_hmac_key:
            docs_sha_val = str(seal.get("companion_docs_sha256") or "")
            expected_hmac = hmac.new(
                env_hmac_key.encode("utf-8"),
                f"{computed_canonical_sha}:{docs_sha_val}:{expected_sha}".encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            if not hmac.compare_digest(expected_hmac, str(seal.get("hmac_sha256_signature", ""))):
                errors.append(
                    "VIOLAÇÃO CRIPTOGRÁFICA HMAC-SHA256: A assinatura 'hmac_sha256_signature' do manifesto é inválida!"
                )

    if errors:
        raise ValueError("Falha na validação determinística de governança:\n- " + "\n- ".join(errors))

    now = datetime.datetime.now(datetime.timezone.utc)
    if ttl_mode == "finite" and ttl_minutes > 0:
        expires_at = now + datetime.timedelta(minutes=ttl_minutes)
        exp_epoch = int(expires_at.timestamp())
        exp_utc = expires_at.strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        exp_epoch = 0
        exp_utc = ""

    compare_url = f"https://github.com/{github_org}/{solution_repo}/compare/main...{git_tag}"
    est_daily = float(data.get("estimated_daily_cost_brl") or 0.0)
    est_monthly = float(data.get("estimated_monthly_cost_brl") or 0.0)
    doms = (data.get("gclb_nip_io_edge_contract") or {}).get("domains") or {}
    has_bff = bool(doms.get("backend_bff"))

    allow_deploy = approval_status in {
        "PENDING_LGTM_AND_TTL",
        "APPROVED_ON_MERGE",
        "APPROVED",
        "PENDING_APPROVAL",
    }
    if mode == "pre-deploy" and (lgtm_approved is False or ttl_mode == "pending_approver"):
        allow_deploy = False

    companion_json = json.dumps(
        companion_cloud_run_services,
        separators=(",", ":"),
        ensure_ascii=False,
    )

    return {
        "workload_slug": workload_slug,
        "request_type": request_type,
        "deploy_target_mode": deploy_target_mode,
        "reaper_policy": reaper_policy,
        "code_pr_url": code_pr_url,
        "existing_reasoning_engine_id": existing_reasoning_engine_id,
        "existing_region": existing_region,
        "existing_cloud_run_service": existing_cloud_run_service,
        "existing_cloud_run_region": existing_cloud_run_region,
        "companion_cloud_run_services_json": companion_json,
        "github_org": github_org,
        "solution_repo": solution_repo,
        "git_tag": git_tag,
        "git_branch": str(data.get("git_branch", "gcp/sandbox")).strip(),
        "expected_commit_sha": expected_sha,
        "source_commit_sha": expected_sha,
        "compare_url": compare_url,
        "target_gcp_project": target_project,
        "provisioner_service_account": sa_email,
        "budget_brl": f"{budget_brl:.2f}",
        "ttl": norm_ttl,
        "ttl_mode": ttl_mode,
        "ttl_minutes": ttl_minutes,
        "database_type": database_type,
        "enable_redis": enable_redis,
        "has_separate_bff": has_bff,
        "estimated_daily_cost_brl": f"{est_daily:.2f}",
        "estimated_monthly_cost_brl": f"{est_monthly:.2f}",
        "alert_emails_csv": ",".join(alert_emails),
        "slo_availability_goal": slo_avail,
        "slo_latency_p95_ms": slo_lat_ms,
        "approval_status": approval_status,
        "allow_deploy": allow_deploy,
        "expires_at_epoch": exp_epoch,
        "expires_at_utc": exp_utc,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Enforce provisioning governance policy.")
    parser.add_argument("--mode", choices=["validate-pr", "pre-deploy"], required=True)
    parser.add_argument("--manifest", required=True, help="Path to approval-manifest.json")
    parser.add_argument("--approver-ttl", default="", help="TTL resolved from PR human LGTM comment")
    parser.add_argument("--approver-budget", default="", help="Optional budget resolved from PR human LGTM comment")
    parser.add_argument("--approver-budget-none", default="false")
    parser.add_argument("--lgtm-approved", default="", help="'true' or 'false' from resolve_pr_lgtm_approval.py")
    parser.add_argument("--github-output", default="", help="Optional path to $GITHUB_OUTPUT")
    args = parser.parse_args()

    repo_root = pathlib.Path(__file__).resolve().parents[1]
    policy = load_policy(repo_root)
    manifest_path = pathlib.Path(args.manifest).resolve()

    lgtm_flag: bool | None = None
    if args.lgtm_approved.strip().lower() == "true":
        lgtm_flag = True
    elif args.lgtm_approved.strip().lower() == "false":
        lgtm_flag = False

    validated = validate_manifest(
        manifest_path,
        policy,
        mode=args.mode,
        approver_ttl_override=args.approver_ttl,
        approver_budget_override=args.approver_budget,
        approver_budget_explicit_none=args.approver_budget_none.strip().lower() == "true",
        lgtm_approved=lgtm_flag,
    )
    if args.mode == "pre-deploy" and validated["approval_status"] == "REJECTED":
        validated["allow_deploy"] = False
        print(
            f"[GOVERNANCE GATE] Solicitação '{validated['workload_slug']}' marcada como REJECTED. Provisionamento bloqueado."
        )
    else:
        print(
            f"[GOVERNANCE GATE PASS] workload={validated['workload_slug']} "
            f"mode={validated['deploy_target_mode']} reaper={validated['reaper_policy']} "
            f"repo={validated['github_org']}/{validated['solution_repo']}@{validated['git_tag']} "
            f"(sha={validated['expected_commit_sha'][:8]}, db={validated['database_type']}, "
            f"alerts={validated['alert_emails_csv']}) "
            f"budget_brl=R$ {validated['budget_brl']} ttl={validated['ttl']} ({validated['ttl_mode']}) "
            f"est_daily=R$ {validated['estimated_daily_cost_brl']}/dia"
        )

    if args.github_output:
        out_path = pathlib.Path(args.github_output)
        with out_path.open("a", encoding="utf-8") as fh:
            for k, v in validated.items():
                val_str = "true" if v is True else ("false" if v is False else str(v))
                fh.write(f"{k}={val_str}\n")

    return 0


if __name__ == "__main__":
    sys.exit(main())
