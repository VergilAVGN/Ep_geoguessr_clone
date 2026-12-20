import base64
import logging
import math
import random
import time
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query
from fastapi.responses import Response
from pydantic import ValidationError
from redis.exceptions import RedisError

from app.schemas.orbit import (
    OrbitGameResults,
    OrbitGuessRequest,
    OrbitGuessResult,
    OrbitHintResponse,
    OrbitImageResponse,
    OrbitMetadata,
    OrbitRoundSummary,
    OrbitStartRequest,
    OrbitStartResponse,
)
from app.services.image_store import orbit_image_store
from app.services.nasa_service import NasaImageFetchError, nasa_service
from app.services.hints_orbit_service import build_orbit_hint_facts
from app.services.orbit_round_pool import (
    PoolImage,
    PreparedOrbitRound,
    finish_game as finish_orbit_pool,
    invalidate_round,
    mark_round_started,
    prefetch_game_rounds,
    publish_round,
    try_take_round,
)
from app.services.orbit_service import generate_hint

router = APIRouter(prefix="/api/orbit", tags=["orbit"])
logger = logging.getLogger(__name__)

TOTAL_ORBIT_ROUNDS = 5
MAX_SCORE_PER_ROUND = 5000
POOL_WAIT_SECONDS = 10
POOL_POLL_INTERVAL_SECONDS = 0.2
orbit_games: dict[str, dict[str, object]] = {}


@router.get("/random")
def get_random_orbit_image(
    format: Literal["jpeg", "json"] = Query(
        default="jpeg",
        description="Return raw JPEG bytes or a JSON payload with metadata.",
    ),
    game_id: str | None = Query(
        default=None,
        description="Load the next prepared round for an active Orbit game.",
    ),
):
    """
    Fetch a random satellite image from NASA GIBS.

    - `format=jpeg` (default): raw JPEG image
    - `format=json`: metadata + base64-encoded JPEG
    """
    expected_round: int | None = None
    if game_id is not None:
        game = orbit_games.get(game_id)
        if game is None:
            raise HTTPException(status_code=404, detail="Game not found")
        if bool(game["finished"]):
            raise HTTPException(status_code=400, detail="Orbit game already finished")
        expected_round = int(game["completed_rounds"]) + 1
        if expected_round > TOTAL_ORBIT_ROUNDS:
            raise HTTPException(status_code=400, detail="Orbit game already reached the last round")

    redis_available = True
    if game_id is not None and expected_round is not None and expected_round > 1:
        prepared, redis_available = _wait_for_prepared_round(game_id, expected_round)
        if prepared is not None:
            response = _format_prepared_round(game_id, expected_round, prepared, format)
            if response is not None:
                return response

    try:
        image_bytes, raw_metadata = nasa_service.get_random_satellite_image()
    except NasaImageFetchError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    if game_id is not None and expected_round is not None and expected_round > 1:
        prepared = _publish_fallback_round(
            game_id,
            expected_round,
            image_bytes,
            raw_metadata,
            redis_available,
        )
        if prepared is not None:
            response = _format_prepared_round(game_id, expected_round, prepared, format)
            if response is not None:
                return response

    return _format_orbit_image(image_bytes, raw_metadata, format)


def _wait_for_prepared_round(
    game_id: str,
    round_number: int,
) -> tuple[PoolImage | None, bool]:
    deadline = time.monotonic() + POOL_WAIT_SECONDS
    while True:
        try:
            prepared = try_take_round(game_id, round_number)
        except RedisError:
            logger.warning("Redis Orbit pool read failed for game %s", game_id, exc_info=True)
            return None, False
        if prepared is not None:
            return prepared, True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, True
        time.sleep(min(POOL_POLL_INTERVAL_SECONDS, remaining))


def _publish_fallback_round(
    game_id: str,
    round_number: int,
    image_bytes: bytes,
    metadata: dict[str, object],
    redis_available: bool,
) -> PoolImage | None:
    if not redis_available:
        return None

    try:
        image_ref = orbit_image_store.save(image_bytes)
    except OSError as exc:
        raise HTTPException(status_code=500, detail="Could not store Orbit image") from exc

    payload = PreparedOrbitRound(
        round_number=round_number,
        metadata=metadata,
        image_ref=image_ref,
    )
    try:
        publish_result = publish_round(game_id, payload)
    except RedisError:
        logger.warning("Redis Orbit pool write failed for game %s", game_id, exc_info=True)
        return None

    if publish_result != 1:
        orbit_image_store.delete(image_ref)

    try:
        return try_take_round(game_id, round_number)
    except RedisError:
        logger.warning("Redis Orbit pool read failed after fallback for game %s", game_id, exc_info=True)
        return None


def _format_prepared_round(
        game_id: str,
        round_number: int,
        prepared: PoolImage,
        image_format: Literal["jpeg", "json"],
) -> OrbitImageResponse | Response | None:
        try:
            return _format_orbit_image(
                prepared.image_bytes,
                prepared.payload.metadata,
                image_format,
            )
        except ValidationError:
            logger.warning("Ignoring prepared Orbit metadata with an invalid shape", exc_info=True)
            try:
                invalidate_round(game_id, round_number)
            except RedisError:
                logger.warning("Could not invalidate bad Orbit metadata for game %s", game_id, exc_info=True)
            return None


def _format_orbit_image(
    image_bytes: bytes,
    raw_metadata: dict[str, object],
    image_format: Literal["jpeg", "json"],
) -> OrbitImageResponse | Response:
    metadata = OrbitMetadata(**raw_metadata)

    if image_format == "json":
        return OrbitImageResponse(
            metadata=metadata,
            image_base64=base64.b64encode(image_bytes).decode("ascii"),
        )

    return Response(content=image_bytes, media_type="image/jpeg")


@router.post("/start", response_model=OrbitStartResponse)
def start_orbit_game(payload: OrbitStartRequest, background_tasks: BackgroundTasks):
    game_id = payload.game_id or str(random.randint(100000, 999999))
    game = orbit_games.get(game_id)
    is_new_game = game is None

    if game is None:
        game = {
            "round_number": 1,
            "total_rounds": TOTAL_ORBIT_ROUNDS,
            "total_score": 0,
            "finished": False,
            "correct_lat": payload.lat,
            "correct_lon": payload.lon,
            "completed_rounds": 0,
            "rounds": [],
            "hint_used": False,
            "circle_hint_used": False,
            "data_hint_used": False,
            "layer": payload.layer,
            "date": payload.date,
        }
        orbit_games[game_id] = game
    else:
        if bool(game["finished"]):
            raise HTTPException(status_code=400, detail="Orbit game already finished")

        if int(game["completed_rounds"]) >= TOTAL_ORBIT_ROUNDS:
            game["finished"] = True
            raise HTTPException(status_code=400, detail="Orbit game already reached the last round")

        game["round_number"] = int(game["completed_rounds"]) + 1
        game["correct_lat"] = payload.lat
        game["correct_lon"] = payload.lon
        game["hint_used"] = False
        game["circle_hint_used"] = False
        game["data_hint_used"] = False
        game["layer"] = payload.layer
        game["date"] = payload.date

    if is_new_game:
        background_tasks.add_task(prefetch_game_rounds, game_id)
    elif int(game["round_number"]) > 1:
        try:
            mark_round_started(game_id, int(game["round_number"]))
        except RedisError:
            logger.warning("Could not mark Orbit round as started for game %s", game_id, exc_info=True)

    return OrbitStartResponse(
        id=game_id,
        correct_lat=float(game["correct_lat"]),
        correct_lon=float(game["correct_lon"]),
        round_number=int(game["round_number"]),
        total_rounds=int(game["total_rounds"]),
        total_score=int(game["total_score"]),
        finished=bool(game["finished"]),
    )


@router.post("/guess", response_model=OrbitGuessResult)
def submit_orbit_guess(payload: OrbitGuessRequest):
    game = orbit_games.get(payload.id)
    if not game:
        raise HTTPException(status_code=404, detail="Game not found")

    guess_lat = payload.lat
    guess_lon = payload.lon

    if payload.timed_out:
        guess_lat = game.get("last_guess_lat")
        guess_lon = game.get("last_guess_lon")

    if guess_lat is None or guess_lon is None:
        score = 0
        distance_km = 0.0
    else:
        distance_km = _calculate_distance_km(
            guess_lat,
            guess_lon,
            float(game["correct_lat"]),
            float(game["correct_lon"]),
        )
        score = _score_from_distance(distance_km)
    round_number = int(game["round_number"])
    completed_rounds = int(game["completed_rounds"]) + 1
    total_score = int(game["total_score"]) + score
    game["completed_rounds"] = completed_rounds
    game["total_score"] = total_score
    game["finished"] = completed_rounds >= TOTAL_ORBIT_ROUNDS
    if bool(game["finished"]):
        try:
            finish_orbit_pool(payload.id)
        except RedisError:
            logger.warning("Could not clean up Orbit pool for game %s", payload.id, exc_info=True)

    rounds = game.setdefault("rounds", [])
    rounds.append(
        {
            "round_number": round_number,
            "score": score,
            "distance": round(distance_km, 2),
            "guess_lat": guess_lat if guess_lat is not None else 0.0,
            "guess_lon": guess_lon if guess_lon is not None else 0.0,
            "correct_lat": float(game["correct_lat"]),
            "correct_lon": float(game["correct_lon"]),
        }
    )

    return OrbitGuessResult(
        score=score,
        distance=round(distance_km, 2),
        correct_lat=float(game["correct_lat"]),
        correct_lon=float(game["correct_lon"]),
        finished=bool(game["finished"]),
        round_number=round_number,
        total_rounds=TOTAL_ORBIT_ROUNDS,
        game_finished=bool(game["finished"]),
        total_score=total_score,
    )


@router.get("/hint", response_model=OrbitHintResponse)
@router.get("/hint/{game_id}", response_model=OrbitHintResponse)
def get_orbit_hint(game_id: str | None = None):
    if game_id is None:
        if not orbit_games:
            raise HTTPException(status_code=404, detail="Game not found")
        game = next(reversed(orbit_games.values()))
    else:
        game = orbit_games.get(game_id)

    if not game:
        raise HTTPException(status_code=404, detail="Game not found")

    if bool(game.get("circle_hint_used", False)):
        raise HTTPException(status_code=400, detail="Circle hint already used")

    center_lat, center_lon, radius_km = generate_hint(
        float(game["correct_lat"]),
        float(game["correct_lon"]),
    )
    game["circle_hint_used"] = True
    game["hint_used"] = True
    return OrbitHintResponse(
        center_lat=center_lat,
        center_lon=center_lon,
        radius_km=radius_km,
        used=True,
    )


@router.get("/hint/{game_id}/data", response_model=OrbitHintResponse)
def get_orbit_data_hint(game_id: str):
    game = orbit_games.get(game_id)
    if not game:
        raise HTTPException(status_code=404, detail="Game not found")
    if bool(game.get("data_hint_used", False)):
        raise HTTPException(status_code=400, detail="Data hint already used")

    game["data_hint_used"] = True
    return OrbitHintResponse(
        used=True,
        facts=build_orbit_hint_facts(
            latitude=float(game["correct_lat"]),
            longitude=float(game["correct_lon"]),
            layer=game.get("layer") if isinstance(game.get("layer"), str) else None,
            acquisition_date=game.get("date") if isinstance(game.get("date"), str) else None,
        ),
    )


@router.get("/{game_id}/results", response_model=OrbitGameResults)
def get_orbit_results(game_id: str):
    game = orbit_games.get(game_id)
    if not game:
        raise HTTPException(status_code=404, detail="Game not found")

    completed_rounds = int(game.get("completed_rounds", 0))
    if completed_rounds < TOTAL_ORBIT_ROUNDS:
        raise HTTPException(status_code=400, detail="Game is not finished yet")

    total_score = int(game["total_score"])
    max_score = TOTAL_ORBIT_ROUNDS * MAX_SCORE_PER_ROUND
    rounds = [
        OrbitRoundSummary(**round_data)
        for round_data in game.get("rounds", [])
    ]

    return OrbitGameResults(
        id=game_id,
        total_score=total_score,
        max_score=max_score,
        total_rounds=TOTAL_ORBIT_ROUNDS,
        stars=_stars_from_score(total_score, max_score),
        rounds=rounds,
    )


def _stars_from_score(total_score: int, max_score: int) -> int:
    if max_score <= 0:
        return 0

    ratio = total_score / max_score
    if ratio >= 0.9:
        return 5
    if ratio >= 0.7:
        return 4
    if ratio >= 0.5:
        return 3
    if ratio >= 0.3:
        return 2
    if ratio > 0:
        return 1
    return 0


def _calculate_distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius = 6371
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)

    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return radius * c


def _score_from_distance(distance_km: float) -> int:
    if distance_km < 100:
        return 5000
    if distance_km < 500:
        return 3000
    if distance_km < 2000:
        return 1000
    return 0
