#!/usr/bin/env python3
"""Mints a short-lived (1h) GitHub App installation token (`ghs_...`) with zero third-party pip deps.

Uses Python 3 stdlib + `openssl dgst -sha256 -sign` for RS256 JWT signing. Reads JSON credentials
from stdin (`--stdin`) or `GITHUB_APP_CREDENTIALS_JSON` env var, writes the private key strictly
to a `0o600` temporary file deleted in `finally:`, exchanges the JWT at GitHub REST API, and
prints ONLY the ephemeral installation token to stdout.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from typing import Any

DEFAULT_ORG = "gemini-enterprise-sdlc-org"
GITHUB_API_BASE = "https://api.github.com"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def parse_credentials(raw_json: str) -> tuple[str, str, str]:
    """Extracts `(app_id, private_key_pem, installation_id)` from JSON payload."""
    text = (raw_json or "").strip()
    if not text:
        raise ValueError("Empty GitHub App credentials payload.")
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("GitHub App credentials payload must be a JSON object.")

    app_id = str(data.get("app_id") or data.get("id") or "").strip()
    pem = str(data.get("private_key") or data.get("pem") or "").strip()
    inst_id = str(data.get("installation_id") or "").strip()

    if not app_id or not app_id.isdigit():
        raise ValueError("Missing or non-numeric app_id/id in GitHub App credentials.")
    if not pem:
        raise ValueError("Missing private_key/pem in GitHub App credentials.")

    pem = pem.replace("\\n", "\n").strip() + "\n"
    if "BEGIN" not in pem or "PRIVATE KEY" not in pem:
        raise ValueError("Invalid PEM private key format in GitHub App credentials.")

    return app_id, pem, inst_id


def sign_rs256_jwt(app_id: str, private_key_pem: str, now_ts: int | None = None) -> str:
    """Signs a GitHub App RS256 JWT using `openssl dgst -sha256 -sign` and a 0o600 temp key file."""
    openssl_bin = shutil.which("openssl")
    if not openssl_bin:
        raise RuntimeError("Required binary openssl not found in PATH.")

    now = int(now_ts if now_ts is not None else time.time())
    header = {"alg": "RS256", "typ": "JWT"}
    payload = {"iat": now - 60, "exp": now + 540, "iss": str(app_id)}
    header_b64 = _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    payload_b64 = _b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_str = f"{header_b64}.{payload_b64}"
    signing_input = signing_str.encode("ascii")

    tmp_dir = tempfile.mkdtemp(prefix="gh-app-jwt-")
    key_path = os.path.join(tmp_dir, "key.pem")
    try:
        os.chmod(tmp_dir, 0o700)
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(private_key_pem)
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise

        proc = subprocess.run(
            [openssl_bin, "dgst", "-sha256", "-sign", key_path],
            input=signing_input,
            capture_output=True,
            check=False,
            timeout=15,
        )
        if proc.returncode != 0 or not proc.stdout:
            raise RuntimeError(
                f"openssl RS256 signing failed (exit={proc.returncode})."
            )
        signature = _b64url(proc.stdout)
        return f"{signing_str}.{signature}"
    finally:
        try:
            if os.path.exists(key_path):
                os.unlink(key_path)
        except OSError:
            pass
        try:
            os.rmdir(tmp_dir)
        except OSError:
            pass


def _github_json_request(
    url: str,
    jwt_token: str,
    method: str = "GET",
    body: bytes | None = None,
) -> Any:
    headers = {
        "Authorization": f"Bearer {jwt_token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "sdlc-factory-bot-minter/1.0",
    }
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def discover_installation_id(jwt_token: str, target_org: str = DEFAULT_ORG) -> str:
    """Discovers the installation ID matching `target_org` via `GET /app/installations`."""
    items = _github_json_request(f"{GITHUB_API_BASE}/app/installations", jwt_token, method="GET")
    if not isinstance(items, list) or not items:
        raise RuntimeError("No GitHub App installations found.")
    want = (target_org or "").strip().lower()
    if want:
        for item in items:
            if not isinstance(item, dict):
                continue
            login = str((item.get("account") or {}).get("login") or "").strip().lower()
            if login == want:
                inst_id = str(item.get("id") or "").strip()
                if inst_id.isdigit():
                    return inst_id
    if len(items) == 1 and isinstance(items[0], dict):
        inst_id = str(items[0].get("id") or "").strip()
        if inst_id.isdigit():
            return inst_id
    raise RuntimeError(f"Could not locate GitHub App installation matching org {target_org!r}.")


def mint_installation_token(
    raw_credentials_json: str,
    target_org: str = DEFAULT_ORG,
    now_ts: int | None = None,
) -> str:
    """Mints an ephemeral GitHub App installation token (`ghs_...`)."""
    app_id, pem, inst_id = parse_credentials(raw_credentials_json)
    jwt_token = sign_rs256_jwt(app_id, pem, now_ts=now_ts)
    if not inst_id or not inst_id.isdigit():
        inst_id = discover_installation_id(jwt_token, target_org=target_org)
    resp = _github_json_request(
        f"{GITHUB_API_BASE}/app/installations/{inst_id}/access_tokens",
        jwt_token,
        method="POST",
        body=b"{}",
    )
    token = str((resp or {}).get("token") or "").strip()
    if not token:
        raise RuntimeError("GitHub API returned empty installation access token.")
    return token


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Mint an ephemeral GitHub App installation access token (zero pip deps)."
    )
    parser.add_argument(
        "--stdin",
        action="store_true",
        help="Read GitHub App credentials JSON from stdin instead of GITHUB_APP_CREDENTIALS_JSON.",
    )
    parser.add_argument(
        "--org",
        default=os.environ.get("SDLC_GITHUB_ORG", DEFAULT_ORG),
        help="Target GitHub organization if installation_id is omitted in credentials JSON.",
    )
    args = parser.parse_args(argv)

    try:
        if args.stdin:
            raw_json = sys.stdin.read()
        else:
            raw_json = os.environ.get("GITHUB_APP_CREDENTIALS_JSON", "")
        token = mint_installation_token(raw_json, target_org=args.org)
    except urllib.error.HTTPError as exc:
        print(f"ERROR: GitHub API returned HTTP {exc.code} while minting installation token.", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"ERROR: Failed to mint GitHub App installation token: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    sys.stdout.write(token + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
