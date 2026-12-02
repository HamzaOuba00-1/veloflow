"""Public API: station forecasts, critical stations, "should I go now?".

The API serves the document written by ``veloflow-predict`` (a local file or
an ``https://`` URL, such as the public object in Cloud Storage), reloaded at
most once per ``ttl`` seconds. It computes nothing heavy: every request is a
lookup or a sort over about 1,500 stations.

Endpoints (OpenAPI documentation at ``/docs``):

* ``GET /health``: age of the forecasts and model in service;
* ``GET /stations`` and ``GET /stations/{station_id}`` (requirement F5);
* ``GET /critical``: stations most likely to be empty or full (F3);
* ``GET /recommend``: near a point, where to find a bike or a dock (F2).
"""

import os
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from veloflow.serving.queries import (
    best_option,
    freshness,
    options_near,
)
from veloflow.serving.queries import (
    critical as rank_critical,
)
from veloflow.serving.source import (
    DEFAULT_SOURCE,
    SOURCE_ENV,
    ForecastStore,
    ForecastsUnavailableError,
)

Horizon = Literal["15", "30", "60"]

# Responses above this size are gzipped: ``/stations`` is about 1,500 stations
# of JSON, and outbound traffic is the only thing the service is billed for.
GZIP_MINIMUM_BYTES = 1_000


class Counts(BaseModel):
    """Bikes and docks at a station."""

    mechanical: float
    ebike: float
    docks: float


class Forecast(BaseModel):
    """Forecast of a station at one horizon."""

    mechanical: float
    ebike: float
    docks: float
    mechanical_interval: tuple[float, float]
    ebike_interval: tuple[float, float]
    docks_interval: tuple[float, float]
    p_empty: float
    p_full: float


class Station(BaseModel):
    """A station, its state at the forecast origin and its forecasts."""

    station_id: int
    code: str | None
    name: str
    lat: float
    lon: float
    capacity: int | None
    now: Counts
    forecasts: dict[str, Forecast]


class Health(BaseModel):
    """Freshness of the forecasts in service."""

    status: Literal["ok", "stale"]
    origin: str | None
    generated_at: str
    age_seconds: float
    stations: int
    model: dict[str, str]


class Critical(BaseModel):
    """A station at risk, with its probability."""

    station_id: int
    name: str
    lat: float
    lon: float
    probability: float
    now: Counts


class Option(BaseModel):
    """A nearby station and the chance to find what is needed there."""

    station_id: int
    name: str
    distance_m: float
    probability: float
    now: Counts


class Recommendation(BaseModel):
    """Answer to "should I go now?" near a point."""

    need: Literal["bike", "dock"]
    horizon: Horizon
    nearest: Option | None
    go_to_nearest: bool
    best: Option | None
    options: list[Option]


def create_app(store: ForecastStore) -> FastAPI:
    """The FastAPI application over a forecast store."""
    app = FastAPI(
        title="VéloFlow",
        version="0.1.0",
        description="Forecasts of Vélib' Métropole bikes and docks at 15, 30 and 60 minutes.",
    )
    app.add_middleware(GZipMiddleware, minimum_size=GZIP_MINIMUM_BYTES)

    @app.exception_handler(ForecastsUnavailableError)
    async def unavailable(_: Request, error: ForecastsUnavailableError) -> JSONResponse:
        """No usable document yet: 503, so that clients retry later."""
        return JSONResponse(status_code=503, content={"detail": f"forecasts unavailable: {error}"})

    @app.get("/health")
    def health() -> Health:
        """Age of the forecasts in service; ``stale`` after 30 minutes."""
        document = store.document()
        status, age = freshness(document, datetime.now(UTC))
        return Health(
            status=status,
            origin=document["origin"],
            generated_at=document["generated_at"],
            age_seconds=round(age, 1),
            stations=len(document["stations"]),
            model={k: str(v) for k, v in document["model"].items()},
        )

    @app.get("/stations")
    def stations() -> list[Station]:
        """Every station with its state and forecasts."""
        return [Station(**s) for s in store.stations()]

    @app.get("/stations/{station_id}")
    def station(station_id: int) -> Station:
        """One station; 404 if it has no forecast."""
        for entry in store.stations():
            if entry["station_id"] == station_id:
                return Station(**entry)
        raise HTTPException(404, f"no forecast for station {station_id}")

    @app.get("/critical")
    def critical(
        event: Literal["empty", "full"] = "empty",
        horizon: Horizon = "60",
        limit: Annotated[int, Query(ge=1, le=500)] = 20,
        min_probability: Annotated[float, Query(ge=0.0, le=1.0)] = 0.0,
    ) -> list[Critical]:
        """Stations most likely to be empty (or full) at the horizon."""
        return [
            Critical(
                station_id=s["station_id"],
                name=s["name"],
                lat=s["lat"],
                lon=s["lon"],
                probability=p,
                now=Counts(**s["now"]),
            )
            for p, s in rank_critical(store.stations(), event, horizon, limit, min_probability)
        ]

    @app.get("/recommend")
    def recommend(
        lat: Annotated[float, Query(ge=48.5, le=49.2)],
        lon: Annotated[float, Query(ge=1.9, le=2.8)],
        need: Literal["bike", "dock"] = "bike",
        horizon: Horizon = "15",
        radius_m: Annotated[float, Query(gt=0, le=2000)] = 500.0,
        min_probability: Annotated[float, Query(ge=0.0, le=1.0)] = 0.8,
    ) -> Recommendation:
        """Should I go to the nearest station now, or to another one nearby?

        The chance of success is ``1 - P(empty)`` for a bike and
        ``1 - P(full)`` for a dock at the horizon (the time to walk there).
        ``best`` is the nearest station with at least ``min_probability``.
        """
        options = [
            Option(
                station_id=o["station"]["station_id"],
                name=o["station"]["name"],
                distance_m=o["distance_m"],
                probability=round(o["probability"], 3),
                now=Counts(**o["station"]["now"]),
            )
            for o in options_near(store.stations(), lat, lon, need, horizon, radius_m)
        ]
        nearest = options[0] if options else None
        best = best_option([o.model_dump() for o in options], min_probability)
        return Recommendation(
            need=need,
            horizon=horizon,
            nearest=nearest,
            go_to_nearest=nearest is not None and nearest.probability >= min_probability,
            best=Option(**best) if best else None,
            options=options,
        )

    @app.get("/status")
    def status() -> dict[str, Any]:
        """Monitoring, measured on the VM at each forecast run.

        Collector health over the last hour, models in service, real accuracy
        per horizon over the last 24 hours (model and persistence), interval
        coverage, and the alerts raised by the rules it lists. 404 for a
        document written before monitoring existed.
        """
        block: dict[str, Any] | None = store.document().get("status")
        if block is None:
            raise HTTPException(404, "this forecast document has no monitoring block")
        return block

    return app


app = create_app(ForecastStore(os.environ.get(SOURCE_ENV, DEFAULT_SOURCE)))


def main() -> None:  # pragma: no cover - starts a server
    """Serve the API on ``$PORT`` (Cloud Run sets it), 8000 by default."""
    import uvicorn

    uvicorn.run(
        app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000"))
    )  # all interfaces: inside a container
