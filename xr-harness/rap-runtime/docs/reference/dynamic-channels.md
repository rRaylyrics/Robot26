# Dynamic Channel Describe hook

This page defines the shared, adapter-facing hook for reporting changing
`pb.Channel` values through the existing `Describe` response. It adds no RPC,
wire message, SDK method, or second descriptor DTO: the key is the existing
`capability_key` (`"<instance_id>.<capability>"`) and the value is the existing
`rap.v3.Channel`.

The hook is common runtime plumbing, not proof of native media readiness. At
this revision it is exercised by developer regression tests only; it does not
mean every adapter is wired, and it does not make any stream `ready`.

## API

```python
Runtime(
    capabilities, motion, state,
    *,
    ...,
    describe_channels=None,          # Callable[[], Mapping[str, list[pb.Channel]] | None]
    describe_channels_managed=(),    # Iterable[str] of existing capability_key values
)
```

`describe_channels` and `describe_channels_managed` must be supplied together.
Managed keys are validated against the registered capabilities; a typo is a
startup error, not a silently ignored channel.

For the normal server path, an adapter exposes the same two names and the
server passes them to `Runtime`:

```python
from rap.protocol import rap_pb2 as pb


class ExampleAdapter:
    # Only these capability keys are owned by the dynamic snapshot.
    describe_channels_managed = ("camera.front.rgb_stream",)

    def __init__(self, media):
        # The owner loop is responsible for refreshing this cache.
        self._media = media

    def describe_channels(self):
        # Pure get-latest call. No HTTP, SDK call, render, physics step, or
        # blocking health probe happens here.
        latest = self._media.cached_channel_snapshot()
        if latest is None:
            return None
        if not latest.ready:
            return {"camera.front.rgb_stream": []}
        return {
            "camera.front.rgb_stream": [
                pb.Channel(
                    transport="whep",
                    endpoint=latest.endpoint,
                    encoding="h264",
                    port=latest.port,
                )
            ]
        }
```

This example is schematic. It does not represent a native adapter, a live
bridge, or an accepted stream.

## Managed keys and snapshot semantics

The callback is synchronous and is invoked once per `Describe`, including
target- or profile-filtered `Describe` calls. The result applies only to the
selected managed capabilities in that response.

| Callback result | Effect |
|---|---|
| `None` | Keep the adapter's static channels exactly as declared for this response. |
| Mapping containing a managed key | Replace that capability's channels with the supplied list. |
| Mapping omitting a managed key | Treat that managed capability as having no channels. |
| `{}` | Withdraw channels from every managed capability. |
| Invalid value or callback exception | Withdraw channels from every managed capability atomically. |
| Unmanaged key in the mapping | Reject the whole snapshot as invalid; withdrawals stay limited to managed keys. |

A mapping is authoritative for its managed keys. It never clears channels on
capabilities outside `describe_channels_managed`. Static control or other
non-managed channels remain untouched.

The hook does not mutate stored declarations, the adapter cache, the contract
catalogue, or the `Runtime` capability table. Each `pb.Channel` is copied into
the response, so a client mutating a Describe result cannot affect the next
`Describe`.

## Failure policy

A callback failure does not fail `Describe` and does not keep an earlier
`ready` channel alive. Managed channels are withdrawn, other capabilities stay
describable, and the reason is recorded on
`Runtime.channel_snapshot_error`. A later successful snapshot (or `None`) clears
that media-local error.

The media error is deliberately kept out of `RuntimeStatus.healthy` and
`RuntimeStatus.control_error`. A channel cache fault must not mark motion or
control offline, and an existing real control error remains unchanged.

Invalid snapshot input is also fail-closed for managed channels only. This
includes a non-mapping result, a non-list/tuple channel value, a
non-`pb.Channel` item, an empty `transport`, or a key outside the managed set.

## Readiness and cache-only rule

`Channel` metadata may describe only factual health from the actual backend
source, the live encoder, and the MediaMTX video-track check. A URL, process id,
configured endpoint, or an earlier ready state is not sufficient.

The callback must not start FFmpeg, poll MediaMTX, call a vendor SDK, render,
step physics, or perform network I/O per `Describe`. If the owner bridge checks
health over the network (for example inside its `stream_descriptors()` method),
the owner must run that check on its own background loop and hand the callback
a cached snapshot. The callback only reads that snapshot.

Browser playback or decoded-track receipts are separate acceptance evidence.
They are not a startup gate for publishing a factually healthy track, and the
hook must not convert an absent browser receipt into a current/ready
verification claim.

## Non-claims

- This revision adds the common hook and developer regression coverage only.
- It does not wire a specific adapter, start a bridge, or validate a native
  source, encoder, MediaMTX track, WHEP signalling, UDP path, or browser.
- A `pb.Channel` in a `Describe` response is a reported channel, not proof of
  playback or a completed media acceptance run.
