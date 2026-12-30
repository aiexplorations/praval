"""Unit tests for Praval's Jenkinsfile and Jenkins job setup script."""

from __future__ import annotations

import importlib.util
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

ROOT = Path(__file__).resolve().parents[1]
JENKINSFILE = ROOT / "Jenkinsfile"
SETUP_SCRIPT = ROOT / "scripts" / "setup_jenkins_job.py"


def _load_setup_module() -> Any:
    spec = importlib.util.spec_from_file_location("setup_jenkins_job", SETUP_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_jenkinsfile_enforces_praval_quality_and_release_contracts() -> None:
    content = JENKINSFILE.read_text(encoding="utf-8")

    # Core quality, build, local cert, and gated release stages
    for required in (
        "stage('Setup Environment')",
        "stage('Static Quality & Metadata')",
        "stage('Host Tests, MCP Contracts & Coverage')",
        "stage('Linux Python 3.10-3.14 Matrix (Docker)')",
        "stage('Build & Reproducibility')",
        "stage('Exact-Wheel Verification')",
        "stage('Exact-Wheel Service Demos (Docker)')",
        "stage('Mac Studio Local-Model Certification')",
        "stage('Release Approval, PyPI Publish & GitHub Release')",
        "--cov-fail-under=90",
        "scripts/check_coverage_floors.py",
        "scripts/check_types.py",
        "scripts/check_reproducible_build.sh",
        "scripts/build_exact_wheel_docs.py",
        "scripts/smoke_install.py dist --extra eval-ragas",
        "ci/docker-compose.services.yml",
        "examples/certification/local_model_profiles.py",
        "scripts/verify_pypi_wheel.py",
        "withCredentials",
        "praval-pypi-token",
        "praval-github-token",
        "gh release create",
        "input(",
        'twine upload --non-interactive "dist/${WHEEL_NAME}"',
    ):
        assert required in content, f"Missing expected Jenkinsfile contract: {required}"

    # Docker service fixtures file exists and pins images (never :latest)
    compose = (ROOT / "ci" / "docker-compose.services.yml").read_text(encoding="utf-8")
    for service in (
        "postgres:",
        "redis:",
        "rabbitmq:",
        "qdrant:",
        "minio:",
        "otel-collector:",
    ):
        assert service in compose
    assert ":latest" not in compose

    # GitHub Actions workflows have been retired in favor of Mac Studio Jenkins
    assert not (ROOT / ".github" / "workflows").exists()

    # Never upload wildcard wheels (RELEASE.md contract)
    assert "twine upload dist/*" not in content
    assert "twine upload --non-interactive dist/*" not in content


def test_resolve_jenkins_url_handles_studio_url_and_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load_setup_module()
    monkeypatch.delenv("JENKINS_URL", raising=False)
    monkeypatch.setenv("STUDIO_URL", "https://studio.example.ts.net/")
    assert mod.resolve_jenkins_url() == "https://studio.example.ts.net:8080"

    monkeypatch.setenv("JENKINS_URL", "https://ci.example.com/jenkins/")
    assert mod.resolve_jenkins_url() == "https://ci.example.com/jenkins"

    assert mod.resolve_jenkins_url("http://localhost:9090/") == "http://localhost:9090"

    with pytest.raises(ValueError, match="Invalid Jenkins URL"):
        mod.resolve_jenkins_url("ftp://bad-scheme")


def test_render_job_xml_produces_valid_escaped_xml() -> None:
    mod = _load_setup_module()
    xml_text = mod.render_job_xml(
        repo_url="https://github.com/aiexplorations/praval.git",
        branch="*/release/v0.8.5",
        script_path="Jenkinsfile",
        description="Praval CI & CD <test>",
        scm_credentials_id="gh-token",
    )
    root = ET.fromstring(xml_text)
    assert root.tag == "flow-definition"
    assert root.findtext("description") == "Praval CI & CD <test>"
    assert root.findtext(".//scriptPath") == "Jenkinsfile"
    assert root.findtext(".//branches//name") == "*/release/v0.8.5"
    assert root.findtext(".//credentialsId") == "gh-token"


def test_jenkins_client_upsert_create_update_and_trigger() -> None:
    mod = _load_setup_module()
    client = mod.JenkinsClient("https://studio.example:8080", "alice", "tok-123")
    calls: List[Tuple[str, str]] = []

    def fake_request(
        method: str,
        path: str,
        *,
        data: Optional[bytes] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: float = 15.0,
    ) -> Tuple[int, bytes]:
        calls.append((method, path))
        if path == "/crumbIssuer/api/json":
            return 200, b'{"crumbRequestField": "Jenkins-Crumb", "crumb": "abc"}'
        if path.startswith("/job/praval-ci-cd/api/json"):
            return (
                (200, b'{"name": "praval-ci-cd"}') if existing["flag"] else (404, b"")
            )
        if path.startswith("/createItem"):
            assert headers is not None and headers.get("Jenkins-Crumb") == "abc"
            existing["flag"] = True
            return 200, b""
        if path == "/job/praval-ci-cd/config.xml":
            assert headers is not None and headers.get("Jenkins-Crumb") == "abc"
            return 200, b""
        if path == "/job/praval-ci-cd/buildWithParameters":
            return 400, b"no params yet"
        if path == "/job/praval-ci-cd/build":
            return 201, b""
        raise AssertionError(f"Unexpected call: {method} {path}")

    existing = {"flag": False}
    client._request = fake_request  # type: ignore[method-assign]

    xml_text = mod.render_job_xml()
    assert client.upsert_job("praval-ci-cd", xml_text) == "created"
    assert client.upsert_job("praval-ci-cd", xml_text) == "updated"
    assert client.trigger_build("praval-ci-cd") == 201


def test_setup_script_cli_modes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_setup_module()
    assert mod.main(["--print-xml"]) == 0
    assert "<flow-definition" in capsys.readouterr().out

    monkeypatch.delenv("JENKINS_URL", raising=False)
    monkeypatch.setenv("STUDIO_URL", "https://studio.example.ts.net")
    assert mod.main(["--dry-run", "--branch", "*/release/v0.8.5"]) == 0
    out = capsys.readouterr().out
    assert "https://studio.example.ts.net:8080" in out
    assert "*/release/v0.8.5" in out

    monkeypatch.delenv("JENKINS_USER", raising=False)
    monkeypatch.delenv("JENKINS_TOKEN", raising=False)
    assert mod.main([]) == 2
    assert "JENKINS_USER" in capsys.readouterr().err
