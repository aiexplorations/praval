# Praval release process

Praval publishes one universal Python wheel. The wheel attached to GitHub must
be the same file that normal `main` CI tested and that PyPI serves. Release
workflows do not rebuild the package.

## Sources of truth

- `pyproject.toml` contains the package version.
- `praval.__version__` comes from installed distribution metadata.
- `CHANGELOG.md` describes user-visible changes.
- `docs/releases/RELEASE_NOTES_<version>.md` describes release scope without
  copied test counts or hashes.
- `dist/` contains exactly one `.whl` file and nothing else.
- `evidence/` contains checksums, manifests, coverage, and demo records.

Run the metadata contracts before the release freeze:

```bash
source venv/bin/activate
python scripts/check_release_metadata.py
python scripts/check_api_surface.py --report evidence/api-coverage.json
```

## Required and optional validation

Mac Studio Jenkins (`$STUDIO_URL:8080`, defined in `Jenkinsfile`) is the
authoritative CI/CD system. Normal CI tests Python 3.10 through 3.14 (via
Docker containers on Mac Studio), runs quality and 90%+ coverage/floor checks,
builds exact-wheel documentation, certifies offline and Docker service-backed
demos against the built wheel, and optionally runs Mac Studio local-model
certification (`examples/certification/local_model_profiles.py`).

Paid live checks are optional and run explicitly with real provider keys. They
can exercise real provider models, model-generated HITL, multimodal input,
embeddings, STT, and TTS. A developer can run the checks locally or on Mac
Studio following the demo certification guide.

Praval Research is optional downstream integration evidence. Its state does
not block a framework patch release.

## Release sequence

1. Update the version, changelog, release notes, examples, and current docs in
   one reviewable PR.
2. Merge the clean candidate commit to `main`.
3. Run the `praval-ci-cd` pipeline on Mac Studio Jenkins (`$STUDIO_URL:8080`)
   for that exact `main` commit and verify all stages pass (host tests + 90%+
   coverage & floors, Linux Python 3.10–3.14 matrix, reproducible wheel build,
   wheel smoke tests including `eval-ragas`, exact-wheel docs, offline demos,
   Docker service demos, and Mac Studio local-model certification).
4. Prepare the `praval-ai` PR from the archived exact-wheel docs artifact. Do
   not merge it while PyPI still reports the prior version.
5. Either use Jenkins's manually gated release stage (`PUBLISH_TO_PYPI=true`
   and `CREATE_GITHUB_RELEASE=true`), or download the archived Jenkins wheel
   into `dist/` and its manifest and checksum into `evidence/` and verify
   locally:

   ```bash
   (cd dist && shasum -a 256 -c ../evidence/SHA256SUMS)
   twine check dist/praval-0.8.5-py3-none-any.whl
   python scripts/validate_distribution.py dist
   python scripts/check_release_metadata.py --dist dist
   ```

6. Upload only the named wheel. Do not use a wildcard:

   ```bash
   twine upload dist/praval-0.8.5-py3-none-any.whl
   ```

7. Verify that PyPI serves the exact CI hash:

   ```bash
   python scripts/verify_pypi_wheel.py \
     evidence/build-manifest.json \
     --version 0.8.5
   ```

8. Create the GitHub Release and push tag `v0.8.5` on the exact tested `main`
   commit only after every gate in the v0.8.5 plan passes (either automatically
   via Jenkins `CREATE_GITHUB_RELEASE=true` or with `gh release create`),
   attaching the exact verified wheel, `SHA256SUMS`, `build-manifest.json`,
   `documentation-manifest.json`, and `RELEASE_NOTES_0.8.5.md`.
9. Merge the prepared `praval-ai` PR and verify the production site.

Any source change after the CI build requires a new CI artifact. Do not rebuild
locally and upload a different wheel under the same release plan.

## Local candidate validation

Local builds are useful before merge. They do not replace the exact `main` CI
artifact used for publication.

```bash
source venv/bin/activate
rm -rf build dist
python -m build --wheel
twine check dist/praval-0.8.5-py3-none-any.whl
python scripts/validate_distribution.py dist
python scripts/write_build_manifest.py dist --evidence-dir evidence
python scripts/check_release_metadata.py --dist dist
```

The wheel-only contract prevents the earlier Twine error where
`build-manifest.json` was selected as if it were a Python distribution. Twine
accepts wheels and source distributions, not JSON evidence files. Praval now
publishes only the named wheel and keeps every evidence file outside `dist/`.

## Post-publication verification

Install from PyPI in a clean environment and inspect the installation:

```bash
python -m venv /tmp/praval-release-check
/tmp/praval-release-check/bin/python -m pip install --upgrade praval==0.8.5
/tmp/praval-release-check/bin/praval --version
/tmp/praval-release-check/bin/praval doctor
```

Verify that PyPI, the Git tag, GitHub release, `pravalagents.com` badge,
`docs/versions.json`, `docs/latest`, and the versioned documentation report the
same version. PyPI releases cannot be replaced. If a serious defect appears,
yank the affected release and publish a new patch version.
