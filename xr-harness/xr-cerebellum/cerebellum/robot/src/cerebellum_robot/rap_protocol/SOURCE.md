> Historical v2 client wire snapshot. The former Runtime source is no longer bundled; old source paths below are provenance, not deployment instructions.

RAP v2 protocol snapshot from RAP Runtime.

Proto SHA-256: `f71a13a5cbe77ef322a9a059c4c9c68a4f829c3f5e38b7c04592d2242d8a6b84`.

Source: dev_alan_robodojo_rap, ecd8da137234892246bcc0e84523bbf8a7ba4bca (protocol unchanged in local image-format work).
Bindings generated upstream with grpcio-tools 1.78.0; only Python package imports/module names are adapted.
Regenerate with `python cerebellum/robot/scripts/sync_rap_proto.py /path/to/rap-v2-checkout`.

## Platform compatibility update — 2026-11-09

RAP v2 client snapshot from the platform RAP compatibility update.

Preserves existing RTC fields; adds optional Motion.PlanAction, Description.read_cache_policy and ReadRequest.accept_cached. Legacy max_age_ms=0 still means 500 ms unless accept_cached is explicitly true.

Proto SHA-256: `eb5030b646c64fbce79d256fba027383cec239d52d0697dc30635cbc53372a72`.

Generated with grpcio-tools 1.78.0. Only Python package imports are adapted.

Local RAP compatibility source commit: `c6e1843c1d1df497eb45be40586977419cf94ba9`; see `cerebellum/rap_runtime/SOURCE.md`.

Integrated platform branch 2026-11-09: retain the updated RTC comments from `9cc8090d`. Protocol SHA-256: `7bcede194d840936f9e930f82f9650df9cf69073302863811163ab4ce06ee3e8`. Client wire bindings are unchanged by this comment-only synchronization.

## Local additive platform IPC extension — 2026-11-12

Added optional `google.protobuf.Struct native_wire = 3` to `ActionEvent` as a
wire-compatible platform IPC extension sourced from the actual RAP v3
`WriteEvent`; RAP v3 Describe/Write/Read and all existing field numbers are
unchanged. Generated from the canonical
`cerebellum/rap_runtime/src/rap/protocol/rap.proto` with grpcio-tools 1.78.0.

Proto SHA-256: `5c758186513905a18a7d93d136c553efb3572c6614574b56643de42a4b4073b9`.
