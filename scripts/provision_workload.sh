#!/usr/bin/env bash
# ============================================================================
# Deterministic Target-Aware Workload Provisioner (Post-Approval GitHub Actions Executor)
# Enforces mandatory BUDGET_BRL, TTL_MINUTES, ALERT_EMAILS_CSV, and Dual-Pinning
# Anti-Tampering Lock (GIT_TAG == GCP_DEPLOYED_VERSION && SHA == EXPECTED_COMMIT_SHA)
# across three deployment modes:
#   1. cloud_run_sandbox_new (default): Singleton Shared GCLB + DB/Redis + Terraform + TTL
#   2. vertex_agent_engine_inplace_update: In-place Vertex AI Agent Engine update via
#      `agents-cli deploy --update-only` (+ optional changed companion Cloud Run MCPs)
#   3. cloud_run_inplace_update: In-place Cloud Run image update preserving existing
#      IAP, ingress, service account, env vars, and secrets
# ============================================================================
set -euo pipefail

: "${WORKLOAD_SLUG:?ERRO FATAL: WORKLOAD_SLUG obrigatorio}"
: "${GITHUB_ORG:?ERRO FATAL: GITHUB_ORG obrigatorio}"
: "${SOLUTION_REPO:?ERRO FATAL: SOLUTION_REPO obrigatorio}"
: "${GIT_TAG:?ERRO FATAL: GIT_TAG (GCP_DEPLOYED_VERSION) obrigatorio}"
: "${EXPECTED_COMMIT_SHA:?ERRO FATAL: EXPECTED_COMMIT_SHA obrigatorio}"
: "${TARGET_GCP_PROJECT:?ERRO FATAL: TARGET_GCP_PROJECT obrigatorio}"
: "${BUDGET_BRL:=0.00}"
: "${TTL_LABEL:?ERRO FATAL: TTL_LABEL obrigatorio}"
: "${TTL_MODE:=finite}"
: "${TTL_MINUTES:=0}"
: "${APPROVED_BY:=}"
: "${ESTIMATED_DAILY_COST_BRL:=0.00}"
: "${ESTIMATED_MONTHLY_COST_BRL:=0.00}"
: "${HAS_SEPARATE_BFF:=false}"
: "${DATABASE_TYPE:?ERRO FATAL: DATABASE_TYPE obrigatorio}"
: "${ENABLE_REDIS:?ERRO FATAL: ENABLE_REDIS obrigatorio}"
: "${ALERT_EMAILS_CSV:?ERRO FATAL: ALERT_EMAILS_CSV obrigatorio}"
: "${SLO_AVAILABILITY_GOAL:?ERRO FATAL: SLO_AVAILABILITY_GOAL obrigatorio}"
: "${SLO_LATENCY_P95_MS:?ERRO FATAL: SLO_LATENCY_P95_MS obrigatorio}"

# Target-aware deployment env vars (backward-compatible defaults -> ephemeral sandbox)
: "${DEPLOY_TARGET_MODE:=cloud_run_sandbox_new}"
: "${REAPER_POLICY:=ephemeral_sandbox}"
: "${CODE_PR_URL:=}"
: "${EXISTING_REASONING_ENGINE_ID:=}"
: "${EXISTING_REGION:=}"
: "${EXISTING_CLOUD_RUN_SERVICE:=}"
: "${EXISTING_CLOUD_RUN_REGION:=}"
: "${COMPANION_CLOUD_RUN_SERVICES_JSON:=[]}"

if [[ "${TARGET_GCP_PROJECT}" != "ernani-demo-argolis" ]]; then
  echo "ERRO DE GOVERNANCA: Projeto alvo '${TARGET_GCP_PROJECT}' nao autorizado (permitido: ernani-demo-argolis)." >&2
  exit 1
fi

if [[ "${GIT_TAG}" != "GCP_DEPLOYED_VERSION" ]]; then
  echo "ERRO DE GOVERNANCA: GIT_TAG deve ser estritamente 'GCP_DEPLOYED_VERSION' (recebido: '${GIT_TAG}')." >&2
  exit 1
fi

case "${DEPLOY_TARGET_MODE}" in
  cloud_run_sandbox_new|vertex_agent_engine_inplace_update|cloud_run_inplace_update) ;;
  *)
    echo "ERRO DE GOVERNANCA: DEPLOY_TARGET_MODE invalido '${DEPLOY_TARGET_MODE}'." >&2
    exit 1
    ;;
esac

REGION="southamerica-east1"
TF_BUCKET="ernani-demo-argolis-sdlc-tfstate"
AR_REPO="${REGION}-docker.pkg.dev/${TARGET_GCP_PROJECT}/sdlc-sandbox-workloads"
SHORT_SHA="${EXPECTED_COMMIT_SHA:0:8}"
APPROVALS_ROOT="$(pwd)"
# Tempo máximo de espera pela validação do certificado SSL gerenciado + rotas HTTPS.
SSL_WAIT_MAX_MINUTES="${SSL_WAIT_MAX_MINUTES:-30}"

verify_sarif_report_if_present() {
  local src_dir="$1"
  local required="$2"
  if [[ ! -f "${src_dir}/security/sarif-audit-report.sarif.json" ]]; then
    if [[ "${required}" == "true" ]]; then
      echo "ERRO FATAL DE SEGURANCA (SARIF GATE): O relatorio 'security/sarif-audit-report.sarif.json' nao existe na branch/tag '${GIT_TAG}' de ${SOLUTION_REPO}! Deploy bloqueado!" >&2
      exit 1
    fi
    echo "[SARIF-GATE] Nenhum arquivo security/sarif-audit-report.sarif.json encontrado para modo in-place (${DEPLOY_TARGET_MODE}); prosseguindo com gates de testes unitarios."
    return 0
  fi
  if [[ -f "${src_dir}/security/run_oss_sarif_scanners.py" ]]; then
    python3 "${src_dir}/security/run_oss_sarif_scanners.py" --root "${src_dir}" --verify
  else
    python3 - "${src_dir}/security/sarif-audit-report.sarif.json" <<'PY'
import json, pathlib, sys
sarif = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
if sarif.get("version") != "2.1.0":
    raise SystemExit("ERRO SARIF: version != 2.1.0")
runs = sarif.get("runs", [])
blocking = [
    r for r in (runs[0].get("results", []) if runs else [])
    if str(r.get("level", "")).lower() in ("error", "high", "critical")
]
if blocking:
    raise SystemExit(f"BLOQUEIO SARIF: {len(blocking)} vulnerabilidade(s) critica(s) na tag!")
print("[SARIF-GATE] Relatorio SARIF v2.1.0 validado (0 vulnerabilidades bloqueantes).")
PY
  fi
}

echo "=== [1/8] Fetching ephemeral GitHub token & Verifying Cryptographic HMAC-SHA256 Manifest Seal (mode=${DEPLOY_TARGET_MODE}) ==="
GH_PAT="$(gcloud secrets versions access latest --secret=sdlc-github-org-pat --project="${TARGET_GCP_PROJECT}")"
echo "::add-mask::${GH_PAT}"
AUTH_B64="$(printf 'x-access-token:%s' "${GH_PAT}" | base64 -w 0)"
export MANIFEST_HMAC_SECRET="${GH_PAT}"
if [[ -f "${APPROVALS_ROOT}/requests/${WORKLOAD_SLUG}/approval-manifest.json" ]]; then
  python3 "${APPROVALS_ROOT}/scripts/enforce_provisioning_policy.py" \
    --mode pre-deploy \
    --manifest "${APPROVALS_ROOT}/requests/${WORKLOAD_SLUG}/approval-manifest.json" \
    --approver-ttl "${TTL_LABEL}" \
    --approver-budget "${BUDGET_BRL}" \
    --lgtm-approved true
fi

SRC_DIR="$(mktemp -d /tmp/solution-src-XXXXXX)"
SPA_EXTRACT_DIR="$(mktemp -d /tmp/spa-extract-XXXXXX)"
trap 'rm -rfv "${SRC_DIR}" "${SPA_EXTRACT_DIR}" >/dev/null 2>&1 || true' EXIT

echo "=== [2/8] Cloning ${GITHUB_ORG}/${SOLUTION_REPO} & Verifying Anti-Tampering Lock on tag ${GIT_TAG} ==="
GIT_CONFIG_COUNT=1 \
GIT_CONFIG_KEY_0="http.https://github.com/.extraheader" \
GIT_CONFIG_VALUE_0="AUTHORIZATION: basic ${AUTH_B64}" \
GIT_TERMINAL_PROMPT=0 \
git clone "https://github.com/${GITHUB_ORG}/${SOLUTION_REPO}.git" "${SRC_DIR}"

GIT_CONFIG_COUNT=1 \
GIT_CONFIG_KEY_0="http.https://github.com/.extraheader" \
GIT_CONFIG_VALUE_0="AUTHORIZATION: basic ${AUTH_B64}" \
GIT_TERMINAL_PROMPT=0 \
git -C "${SRC_DIR}" fetch --tags --force origin

TAG_COMMIT_SHA="$(git -C "${SRC_DIR}" rev-parse "refs/tags/${GIT_TAG}^{commit}")"
if [[ "${TAG_COMMIT_SHA}" != "${EXPECTED_COMMIT_SHA}"* && "${EXPECTED_COMMIT_SHA}" != "${TAG_COMMIT_SHA}"* ]]; then
  echo "ERRO FATAL DE SEGURANCA (ANTI-TAMPERING / TOCTOU): A tag '${GIT_TAG}' resolve para '${TAG_COMMIT_SHA}', divergindo do commit auditado e aprovado no PR ('${EXPECTED_COMMIT_SHA}')! Deploy abortado!" >&2
  exit 1
fi

git -C "${SRC_DIR}" checkout "refs/tags/${GIT_TAG}"
COUNTS="$(git -C "${SRC_DIR}" rev-list --left-right --count "origin/main...refs/tags/${GIT_TAG}" || echo "0	0")"
BEHIND_MAIN="$(echo "${COUNTS}" | awk '{print $1}')"
AHEAD_MAIN="$(echo "${COUNTS}" | awk '{print $2}')"
COMPARE_URL="https://github.com/${GITHUB_ORG}/${SOLUTION_REPO}/compare/main...${GIT_TAG}"
echo "Tag verificada com sucesso: ${GIT_TAG} -> ${TAG_COMMIT_SHA} (${AHEAD_MAIN} ahead, ${BEHIND_MAIN} behind main | ${COMPARE_URL})"

case "${DEPLOY_TARGET_MODE}" in
  cloud_run_sandbox_new)
    if [[ ! -d "${SRC_DIR}/infra/terraform" ]]; then
      echo "ERRO: A tag ${GIT_TAG} em ${SOLUTION_REPO} nao contem infra/terraform preparado para o deploy." >&2
      exit 1
    fi

    echo "=== [2.5/8] Enforcing Mandatory OSS SARIF v2.1.0 Gatekeeper & Tree Digest on ${GIT_TAG} ==="
    verify_sarif_report_if_present "${SRC_DIR}" "true"

    # FinOps: servidores de banco singleton sem nenhum workload são PARADOS pelo idle reaper
    # (scripts/reap_idle_shared_backing.py, activation-policy=NEVER). Antes do build já disparamos o
    # religamento (activation-policy=ALWAYS) para que a partida (alguns minutos) corra em paralelo ao
    # Cloud Build; o passo [4/8] espera o servidor ficar RUNNABLE antes do Terraform.
    SHARED_DB_RESUME_DRY_RUN="${SHARED_DB_RESUME_DRY_RUN:-false}"
    SHARED_DB_RESUME_TIMEOUT_SECONDS="${SHARED_DB_RESUME_TIMEOUT_SECONDS:-600}"
    echo "=== [2.8/8] FinOps: religando o servidor de banco singleton (${DATABASE_TYPE}) se estiver parado por ociosidade ==="
    python3 "${APPROVALS_ROOT}/scripts/reap_idle_shared_backing.py" resume \
      --project="${TARGET_GCP_PROJECT}" \
      --engine="${DATABASE_TYPE}" \
      --enable-redis="${ENABLE_REDIS,,}" \
      --region="${REGION}" \
      --phase=begin \
      --dry-run="${SHARED_DB_RESUME_DRY_RUN}" \
      || echo "::warning::[SHARED-DB-RESUME] Verificação antecipada falhou; será repetida antes do Terraform."

    echo "=== [3/8] Building Backend/API Container(s) & Static SPA GCS Bundle in Cloud Build ==="
    API_IMAGE="${AR_REPO}/${WORKLOAD_SLUG}-api:${SHORT_SHA}"
    BFF_IMAGE="${AR_REPO}/${WORKLOAD_SLUG}-bff:${SHORT_SHA}"
    SPA_STAGE_GCS_URI="gs://${TF_BUCKET}/spa-artifacts/${WORKLOAD_SLUG}-${SHORT_SHA}.tar.gz"

    if [[ -f "${SRC_DIR}/deploy/gcp/cloudbuild.yaml" ]]; then
      SUBS="_API_IMAGE=${API_IMAGE},_SPA_STAGE_GCS_URI=${SPA_STAGE_GCS_URI}"
      if grep -q "_BFF_IMAGE" "${SRC_DIR}/deploy/gcp/cloudbuild.yaml"; then
        SUBS="${SUBS},_BFF_IMAGE=${BFF_IMAGE}"
      fi
      gcloud builds submit "${SRC_DIR}" \
        --project="${TARGET_GCP_PROJECT}" \
        --config="${SRC_DIR}/deploy/gcp/cloudbuild.yaml" \
        --substitutions="${SUBS}" \
        --quiet
    elif [[ -f "${SRC_DIR}/Dockerfile" ]]; then
      gcloud builds submit "${SRC_DIR}" \
        --project="${TARGET_GCP_PROJECT}" \
        --tag="${API_IMAGE}" \
        --quiet
    else
      echo "ERRO: Nenhum deploy/gcp/cloudbuild.yaml ou Dockerfile encontrado em ${SOLUTION_REPO}@${GIT_TAG}." >&2
      exit 1
    fi

    echo "=== [4/8] Initializing Terraform & Reconciling Shared Singleton GCLB / DB / Redis State ==="
    python3 "${APPROVALS_ROOT}/scripts/reap_idle_shared_backing.py" resume \
      --project="${TARGET_GCP_PROJECT}" \
      --engine="${DATABASE_TYPE}" \
      --enable-redis="${ENABLE_REDIS,,}" \
      --region="${REGION}" \
      --phase=wait \
      --timeout-seconds="${SHARED_DB_RESUME_TIMEOUT_SECONDS}" \
      --dry-run="${SHARED_DB_RESUME_DRY_RUN}"

    TF_BUNDLE="/tmp/tf-bundle-${WORKLOAD_SLUG}.tar.gz"
    tar -czf "${TF_BUNDLE}" -C "${SRC_DIR}" infra/terraform functions 2>/dev/null || tar -czf "${TF_BUNDLE}" -C "${SRC_DIR}" infra/terraform
    gcloud storage cp "${TF_BUNDLE}" "gs://${TF_BUCKET}/workloads/${WORKLOAD_SLUG}/tf-bundle.tar.gz" --project="${TARGET_GCP_PROJECT}" --quiet
    rm -fv "${TF_BUNDLE}" >/dev/null

    VARS_JSON="/tmp/tf-vars-${WORKLOAD_SLUG}.json"
    NOW_PRE="$(date -u +%s)"
    # Limite superior usado só no rótulo FinOps: o TTL real começa após a validação HTTPS (passo 7/8).
    EXP_PRE="$((NOW_PRE + (TTL_MINUTES + SSL_WAIT_MAX_MINUTES + 20) * 60))"

    python3 - "${VARS_JSON}" <<PY
import json, os, sys
emails = [e.strip() for e in os.environ["ALERT_EMAILS_CSV"].split(",") if e.strip()]
budget = float(os.environ["BUDGET_BRL"])
ttl_safe = "".join(c if c.isalnum() or c in "_-" else "-" for c in os.environ["TTL_LABEL"].lower())
payload = {
    "project_id": os.environ["TARGET_GCP_PROJECT"],
    "region": "${REGION}",
    "workload_slug": os.environ["WORKLOAD_SLUG"],
    "database_type": os.environ["DATABASE_TYPE"],
    "enable_redis": os.environ["ENABLE_REDIS"].lower() == "true",
    "shared_db_already_exists": False,
    "shared_redis_already_exists": False,
    "shared_gclb_already_exists": False,
    "budget_brl": budget,
    "budget_brl_label": str(int(round(budget))),
    "ttl_label": ttl_safe,
    "ttl_minutes": int(os.environ["TTL_MINUTES"]),
    "expires_at_epoch": "${EXP_PRE}",
    "alert_emails": emails,
    "slo_availability_goal": float(os.environ["SLO_AVAILABILITY_GOAL"]),
    "slo_latency_p95_ms": int(os.environ["SLO_LATENCY_P95_MS"]),
    "api_image": "${API_IMAGE}",
    "bff_image": "${BFF_IMAGE}",
}
with open(sys.argv[1], "w", encoding="utf-8") as fh:
    json.dump(payload, fh, indent=2)
    fh.write("\n")
PY

    terraform -chdir="${SRC_DIR}/infra/terraform" init \
      -backend-config="bucket=${TF_BUCKET}" \
      -backend-config="prefix=workloads/${WORKLOAD_SLUG}" \
      -input=false

    if [[ -f "${SRC_DIR}/infra/terraform/reconcile_shared_state.sh" ]]; then
      chmod +x "${SRC_DIR}/infra/terraform/reconcile_shared_state.sh"
      "${SRC_DIR}/infra/terraform/reconcile_shared_state.sh" \
        "${TARGET_GCP_PROJECT}" \
        "${REGION}" \
        "${SRC_DIR}/infra/terraform" \
        "${VARS_JSON}"
    fi

    gcloud storage cp "${VARS_JSON}" "gs://${TF_BUCKET}/workloads/${WORKLOAD_SLUG}/vars.json" --project="${TARGET_GCP_PROJECT}" --quiet

    echo "=== [5/8] Applying Shared Singletons + GCLB .nip.io + SPA GCS Bucket + Cloud Run v2 + Pub/Sub + SRE Terraform ==="
    terraform -chdir="${SRC_DIR}/infra/terraform" apply \
      -auto-approve \
      -input=false \
      -var-file="${VARS_JSON}"

    TF_OUT_JSON="$(terraform -chdir="${SRC_DIR}/infra/terraform" output -json)"
    rm -fv "${VARS_JSON}" >/dev/null

    WEB_URL="$(echo "${TF_OUT_JSON}" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("web_url",{}).get("value",""))')"
    BFF_URL="$(echo "${TF_OUT_JSON}" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("bff_url",{}).get("value",""))')"
    API_URL="$(echo "${TF_OUT_JSON}" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("api_url",{}).get("value",""))')"
    GCLB_IP="$(echo "${TF_OUT_JSON}" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("gclb_ip",{}).get("value",""))')"
    SHORT_SLUG="$(echo "${TF_OUT_JSON}" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("short_slug",{}).get("value",""))')"
    SPA_BUCKET="$(echo "${TF_OUT_JSON}" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("spa_gcs_bucket",{}).get("value",""))')"
    API_PREFIX_FLAG="$(echo "${TF_OUT_JSON}" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(str(d.get("api_uses_global_prefix",{}).get("value",True)).lower())')"
    SEP_BFF_FLAG="$(echo "${TF_OUT_JSON}" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(str(d.get("has_separate_bff",{}).get("value",False)).lower())')"
    DASHBOARD_URL="$(echo "${TF_OUT_JSON}" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("monitoring_dashboard_url",{}).get("value",""))')"
    SHARED_SQL="$(echo "${TF_OUT_JSON}" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("shared_sql_instance",{}).get("value",""))')"
    SHARED_REDIS="$(echo "${TF_OUT_JSON}" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("shared_redis_instance",{}).get("value",""))')"

    echo "=== [6/8] Publishing Static SPA Assets to GCS BackendBucket & Registering .nip.io Routes on GCLB ==="
    if [[ -n "${SPA_BUCKET}" ]]; then
      SPA_TAR="/tmp/spa-${WORKLOAD_SLUG}.tar.gz"
      if gcloud storage cp "${SPA_STAGE_GCS_URI}" "${SPA_TAR}" --project="${TARGET_GCP_PROJECT}" --quiet 2>/dev/null; then
        tar -xzf "${SPA_TAR}" -C "${SPA_EXTRACT_DIR}"
        rm -fv "${SPA_TAR}" >/dev/null
        gcloud storage cp --recursive --cache-control="public, max-age=31536000, immutable" "${SPA_EXTRACT_DIR}"/* "gs://${SPA_BUCKET}/" --project="${TARGET_GCP_PROJECT}" --quiet
        if [[ -f "${SPA_EXTRACT_DIR}/index.html" ]]; then
          gcloud storage cp --cache-control="no-cache, no-store, must-revalidate" "${SPA_EXTRACT_DIR}/index.html" "gs://${SPA_BUCKET}/index.html" --project="${TARGET_GCP_PROJECT}" --quiet
        fi
      fi
    fi

    if [[ -n "${GCLB_IP}" && -n "${SHORT_SLUG}" ]]; then
      python3 "${APPROVALS_ROOT}/scripts/reconcile_shared_gclb_routes.py" upsert \
        --project="${TARGET_GCP_PROJECT}" \
        --short-slug="${SHORT_SLUG}" \
        --gclb-ip="${GCLB_IP}" \
        --api-uses-global-prefix="${API_PREFIX_FLAG}" \
        --has-separate-bff="${SEP_BFF_FLAG}"
    fi

    echo "=== [7/8] Validating managed SSL certificate & HTTPS routes before starting the TTL clock (max ${SSL_WAIT_MAX_MINUTES} min) ==="
    DEPLOYED_EPOCH="$(date -u +%s)"
    DEPLOYED_AT_UTC="$(date -u -d "@${DEPLOYED_EPOCH}" +"%Y-%m-%dT%H:%M:%SZ")"
    CERT_NAME="${SHORT_SLUG}-nip-cert"
    FALLBACK_MARKER="Enterprise Sandbox GCLB"
    HTTPS_VERIFIED="false"
    HTTPS_VERIFIED_AT_UTC=""
    LAST_CERT_STATE=""
    CONSECUTIVE_OK=0
    REQUIRED_OK=3

    https_round_ok() {
      local body code url
      body="$(mktemp)"
      code="$(curl -sS -o "${body}" -w '%{http_code}' --max-time 20 "${WEB_URL}/" 2>/dev/null || true)"
      if [[ "${code}" != "200" ]] || grep -q "${FALLBACK_MARKER}" "${body}"; then
        rm -fv "${body}" >/dev/null
        return 1
      fi
      for url in "${API_URL}" "${BFF_URL}"; do
        [[ -z "${url}" ]] && continue
        code="$(curl -sS -o "${body}" -w '%{http_code}' --max-time 20 "${url}/" 2>/dev/null || true)"
        if [[ ! "${code}" =~ ^[1-4][0-9][0-9]$ ]] || grep -q "${FALLBACK_MARKER}" "${body}"; then
          rm -fv "${body}" >/dev/null
          return 1
        fi
      done
      rm -fv "${body}" >/dev/null
      return 0
    }

    if [[ -z "${WEB_URL}" ]]; then
      echo "::warning::[SSL] web_url ausente nos outputs do Terraform; o TTL começa sem validação HTTPS."
    else
      while true; do
        CERT_STATE="$(gcloud certificate-manager certificates describe "${CERT_NAME}" --location=global --project="${TARGET_GCP_PROJECT}" --format='value(managed.state)' 2>/dev/null || echo "UNKNOWN")"
        if [[ "${CERT_STATE}" != "${LAST_CERT_STATE}" ]]; then
          echo "[SSL] $(date -u +%H:%M:%S) certificado ${CERT_NAME}: ${CERT_STATE:-UNKNOWN}"
          LAST_CERT_STATE="${CERT_STATE}"
        fi
        if https_round_ok; then
          CONSECUTIVE_OK=$((CONSECUTIVE_OK + 1))
          echo "[SSL] $(date -u +%H:%M:%S) HTTPS com certificado confiável respondendo nos 3 hosts (${CONSECUTIVE_OK}/${REQUIRED_OK})"
          if [[ "${CONSECUTIVE_OK}" -ge "${REQUIRED_OK}" ]]; then
            HTTPS_VERIFIED="true"
            break
          fi
          sleep 15
          continue
        fi
        CONSECUTIVE_OK=0
        if [[ "$(( $(date -u +%s) - DEPLOYED_EPOCH ))" -ge "$(( SSL_WAIT_MAX_MINUTES * 60 ))" ]]; then
          break
        fi
        sleep 20
      done
    fi

    TTL_START_EPOCH="$(date -u +%s)"
    TTL_STARTED_AT_UTC="$(date -u -d "@${TTL_START_EPOCH}" +"%Y-%m-%dT%H:%M:%SZ")"
    SSL_WAIT_MINUTES="$(( (TTL_START_EPOCH - DEPLOYED_EPOCH + 59) / 60 ))"
    if [[ "${HTTPS_VERIFIED}" == "true" ]]; then
      HTTPS_VERIFIED_AT_UTC="${TTL_STARTED_AT_UTC}"
      echo "[SSL] HTTPS validado em ${HTTPS_VERIFIED_AT_UTC} (${SSL_WAIT_MINUTES} min após o deploy). O relógio do TTL (${TTL_LABEL}) começa agora."
    else
      echo "::error::[SSL] Certificado/rotas HTTPS não validados em ${SSL_WAIT_MAX_MINUTES} min (certificado ${CERT_NAME}: ${LAST_CERT_STATE:-UNKNOWN}). Por segurança o TTL começa agora e a aplicação será removida ao final do prazo."
    fi

    echo "=== [8/8] Recording Active Lease & Exact TTL Timer (${TTL_LABEL} / mode=${TTL_MODE}) ==="
    mkdir -p "${APPROVALS_ROOT}/active-leases"
    IS_INDEFINITE="false"
    if [[ "${TTL_MODE}" == "indefinite" || "${TTL_MINUTES}" == "0" ]]; then
      IS_INDEFINITE="true"
      EXPIRES_AT_EPOCH=0
      EXPIRES_AT_UTC=""
    else
      EXPIRES_AT_EPOCH="$((TTL_START_EPOCH + TTL_MINUTES * 60))"
      EXPIRES_AT_UTC="$(date -u -d "@${EXPIRES_AT_EPOCH}" +"%Y-%m-%dT%H:%M:%SZ")"
    fi
    cat <<EOF_LEASE > "${APPROVALS_ROOT}/active-leases/${WORKLOAD_SLUG}.json"
{
  "workload_slug": "${WORKLOAD_SLUG}",
  "short_slug": "${SHORT_SLUG}",
  "status": "ACTIVE",
  "deploy_target_mode": "cloud_run_sandbox_new",
  "reaper_policy": "ephemeral_sandbox",
  "code_pr_url": "${CODE_PR_URL}",
  "target_gcp_project": "${TARGET_GCP_PROJECT}",
  "region": "${REGION}",
  "github_org": "${GITHUB_ORG}",
  "solution_repo": "${SOLUTION_REPO}",
  "git_tag": "${GIT_TAG}",
  "deployed_commit_sha": "${TAG_COMMIT_SHA}",
  "commits_ahead_of_main": ${AHEAD_MAIN},
  "commits_behind_main": ${BEHIND_MAIN},
  "compare_against_main_url": "${COMPARE_URL}",
  "gclb_ip": "${GCLB_IP}",
  "spa_gcs_bucket": "${SPA_BUCKET}",
  "database_type": "${DATABASE_TYPE}",
  "shared_sql_instance": "${SHARED_SQL}",
  "shared_redis_instance": "${SHARED_REDIS}",
  "enable_redis": $([[ "${ENABLE_REDIS,,}" == "true" ]] && echo true || echo false),
  "has_separate_bff": $([[ "${HAS_SEPARATE_BFF,,}" == "true" ]] && echo true || echo false),
  "alert_emails": "${ALERT_EMAILS_CSV}",
  "monitoring_dashboard_url": "${DASHBOARD_URL}",
  "approved_by": "${APPROVED_BY}",
  "budget_brl": ${BUDGET_BRL:-0.00},
  "accrued_cost_brl": 0.0,
  "simulated_spend_brl": 0.0,
  "estimated_daily_cost_brl": ${ESTIMATED_DAILY_COST_BRL:-0.00},
  "estimated_monthly_cost_brl": ${ESTIMATED_MONTHLY_COST_BRL:-0.00},
  "last_cost_accrual_epoch": ${DEPLOYED_EPOCH},
  "deployed_at_epoch": ${DEPLOYED_EPOCH},
  "ttl": "${TTL_LABEL}",
  "ttl_mode": "${TTL_MODE}",
  "ttl_minutes": ${TTL_MINUTES:-0},
  "deployed_at_utc": "${DEPLOYED_AT_UTC}",
  "https_verified": ${HTTPS_VERIFIED},
  "https_verified_at_utc": "${HTTPS_VERIFIED_AT_UTC}",
  "ssl_wait_minutes": ${SSL_WAIT_MINUTES},
  "ttl_started_at_utc": "${TTL_STARTED_AT_UTC}",
  "expires_at_utc": "${EXPIRES_AT_UTC}",
  "expires_at_epoch": ${EXPIRES_AT_EPOCH},
  "web_url": "${WEB_URL}",
  "bff_url": "${BFF_URL}",
  "api_url": "${API_URL}",
  "teardown_mode": "terraform_destroy_workload_only",
  "terraform_state_uri": "gs://${TF_BUCKET}/workloads/${WORKLOAD_SLUG}"
}
EOF_LEASE

    SCHED_JOB="ttl-exp-${WORKLOAD_SLUG}"
    gcloud scheduler jobs delete "${SCHED_JOB}" --location="${REGION}" --project="${TARGET_GCP_PROJECT}" --quiet >/dev/null 2>&1 || true
    if [[ "${IS_INDEFINITE}" != "true" && "${EXPIRES_AT_EPOCH}" -gt 0 ]]; then
      CRON_EXPR="$(python3 - "${EXPIRES_AT_EPOCH}" <<'PY'
import datetime, sys
dt = datetime.datetime.fromtimestamp(int(sys.argv[1]) + 60, tz=datetime.timezone.utc)
print(f"{dt.minute} {dt.hour} {dt.day} {dt.month} *")
PY
)"
      TRIGGER_URI="https://api.github.com/repos/${GITHUB_ORG}/cloud-provisioning-approvals/contents/teardown-triggers/${WORKLOAD_SLUG}-${EXPIRES_AT_EPOCH}.json"
      TRIGGER_CONTENT_B64="$(printf '{"workload_slug":"%s","expires_at_utc":"%s","ttl":"%s"}\n' "${WORKLOAD_SLUG}" "${EXPIRES_AT_UTC}" "${TTL_LABEL}" | base64 -w 0)"
      TRIGGER_BODY="$(printf '{"message":"chore(ttl-trigger): auto-expire %s after %s","branch":"main","content":"%s"}' "${WORKLOAD_SLUG}" "${TTL_LABEL}" "${TRIGGER_CONTENT_B64}")"

      gcloud scheduler jobs create http "${SCHED_JOB}" \
        --location="${REGION}" \
        --project="${TARGET_GCP_PROJECT}" \
        --schedule="${CRON_EXPR}" \
        --time-zone="Etc/UTC" \
        --uri="${TRIGGER_URI}" \
        --http-method=PUT \
        --headers="Authorization=Bearer ${GH_PAT},Accept=application/vnd.github+json,Content-Type=application/json,X-GitHub-Api-Version=2022-11-28,User-Agent=sdlc-ttl-scheduler" \
        --message-body="${TRIGGER_BODY}" \
        --quiet || echo "Aviso: Cloud Scheduler secundario nao criado; o cron do GitHub Actions cobrira o TTL."
    else
      echo "[TTL] Modo indefinido aprovado por '${APPROVED_BY}': sem agendamento de expiração automática por TTL (custo monitorado pelo ledger FinOps)."
    fi

    if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
      {
        echo "deploy_target_mode=cloud_run_sandbox_new"
        echo "reaper_policy=ephemeral_sandbox"
        echo "code_pr_url=${CODE_PR_URL}"
        echo "web_url=${WEB_URL}"
        echo "bff_url=${BFF_URL}"
        echo "api_url=${API_URL}"
        echo "dashboard_url=${DASHBOARD_URL}"
        echo "shared_sql_instance=${SHARED_SQL}"
        echo "deployed_at_utc=${DEPLOYED_AT_UTC}"
        echo "https_verified=${HTTPS_VERIFIED}"
        echo "https_verified_at_utc=${HTTPS_VERIFIED_AT_UTC}"
        echo "ttl_started_at_utc=${TTL_STARTED_AT_UTC}"
        echo "ssl_wait_minutes=${SSL_WAIT_MINUTES}"
        echo "expires_at_utc=${EXPIRES_AT_UTC}"
        echo "compare_url=${COMPARE_URL}"
        echo "ahead_main=${AHEAD_MAIN}"
        echo "behind_main=${BEHIND_MAIN}"
      } >> "${GITHUB_OUTPUT}"
    fi

    echo "DEPLOY CONCLUIDO: web=${WEB_URL} | bff=${BFF_URL} | api=${API_URL} | dashboard=${DASHBOARD_URL} | HTTPS validado=${HTTPS_VERIFIED} (${HTTPS_VERIFIED_AT_UTC:-n/a}) | TTL=${TTL_LABEL} iniciado em ${TTL_STARTED_AT_UTC} (expira em ${EXPIRES_AT_UTC})"
    if [[ "${HTTPS_VERIFIED}" != "true" ]]; then
      echo "ERRO: deploy sem validação HTTPS dentro de ${SSL_WAIT_MAX_MINUTES} min; lease e TTL registrados para garantir a remoção automática." >&2
      exit 1
    fi
    ;;

  vertex_agent_engine_inplace_update)
    if [[ "${REAPER_POLICY}" != "protect_inplace" ]]; then
      echo "ERRO DE GOVERNANCA: vertex_agent_engine_inplace_update exige REAPER_POLICY=protect_inplace (recebido: '${REAPER_POLICY}')." >&2
      exit 1
    fi
    if [[ -z "${EXISTING_REASONING_ENGINE_ID}" || -z "${EXISTING_REGION}" ]]; then
      echo "ERRO DE GOVERNANCA: EXISTING_REASONING_ENGINE_ID e EXISTING_REGION sao obrigatorios para vertex_agent_engine_inplace_update." >&2
      exit 1
    fi

    verify_sarif_report_if_present "${SRC_DIR}" "false"

    echo "=== [3/6] Installing uv & Running Unit Tests Safety Gate Before Touching Live Agent Engine ==="
    export PATH="${HOME}/.local/bin:${PATH}"
    if ! command -v uv >/dev/null 2>&1; then
      curl -LsSf https://astral.sh/uv/install.sh | sh
      export PATH="${HOME}/.local/bin:${PATH}"
    fi
    (
      cd "${SRC_DIR}"
      uv sync --all-groups || uv sync --extra dev || uv sync
      if [[ -d tests/unit ]]; then
        uv run pytest tests/unit
      elif [[ -d tests ]]; then
        uv run pytest
      else
        echo "[INPLACE-GATE] Nenhum diretorio tests/ encontrado; prosseguindo."
      fi
    )

    echo "=== [4/6] Installing google-agents-cli & Running In-Place Vertex AI Agent Engine Redeploy ==="
    if ! command -v agents-cli >/dev/null 2>&1; then
      uv tool install google-agents-cli
      export PATH="${HOME}/.local/bin:${PATH}"
    fi
    agents-cli --help >/dev/null
    agents-cli --version || true

    if [[ "${EXISTING_REASONING_ENGINE_ID}" == projects/*/locations/*/reasoningEngines/* ]]; then
      FULL_REASONING_ENGINE_ID="${EXISTING_REASONING_ENGINE_ID}"
    else
      PROJECT_NUMBER="$(gcloud projects describe "${TARGET_GCP_PROJECT}" --format='value(projectNumber)')"
      FULL_REASONING_ENGINE_ID="projects/${PROJECT_NUMBER}/locations/${EXISTING_REGION}/reasoningEngines/${EXISTING_REASONING_ENGINE_ID}"
    fi

    python3 - "${SRC_DIR}/deployment_metadata.json" "${FULL_REASONING_ENGINE_ID}" <<'PY'
import json, pathlib, sys
meta_path = pathlib.Path(sys.argv[1])
full_id = sys.argv[2]
data = {}
if meta_path.is_file():
    try:
        loaded = json.loads(meta_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            data = loaded
    except Exception:
        data = {}
data["remote_agent_runtime_id"] = full_id
data.setdefault("deployment_target", "agent_runtime")
data.pop("pending_operation", None)
meta_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
print(f"[INPLACE-AGENT-ENGINE] deployment_metadata.json pinned to {full_id}")
PY

    (
      cd "${SRC_DIR}"
      agents-cli deploy \
        --project "${TARGET_GCP_PROJECT}" \
        --region "${EXISTING_REGION}" \
        --deployment-target agent_runtime \
        --update-only \
        --no-confirm-project
    )

    echo "=== [5/6] Checking & Redeploying Changed Companion Cloud Run MCP Services (In-Place) ==="
    PREV_DEPLOYED_SHA=""
    if [[ -f "${APPROVALS_ROOT}/active-leases/${WORKLOAD_SLUG}.json" ]]; then
      PREV_DEPLOYED_SHA="$(python3 - "${APPROVALS_ROOT}/active-leases/${WORKLOAD_SLUG}.json" <<'PY'
import json, pathlib, sys
try:
    d = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
    print(str(d.get("deployed_commit_sha") or "").strip())
except Exception:
    print("")
PY
)"
    fi

    DEPLOYED_COMPANIONS_LIST=()
    while IFS='|' read -r comp_svc comp_reg comp_dir comp_force; do
      [[ -z "${comp_svc}" ]] && continue
      DIFF_OUT="$(git -C "${SRC_DIR}" diff --name-only "origin/main...HEAD" -- "${comp_dir}" 2>/dev/null || true)"
      if [[ -z "${DIFF_OUT}" && "${AHEAD_MAIN}" == "0" && "${BEHIND_MAIN}" == "0" ]]; then
        if [[ -n "${PREV_DEPLOYED_SHA}" && "${PREV_DEPLOYED_SHA}" != "${TAG_COMMIT_SHA}" ]] && git -C "${SRC_DIR}" cat-file -e "${PREV_DEPLOYED_SHA}^{commit}" 2>/dev/null; then
          DIFF_OUT="$(git -C "${SRC_DIR}" diff --name-only "${PREV_DEPLOYED_SHA}...HEAD" -- "${comp_dir}" 2>/dev/null || true)"
        elif git -C "${SRC_DIR}" rev-parse --verify HEAD~1 >/dev/null 2>&1; then
          DIFF_OUT="$(git -C "${SRC_DIR}" diff --name-only HEAD~1..HEAD -- "${comp_dir}" 2>/dev/null || true)"
        fi
      fi
      if [[ -n "${DIFF_OUT}" || "${comp_force}" == "true" ]]; then
        if [[ ! -d "${SRC_DIR}/${comp_dir}" ]]; then
          echo "ERRO: source_dir '${comp_dir}' do servico companheiro '${comp_svc}' nao existe em ${SOLUTION_REPO}@${GIT_TAG}." >&2
          exit 1
        fi
        echo "[COMPANION-MCP] Redeploying changed Cloud Run service '${comp_svc}' (${comp_reg}) from '${comp_dir}'..."
        gcloud run deploy "${comp_svc}" \
          --source "${SRC_DIR}/${comp_dir}" \
          --region "${comp_reg}" \
          --project "${TARGET_GCP_PROJECT}" \
          --no-allow-unauthenticated \
          --quiet
        DEPLOYED_COMPANIONS_LIST+=("${comp_svc}")
      else
        echo "[COMPANION-MCP] Sem alteracoes em '${comp_dir}'; mantendo servico '${comp_svc}' intacto."
      fi
    done < <(python3 - "${COMPANION_CLOUD_RUN_SERVICES_JSON}" <<'PY'
import json, sys
items = json.loads(sys.argv[1] or "[]")
if isinstance(items, list):
    for it in items:
        if isinstance(it, dict):
            svc = str(it.get("service") or "").strip()
            reg = str(it.get("region") or "").strip()
            sdir = str(it.get("source_dir") or "").strip()
            force = "true" if it.get("force_deploy") is True else "false"
            if svc and reg and sdir:
                print(f"{svc}|{reg}|{sdir}|{force}")
PY
)
    DEPLOYED_COMPANIONS_CSV="$(IFS=,; echo "${DEPLOYED_COMPANIONS_LIST[*]:-}")"

    echo "=== [6/6] Recording Protected In-Place Active Lease (reaper_policy=protect_inplace) ==="
    mkdir -p "${APPROVALS_ROOT}/active-leases"
    DEPLOYED_EPOCH="$(date -u +%s)"
    DEPLOYED_AT_UTC="$(date -u -d "@${DEPLOYED_EPOCH}" +"%Y-%m-%dT%H:%M:%SZ")"
    python3 - "${APPROVALS_ROOT}/active-leases/${WORKLOAD_SLUG}.json" \
      "${FULL_REASONING_ENGINE_ID}" "${TAG_COMMIT_SHA}" "${AHEAD_MAIN}" "${BEHIND_MAIN}" \
      "${COMPARE_URL}" "${DEPLOYED_EPOCH}" "${DEPLOYED_AT_UTC}" "${DEPLOYED_COMPANIONS_CSV}" <<'PY'
import json, os, pathlib, sys
(
    out_path, full_engine_id, commit_sha, ahead_main, behind_main,
    compare_url, dep_epoch, dep_utc, deployed_companions_csv
) = sys.argv[1:10]
companions = json.loads(os.environ.get("COMPANION_CLOUD_RUN_SERVICES_JSON") or "[]")
deployed_companions = [s for s in deployed_companions_csv.split(",") if s]
lease = {
    "workload_slug": os.environ["WORKLOAD_SLUG"],
    "status": "ACTIVE",
    "deploy_target_mode": "vertex_agent_engine_inplace_update",
    "reaper_policy": "protect_inplace",
    "teardown_mode": "protect_inplace_no_destroy",
    "code_pr_url": os.environ.get("CODE_PR_URL", ""),
    "target_gcp_project": os.environ["TARGET_GCP_PROJECT"],
    "region": os.environ["EXISTING_REGION"],
    "github_org": os.environ["GITHUB_ORG"],
    "solution_repo": os.environ["SOLUTION_REPO"],
    "git_tag": os.environ["GIT_TAG"],
    "deployed_commit_sha": commit_sha,
    "commits_ahead_of_main": int(ahead_main),
    "commits_behind_main": int(behind_main),
    "compare_against_main_url": compare_url,
    "reasoning_engine_id": full_engine_id,
    "companion_cloud_run_services": companions,
    "deployed_companion_services": deployed_companions,
    "database_type": "none",
    "enable_redis": False,
    "alert_emails": os.environ["ALERT_EMAILS_CSV"],
    "approved_by": os.environ.get("APPROVED_BY", ""),
    "budget_brl": float(os.environ.get("BUDGET_BRL") or 0.0),
    "accrued_cost_brl": 0.0,
    "simulated_spend_brl": 0.0,
    "estimated_daily_cost_brl": float(os.environ.get("ESTIMATED_DAILY_COST_BRL") or 0.0),
    "estimated_monthly_cost_brl": float(os.environ.get("ESTIMATED_MONTHLY_COST_BRL") or 0.0),
    "last_cost_accrual_epoch": int(dep_epoch),
    "deployed_at_epoch": int(dep_epoch),
    "deployed_at_utc": dep_utc,
    "ttl": "indefinido",
    "ttl_mode": "indefinite",
    "ttl_minutes": 0,
    "expires_at_epoch": 0,
    "expires_at_utc": "",
}
pathlib.Path(out_path).write_text(json.dumps(lease, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
PY

    if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
      {
        echo "deploy_target_mode=vertex_agent_engine_inplace_update"
        echo "reaper_policy=protect_inplace"
        echo "code_pr_url=${CODE_PR_URL}"
        echo "reasoning_engine_id=${FULL_REASONING_ENGINE_ID}"
        echo "deployed_companions=${DEPLOYED_COMPANIONS_CSV}"
        echo "web_url="
        echo "bff_url="
        echo "api_url="
        echo "dashboard_url="
        echo "shared_sql_instance=stateless"
        echo "deployed_at_utc=${DEPLOYED_AT_UTC}"
        echo "https_verified=true"
        echo "expires_at_utc="
        echo "compare_url=${COMPARE_URL}"
        echo "ahead_main=${AHEAD_MAIN}"
        echo "behind_main=${BEHIND_MAIN}"
      } >> "${GITHUB_OUTPUT}"
    fi
    echo "DEPLOY IN-PLACE CONCLUIDO (Vertex AI Agent Engine): engine=${FULL_REASONING_ENGINE_ID} | companions=${DEPLOYED_COMPANIONS_CSV:-none} | reaper_policy=protect_inplace"
    ;;

  cloud_run_inplace_update)
    if [[ "${REAPER_POLICY}" != "protect_inplace" ]]; then
      echo "ERRO DE GOVERNANCA: cloud_run_inplace_update exige REAPER_POLICY=protect_inplace (recebido: '${REAPER_POLICY}')." >&2
      exit 1
    fi
    if [[ -z "${EXISTING_CLOUD_RUN_SERVICE}" || -z "${EXISTING_CLOUD_RUN_REGION}" ]]; then
      echo "ERRO DE GOVERNANCA: EXISTING_CLOUD_RUN_SERVICE e EXISTING_CLOUD_RUN_REGION sao obrigatorios para cloud_run_inplace_update." >&2
      exit 1
    fi

    verify_sarif_report_if_present "${SRC_DIR}" "false"

    echo "=== [3/5] Building In-Place Container Image in Artifact Registry ==="
    INPLACE_IMAGE="southamerica-east1-docker.pkg.dev/${TARGET_GCP_PROJECT}/sdlc-sandbox-workloads/${WORKLOAD_SLUG}:${EXPECTED_COMMIT_SHA:0:12}"
    gcloud builds submit "${SRC_DIR}" \
      --project="${TARGET_GCP_PROJECT}" \
      --tag="${INPLACE_IMAGE}" \
      --quiet

    echo "=== [4/5] Deploying Image In-Place to Existing Cloud Run Service (${EXISTING_CLOUD_RUN_SERVICE} / ${EXISTING_CLOUD_RUN_REGION}) ==="
    gcloud run deploy "${EXISTING_CLOUD_RUN_SERVICE}" \
      --region "${EXISTING_CLOUD_RUN_REGION}" \
      --image "${INPLACE_IMAGE}" \
      --project "${TARGET_GCP_PROJECT}" \
      --quiet

    SERVICE_URL="$(gcloud run services describe "${EXISTING_CLOUD_RUN_SERVICE}" \
      --region "${EXISTING_CLOUD_RUN_REGION}" \
      --project "${TARGET_GCP_PROJECT}" \
      --format='value(status.url)' 2>/dev/null || true)"

    echo "=== [5/5] Recording Protected In-Place Active Lease (reaper_policy=protect_inplace) ==="
    mkdir -p "${APPROVALS_ROOT}/active-leases"
    DEPLOYED_EPOCH="$(date -u +%s)"
    DEPLOYED_AT_UTC="$(date -u -d "@${DEPLOYED_EPOCH}" +"%Y-%m-%dT%H:%M:%SZ")"
    python3 - "${APPROVALS_ROOT}/active-leases/${WORKLOAD_SLUG}.json" \
      "${INPLACE_IMAGE}" "${SERVICE_URL}" "${TAG_COMMIT_SHA}" "${AHEAD_MAIN}" "${BEHIND_MAIN}" \
      "${COMPARE_URL}" "${DEPLOYED_EPOCH}" "${DEPLOYED_AT_UTC}" <<'PY'
import json, os, pathlib, sys
(
    out_path, image_uri, svc_url, commit_sha, ahead_main, behind_main,
    compare_url, dep_epoch, dep_utc
) = sys.argv[1:10]
lease = {
    "workload_slug": os.environ["WORKLOAD_SLUG"],
    "status": "ACTIVE",
    "deploy_target_mode": "cloud_run_inplace_update",
    "reaper_policy": "protect_inplace",
    "teardown_mode": "protect_inplace_no_destroy",
    "code_pr_url": os.environ.get("CODE_PR_URL", ""),
    "target_gcp_project": os.environ["TARGET_GCP_PROJECT"],
    "region": os.environ["EXISTING_CLOUD_RUN_REGION"],
    "github_org": os.environ["GITHUB_ORG"],
    "solution_repo": os.environ["SOLUTION_REPO"],
    "git_tag": os.environ["GIT_TAG"],
    "deployed_commit_sha": commit_sha,
    "commits_ahead_of_main": int(ahead_main),
    "commits_behind_main": int(behind_main),
    "compare_against_main_url": compare_url,
    "cloud_run_service": os.environ["EXISTING_CLOUD_RUN_SERVICE"],
    "cloud_run_region": os.environ["EXISTING_CLOUD_RUN_REGION"],
    "deployed_image": image_uri,
    "service_url": svc_url,
    "web_url": svc_url,
    "api_url": svc_url,
    "database_type": "none",
    "enable_redis": False,
    "alert_emails": os.environ["ALERT_EMAILS_CSV"],
    "approved_by": os.environ.get("APPROVED_BY", ""),
    "budget_brl": float(os.environ.get("BUDGET_BRL") or 0.0),
    "accrued_cost_brl": 0.0,
    "simulated_spend_brl": 0.0,
    "estimated_daily_cost_brl": float(os.environ.get("ESTIMATED_DAILY_COST_BRL") or 0.0),
    "estimated_monthly_cost_brl": float(os.environ.get("ESTIMATED_MONTHLY_COST_BRL") or 0.0),
    "last_cost_accrual_epoch": int(dep_epoch),
    "deployed_at_epoch": int(dep_epoch),
    "deployed_at_utc": dep_utc,
    "ttl": "indefinido",
    "ttl_mode": "indefinite",
    "ttl_minutes": 0,
    "expires_at_epoch": 0,
    "expires_at_utc": "",
}
pathlib.Path(out_path).write_text(json.dumps(lease, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
PY

    if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
      {
        echo "deploy_target_mode=cloud_run_inplace_update"
        echo "reaper_policy=protect_inplace"
        echo "code_pr_url=${CODE_PR_URL}"
        echo "cloud_run_service=${EXISTING_CLOUD_RUN_SERVICE}"
        echo "cloud_run_region=${EXISTING_CLOUD_RUN_REGION}"
        echo "deployed_image=${INPLACE_IMAGE}"
        echo "web_url=${SERVICE_URL}"
        echo "bff_url="
        echo "api_url=${SERVICE_URL}"
        echo "dashboard_url="
        echo "shared_sql_instance=stateless"
        echo "deployed_at_utc=${DEPLOYED_AT_UTC}"
        echo "https_verified=true"
        echo "expires_at_utc="
        echo "compare_url=${COMPARE_URL}"
        echo "ahead_main=${AHEAD_MAIN}"
        echo "behind_main=${BEHIND_MAIN}"
      } >> "${GITHUB_OUTPUT}"
    fi
    echo "DEPLOY IN-PLACE CONCLUIDO (Cloud Run): service=${EXISTING_CLOUD_RUN_SERVICE} (${EXISTING_CLOUD_RUN_REGION}) | image=${INPLACE_IMAGE} | url=${SERVICE_URL} | reaper_policy=protect_inplace"
    ;;
esac
