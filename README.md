# Aseprite Extension Action

[![CI](https://github.com/martincalander/aseprite-extension-action/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/martincalander/aseprite-extension-action/actions/workflows/ci.yml)
[![Latest release](https://img.shields.io/github/v/release/martincalander/aseprite-extension-action?sort=semver)](https://github.com/martincalander/aseprite-extension-action/releases/latest)
[![License](https://img.shields.io/github/license/martincalander/aseprite-extension-action)](LICENSE)

Reusable GitHub Actions automation for validating, packaging, and releasing Aseprite extensions.

Created and maintained by Martin Calander. This project is unofficial and is not affiliated with Igara Studio.

## What it does

- Validates the root `package.json` and every contributed file path.
- Packages tracked extension files into a deterministic `.aseprite-extension` archive.
- Rejects unsafe paths, links, case-colliding paths, generated state, and oversized packages.
- Produces a SHA-256 checksum beside the package.
- Uploads a CI artifact on branches and pull requests.
- Publishes a create-once GitHub Release only when a `vMAJOR.MINOR.PATCH` tag matches the manifest version.
- Builds a draft first, verifies both assets, and only then publishes it.
- Safely resumes an interrupted draft, while refusing to modify a published release that is incomplete or differs.

The action uses Python from the GitHub-hosted runner. Aseprite extension projects do not need Rust, Node.js, or a project-specific build script.

## Recommended workflow

Add `.github/workflows/extension.yml` to an Aseprite extension repository:

```yaml
name: Extension

on:
  push:
    branches:
      - main
    tags:
      - "v*.*.*"
  pull_request:
    branches:
      - main
  workflow_dispatch:

permissions:
  contents: read

concurrency:
  group: ${{ github.workflow }}-${{ github.ref }}
  cancel-in-progress: ${{ !startsWith(github.ref, 'refs/tags/') }}

jobs:
  validate:
    name: Validate and package
    uses: martincalander/aseprite-extension-action/.github/workflows/validate.yml@v1

  release:
    name: Publish GitHub Release
    if: startsWith(github.ref, 'refs/tags/v')
    needs: validate
    permissions:
      actions: read
      contents: write
    uses: martincalander/aseprite-extension-action/.github/workflows/release.yml@v1
    with:
      artifact-name: ${{ needs.validate.outputs.artifact-name }}
      asset-name: ${{ needs.validate.outputs.asset-name }}
      checksum-name: ${{ needs.validate.outputs.checksum-name }}
      package-name: ${{ needs.validate.outputs.package-name }}
      display-name: ${{ needs.validate.outputs.display-name }}
      version: ${{ needs.validate.outputs.version }}
      sha256: ${{ needs.validate.outputs.sha256 }}
```

The validation job is read-only. Only the tag-only release job receives `contents: write`. Tag runs are not cancelled, so a newer push cannot interrupt publishing. The reusable validator checks out the shared action at the exact commit that defines the called workflow; it does not float to a different implementation during the run. Release titles and notes use the manifest `displayName`; filenames and package identity continue to use the manifest `name`. Older callers may omit `display-name`, in which case release text falls back to `package-name`.

If the extension package lives in a subdirectory, pass a repository-relative `package-root` to validation:

```yaml
  validate:
    uses: martincalander/aseprite-extension-action/.github/workflows/validate.yml@v1
    with:
      package-root: extension
```

## Direct composite-action use

Use the root action when a custom workflow needs the validated package directly:

```yaml
steps:
  - name: Check out repository
    uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1

  - name: Build extension package
    id: package
    uses: martincalander/aseprite-extension-action@v1
    with:
      package-root: .
      output-directory: dist

  - name: Show package digest
    shell: bash
    env:
      ASSET_NAME: ${{ steps.package.outputs.asset-name }}
      SHA256: ${{ steps.package.outputs.sha256 }}
    run: echo "$SHA256  $ASSET_NAME"
```

The composite action returns:

| Output | Meaning |
| --- | --- |
| `asset-path` | Absolute path to the extension archive |
| `asset-name` | Archive filename |
| `package-name` | Manifest `name` |
| `display-name` | Human-readable manifest `displayName` |
| `version` | Manifest semantic version |
| `sha256` | Lowercase SHA-256 digest of the archive |
| `checksum-path` | Path to the generated `.sha256` file |

For reproducible supply-chain pinning, consumers may replace `@v1` with a full commit SHA. The moving `v1` tag receives backward-compatible updates; versioned `v1.x.y` tags identify exact releases.

## Package layout

The package root must contain exactly one root `package.json`. Manifest contribution paths must resolve to included regular files inside that root; the documented theme path `.` is also supported and requires package payload beside the manifest. Files are ordered and timestamped consistently so identical source content produces identical archive bytes.

Repository-only and generated files are excluded by default, including `.github/`, IDE settings, Aseprite-generated `__info.json` and `__pref.lua`, existing package archives, and `.aem-*` state. Add project-specific exclusions to `.aseprite-extension-ignore`, one repository-relative glob per line. Blank lines and lines beginning with `#` are ignored; prefix a pattern with `!` to re-include a path.

The packager does not run extension code or project-defined hooks.

## Releasing an extension

1. Update `package.json` to a `MAJOR.MINOR.PATCH` version and merge it to `main`.
2. Confirm the validation workflow passes.
3. Create and push the matching tag, for example `v1.2.3`.
4. The release workflow downloads the exact validated CI artifact, verifies its checksum, creates a draft, uploads and verifies both assets, and publishes the GitHub Release.

Re-running the same tag is safe. A matching published release is left untouched. An interrupted draft can receive a missing expected asset, but a published release with missing, extra, or different assets causes the workflow to fail instead of modifying published software. The workflow writes concise package notes itself and does not use GitHub's generated release notes.

For server-enforced protection, enable [GitHub immutable releases](https://docs.github.com/en/code-security/how-tos/secure-your-supply-chain/establish-provenance-and-integrity/prevent-release-changes) in each extension repository before publishing its first release. The workflow follows GitHub's recommended draft-upload-publish order, but a workflow cannot enable that repository policy on its own.

## Development

Run the test suite locally with:

```bash
python3 -m unittest discover -s tests -p 'test_*.py' -v
```

The repository uses only `main` for development. Release tags are cut from tested commits on `main`.

## License

Released under the [MIT License](LICENSE).
