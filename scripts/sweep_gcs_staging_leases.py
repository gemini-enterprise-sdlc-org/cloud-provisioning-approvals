#!/usr/bin/env python3
"""Sweeps expired (>30d inactivity) OR deleted-GE-conversation (Vertex AI Session 404) GCS staging blobs.

Runs at $0/month inside the existing hourly `ttl-and-budget-teardown.yml` cron via OIDC WIF.
NEVER touches any GitHub repository or `ui-staging-repo-links/*.json`!
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

STAGING_MAX_RETENTION_SECONDS = 30 * 86400
_SAFE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


def _gcloud_access_token() -> str:
    if not shutil.which("gcloud"):
        return ""
    proc = subprocess.run(
        ["gcloud", "auth", "print-access-token"],
        check=False,
        capture_output=True,
        text=True,
    )
    return (proc.stdout or "").strip() if proc.returncode == 0 else ""


def check_vertex_session_exists(
    reasoning_engine: str,
    session_id: str,
    token: str,
) -> bool | None:
    re_name = (reasoning_engine or "").strip().strip("/")
    sid = (session_id or "").strip()
    if not re_name or not sid or not token:
        return None
    loc_m = re.search(r"/locations/([^/]+)/reasoningEngines/", re_name)
    loc = loc_m.group(1) if loc_m else "us-central1"
    url = f"https://{loc}-aiplatform.googleapis.com/v1beta1/{re_name}/sessions/{urllib.parse.quote(sid, safe='')}"
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return 200 <= resp.status < 300
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return False
        return None
    except Exception:
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Sweep expired or orphaned GCS UI staging leases.")
    parser.add_argument("--project", default="ernani-demo-argolis")
    parser.add_argument("--bucket", default="ernani-demo-argolis-sdlc-artifacts")
    parser.add_argument(
        "--reasoning-engine",
        default="projects/270170641495/locations/us-central1/reasoningEngines/401221963458019328",
    )
    parser.add_argument("--dry-run", default="false")
    args = parser.parse_args()

    dry_run = str(args.dry_run).strip().lower() == "true"
    bucket = args.bucket.strip().removeprefix("gs://").strip("/")
    if not bucket or not shutil.which("gcloud"):
        print("Skipping GCS staging sweep: bucket or gcloud unavailable.")
        return 0

    ls_proc = subprocess.run(
        ["gcloud", "storage", "ls", f"gs://{bucket}/ui-staging/*/lease.json", f"--project={args.project}"],
        check=False,
        capture_output=True,
        text=True,
    )
    if ls_proc.returncode != 0:
        print("Nenhum ui-staging/*/lease.json ativo no bucket.")
        return 0

    token = _gcloud_access_token()
    now_ts = int(time.time())
    purged: list[dict[str, Any]] = []
    retained = 0

    for line in (ls_proc.stdout or "").splitlines():
        uri = line.strip()
        if not uri.endswith("/lease.json"):
            continue
        m = re.search(r"/ui-staging/([^/]+)/lease\.json$", uri)
        if not m:
            continue
        slug = m.group(1)
        if not _SAFE_SLUG_RE.match(slug):
            continue
        cat_proc = subprocess.run(
            ["gcloud", "storage", "cat", uri, f"--project={args.project}"],
            check=False,
            capture_output=True,
            text=True,
        )
        if cat_proc.returncode != 0:
            continue
        try:
            lease = json.loads(cat_proc.stdout)
        except Exception:
            continue
        if not isinstance(lease, dict):
            continue

        exp_ts = int(lease.get("expires_at_epoch") or 0)
        last_act = int(lease.get("last_activity_epoch") or 0)
        if exp_ts <= 0 and last_act > 0:
            exp_ts = last_act + STAGING_MAX_RETENTION_SECONDS

        reason = ""
        if exp_ts > 0 and now_ts >= exp_ts:
            reason = "INACTIVITY_30D_EXPIRED"
        else:
            sid = str(lease.get("session_id") or "").strip()
            re_name = str(lease.get("reasoning_engine") or args.reasoning_engine).strip()
            if sid and re_name:
                if check_vertex_session_exists(re_name, sid, token) is False:
                    reason = "GE_CONVERSATION_DELETED"

        if not reason:
            retained += 1
            continue

        print(f"[STAGING-SWEEP] slug={slug} reason={reason} dry_run={dry_run}")
        if not dry_run:
            for target_uri, rec in (
                (f"gs://{bucket}/ui-staging/{slug}/", True),
                (f"gs://{bucket}/canvas/{slug}.html", False),
                (f"gs://{bucket}/diagrams/{slug}-4k.png", False),
            ):
                cmd = ["gcloud", "storage", "rm"]
                if rec:
                    cmd.append("--recursive")
                cmd.extend([target_uri, f"--project={args.project}", "--quiet"])
                subprocess.run(cmd, check=False, capture_output=True, text=True)
        purged.append({"slug": slug, "reason": reason, "github_repo": lease.get("github_repo", "")})

    print(json.dumps({"purged": purged, "retained": retained, "dry_run": dry_run}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
