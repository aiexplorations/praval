// Authoritative CI/CD pipeline for Praval on Mac Studio Jenkins ($STUDIO_URL:8080).
//
// Runs all CI, Linux Python 3.10-3.14 matrix tests, quality/90%+ coverage gates,
// reproducible wheel builds, exact-wheel smoke/docs/offline/service demos,
// Mac Studio local-model certification (Ollama / oMLX), and manually approved
// PyPI publication + GitHub Release creation.

pipeline {
    agent any

    options {
        timeout(time: 60, unit: 'MINUTES')
        disableConcurrentBuilds(abortPrevious: true)
        buildDiscarder(logRotator(numToKeepStr: '30', artifactNumToKeepStr: '15'))
    }

    parameters {
        string(
            name: 'PYTHON_BIN',
            defaultValue: 'python3.13',
            description: 'Host Python interpreter for quality, docs, and wheel stages (3.13 recommended).'
        )
        booleanParam(
            name: 'RUN_PYTHON_MATRIX',
            defaultValue: true,
            description: 'Run Linux Python 3.10-3.14 compatibility matrix in Docker containers.'
        )
        string(
            name: 'PYTHON_MATRIX_VERSIONS',
            defaultValue: '3.10 3.11 3.12 3.13 3.14',
            description: 'Space-separated Python minor versions for Docker matrix testing.'
        )
        booleanParam(
            name: 'RUN_SERVICE_DEMOS',
            defaultValue: true,
            description: 'Run exact-wheel service demos against ephemeral Postgres/Redis/RabbitMQ/Qdrant/MinIO/OTLP containers.'
        )
        booleanParam(
            name: 'RUN_LOCAL_CERT',
            defaultValue: true,
            description: 'Run Mac Studio local-model profile certification (Ollama / optional oMLX).'
        )
        string(
            name: 'OLLAMA_BASE_URL',
            defaultValue: 'http://127.0.0.1:11434',
            description: 'Ollama server root URL for local-model certification.'
        )
        string(
            name: 'OLLAMA_MODELS',
            defaultValue: 'qwen3.5:2b qwen3.5:4b',
            description: 'Space-separated Ollama model tags to certify.'
        )
        string(
            name: 'OMLX_URL',
            defaultValue: '',
            description: 'Optional oMLX server URL (leave empty to skip oMLX checks).'
        )
        string(
            name: 'OMLX_MODELS',
            defaultValue: '',
            description: 'Optional space-separated oMLX model IDs to certify.'
        )
        booleanParam(
            name: 'PUBLISH_TO_PYPI',
            defaultValue: false,
            description: 'Enable the manually approved PyPI wheel publication gate (requires praval-pypi-token credential).'
        )
        booleanParam(
            name: 'CREATE_GITHUB_RELEASE',
            defaultValue: false,
            description: 'After PyPI verification, create the Git tag v<version> and GitHub Release (requires praval-github-token credential).'
        )
    }

    environment {
        VENV_DIR = "${WORKSPACE}/.jenkins-venv"
        PATH = "${WORKSPACE}/.jenkins-venv/bin:/opt/homebrew/bin:/usr/local/bin:${env.PATH}"
        PRAVAL_DOCS_OFFLINE = '1'
        PIP_DISABLE_PIP_VERSION_CHECK = '1'
        PYTHONUNBUFFERED = '1'
        COMPOSE_PROJECT_NAME = "praval-ci-${env.BUILD_NUMBER}"
    }

    triggers {
        pollSCM('H/15 * * * *')
    }

    stages {
        stage('Setup Environment') {
            steps {
                sh '''#!/usr/bin/env bash
set -euo pipefail

PY="${PYTHON_BIN:-python3.13}"
if ! command -v "$PY" >/dev/null 2>&1; then
    for candidate in python3.13 python3.12 python3.11 python3.10 python3; do
        if command -v "$candidate" >/dev/null 2>&1; then
            PY="$candidate"
            break
        fi
    done
fi
echo "Using host interpreter: $(command -v "$PY") ($("$PY" --version))"

rm -rf "$VENV_DIR" build dist documentation-artifact
mkdir -p evidence

"$PY" -m venv "$VENV_DIR"
"$VENV_DIR/bin/python" -m pip install --upgrade pip setuptools wheel build twine
"$VENV_DIR/bin/python" -m pip install -e ".[dev,docs,mcp,notebooks,secure]"
'''
            }
        }

        stage('Static Quality & Metadata') {
            parallel {
                stage('Format & Lint') {
                    steps {
                        sh '''#!/usr/bin/env bash
set -euo pipefail
black --check src/ tests/ scripts/ examples/certification/ examples/notebooks/*.py
isort --check-only src/ tests/ scripts/ examples/certification/ examples/notebooks/*.py --profile black
flake8 src/ tests/ scripts/ examples/certification/ examples/notebooks/*.py --max-line-length=88 --extend-ignore=E203,W503
'''
                    }
                }

                stage('Type Check (3.13 & 3.10)') {
                    steps {
                        sh '''#!/usr/bin/env bash
set -euo pipefail
python scripts/check_types.py
'''
                    }
                }

                stage('Release Metadata & API Surface') {
                    steps {
                        sh '''#!/usr/bin/env bash
set -euo pipefail
python scripts/check_release_metadata.py
python scripts/check_api_surface.py --report evidence/api-coverage.json
'''
                    }
                }

                stage('Notebook Catalog & HTML') {
                    steps {
                        sh '''#!/usr/bin/env bash
set -euo pipefail
python scripts/run_notebooks.py \
  --manifest examples/notebooks/manifest.toml \
  --validate-only
mkdir -p evidence/notebook-html
jupyter nbconvert \
  --to html \
  --output-dir evidence/notebook-html \
  --TemplateExporter.exclude_input_prompt=True \
  --TemplateExporter.exclude_output_prompt=True \
  examples/notebooks/course/*.ipynb \
  examples/notebooks/case_studies/*.ipynb
'''
                    }
                }
            }
        }

        stage('Host Tests, MCP Contracts & Coverage') {
            options {
                timeout(time: 20, unit: 'MINUTES')
            }
            steps {
                sh '''#!/usr/bin/env bash
set -euo pipefail
pytest tests/ \
  --ignore=tests/test_arxiv_downloader.py \
  --ignore=tests/test_message_filtering.py \
  --ignore=tests/test_venturelens_demo.py \
  --timeout=60 \
  --timeout-method=thread \
  --junitxml=evidence/junit.xml \
  --cov=src/praval \
  --cov-report=term-missing \
  --cov-report=xml:evidence/coverage.xml \
  --cov-report=json:evidence/coverage.json \
  --cov-fail-under=90 \
  -q

python scripts/check_coverage_floors.py evidence/coverage.json
pytest tests/mcp/ -v --junitxml=evidence/junit-mcp.xml
'''
            }
        }

        stage('Linux Python 3.10-3.14 Matrix (Docker)') {
            when {
                expression { params.RUN_PYTHON_MATRIX }
            }
            options {
                timeout(time: 25, unit: 'MINUTES')
            }
            steps {
                script {
                    def versions = (params.PYTHON_MATRIX_VERSIONS ?: '3.10 3.11 3.12 3.13 3.14').trim().split(/\s+/)
                    def matrixBranches = [:]
                    for (def ver : versions) {
                        def pyVer = ver
                        matrixBranches["Linux Python ${pyVer}"] = {
                            sh """#!/usr/bin/env bash
set -euo pipefail
if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
    echo "Docker daemon is not available on this agent; cannot run Python ${pyVer} matrix." >&2
    exit 1
fi
docker run --rm \
  -v "${WORKSPACE}:/workspace:ro" \
  -v "praval-pip-cache:/cache/pip" \
  -e PIP_CACHE_DIR=/cache/pip \
  -w /tmp/praval-src \
  "python:${pyVer}-slim" \
  bash -euo pipefail -c '
    apt-get update -qq && apt-get install -y -qq --no-install-recommends git build-essential >/dev/null
    cp -a /workspace/. /tmp/praval-src/
    rm -rf /tmp/praval-src/.jenkins-venv /tmp/praval-src/venv
    python -m pip install -q -e ".[dev,mcp,secure]"
    useradd -m ciuser
    chown -R ciuser:ciuser /tmp/praval-src
    su -s /bin/bash ciuser -c "
      pytest tests/ \
        --ignore=tests/test_arxiv_downloader.py \
        --ignore=tests/test_message_filtering.py \
        --ignore=tests/test_venturelens_demo.py \
        --timeout=60 \
        --timeout-method=thread \
        -q
    "
  '
"""
                        }
                    }
                    parallel matrixBranches
                }
            }
        }

        stage('Build & Reproducibility') {
            steps {
                sh '''#!/usr/bin/env bash
set -euo pipefail
export SOURCE_DATE_EPOCH="$(git show -s --format=%ct HEAD)"
./scripts/check_reproducible_build.sh

rm -rf build dist
python -m build --wheel
twine check dist/*.whl
python scripts/validate_distribution.py dist
python scripts/write_build_manifest.py dist --evidence-dir evidence
python scripts/check_release_metadata.py --dist dist
(cd dist && shasum -a 256 -c ../evidence/SHA256SUMS)
'''
            }
        }

        stage('Exact-Wheel Verification') {
            parallel {
                stage('Wheel Smoke Tests') {
                    steps {
                        sh '''#!/usr/bin/env bash
set -euo pipefail
python scripts/smoke_install.py dist
python scripts/smoke_install.py dist --extra observability
python scripts/smoke_install.py dist --extra mcp
python scripts/smoke_install.py dist --extra eval-ragas
'''
                    }
                }

                stage('Exact-Wheel Docs (-W)') {
                    steps {
                        sh '''#!/usr/bin/env bash
set -euo pipefail
GIT_SHA="$(git rev-parse HEAD)"
python scripts/build_exact_wheel_docs.py \
  --dist dist \
  --output documentation-artifact \
  --commit "$GIT_SHA"
tar -czf evidence/praval-docs-artifact.tar.gz -C documentation-artifact .
'''
                    }
                }

                stage('Exact-Wheel Offline Demos & Notebooks') {
                    steps {
                        sh '''#!/usr/bin/env bash
set -euo pipefail
GIT_SHA="$(git rev-parse HEAD)"
python scripts/run_demos.py \
  --manifest examples/manifest.toml \
  --wheel dist \
  --mode offline \
  --report-dir evidence/demo-results/offline \
  --commit-sha "$GIT_SHA"
python scripts/run_notebooks.py \
  --manifest examples/notebooks/manifest.toml \
  --wheel dist \
  --mode offline \
  --report-dir evidence/notebook-results/offline \
  --commit-sha "$GIT_SHA"
'''
                    }
                }
            }
        }

        stage('Exact-Wheel Service Demos (Docker)') {
            when {
                expression { params.RUN_SERVICE_DEMOS }
            }
            options {
                timeout(time: 25, unit: 'MINUTES')
            }
            environment {
                CI_POSTGRES_PORT = '15432'
                CI_REDIS_PORT = '16379'
                CI_RABBITMQ_PORT = '15672'
                CI_QDRANT_PORT = '16333'
                CI_MINIO_PORT = '19000'
                CI_OTLP_PORT = '14318'
                POSTGRES_HOST = '127.0.0.1'
                POSTGRES_PORT = '15432'
                POSTGRES_DB = 'praval'
                POSTGRES_USER = 'praval'
                POSTGRES_PASSWORD = 'praval-certification'
                REDIS_HOST = '127.0.0.1'
                REDIS_PORT = '16379'
                MINIO_ENDPOINT = 'http://127.0.0.1:19000'
                MINIO_ACCESS_KEY = 'pravalminio'
                MINIO_SECRET_KEY = 'pravalminio-certification'
                AWS_EC2_METADATA_DISABLED = 'true'
                QDRANT_URL = 'http://127.0.0.1:16333'
                RABBITMQ_URL = 'amqp://guest:guest@127.0.0.1:15672/'
                OTLP_HTTP_ENDPOINT = 'http://127.0.0.1:14318/v1/traces'
            }
            steps {
                sh '''#!/usr/bin/env bash
set -euo pipefail
cleanup() {
    docker compose -f ci/docker-compose.services.yml down -v --remove-orphans || true
}
trap cleanup EXIT

docker compose -f ci/docker-compose.services.yml up -d --build --wait

for attempt in {1..30}; do
    if curl -fsS "http://127.0.0.1:${CI_MINIO_PORT}/minio/health/live" >/dev/null && \
       curl -fsS "http://127.0.0.1:${CI_QDRANT_PORT}/readyz" >/dev/null && \
       [[ "$(curl -sS --max-time 2 -o /dev/null -w '%{http_code}' "http://127.0.0.1:${CI_OTLP_PORT}/" 2>/dev/null || true)" != "000" ]]; then
        break
    fi
    if [[ "$attempt" == "30" ]]; then
        echo "Service fixtures did not become healthy" >&2
        docker compose -f ci/docker-compose.services.yml logs || true
        exit 1
    fi
    sleep 1
done

GIT_SHA="$(git rev-parse HEAD)"
python scripts/run_demos.py \
  --manifest examples/manifest.toml \
  --wheel dist \
  --mode services \
  --report-dir evidence/demo-results/services \
  --commit-sha "$GIT_SHA"
python scripts/run_notebooks.py \
  --manifest examples/notebooks/manifest.toml \
  --wheel dist \
  --mode services \
  --report-dir evidence/notebook-results/services \
  --commit-sha "$GIT_SHA"
'''
            }
        }

        stage('Mac Studio Local-Model Certification') {
            when {
                expression { params.RUN_LOCAL_CERT }
            }
            steps {
                script {
                    def runCert = {
                        sh '''#!/usr/bin/env bash
set -euo pipefail
OLLAMA_URL="${OLLAMA_BASE_URL:-http://127.0.0.1:11434}"
MODELS_VAL="${OLLAMA_MODELS:-qwen3.5:2b qwen3.5:4b}"
if ! curl -fsS --max-time 5 "${OLLAMA_URL%/}/api/version" >/dev/null; then
    echo "Ollama not reachable at ${OLLAMA_URL}; skipping local-model certification."
    exit 0
fi

ARGS=(
  --base-url "${OLLAMA_URL}"
  --models ${MODELS_VAL}
  --json-out evidence/local-model-certification.json
)
if [[ -n "${OMLX_URL:-}" && -n "${OMLX_MODELS:-}" ]]; then
    ARGS+=(--omlx-url "${OMLX_URL}" --omlx-models ${OMLX_MODELS})
fi

python examples/certification/local_model_profiles.py "${ARGS[@]}"
'''
                    }
                    if (params.OMLX_URL?.trim()) {
                        withCredentials([string(credentialsId: 'praval-omlx-key', variable: 'OMLX_KEY')]) {
                            runCert()
                        }
                    } else {
                        runCert()
                    }
                }
            }
        }

        stage('Release Approval, PyPI Publish & GitHub Release') {
            when {
                expression { params.PUBLISH_TO_PYPI }
            }
            steps {
                script {
                    def wheelName = sh(
                        script: 'basename "$(ls dist/praval-*.whl)"',
                        returnStdout: true
                    ).trim()
                    def wheelSha = sh(
                        script: 'shasum -a 256 "dist/' + wheelName + '" | awk \'{print $1}\'',
                        returnStdout: true
                    ).trim()
                    def version = sh(
                        script: "python -c \"import tomllib; print(tomllib.load(open('pyproject.toml','rb'))['project']['version'])\"",
                        returnStdout: true
                    ).trim()
                    def commitSha = sh(
                        script: 'git rev-parse HEAD',
                        returnStdout: true
                    ).trim()
                    def shortSha = commitSha.take(7)

                    input(
                        message: "Approve publishing ${wheelName} (v${version}, commit ${shortSha}, sha256=${wheelSha}) to PyPI?",
                        ok: 'Publish to PyPI'
                    )

                    withCredentials([string(credentialsId: 'praval-pypi-token', variable: 'TWINE_PASSWORD')]) {
                        withEnv([
                            'TWINE_USERNAME=__token__',
                            "WHEEL_NAME=${wheelName}",
                            "RELEASE_VERSION=${version}",
                        ]) {
                            sh '''#!/usr/bin/env bash
set -euo pipefail
(cd dist && shasum -a 256 -c ../evidence/SHA256SUMS)
twine check "dist/${WHEEL_NAME}"
python scripts/validate_distribution.py dist --tag "v${RELEASE_VERSION}"
python scripts/check_release_metadata.py --dist dist --tag "v${RELEASE_VERSION}"

# Upload only the single named wheel (never a wildcard, per RELEASE.md).
twine upload --non-interactive "dist/${WHEEL_NAME}"

# Verify PyPI serves the exact built SHA-256.
python scripts/verify_pypi_wheel.py \
  evidence/build-manifest.json \
  --version "${RELEASE_VERSION}"

# Post-publication clean-environment smoke check.
VERIFY_VENV="$(mktemp -d)"
trap 'rm -rf "$VERIFY_VENV"' EXIT
python -m venv "$VERIFY_VENV"
"$VERIFY_VENV/bin/python" -m pip install --upgrade "praval==${RELEASE_VERSION}"
"$VERIFY_VENV/bin/praval" --version
"$VERIFY_VENV/bin/praval" doctor
'''
                        }
                    }

                    if (params.CREATE_GITHUB_RELEASE) {
                        withCredentials([string(credentialsId: 'praval-github-token', variable: 'GH_TOKEN')]) {
                            withEnv([
                                "WHEEL_NAME=${wheelName}",
                                "RELEASE_VERSION=${version}",
                                "RELEASE_COMMIT=${commitSha}",
                            ]) {
                                sh '''#!/usr/bin/env bash
set -euo pipefail
python - <<'PY'
import json
import os
from pathlib import Path

build = json.loads(Path("evidence/build-manifest.json").read_text())
docs = json.loads(Path("documentation-artifact/documentation-manifest.json").read_text())
wheel = build["artifacts"][0]
expected = {
    "commit": os.environ["RELEASE_COMMIT"],
    "version": os.environ["RELEASE_VERSION"],
    "wheel_sha256": wheel["sha256"],
}
actual = {key: docs.get(key) for key in expected}
if actual != expected:
    raise SystemExit(f"Documentation provenance mismatch: {actual} != {expected}")
PY

NOTES="docs/releases/RELEASE_NOTES_${RELEASE_VERSION}.md"
if [[ ! -f "$NOTES" ]]; then
    echo "Release notes not found: $NOTES" >&2
    exit 1
fi

TAG="v${RELEASE_VERSION}"
gh release create "$TAG" \
  "dist/${WHEEL_NAME}" \
  evidence/SHA256SUMS \
  evidence/build-manifest.json \
  documentation-artifact/documentation-manifest.json \
  --target "${RELEASE_COMMIT}" \
  --title "Praval ${TAG}" \
  --notes-file "$NOTES"
'''
                            }
                        }
                    }
                }
            }
        }
    }

    post {
        always {
            junit allowEmptyResults: true, testResults: 'evidence/junit*.xml'
            archiveArtifacts(
                artifacts: 'dist/*.whl, evidence/SHA256SUMS, evidence/build-manifest.json, evidence/api-coverage.json, evidence/coverage.json, evidence/local-model-certification.json, evidence/demo-results/**, evidence/notebook-results/**, evidence/praval-docs-artifact.tar.gz, documentation-artifact/documentation-manifest.json',
                allowEmptyArchive: true,
                fingerprint: true
            )
            sh '''#!/usr/bin/env bash
docker compose -f ci/docker-compose.services.yml down -v --remove-orphans >/dev/null 2>&1 || true
rm -rf "$VENV_DIR" build
'''
        }
    }
}
