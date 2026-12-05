> Historical v2 client wire snapshot. The former Runtime source is no longer bundled; old source paths below are provenance, not deployment instructions.

RAP v2 protocol snapshot from RAP Runtime.

Proto SHA-256: `8cd0fb344463040f34bf943e831eb146ea23dfaeeae47217f60c7efd3464857a`.

Upstream RoboDojo revision: 3608acb8e7451b7027f595e2c9cbde5e5ed2d1a9 (Motion.PlanAction).
Generated with grpcio-tools 1.78.0; only Python package imports/module names are adapted.
Regenerate with `python scripts/sync_rap_proto.py /path/to/rap-v2-checkout`.
No runtime or driver code is bundled.

Platform embedding: `descriptor_namespace.py` assigns Python descriptors a private
package so the bundled RTC client and this PlanAction client can coexist. Wire
field numbers and gRPC `/rap.v2.*` paths are unchanged. When regenerating, retain
the `_add_serialized_file` loader in `rap_pb2.py`.

## Platform compatibility update — 2026-11-09

RAP v2 client snapshot from the platform RAP compatibility update.

Preserves existing RTC fields; adds optional Motion.PlanAction, Description.read_cache_policy and ReadRequest.accept_cached. Legacy max_age_ms=0 still means 500 ms unless accept_cached is explicitly true.

Proto SHA-256: `eb5030b646c64fbce79d256fba027383cec239d52d0697dc30635cbc53372a72`.

Generated with grpcio-tools 1.78.0. Python descriptors use a private namespace; wire paths and numbers are unchanged.

Local RAP compatibility source commit: `c6e1843c1d1df497eb45be40586977419cf94ba9`; see `cerebellum/rap_runtime/SOURCE.md`.

Integrated platform branch 2026-11-09: retain the updated RTC comments from `9cc8090d`. Protocol SHA-256: `7bcede194d840936f9e930f82f9650df9cf69073302863811163ab4ce06ee3e8`. Client wire bindings are unchanged by this comment-only synchronization.
