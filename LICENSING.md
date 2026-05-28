# Licensing

Curb is published under a tri-licence reflecting the three different roles its
artifacts play. The licence texts are SPDX-canonical and live in [`LICENSES/`](LICENSES/).

## Per-component licence

| Component | Licence | Why |
|---|---|---|
| **Core library** — the Python package `curb/` (PDP, ledger, policy, store, audit, enforcement, rails, CLI), `demo.py`, `curb-cli.py` | **EUPL-1.2** | Strong copyleft compatible with most major OSS licences; the licence pattern used by comparable EU-funded FOSS such as Autogram and Open Terms Archive. |
| **SDKs / adapters** — any future binding libraries (Python/TS SDKs, MCP wrappers, additional rail adapters) | **Apache-2.0** | Frictionless adoption in commercial and OSS downstream codebases. |
| **Specification & docs** — `docs/DESIGN.md`, `INTERFACES.md`, the JSON-schema definitions in `curb/models.py` *as a specification*, and any other prose documents | **CC-BY-4.0** | Standard for openly-licensed written specifications; attribution-only, permits redistribution and adaptation. |

The root [`LICENSE`](LICENSE) is the EUPL-1.2 text and is the default licence
for any file in the repository that does not declare otherwise. To override on
a per-file basis, add an [SPDX identifier](https://spdx.dev/ids/) at the top of
the file, for example:

```python
# SPDX-License-Identifier: Apache-2.0
```

```markdown
<!-- SPDX-License-Identifier: CC-BY-4.0 -->
```

## Licence texts

- [`LICENSES/EUPL-1.2.txt`](LICENSES/EUPL-1.2.txt) — European Union Public Licence v1.2
- [`LICENSES/Apache-2.0.txt`](LICENSES/Apache-2.0.txt) — Apache Licence 2.0
- [`LICENSES/CC-BY-4.0.txt`](LICENSES/CC-BY-4.0.txt) — Creative Commons Attribution 4.0 International

All three texts are the SPDX-canonical versions
(<https://github.com/spdx/license-list-data>), unmodified.

## Contributions

By submitting a contribution to this repository you agree to license it under
the licence applicable to the file or directory you are modifying (per the
table above and any in-file SPDX identifier). No CLA is required.
