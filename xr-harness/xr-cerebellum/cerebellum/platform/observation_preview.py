"""Browser preview of the shared RAP observation cache, without per-viewer capture."""
import json
import time


def serve_preview(handler, host):
    # An advertised WHEP channel does not forbid fallback: a stalled browser
    # uses the same resident pool, never an independent per-viewer RAP capture.
    source = host._system0_observation_key()
    handler.close_connection = True
    handler._response_started = True
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Accel-Buffering", "no")
    handler.send_header("Connection", "close")
    handler.end_headers()
    if handler.command == "HEAD":
        return
    # A slow/disconnected viewer cannot build an unbounded queue of old frames.
    handler.connection.settimeout(5)
    previous = None
    try:
        while source == host._system0_observation_key():
            started = time.monotonic()
            payload = host._observation_stream().get()
            if source != host._system0_observation_key():
                break
            cache = payload.get("cache", {})
            loading = payload.get("state") == "loading" and payload.get("code") == "environment_reset"
            failed = bool(not loading and (payload.get("error") or cache.get("stale")))
            sequence = cache.get("sequence")
            if loading or failed or sequence is None or sequence != previous:
                if failed:
                    payload = {"error": payload.get("error") or "observation_stale", "images": []}
                data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                handler.wfile.write(f"data: {data}\n\n".encode())
                previous = sequence
            else:
                handler.wfile.write(b": waiting\n\n")
            handler.wfile.flush()
            time.sleep(max(0, (1 if (failed or loading) else 1 / host.OBS_CACHE_HZ) - (time.monotonic() - started)))
    except (OSError, TimeoutError):
        pass  # Browser closed or stopped reading; the shared cache idles itself.
