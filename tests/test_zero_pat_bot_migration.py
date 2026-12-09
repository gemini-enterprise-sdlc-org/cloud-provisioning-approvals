"""Unit tests for Zero-PAT GitHub App token minting and zero legacy PAT references."""

from __future__ import annotations

import base64
import io
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import apply_lifecycle_override as lifecycle  # noqa: E402
import mint_github_app_token as minter  # noqa: E402


def _generate_test_rsa_key() -> str:
    with tempfile.TemporaryDirectory() as tmp:
        key_file = pathlib.Path(tmp) / "rsa.pem"
        subprocess.run(
            ["openssl", "genrsa", "-out", str(key_file), "2048"],
            check=True,
            capture_output=True,
        )
        return key_file.read_text(encoding="utf-8")


def _b64url_decode(segment: str) -> bytes:
    pad = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + pad)


class TestMintGitHubAppToken(unittest.TestCase):
    def test_parse_credentials_supports_aliases(self) -> None:
        key_pem = "-----BEGIN RSA PRIVATE KEY-----\\nABC\\n-----END RSA PRIVATE KEY-----"
        app_id, pem, inst = minter.parse_credentials(
            json.dumps({"id": 5882938, "private_key": key_pem, "installation_id": "184885985"})
        )
        self.assertEqual(app_id, "5882938")
        self.assertEqual(inst, "184885985")
        self.assertIn("\nABC\n", pem)

    def test_sign_rs256_jwt_produces_valid_three_part_jwt(self) -> None:
        pem = _generate_test_rsa_key()
        token = minter.sign_rs256_jwt("5882938", pem, now_ts=1790000000)
        parts = token.split(".")
        self.assertEqual(len(parts), 3)
        header = json.loads(_b64url_decode(parts[0]).decode("utf-8"))
        payload = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
        self.assertEqual(header, {"alg": "RS256", "typ": "JWT"})
        self.assertEqual(payload["iss"], "5882938")
        self.assertEqual(payload["iat"], 1790000000 - 60)
        self.assertEqual(payload["exp"], 1790000000 + 540)

    def test_mint_installation_token_discovers_installation_when_omitted(self) -> None:
        pem = _generate_test_rsa_key()
        creds = json.dumps({"app_id": "5882938", "pem": pem})
        calls: list[tuple[str, str]] = []

        def fake_req(url: str, jwt_token: str, method: str = "GET", body: bytes | None = None):
            calls.append((method, url))
            self.assertEqual(len(jwt_token.split(".")), 3)
            if url.endswith("/app/installations"):
                return [
                    {"id": 999, "account": {"login": "other-org"}},
                    {"id": 184885985, "account": {"login": "gemini-enterprise-sdlc-org"}},
                ]
            if url.endswith("/app/installations/184885985/access_tokens"):
                return {"token": "ghs_ephemeral_bot_token_12345"}
            raise AssertionError(f"Unexpected URL: {url}")

        with mock.patch.object(minter, "_github_json_request", side_effect=fake_req):
            tok = minter.mint_installation_token(creds, target_org="gemini-enterprise-sdlc-org")
        self.assertEqual(tok, "ghs_ephemeral_bot_token_12345")
        self.assertEqual(len(calls), 2)

    def test_cli_stdin_prints_only_token(self) -> None:
        pem = _generate_test_rsa_key()
        creds = json.dumps({"app_id": "5882938", "pem": pem, "installation_id": "184885985"})
        fake_stdout = io.StringIO()
        fake_stdin = io.StringIO(creds)
        with (
            mock.patch.object(minter, "_github_json_request", return_value={"token": "ghs_only_token_output"}),
            mock.patch.object(sys, "stdin", fake_stdin),
            mock.patch.object(sys, "stdout", fake_stdout),
        ):
            rc = minter.main(["--stdin"])
        self.assertEqual(rc, 0)
        self.assertEqual(fake_stdout.getvalue(), "ghs_only_token_output\n")


class TestZeroPatRepositoryInvariants(unittest.TestCase):
    def test_zero_legacy_pat_references_in_workflows_scripts_and_docs(self) -> None:
        targets = (
            sorted((REPO_ROOT / ".github" / "workflows").glob("*.yml"))
            + sorted((REPO_ROOT / "scripts").glob("*.sh"))
            + sorted((REPO_ROOT / "scripts").glob("*.py"))
            + sorted((REPO_ROOT / "docs").glob("*.md"))
        )
        self.assertTrue(targets)
        offenders: list[str] = []
        for path in targets:
            text = path.read_text(encoding="utf-8")
            if "sdlc-github-org-pat" in text:
                offenders.append(str(path.relative_to(REPO_ROOT)))
        self.assertEqual(offenders, [], f"Found legacy PAT references in: {offenders}")

    def test_no_cloud_scheduler_http_job_created_with_static_token(self) -> None:
        prov = (REPO_ROOT / "scripts" / "provision_workload.sh").read_text(encoding="utf-8")
        self.assertNotIn("scheduler jobs create http", prov)
        self.assertIn("sdlc-manifest-hmac-secret", prov)
        self.assertIn("sdlc-github-app-credentials", prov)

        note = lifecycle.recreate_scheduler(
            {"target_gcp_project": "ernani-demo-argolis", "region": "southamerica-east1"},
            "demo-app",
            1790003600,
            "1h",
            "ghs_ephemeral_token",
        )
        self.assertIn("Zero-PAT", note)

    def test_workflows_commit_as_bot_and_mask_tokens(self) -> None:
        for wf_name in (
            "provision-approved-workload.yml",
            "ttl-and-budget-teardown.yml",
            "workload-lifecycle-override.yml",
        ):
            text = (REPO_ROOT / ".github" / "workflows" / wf_name).read_text(encoding="utf-8")
            self.assertIn("sdlc-factory-bot-70819f[bot]", text, wf_name)
            self.assertIn(
                "5882938+sdlc-factory-bot-70819f[bot]@users.noreply.github.com",
                text,
                wf_name,
            )
            self.assertIn("scripts/mint_github_app_token.py --stdin", text, wf_name)
            self.assertIn("::add-mask::", text, wf_name)


if __name__ == "__main__":
    unittest.main()
