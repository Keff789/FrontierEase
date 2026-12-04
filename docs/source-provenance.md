# Licensing and source provenance

The project owner selected Apache-2.0 on 2026-12-04 and approved the release of project-owned contributions in `7f190d6` and the official `main` branch, insofar as they hold the necessary rights. The approval includes product implementations, tests, documentation, configuration templates, project assets and the PR #2 architecture illustration. The [official license text](../LICENSE) is included unmodified. [NOTICE](../NOTICE) identifies vendored material. The distribution license expression is `Apache-2.0 AND MIT` because it ships the FrontierEase product and Rutherford together.

| Source | Evidence | Terms or review status |
| --- | --- | --- |
| FrontierEase product code, tests, scripts, and examples | Product implementation starts at `5cbb814`. The original integration history is separate from the Rutherford candidate. | Apache-2.0 for cleared contributions. The owner's grant covers contributions they may license. |
| Official project documentation and architecture illustration | The Rutherford baseline is `49433da`. Official rebrand is `88ccd9d`. The illustration entered the official repository at `77244dd`. | The owner explicitly identified these project materials in the grant. Separately owned contributions still require their own documented permission. |
| Rutherford source, tests and selected fixtures | Initial import `b519e15` matches upstream [`57dd9d22f6f111cf9d8d2a0d8205ae3c2081b943`](https://github.com/chapmanjw/rutherford-mcp-server/tree/57dd9d22f6f111cf9d8d2a0d8205ae3c2081b943). See the [integration notes](rutherford.md) for the local changes. | [MIT, copyright John Chapman](../third-party/rutherford/LICENSE). The original notices and license remain in the distribution. |
| PAL MCP and OpenClink | Historical references. Candidate ancestry excludes the inherited PAL/OpenClink tree and the private integration branch. The candidate review checks imported paths and compares actual Git blobs against the historical tree. | Excluded from the release. |

## Contribution clearance

Git identifies the author recorded for each change. Establish permission independently for contributions with another rights holder and record which paths the clearance covers. Release review must verify contribution rights, source provenance and any shared-history exposure against the exact release ref. The product license decision itself supplies no third-party or employer authorization.

New contributions follow the [contribution guidelines](../CONTRIBUTING.md). FrontierEase's MCP and ACP interfaces and configurable adapters allow independent extensions. The Apache-2.0 core can be used commercially under its published terms. An independently distributed extension can use its own license, subject to the licenses of the code it incorporates.

## Third-party dependencies

The Linux wheel bundles Rutherford source and role documents. The sdist also carries its tests, dependency manifest and upstream layout fixtures. Both include the Rutherford MIT notice. Other Python distributions are resolved separately from `uv.lock`; their code and notices are carried by those distributions. The reviewed lock includes the Apache-2.0 ACP SDK and MPL-2.0 `certifi`. Proprietary callers and coding agents are separately installed through their official distributors.

A bundled runtime needs a separate redistribution review. In particular, the Windows-only `pywin32` dependency contains an LGPL-2.1-or-later `adodbapi` component, and `certifi` carries MPL-2.0 notice and source obligations when redistributed. The thin wheel and source distribution do not include either dependency archive.
