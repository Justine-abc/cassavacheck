"""Integration tests through the HTTP layer. Diagnosis tests are skipped automatically when the weights file is absent."""
import io
import os

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from api import config
from api.main import app

client = TestClient(app)
OFFICER_CODE = "test-officer-code"
os.environ[config.OFFICER_CODE_VARIABLE] = OFFICER_CODE
OFFICER = {"X-Officer-Code": OFFICER_CODE}


def green_leaf_jpeg() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (320, 240), (60, 140, 50)).save(buffer, format="JPEG")
    return buffer.getvalue()


def test_health_lists_five_classes():
    body = client.get("/health").json()
    assert body["classes"] == ["CBB", "CBSD", "CGM", "CMD", "healthy"] and "threshold" in body


def test_districts_endpoint_returns_rows():
    rows = client.get("/districts").json()
    assert isinstance(rows, list) and rows and "plants_examined" in rows[0]


def test_wrong_file_type_is_rejected_with_415():
    response = client.post("/diagnose", files={"image": ("notes.txt", b"hello", "text/plain")})
    assert response.status_code == 415


def test_corrupt_image_is_rejected_with_422():
    response = client.post("/diagnose", files={"image": ("broken.jpg", b"not really a jpeg", "image/jpeg")})
    assert response.status_code in (422, 503)   # 503 only when weights are absent on the test machine


@pytest.mark.skipif(not config.WEIGHTS_PATH.exists(), reason="model weights not present")
def test_diagnose_returns_schema_and_district_panel():
    response = client.post("/diagnose", data={"district": "Nyanza", "season": "A"},
                           files={"image": ("leaf.jpg", green_leaf_jpeg(), "image/jpeg")})
    assert response.status_code == 200
    body = response.json()
    assert set(body["probabilities"]) == {"CBB", "CBSD", "CGM", "CMD", "healthy"}
    assert abs(sum(body["probabilities"].values()) - 1.0) < 0.01
    assert body["decision"] in {"abstain", "CBB", "CBSD", "CGM", "CMD", "healthy"}
    assert (body["decision"] == "abstain") == (body["confidence"] < body["threshold"])
    assert body["district_panel"] is not None and "Nyanza" in body["district_panel"]
@pytest.mark.skipif(not config.WEIGHTS_PATH.exists(), reason="model weights not present")
def test_district_does_not_change_the_probabilities():
    photo = green_leaf_jpeg()
    with_district = client.post("/diagnose", data={"district": "Nyanza", "season": "A"}, files={"image": ("leaf.jpg", photo, "image/jpeg")}).json()
    without_district = client.post("/diagnose", files={"image": ("leaf.jpg", photo, "image/jpeg")}).json()
    assert with_district["probabilities"] == without_district["probabilities"]
    assert with_district["decision"] == without_district["decision"]


@pytest.mark.skipif(not config.WEIGHTS_PATH.exists(), reason="model weights not present")
def test_follow_up_is_logged_for_the_officer_and_leaves_the_diagnosis_alone():
    diagnosis = client.post("/diagnose", data={"district": "Nyanza", "season": "A"}, files={"image": ("leaf.jpg", green_leaf_jpeg(), "image/jpeg")}).json()
    reply = client.post("/follow_up", json={"diagnosis_id": diagnosis["diagnosis_id"], "answers": {"whiteflies": "Yes"}, "referral_requested": True})
    assert reply.status_code == 200 and reply.json()["guidance"]
    logged = next(row for row in client.get("/log", headers=OFFICER).json() if row["id"] == diagnosis["diagnosis_id"])
    assert logged["referral_requested"] and logged["answers"] == {"whiteflies": "Yes"}
    assert logged["decision"] == diagnosis["decision"] and logged["confidence"] == diagnosis["confidence"]


def test_follow_up_for_unknown_diagnosis_is_404():
    assert client.post("/follow_up", json={"diagnosis_id": 10**9, "answers": {}}).status_code == 404


def test_every_page_is_served():
    for path in ("/", "/result", "/how-it-works", "/diseases", "/officer", "/my-case", "/privacy"):
        response = client.get(path)
        assert response.status_code == 200 and "<html" in response.text


def test_disease_page_names_no_chemical():
    from api.advice import AdvisoryService
    # The cited source's title contains "Pesticides"; that is a name, not advice.
    text = client.get("/diseases").text.replace("Weeds &amp; Pesticides", "").replace("Weeds & Pesticides", "")
    assert not AdvisoryService.contains_forbidden_words(text)


def test_officer_log_needs_the_access_code():
    assert client.get("/log").status_code == 401
    assert client.get("/log", headers={"X-Officer-Code": "wrong"}).status_code == 401
    assert client.get("/log", headers=OFFICER).status_code == 200


def test_officer_log_is_closed_when_no_code_is_set(monkeypatch):
    monkeypatch.delenv(config.OFFICER_CODE_VARIABLE)
    assert client.get("/log", headers=OFFICER).status_code == 503


def test_farmer_pages_do_not_link_to_the_officer_view():
    for path in ("/", "/result", "/diseases"):
        assert 'href="/officer"' not in client.get(path).text


@pytest.mark.skipif(not config.WEIGHTS_PATH.exists(), reason="model weights not present")
def test_unknown_district_or_season_is_refused_before_anything_is_stored():
    before = len(client.get("/log", headers=OFFICER, params={"limit": 200}).json())
    for data in ({"district": "Atlantis", "season": "A"}, {"district": "Nyanza", "season": "Z"}):
        response = client.post("/diagnose", data=data, files={"image": ("leaf.jpg", green_leaf_jpeg(), "image/jpeg")})
        assert response.status_code == 422
    assert len(client.get("/log", headers=OFFICER, params={"limit": 200}).json()) == before


def test_service_refuses_to_diagnose_without_calibration(monkeypatch):
    import api.main as main
    monkeypatch.setattr(main, "settings", None)
    response = client.post("/diagnose", files={"image": ("leaf.jpg", green_leaf_jpeg(), "image/jpeg")})
    assert response.status_code == 503
