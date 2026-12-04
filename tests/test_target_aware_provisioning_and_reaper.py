"""Deterministic unit tests for target-aware provisioning policy, HMAC anti-drift,
in-place redeploy wiring, and ironclad `protect_inplace` reaper guards.

Run with: `python3 -m unittest tests/test_target_aware_provisioning_and_reaper.py -v`
"""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from typing import Any
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def _load_script(name: str) -> Any:
    path = SCRIPTS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


enforce_mod = _load_script("enforce_provisioning_policy")
teardown_mod = _load_script("teardown_expired_workloads")
reaper_check_mod = _load_script("update_cost_ledger_and_check_reaper")

TEST_HMAC_SECRET = "test-deterministic-hmac-key-v150"


def _write_sealed_request(
    req_dir: pathlib.Path,
    *,
    overrides: dict[str, Any] | None = None,
    hmac_secret: str = TEST_HMAC_SECRET,
    omit_deploy_target_from_seal: bool = False,
) -> pathlib.Path:
    req_dir.mkdir(parents=True, exist_ok=True)
    approval_text = (
        "# Approval Request\n\n"
        "Solicitação auditada de provisionamento / redeploy governado em ernani-demo-argolis com validações completas.\n"
    )
    arch_text = (
        "# Architecture Review\n\n"
        "Revisão arquitetural completa com análise de segurança, FinOps, testes unitários e isolamento de workload.\n"
    )
    prd_text = (
        "# PRD\n\n"
        "Especificação funcional e não-funcional completa para provisionamento governado em ernani-demo-argolis.\n"
    )

    manifest: dict[str, Any] = {
        "schema_version": "1.5.0",
        "workload_slug": "gov-procurement-isv-radar",
        "request_type": "brownfield_repo_review",
        "github_org": "gemini-enterprise-sdlc-org",
        "solution_repo": "gov-procurement-isv-radar",
        "git_branch": "main",
        "git_tag": "GCP_DEPLOYED_VERSION",
        "expected_commit_sha": "2cf86bb1234567890abcdef1234567890abcdef1",
        "target_gcp_project": "ernani-demo-argolis",
        "region": "us-central1",
        "provisioner_service_account": "sdlc-provisioner-sa@ernani-demo-argolis.iam.gserviceaccount.com",
        "budget_brl": 0.0,
        "ttl": "indefinido",
        "ttl_minutes": 0,
        "database_type": "none",
        "enable_redis": False,
        "observability_sre": {
            "alert_emails": ["ops@example.com"],
            "slo_availability_goal": 0.995,
            "slo_latency_p95_ms": 1500,
        },
        "teardown_mode": "terraform_destroy_workload_only",
        "sarif_security_verdict": "PASS",
        "approval_status": "PENDING_LGTM_AND_TTL",
        "estimated_daily_cost_brl": 1.25,
        "estimated_monthly_cost_brl": 37.50,
    }
    if overrides:
        manifest.update(overrides)

    (req_dir / "APPROVAL_REQUEST.md").write_text(approval_text, encoding="utf-8")
    if manifest["request_type"] == "greenfield_new_project":
        comp_text = prd_text
        (req_dir / "PRD.md").write_text(prd_text, encoding="utf-8")
    else:
        comp_text = arch_text
        (req_dir / "ARCHITECTURE_REVIEW.md").write_text(arch_text, encoding="utf-8")

    canonical_fields = [
        "schema_version",
        "workload_slug",
        "request_type",
        "github_org",
        "solution_repo",
        "git_branch",
        "git_tag",
        "expected_commit_sha",
        "target_gcp_project",
        "region",
        "provisioner_service_account",
        "budget_brl",
        "ttl",
        "ttl_minutes",
        "database_type",
        "enable_redis",
        "observability_sre",
        "teardown_mode",
        "sarif_security_verdict",
    ]
    if "deploy_target" in manifest and not omit_deploy_target_from_seal:
        canonical_fields.append("deploy_target")

    canonical_payload = json.dumps(
        {k: manifest.get(k) for k in canonical_fields},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    canonical_sha = hashlib.sha256(canonical_payload.encode("utf-8")).hexdigest()
    docs_sha = hashlib.sha256(
        (comp_text.strip() + "\n---\n" + approval_text.strip()).encode("utf-8")
    ).hexdigest()
    sig = hmac.new(
        hmac_secret.encode("utf-8"),
        f"{canonical_sha}:{docs_sha}:{manifest['expected_commit_sha']}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    manifest["integrity_seal"] = {
        "canonical_fields": canonical_fields,
        "canonical_payload_sha256": canonical_sha,
        "companion_docs_sha256": docs_sha,
        "hmac_sha256_signature": sig,
    }
    manifest_path = req_dir / "approval-manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return manifest_path


class TestEnforceProvisioningPolicyTargetAware(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = enforce_mod.load_policy(REPO_ROOT)

    def test_backward_compatible_default_cloud_run_sandbox_new(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mpath = _write_sealed_request(
                pathlib.Path(tmp) / "sandbox-app",
                overrides={
                    "workload_slug": "sandbox-app",
                    "request_type": "greenfield_new_project",
                    "solution_repo": "sandbox-app",
                    "database_type": "postgresql",
                    "ttl": "7d",
                    "ttl_minutes": 10080,
                },
            )
            with mock.patch.dict(os.environ, {"MANIFEST_HMAC_SECRET": TEST_HMAC_SECRET}):
                res = enforce_mod.validate_manifest(mpath, self.policy, mode="pre-deploy", lgtm_approved=True)
            self.assertEqual(res["deploy_target_mode"], "cloud_run_sandbox_new")
            self.assertEqual(res["reaper_policy"], "ephemeral_sandbox")
            self.assertEqual(res["code_pr_url"], "")
            self.assertEqual(res["existing_reasoning_engine_id"], "")
            self.assertEqual(res["existing_region"], "")
            self.assertEqual(res["existing_cloud_run_service"], "")
            self.assertEqual(res["existing_cloud_run_region"], "")
            self.assertEqual(res["companion_cloud_run_services_json"], "[]")
            self.assertTrue(res["allow_deploy"])

    def test_vertex_agent_engine_inplace_update_valid_and_github_output(self) -> None:
        companions = [
            {
                "service": "gov-pncp-lexml-mcp",
                "region": "southamerica-east1",
                "source_dir": "mcp_servers/pncp_lexml_mcp",
            },
            {
                "service": "gov-sow-validator-mcp",
                "region": "southamerica-east1",
                "source_dir": "mcp_servers/sow_validator_mcp",
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            mpath = _write_sealed_request(
                pathlib.Path(tmp) / "gov-procurement-isv-radar",
                overrides={
                    "teardown_mode": "protect_inplace_no_destroy",
                    "deploy_target": {
                        "mode": "vertex_agent_engine_inplace_update",
                        "reaper_policy": "protect_inplace",
                        "code_pr_url": "https://github.com/gemini-enterprise-sdlc-org/gov-procurement-isv-radar/pull/12",
                        "existing_target": {
                            "reasoning_engine_id": "5308590847850184704",
                            "region": "us-central1",
                        },
                        "companion_cloud_run_services": companions,
                    },
                },
            )
            out_file = pathlib.Path(tmp) / "github_output.txt"
            env = dict(os.environ, MANIFEST_HMAC_SECRET=TEST_HMAC_SECRET)
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "enforce_provisioning_policy.py"),
                    "--mode",
                    "pre-deploy",
                    "--manifest",
                    str(mpath),
                    "--approver-ttl",
                    "indefinido",
                    "--lgtm-approved",
                    "true",
                    "--github-output",
                    str(out_file),
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            kv = dict(
                line.split("=", 1)
                for line in out_file.read_text(encoding="utf-8").splitlines()
                if "=" in line
            )
            self.assertEqual(kv["deploy_target_mode"], "vertex_agent_engine_inplace_update")
            self.assertEqual(kv["reaper_policy"], "protect_inplace")
            self.assertEqual(
                kv["code_pr_url"],
                "https://github.com/gemini-enterprise-sdlc-org/gov-procurement-isv-radar/pull/12",
            )
            self.assertEqual(kv["existing_reasoning_engine_id"], "5308590847850184704")
            self.assertEqual(kv["existing_region"], "us-central1")
            self.assertEqual(kv["existing_cloud_run_service"], "")
            self.assertEqual(kv["existing_cloud_run_region"], "")
            self.assertNotIn("\n", kv["companion_cloud_run_services_json"])
            self.assertEqual(json.loads(kv["companion_cloud_run_services_json"]), companions)

    def test_vertex_agent_engine_accepts_full_resource_name_and_legacy_teardown_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mpath = _write_sealed_request(
                pathlib.Path(tmp) / "gov-procurement-isv-radar",
                overrides={
                    "teardown_mode": "terraform_destroy_workload_only",
                    "deploy_target": {
                        "mode": "vertex_agent_engine_inplace_update",
                        "reaper_policy": "protect_inplace",
                        "existing_target": {
                            "reasoning_engine_id": "projects/270170641495/locations/us-central1/reasoningEngines/5308590847850184704",
                            "region": "us-central1",
                        },
                    },
                },
            )
            with mock.patch.dict(os.environ, {"MANIFEST_HMAC_SECRET": TEST_HMAC_SECRET}):
                res = enforce_mod.validate_manifest(mpath, self.policy, mode="validate-pr")
            self.assertEqual(
                res["existing_reasoning_engine_id"],
                "projects/270170641495/locations/us-central1/reasoningEngines/5308590847850184704",
            )

    def test_cloud_run_inplace_update_valid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mpath = _write_sealed_request(
                pathlib.Path(tmp) / "my-cloud-run-app",
                overrides={
                    "workload_slug": "my-cloud-run-app",
                    "solution_repo": "my-cloud-run-app",
                    "teardown_mode": "protect_inplace_no_destroy",
                    "deploy_target": {
                        "mode": "cloud_run_inplace_update",
                        "reaper_policy": "protect_inplace",
                        "code_pr_url": "https://github.com/gemini-enterprise-sdlc-org/my-cloud-run-app/pull/5",
                        "existing_target": {
                            "cloud_run_service": "my-cloud-run-svc",
                            "cloud_run_region": "southamerica-east1",
                        },
                    },
                },
            )
            with mock.patch.dict(os.environ, {"MANIFEST_HMAC_SECRET": TEST_HMAC_SECRET}):
                res = enforce_mod.validate_manifest(mpath, self.policy, mode="pre-deploy", lgtm_approved=True)
            self.assertEqual(res["deploy_target_mode"], "cloud_run_inplace_update")
            self.assertEqual(res["reaper_policy"], "protect_inplace")
            self.assertEqual(res["existing_cloud_run_service"], "my-cloud-run-svc")
            self.assertEqual(res["existing_cloud_run_region"], "southamerica-east1")

    def test_rejects_invalid_targets_and_wrong_reaper_policy(self) -> None:
        cases = [
            (
                "invalid_mode",
                {"deploy_target": {"mode": "gke_unsupported", "reaper_policy": "protect_inplace"}},
                "deploy_target.mode inválido",
            ),
            (
                "invalid_reaper_policy",
                {"deploy_target": {"mode": "cloud_run_sandbox_new", "reaper_policy": "never_reap"}},
                "deploy_target.reaper_policy inválido",
            ),
            (
                "agent_engine_missing_id",
                {
                    "teardown_mode": "protect_inplace_no_destroy",
                    "deploy_target": {
                        "mode": "vertex_agent_engine_inplace_update",
                        "reaper_policy": "protect_inplace",
                        "existing_target": {"region": "us-central1"},
                    },
                },
                "reasoning_engine_id inválido ou ausente",
            ),
            (
                "agent_engine_ephemeral_reaper_rejected",
                {
                    "teardown_mode": "protect_inplace_no_destroy",
                    "deploy_target": {
                        "mode": "vertex_agent_engine_inplace_update",
                        "reaper_policy": "ephemeral_sandbox",
                        "existing_target": {
                            "reasoning_engine_id": "5308590847850184704",
                            "region": "us-central1",
                        },
                    },
                },
                "reaper_policy deve ser estritamente 'protect_inplace'",
            ),
            (
                "cloud_run_inplace_missing_service",
                {
                    "teardown_mode": "protect_inplace_no_destroy",
                    "deploy_target": {
                        "mode": "cloud_run_inplace_update",
                        "reaper_policy": "protect_inplace",
                        "existing_target": {"cloud_run_region": "us-central1"},
                    },
                },
                "cloud_run_service inválido ou ausente",
            ),
            (
                "cloud_run_inplace_ephemeral_reaper_rejected",
                {
                    "teardown_mode": "protect_inplace_no_destroy",
                    "deploy_target": {
                        "mode": "cloud_run_inplace_update",
                        "reaper_policy": "ephemeral_sandbox",
                        "existing_target": {
                            "cloud_run_service": "my-svc",
                            "cloud_run_region": "us-central1",
                        },
                    },
                },
                "reaper_policy deve ser estritamente 'protect_inplace'",
            ),
            (
                "companion_path_traversal_rejected",
                {
                    "teardown_mode": "protect_inplace_no_destroy",
                    "deploy_target": {
                        "mode": "vertex_agent_engine_inplace_update",
                        "reaper_policy": "protect_inplace",
                        "existing_target": {
                            "reasoning_engine_id": "5308590847850184704",
                            "region": "us-central1",
                        },
                        "companion_cloud_run_services": [
                            {"service": "bad-svc", "region": "us-central1", "source_dir": "../etc/passwd"}
                        ],
                    },
                },
                "source_dir inválido",
            ),
        ]
        for label, overrides, expected_err in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                mpath = _write_sealed_request(pathlib.Path(tmp) / "app", overrides=overrides)
                with mock.patch.dict(os.environ, {"MANIFEST_HMAC_SECRET": TEST_HMAC_SECRET}):
                    with self.assertRaises(ValueError) as ctx:
                        enforce_mod.validate_manifest(mpath, self.policy, mode="validate-pr")
                self.assertIn(expected_err, str(ctx.exception))

    def test_hmac_anti_drift_detects_tampered_deploy_target_and_unsigned_injection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mpath = _write_sealed_request(
                pathlib.Path(tmp) / "tamper",
                overrides={
                    "teardown_mode": "protect_inplace_no_destroy",
                    "deploy_target": {
                        "mode": "vertex_agent_engine_inplace_update",
                        "reaper_policy": "protect_inplace",
                        "existing_target": {
                            "reasoning_engine_id": "5308590847850184704",
                            "region": "us-central1",
                        },
                    },
                },
            )
            # 1. Tamper with reasoning_engine_id post-sealing
            data = json.loads(mpath.read_text(encoding="utf-8"))
            data["deploy_target"]["existing_target"]["reasoning_engine_id"] = "9999999999999999999"
            mpath.write_text(json.dumps(data, indent=2), encoding="utf-8")
            with mock.patch.dict(os.environ, {"MANIFEST_HMAC_SECRET": TEST_HMAC_SECRET}):
                with self.assertRaises(ValueError) as ctx:
                    enforce_mod.validate_manifest(mpath, self.policy, mode="pre-deploy", lgtm_approved=True)
            self.assertIn("VIOLAÇÃO DE INTEGRIDADE (ANTI-DRIFT)", str(ctx.exception))

        with tempfile.TemporaryDirectory() as tmp:
            # 2. Wrong HMAC key
            mpath = _write_sealed_request(
                pathlib.Path(tmp) / "badhmac",
                overrides={
                    "teardown_mode": "protect_inplace_no_destroy",
                    "deploy_target": {
                        "mode": "cloud_run_inplace_update",
                        "reaper_policy": "protect_inplace",
                        "existing_target": {
                            "cloud_run_service": "svc-ok",
                            "cloud_run_region": "us-central1",
                        },
                    },
                },
            )
            with mock.patch.dict(os.environ, {"MANIFEST_HMAC_SECRET": "wrong-secret"}):
                with self.assertRaises(ValueError) as ctx:
                    enforce_mod.validate_manifest(mpath, self.policy, mode="pre-deploy", lgtm_approved=True)
            self.assertIn("VIOLAÇÃO CRIPTOGRÁFICA HMAC-SHA256", str(ctx.exception))

        with tempfile.TemporaryDirectory() as tmp:
            # 3. Unsigned deploy_target omitted from canonical_fields
            mpath = _write_sealed_request(
                pathlib.Path(tmp) / "unsigned",
                overrides={
                    "teardown_mode": "protect_inplace_no_destroy",
                    "deploy_target": {
                        "mode": "cloud_run_inplace_update",
                        "reaper_policy": "protect_inplace",
                        "existing_target": {
                            "cloud_run_service": "svc-ok",
                            "cloud_run_region": "us-central1",
                        },
                    },
                },
                omit_deploy_target_from_seal=True,
            )
            with mock.patch.dict(os.environ, {"MANIFEST_HMAC_SECRET": TEST_HMAC_SECRET}):
                with self.assertRaises(ValueError) as ctx:
                    enforce_mod.validate_manifest(mpath, self.policy, mode="pre-deploy", lgtm_approved=True)
            self.assertIn("ausente em 'integrity_seal.canonical_fields'", str(ctx.exception))


class TestProtectInplaceReaperGuards(unittest.TestCase):
    def test_destroy_workload_skips_protect_inplace_and_no_destroy_leases(self) -> None:
        for idx, extra in enumerate(
            [
                {"reaper_policy": "protect_inplace", "teardown_mode": "terraform_destroy_workload_only"},
                {"reaper_policy": "ephemeral_sandbox", "teardown_mode": "protect_inplace_no_destroy"},
                {"reaper_policy": "protect_inplace", "teardown_mode": "protect_inplace_no_destroy"},
            ]
        ):
            with self.subTest(case=idx), tempfile.TemporaryDirectory() as tmp:
                lease_path = pathlib.Path(tmp) / "gov-procurement-isv-radar.json"
                lease_data = {
                    "workload_slug": "gov-procurement-isv-radar",
                    "status": "ACTIVE",
                    "target_gcp_project": "ernani-demo-argolis",
                    "region": "us-central1",
                    "expires_at_epoch": 1,  # artificially expired
                    "budget_brl": 10.0,
                    "accrued_cost_brl": 999.0,  # artificially over budget
                    **extra,
                }
                lease_path.write_text(json.dumps(lease_data, indent=2), encoding="utf-8")
                buf = io.StringIO()
                with mock.patch.object(teardown_mod.subprocess, "run") as mock_run, redirect_stdout(buf):
                    res = teardown_mod.destroy_workload(lease_path, reason="FORCE_TEST")
                mock_run.assert_not_called()
                self.assertEqual(res["status"], "PROTECTED_SKIPPED")
                self.assertIn("PROTECTED IN-PLACE WORKLOAD — skipping teardown", buf.getvalue())
                # Lease JSON must remain ACTIVE and untouched
                after = json.loads(lease_path.read_text(encoding="utf-8"))
                self.assertEqual(after["status"], "ACTIVE")

    def test_teardown_main_skips_protect_inplace_even_with_force_now(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_repo = pathlib.Path(tmp)
            leases_dir = fake_repo / "active-leases"
            leases_dir.mkdir(parents=True)
            lease_file = leases_dir / "gov-procurement-isv-radar.json"
            lease_file.write_text(
                json.dumps(
                    {
                        "workload_slug": "gov-procurement-isv-radar",
                        "status": "ACTIVE",
                        "deploy_target_mode": "vertex_agent_engine_inplace_update",
                        "reaper_policy": "protect_inplace",
                        "teardown_mode": "protect_inplace_no_destroy",
                        "target_gcp_project": "ernani-demo-argolis",
                        "expires_at_epoch": 1,
                        "budget_brl": 10.0,
                        "accrued_cost_brl": 500.0,
                    }
                ),
                encoding="utf-8",
            )
            gh_out = fake_repo / "gh_out.txt"
            fake_script_path = fake_repo / "scripts" / "teardown_expired_workloads.py"
            fake_script_path.parent.mkdir(parents=True)
            buf = io.StringIO()
            with (
                mock.patch.object(teardown_mod, "__file__", str(fake_script_path)),
                mock.patch.object(teardown_mod, "destroy_workload") as mock_destroy,
                mock.patch.object(
                    sys,
                    "argv",
                    [
                        "teardown_expired_workloads.py",
                        "--workload-slug",
                        "gov-procurement-isv-radar",
                        "--force-now",
                        "true",
                        "--github-output",
                        str(gh_out),
                    ],
                ),
                redirect_stdout(buf),
            ):
                rc = teardown_mod.main()
            self.assertEqual(rc, 0)
            mock_destroy.assert_not_called()
            self.assertIn("PROTECTED IN-PLACE WORKLOAD — skipping teardown", buf.getvalue())
            out_txt = gh_out.read_text(encoding="utf-8")
            self.assertIn("destroyed_count=0", out_txt)
            self.assertIn("destroyed_slugs=\n", out_txt)

    def test_update_cost_ledger_and_check_reaper_skips_protect_inplace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_repo = pathlib.Path(tmp)
            leases_dir = fake_repo / "active-leases"
            leases_dir.mkdir(parents=True)
            now_ts = 1_800_000_000

            # 1. Protected in-place lease with expired timestamp + exceeded budget
            (leases_dir / "gov-procurement-isv-radar.json").write_text(
                json.dumps(
                    {
                        "workload_slug": "gov-procurement-isv-radar",
                        "status": "ACTIVE",
                        "deploy_target_mode": "vertex_agent_engine_inplace_update",
                        "reaper_policy": "protect_inplace",
                        "teardown_mode": "protect_inplace_no_destroy",
                        "database_type": "none",
                        "enable_redis": False,
                        "deployed_at_epoch": now_ts - 7200,
                        "last_cost_accrual_epoch": now_ts - 3600,
                        "ttl": "1h",
                        "ttl_mode": "finite",
                        "expires_at_epoch": now_ts - 100,
                        "budget_brl": 10.0,
                        "accrued_cost_brl": 250.0,
                    }
                ),
                encoding="utf-8",
            )
            # 2. Ephemeral sandbox lease that IS expired
            (leases_dir / "ephemeral-demo.json").write_text(
                json.dumps(
                    {
                        "workload_slug": "ephemeral-demo",
                        "status": "ACTIVE",
                        "deploy_target_mode": "cloud_run_sandbox_new",
                        "reaper_policy": "ephemeral_sandbox",
                        "teardown_mode": "terraform_destroy_workload_only",
                        "database_type": "none",
                        "enable_redis": False,
                        "deployed_at_epoch": now_ts - 7200,
                        "last_cost_accrual_epoch": now_ts - 3600,
                        "ttl": "1h",
                        "ttl_mode": "finite",
                        "expires_at_epoch": now_ts - 100,
                        "budget_brl": 100.0,
                        "accrued_cost_brl": 1.0,
                    }
                ),
                encoding="utf-8",
            )

            buf = io.StringIO()
            with redirect_stdout(buf):
                # Force-target ONLY the protected lease: must NOT trigger teardown!
                res_protected = reaper_check_mod.run_cost_accrual_and_check(
                    fake_repo,
                    now_epoch=now_ts,
                    target_slug="gov-procurement-isv-radar",
                    force_now=True,
                )
            self.assertFalse(res_protected["needs_teardown"])
            self.assertEqual(res_protected["due_slugs"], [])
            self.assertNotIn("gov-procurement-isv-radar", res_protected["budget_exceeded_slugs"])
            self.assertIn("PROTECTED IN-PLACE WORKLOAD — skipping teardown", buf.getvalue())

            # Sweep all leases: ONLY ephemeral-demo is due; gov-procurement-isv-radar stays protected
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                res_all = reaper_check_mod.run_cost_accrual_and_check(
                    fake_repo,
                    now_epoch=now_ts,
                )
            self.assertTrue(res_all["needs_teardown"])
            self.assertEqual(res_all["due_slugs"], ["ephemeral-demo"])
            self.assertNotIn("gov-procurement-isv-radar", res_all["due_slugs"])


class TestProvisionShellAndWorkflowWiring(unittest.TestCase):
    def test_provision_workload_sh_syntax_and_target_branches(self) -> None:
        script_path = SCRIPTS_DIR / "provision_workload.sh"
        proc = subprocess.run(["bash", "-n", str(script_path)], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

        txt = script_path.read_text(encoding="utf-8")
        for needle in (
            "cloud_run_sandbox_new)",
            "vertex_agent_engine_inplace_update)",
            "cloud_run_inplace_update)",
            "remote_agent_runtime_id",
            "--deployment-target agent_runtime",
            "--update-only",
            "--no-confirm-project",
            "COMPANION_CLOUD_RUN_SERVICES_JSON",
            "protect_inplace_no_destroy",
        ):
            self.assertIn(needle, txt)

    def test_workflows_pass_target_aware_env_vars_and_avoid_unsafe_source(self) -> None:
        prov_wf = (REPO_ROOT / ".github" / "workflows" / "provision-approved-workload.yml").read_text(encoding="utf-8")
        for env_key in (
            "DEPLOY_TARGET_MODE",
            "REAPER_POLICY",
            "CODE_PR_URL",
            "EXISTING_REASONING_ENGINE_ID",
            "EXISTING_REGION",
            "EXISTING_CLOUD_RUN_SERVICE",
            "EXISTING_CLOUD_RUN_REGION",
            "COMPANION_CLOUD_RUN_SERVICES_JSON",
        ):
            self.assertIn(env_key, prov_wf)

        val_wf = (REPO_ROOT / ".github" / "workflows" / "validate-approval-pr.yml").read_text(encoding="utf-8")
        self.assertNotIn('source "${TMP_OUT}"', val_wf)
        self.assertNotIn('source "${LGTM_OUT}"', val_wf)
        self.assertIn("deploy_target_mode", val_wf)
        self.assertIn("reaper_policy", val_wf)
        self.assertIn("code_pr_url", val_wf)

    def test_ttl_sweeper_guards_optional_cost_ledger_git_add(self) -> None:
        wf_path = REPO_ROOT / ".github" / "workflows" / "ttl-and-budget-teardown.yml"
        wf_text = wf_path.read_text(encoding="utf-8")
        self.assertNotIn("git add -A active-leases/ cost-ledger/", wf_text)
        self.assertIn("for p in active-leases cost-ledger; do", wf_text)
        self.assertIn("git ls-files --error-unmatch", wf_text)

        # Extract the guarded loop and execute it in a real temp git repo without cost-ledger/
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
            (tmp_path / "active-leases").mkdir()
            (tmp_path / "active-leases" / ".gitkeep").write_text("", encoding="utf-8")
            script = (
                "set -euo pipefail\n"
                "for p in active-leases cost-ledger; do\n"
                "  if [ -e \"$p\" ] || git ls-files --error-unmatch -- \"$p\" >/dev/null 2>&1; then\n"
                "    git add -A -- \"$p\"\n"
                "  fi\n"
                "done\n"
            )
            proc = subprocess.run(["bash", "-c", script], cwd=tmp_path, capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
