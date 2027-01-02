"""HTTP endpoints for the standalone host and client sampler."""
from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime
import sqlite3

from fastapi import FastAPI, HTTPException, Response
from starlette.middleware.trustedhost import TrustedHostMiddleware

from dns_inputs import dns_payload
import periods
import sampler


app = FastAPI(title="fw-metrics", version="2.0", lifespan=sampler.lifespan)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])


@app.get("/health")
def health(response: Response):
    response.headers["Cache-Control"] = "no-store"
    sample = sampler.live_sample()
    ok = sample["collector_status"] == "ok"
    return {
        "ok": ok,
        "sampled_at": sample.get("sampled_at"),
        "age_seconds": sample["sample_age_seconds"],
        "sampling_interval_seconds": sampler.SAMPLE_INTERVAL,
        "smoothing_window_seconds": sampler.SMOOTHING_SECONDS,
    }


@app.get("/stats")
def stats(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return sampler.live_sample()


@app.get("/api/v1/dns/events")
def dns_events() -> Response:
    return Response(content=dns_payload(), media_type="application/json", headers={"Cache-Control": "no-store"})


@app.get("/api/v1/fwrouter/traffic")
def client_traffic(response: Response) -> dict:
    response.headers["Cache-Control"] = "no-store"
    return sampler._clients.traffic(datetime.now(UTC))


@app.get("/api/v1/traffic/period")
def traffic_period(response: Response, start: int, end: int, subject_id: str | None = None) -> dict:
    response.headers["Cache-Control"] = "no-store"
    try:
        with closing(sampler._history_db()) as db:
            return periods.report(db, start, end, subject_id, datetime.now(UTC))
    except ValueError as exc:
        raise HTTPException(422, "Invalid traffic period") from exc
    except (sqlite3.Error, OSError, OverflowError) as exc:
        raise HTTPException(503, "Traffic history unavailable") from exc


@app.get("/api/v1/traffic/monthly")
def client_monthly(response: Response, limit: int = 500, offset: int = 0, snapshot_id: str | None = None) -> dict:
    response.headers["Cache-Control"] = "no-store"
    return sampler._clients.monthly(datetime.now(UTC), limit, offset, snapshot_id)
