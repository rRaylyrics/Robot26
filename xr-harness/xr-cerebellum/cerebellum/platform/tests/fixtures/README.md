# Platform regression fixtures

English | [中文](README.zh.md)

- `roboverse/` holds synthetic RAP v3 Describe payloads for capability discovery tests.
- `rap/` holds protocol samples for the corresponding tests.

RAP Runtime runs as a separate service from the `rap-runtime/` component of XR Harness. The old v2 snapshot and the Desktop Mock acceptance scripts that depended on it were removed. Historical evidence remains. Remaining legacy wire tests require an explicitly supplied pinned checkout, such as through `RAP_V2_COMPAT_ROOT`. They do not fetch or deploy the legacy runtime by default.
