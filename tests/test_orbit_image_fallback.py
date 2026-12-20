import base64

from fastapi.testclient import TestClient

from app.main import app
from app.routers import orbit


client = TestClient(app)


def test_missing_pool_reference_falls_back_to_provider(monkeypatch):
    game_id = "fallback-game"
    orbit.orbit_games[game_id] = {
        "round_number": 1,
        "total_rounds": 5,
        "total_score": 0,
        "finished": False,
        "correct_lat": 0,
        "correct_lon": 0,
        "completed_rounds": 1,
        "rounds": [],
        "hint_used": False,
        "circle_hint_used": False,
        "data_hint_used": False,
        "layer": None,
        "date": None,
    }
    monkeypatch.setattr(orbit, "POOL_WAIT_SECONDS", 0)
    monkeypatch.setattr(orbit, "_wait_for_prepared_round", lambda *_: (None, False))
    monkeypatch.setattr(
        orbit.nasa_service,
        "get_random_satellite_image",
        lambda: (
            b"fallback-jpeg",
            {
                "latitude": 51.5,
                "longitude": -0.1,
                "layer": "MODIS_Terra_CorrectedReflectance_TrueColor",
                "date": "2026-01-01",
                "bbox": "0,0,1,1",
            },
        ),
    )
    monkeypatch.setattr(orbit, "_publish_fallback_round", lambda *args: None)

    try:
        response = client.get(
            "/api/orbit/random",
            params={"format": "json", "game_id": game_id},
        )
    finally:
        orbit.orbit_games.pop(game_id, None)

    assert response.status_code == 200
    assert response.json()["image_base64"] == base64.b64encode(b"fallback-jpeg").decode("ascii")
    assert response.json()["metadata"]["latitude"] == 51.5
