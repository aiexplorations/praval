# Jenkins CI/CD Pipeline (`$STUDIO_URL:8080`)

Praval's sole CI/CD system runs on Mac Studio Jenkins (`$STUDIO_URL:8080`),
defined as code in [Jenkinsfile](../Jenkinsfile) and
[ci/docker-compose.services.yml](../ci/docker-compose.services.yml), with
idempotent job registration via
[scripts/setup_jenkins_job.py](../scripts/setup_jenkins_job.py).

## Pipeline Stages

1. **Setup Environment**: Creates an isolated `.jenkins-venv` and installs
   `praval[dev,docs,mcp,notebooks,secure]`.
2. **Static Quality & Metadata** (parallel):
   - `black --check`, `isort --check-only --profile black`, `flake8`
   - `python scripts/check_types.py` (Python 3.13 strict + Python 3.10)
   - `scripts/check_release_metadata.py` and `scripts/check_api_surface.py`
   - Notebook catalog validation and HTML rendering (`nbconvert`)
3. **Host Tests, MCP Contracts & Coverage**:
   - Full `pytest` suite (`--timeout=60 --timeout-method=thread`, `--cov-fail-under=90`)
   - Focused per-file coverage floors (`scripts/check_coverage_floors.py`)
   - MCP stdio and Streamable HTTP contract suite (`tests/mcp/`)
4. **Linux Python 3.10–3.14 Matrix (Docker)** (`RUN_PYTHON_MATRIX=true`):
   - Runs the test suite in parallel across `python:3.10-slim` through
     `python:3.14-slim` Docker containers on Mac Studio.
5. **Build & Reproducibility**:
   - `./scripts/check_reproducible_build.sh`
   - Deterministic wheel build (`SOURCE_DATE_EPOCH`), `twine check`,
     `validate_distribution.py`, `write_build_manifest.py`, SHA-256 verification
6. **Exact-Wheel Verification** (parallel):
   - Clean-venv install smoke checks (core, `observability`, `mcp`, `eval-ragas`)
   - Exact-wheel warning-free Sphinx docs (`scripts/build_exact_wheel_docs.py`)
   - Exact-wheel offline demos and visual notebooks (`scripts/run_demos.py`,
     `scripts/run_notebooks.py`)
7. **Exact-Wheel Service Demos (Docker)** (`RUN_SERVICE_DEMOS=true`):
   - Spins up ephemeral Postgres, Redis, RabbitMQ, Qdrant, MinIO, and OTLP
     Collector containers from `ci/docker-compose.services.yml`, runs
     `scripts/run_demos.py --mode services` and
     `scripts/run_notebooks.py --mode services`, and tears down all containers
     and volumes on exit.
8. **Mac Studio Local-Model Certification** (`RUN_LOCAL_CERT=true`):
   - Checks Ollama at `OLLAMA_BASE_URL` and runs
     `examples/certification/local_model_profiles.py` (plus optional oMLX via
     `praval-omlx-key`), archiving `evidence/local-model-certification.json`.
9. **Release Approval, PyPI Publish & GitHub Release** (`PUBLISH_TO_PYPI=true`):
   - Pauses at a manual Jenkins `input` approval prompt displaying the exact
     wheel filename, version, short commit SHA, and SHA-256 digest.
   - Uploads only the single named wheel (never a wildcard) using the
     `praval-pypi-token` Secret Text credential (`TWINE_USERNAME=__token__`).
   - Verifies PyPI serves the exact built hash (`scripts/verify_pypi_wheel.py`)
     and smoke-tests `pip install praval==<version>`, `praval --version`, and
     `praval doctor` in a clean virtualenv.
   - When `CREATE_GITHUB_RELEASE=true`, verifies documentation manifest
     provenance and creates the `v<version>` GitHub Release with `gh release create`
     using the `praval-github-token` Secret Text credential.

## Required Jenkins Credentials

Configure these in **Manage Jenkins -> Credentials -> System -> Global credentials**:

| Credential ID | Kind | Required For |
| --- | --- | --- |
| `praval-pypi-token` | Secret text | PyPI API token (`pypi-...`) when `PUBLISH_TO_PYPI=true` |
| `praval-github-token` | Secret text | GitHub PAT (`contents: write`) when `CREATE_GITHUB_RELEASE=true` |
| `praval-omlx-key` | Secret text | Optional oMLX API key when `OMLX_URL` is provided |

Never commit tokens or store them in pipeline parameters.

## Registering the Job on `$STUDIO_URL:8080`

```bash
source venv/bin/activate
export JENKINS_USER="<your-jenkins-username>"
export JENKINS_TOKEN="<your-jenkins-api-token>"

# Create or update the job (defaults to ${STUDIO_URL}:8080 and branch */main)
python scripts/setup_jenkins_job.py

# Or target the release branch and kick off an immediate build
python scripts/setup_jenkins_job.py --branch "*/release/v0.8.5" --trigger
```

## Rollback Procedure

PyPI artifacts are immutable and cannot be re-uploaded under the same version:

1. If a published release has a critical defect, yank the affected version on
   PyPI (`https://pypi.org/manage/project/praval/releases/`) so `pip` avoids
   installing it by default.
2. Revert or fix the defect on a new branch, bump `pyproject.toml`,
   `CHANGELOG.md`, and `docs/releases/RELEASE_NOTES_<next>.md` to the next patch
   version, and run the full pipeline again before approving publication.
