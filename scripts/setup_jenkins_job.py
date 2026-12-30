#!/usr/bin/env python3
"""Create or update the Praval Pipeline job on a Jenkins server.

Uses ``JENKINS_URL`` (falling back to ``${STUDIO_URL}:8080``) and authenticates
with ``JENKINS_USER`` and ``JENKINS_TOKEN`` from the environment. Never prints
or persists credentials.

Examples:
    python scripts/setup_jenkins_job.py --print-xml
    JENKINS_USER=admin JENKINS_TOKEN=... python scripts/setup_jenkins_job.py
    JENKINS_USER=admin JENKINS_TOKEN=... python scripts/setup_jenkins_job.py \
        --branch "*/release/v0.8.5" --trigger
"""

from __future__ import annotations

import argparse
import base64
import http.cookiejar
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, Optional, Tuple
from xml.sax.saxutils import escape

DEFAULT_REPO_URL = "https://github.com/aiexplorations/praval.git"
DEFAULT_JOB_NAME = "praval-ci-cd"
DEFAULT_BRANCH = "*/main"
DEFAULT_SCRIPT_PATH = "Jenkinsfile"


def resolve_jenkins_url(explicit_url: Optional[str] = None) -> str:
    """Resolve the Jenkins base URL from CLI arg, JENKINS_URL, or STUDIO_URL."""
    candidate = (
        explicit_url or os.environ.get("JENKINS_URL") or os.environ.get("STUDIO_URL")
    )
    if not candidate:
        raise ValueError(
            "Jenkins URL not set; pass --url or export JENKINS_URL or STUDIO_URL"
        )
    candidate = candidate.strip().rstrip("/")
    parsed = urllib.parse.urlparse(candidate)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"Invalid Jenkins URL: {candidate!r}")
    # STUDIO_URL is typically https://host without :8080; append :8080 when
    # falling back from STUDIO_URL and no explicit port or path was supplied.
    if (
        explicit_url is None
        and not os.environ.get("JENKINS_URL")
        and parsed.port is None
        and not parsed.path
    ):
        candidate = f"{candidate}:8080"
    return candidate


def render_job_xml(
    *,
    repo_url: str = DEFAULT_REPO_URL,
    branch: str = DEFAULT_BRANCH,
    script_path: str = DEFAULT_SCRIPT_PATH,
    description: str = (
        "Praval CI/CD pipeline: tests, 90%+ coverage, typing, docs, "
        "reproducible wheel, Mac Studio local-model certification, and "
        "manually gated PyPI publication."
    ),
    scm_credentials_id: str = "",
) -> str:
    """Render a Jenkins Pipeline (flow-definition) job config.xml."""
    cred_tag = (
        f"<credentialsId>{escape(scm_credentials_id)}</credentialsId>"
        if scm_credentials_id
        else ""
    )
    return f"""<?xml version='1.1' encoding='UTF-8'?>
<flow-definition plugin="workflow-job">
  <description>{escape(description)}</description>
  <keepDependencies>false</keepDependencies>
  <properties/>
  <definition
      class="org.jenkinsci.plugins.workflow.cps.CpsScmFlowDefinition"
      plugin="workflow-cps">
    <scm class="hudson.plugins.git.GitSCM" plugin="git">
      <configVersion>2</configVersion>
      <userRemoteConfigs>
        <hudson.plugins.git.UserRemoteConfig>
          <url>{escape(repo_url)}</url>
          {cred_tag}
        </hudson.plugins.git.UserRemoteConfig>
      </userRemoteConfigs>
      <branches>
        <hudson.plugins.git.BranchSpec>
          <name>{escape(branch)}</name>
        </hudson.plugins.git.BranchSpec>
      </branches>
      <doGenerateSubmoduleConfigurations>false</doGenerateSubmoduleConfigurations>
      <submoduleCfg class="empty-list"/>
      <extensions/>
    </scm>
    <scriptPath>{escape(script_path)}</scriptPath>
    <lightweight>true</lightweight>
  </definition>
  <triggers/>
  <disabled>false</disabled>
</flow-definition>
"""


class JenkinsClient:
    """Minimal stdlib Jenkins REST client with Basic auth and CSRF crumbs."""

    def __init__(self, base_url: str, username: str, token: str) -> None:
        self.base_url = base_url.rstrip("/")
        raw_auth = f"{username}:{token}".encode("utf-8")
        self._auth_header = "Basic " + base64.b64encode(raw_auth).decode("ascii")
        self._cookies = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self._cookies)
        )

    def _request(
        self,
        method: str,
        path: str,
        *,
        data: Optional[bytes] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: float = 15.0,
    ) -> Tuple[int, bytes]:
        url = f"{self.base_url}{path}"
        req_headers = {"Authorization": self._auth_header}
        if headers:
            req_headers.update(headers)
        request = urllib.request.Request(
            url, data=data, headers=req_headers, method=method
        )
        try:
            with self._opener.open(request, timeout=timeout) as response:
                return int(response.status), response.read()
        except urllib.error.HTTPError as exc:
            return int(exc.code), exc.read()

    def verify_auth(self) -> Dict[str, object]:
        status, body = self._request("GET", "/api/json?tree=mode,nodeName,version")
        if status != 200:
            raise RuntimeError(
                f"Jenkins auth check failed at {self.base_url} (HTTP {status})"
            )
        parsed = json.loads(body.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {}

    def fetch_crumb(self) -> Dict[str, str]:
        status, body = self._request("GET", "/crumbIssuer/api/json")
        if status == 404:
            # CSRF protection disabled on server.
            return {}
        if status != 200:
            raise RuntimeError(f"Failed to obtain Jenkins CSRF crumb (HTTP {status})")
        payload = json.loads(body.decode("utf-8"))
        field = payload.get("crumbRequestField")
        crumb = payload.get("crumb")
        if isinstance(field, str) and isinstance(crumb, str):
            return {field: crumb}
        return {}

    def job_exists(self, job_name: str) -> bool:
        encoded = urllib.parse.quote(job_name, safe="")
        status, _ = self._request("GET", f"/job/{encoded}/api/json?tree=name")
        if status == 200:
            return True
        if status == 404:
            return False
        raise RuntimeError(
            f"Unexpected status checking job '{job_name}': HTTP {status}"
        )

    def upsert_job(self, job_name: str, config_xml: str) -> str:
        crumb_headers = self.fetch_crumb()
        headers = {
            "Content-Type": "application/xml; charset=utf-8",
            **crumb_headers,
        }
        payload = config_xml.encode("utf-8")
        encoded = urllib.parse.quote(job_name, safe="")
        if self.job_exists(job_name):
            status, body = self._request(
                "POST", f"/job/{encoded}/config.xml", data=payload, headers=headers
            )
            if status not in {200, 201}:
                raise RuntimeError(
                    f"Failed to update job '{job_name}' (HTTP {status}): "
                    f"{body.decode('utf-8', errors='replace')[:300]}"
                )
            return "updated"

        query = urllib.parse.urlencode({"name": job_name})
        status, body = self._request(
            "POST", f"/createItem?{query}", data=payload, headers=headers
        )
        if status not in {200, 201}:
            raise RuntimeError(
                f"Failed to create job '{job_name}' (HTTP {status}): "
                f"{body.decode('utf-8', errors='replace')[:300]}"
            )
        return "created"

    def trigger_build(self, job_name: str) -> int:
        crumb_headers = self.fetch_crumb()
        encoded = urllib.parse.quote(job_name, safe="")
        status, body = self._request(
            "POST",
            f"/job/{encoded}/buildWithParameters",
            data=b"",
            headers=crumb_headers,
        )
        if status == 400:
            # First run before Jenkins parses Pipeline parameters{} from SCM.
            status, body = self._request(
                "POST", f"/job/{encoded}/build", data=b"", headers=crumb_headers
            )
        if status not in {200, 201, 202}:
            raise RuntimeError(
                f"Failed to trigger build for '{job_name}' (HTTP {status}): "
                f"{body.decode('utf-8', errors='replace')[:300]}"
            )
        return status


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Register or update the Praval Jenkins Pipeline job."
    )
    parser.add_argument(
        "--url",
        default=None,
        help="Jenkins base URL (default: $JENKINS_URL or ${STUDIO_URL}:8080)",
    )
    parser.add_argument(
        "--job-name",
        default=DEFAULT_JOB_NAME,
        help=f"Jenkins job name (default: {DEFAULT_JOB_NAME})",
    )
    parser.add_argument(
        "--repo-url",
        default=DEFAULT_REPO_URL,
        help=f"Git repository URL (default: {DEFAULT_REPO_URL})",
    )
    parser.add_argument(
        "--branch",
        default=DEFAULT_BRANCH,
        help=f"Git branch spec (default: {DEFAULT_BRANCH})",
    )
    parser.add_argument(
        "--script-path",
        default=DEFAULT_SCRIPT_PATH,
        help=f"Path to Jenkinsfile in repo (default: {DEFAULT_SCRIPT_PATH})",
    )
    parser.add_argument(
        "--scm-credentials-id",
        default="",
        help="Optional Jenkins credentials ID for Git checkout",
    )
    parser.add_argument(
        "--print-xml",
        action="store_true",
        help="Print the generated config.xml to stdout and exit",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Resolve URL and render XML without contacting Jenkins",
    )
    parser.add_argument(
        "--trigger",
        action="store_true",
        help="Trigger a build immediately after creating/updating the job",
    )
    args = parser.parse_args(argv)

    xml = render_job_xml(
        repo_url=args.repo_url,
        branch=args.branch,
        script_path=args.script_path,
        scm_credentials_id=args.scm_credentials_id,
    )
    if args.print_xml:
        print(xml)
        return 0

    jenkins_url = resolve_jenkins_url(args.url)
    if args.dry_run:
        print(
            f"[dry-run] Would upsert Jenkins job '{args.job_name}' at "
            f"{jenkins_url} (repo={args.repo_url}, branch={args.branch})"
        )
        return 0

    username = os.environ.get("JENKINS_USER", "").strip()
    token = os.environ.get("JENKINS_TOKEN", "").strip()
    if not username or not token:
        print(
            "Error: set JENKINS_USER and JENKINS_TOKEN environment variables "
            "(create an API token in Jenkins -> User -> Configure -> API Token).",
            file=sys.stderr,
        )
        return 2

    client = JenkinsClient(jenkins_url, username, token)
    client.verify_auth()
    action = client.upsert_job(args.job_name, xml)
    job_url = f"{jenkins_url}/job/{urllib.parse.quote(args.job_name, safe='')}/"
    print(f"Jenkins job '{args.job_name}' {action}: {job_url}")
    if args.trigger:
        status = client.trigger_build(args.job_name)
        print(f"Triggered build for '{args.job_name}' (HTTP {status}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
