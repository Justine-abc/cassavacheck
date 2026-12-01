"""CassaCheck API: routes only. Every piece of logic lives in its own module (classifier, calibration, districts, advice, log_store).

Run: uvicorn api.main:app --host 0.0.0.0 --port 8000 --reload
Swagger UI: http://localhost:8000/docs   Web page: http://localhost:8000/
"""
import io
import os
import secrets

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel
import torch

from api import config
from api.advice import AdvisoryService
from api.calibration import AbstentionGate, CalibrationSettings, Calibrator
from api.classifier import MobileNetV3Classifier
from api.districts import DistrictRepository, is_known_district
from api.leaf_check import LeafCheck
from api.log_store import CASE_STATUSES, DiagnosisLog
from api.referral import normalise_rwanda_phone, officer_note_problem

app = FastAPI(title="CassaCheck API", version="0.2.0",
              description="Five-class cassava leaf diagnosis with calibrated confidence and abstention. "
                          "District information is served separately and never changes the diagnosis.")

torch.set_num_threads(config.TORCH_THREADS)

# Built once at start-up; each object has one responsibility and can be swapped (another backbone, PostgreSQL log) without touching routes.
classifier = MobileNetV3Classifier(config.WEIGHTS_PATH)
try:
    settings = CalibrationSettings.load(config.CALIBRATION_PATH)
except FileNotFoundError:
    settings = None  # no frozen temperature and threshold: /diagnose refuses (503) instead of answering uncalibrated
calibrator = Calibrator(settings.temperature) if settings else None
gate = AbstentionGate(settings.threshold) if settings else None
leaf_check = LeafCheck.load(config.LEAF_CHECK_PATH)
advisory = AdvisoryService()
districts = DistrictRepository(config.DISTRICT_TABLE_PATH)
log = DiagnosisLog(config.LOG_DATABASE_PATH, config.DATABASE_URL)
MODEL_VERSION = (f"{classifier.name}:{config.WEIGHTS_PATH.name}:T{settings.temperature}:tau{settings.threshold}"
                 if settings else f"{classifier.name}:{config.WEIGHTS_PATH.name}:uncalibrated")


@app.get("/health")
def health():
    return {"status": "ok", "weights_loaded": classifier.weights_loaded, "classes": config.CLASS_NAMES,
            "calibration_loaded": settings is not None,
            "temperature": settings.temperature if settings else None, "threshold": settings.threshold if settings else None,
            "calibration_fitted_on": settings.fitted_on if settings else "calibration.json not found: diagnosis refused",
            "min_plant_fraction": leaf_check.min_plant_fraction, "leaf_check_fitted_on": leaf_check.fitted_on}


@app.get("/districts")
def list_districts():
    """Published district incidence with survey year and number of fields: information for the panel, not a probability for a leaf."""
    return districts.all_rows()


@app.get("/districts/choices")
def district_choices():
    """All 30 districts for the picker, each flagged with whether a published survey value exists."""
    return districts.choices()


def require_officer(x_officer_code: str | None = Header(default=None)) -> None:
    """Only extension officers read the case log. Farmers never sign in and never see it.
    The code lives in an environment variable on the server; if it is missing the log stays closed."""
    expected = os.environ.get(config.OFFICER_CODE_VARIABLE)
    if not expected:
        raise HTTPException(status_code=503, detail="Officer access is not set up on this server.")
    if not x_officer_code or not secrets.compare_digest(x_officer_code.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Officer access code required.")


@app.get("/log", dependencies=[Depends(require_officer)])
def recent_log(limit: int = 50, district: str | None = None):
    """Extension-officer view: recent requests (date, district, season, decision, confidence, answers) and, for referred
    cases, the case status, the officer's note and a phone number only where the farmer consented to be called."""
    return log.recent(limit=min(limit, 200), district=district)


@app.post("/diagnose")
async def diagnose(image: UploadFile = File(...), district: str | None = Form(default=None), season: str | None = Form(default=None)):
    """One leaf photo in; calibrated probabilities, a label or an abstention, advice, and the district panel out."""
    if image.content_type not in config.ACCEPTED_IMAGE_TYPES:
        raise HTTPException(status_code=415, detail="Upload a JPEG or PNG photograph")
    if not classifier.weights_loaded:
        raise HTTPException(status_code=503, detail="Model weights not found in models/; run notebook 02 first")
    if settings is None:
        raise HTTPException(status_code=503, detail="Calibration file not found in models/; the service does not diagnose without its frozen temperature and threshold")
    district = district or None
    season = season or None
    if district is not None and not is_known_district(district):
        raise HTTPException(status_code=422, detail="Unknown district: choose one from the list")
    if season is not None and season not in config.SEASONS:
        raise HTTPException(status_code=422, detail="Unknown season: choose A, B or C")
    raw_bytes = await image.read()
    if len(raw_bytes) > config.MAX_IMAGE_BYTES:
        raise HTTPException(status_code=413, detail="Image larger than 10 MB")
    try:
        picture = Image.open(io.BytesIO(raw_bytes))
        picture.load()
    except (UnidentifiedImageError, OSError):
        raise HTTPException(status_code=422, detail="The file is not a readable image")
    if not leaf_check.looks_like_leaf(picture):
        # Refused before the model: no diagnosis, nothing logged.
        raise HTTPException(status_code=422, detail="This does not look like a leaf photo. Take one cassava leaf filling the frame, in daylight.")

    logits = classifier.predict_logits(picture)
    decision = gate.decide(calibrator.calibrate(logits))
    guidance = advisory.advice_for(decision)
    panel = districts.lookup(district) if district else None
    diagnosis_id = log.record(district, season, decision, MODEL_VERSION)

    return {
        "diagnosis_id": diagnosis_id,
        "decision": "abstain" if decision.abstained else decision.label,
        "label_long": None if decision.abstained else config.CLASS_LONG_NAMES[decision.label],
        "confidence": decision.confidence,
        "threshold": settings.threshold,
        "probabilities": decision.probabilities,
        "advice": guidance["advice"],
        "follow_up_questions": guidance["follow_up_questions"],
        "referral": guidance["referral"],
        "district_panel": panel.sentence() if panel else None,
        "model_version": MODEL_VERSION,
    }


class FollowUp(BaseModel):
    diagnosis_id: int
    answers: dict[str, str] = {}
    referral_requested: bool = False


@app.post("/follow_up")
def follow_up(body: FollowUp):
    """The farmer's answers to the follow-up questions and, if asked, a referral to the extension officer.
    Adds guidance and goes to the officer's log; the diagnosis and its probabilities are never recomputed."""
    if not log.exists(body.diagnosis_id):
        raise HTTPException(status_code=404, detail="Unknown diagnosis")
    answers = advisory.valid_answers(body.answers)
    log.add_follow_up(body.diagnosis_id, answers, body.referral_requested)
    return {"diagnosis_id": body.diagnosis_id, "answers": answers, "guidance": advisory.guidance_for_answers(answers),
            "referral_requested": body.referral_requested}


class Referral(BaseModel):
    diagnosis_id: int
    answers: dict[str, str] = {}
    contact_consent: bool = False
    phone: str | None = None


@app.post("/referral")
def referral(body: Referral):
    """The farmer sends the case to the extension officer. Returns the case number and a check code; with both, the
    farmer can read the officer's answer on the "My case" page. A phone number is accepted only with consent."""
    if not log.exists(body.diagnosis_id):
        raise HTTPException(status_code=404, detail="Unknown diagnosis")
    phone = None
    if body.phone and body.phone.strip():
        if not body.contact_consent:
            raise HTTPException(status_code=422, detail="Tick the consent box to share a phone number, or leave the number empty.")
        phone = normalise_rwanda_phone(body.phone)
        if phone is None:
            raise HTTPException(status_code=422, detail="Enter a Rwandan mobile number, for example 0788 123 456.")
    log.add_follow_up(body.diagnosis_id, advisory.valid_answers(body.answers), True)
    check_code = log.open_referral(body.diagnosis_id, phone)
    return {"case_number": body.diagnosis_id, "check_code": check_code, "contact_saved": phone is not None}


class CaseLookup(BaseModel):
    case_number: int
    check_code: str


@app.post("/case")
def case_status(body: CaseLookup):
    """Farmer's view of one case: status and the officer's note, never the phone number. Needs the check code.
    POST, not GET: the code travels in the request body, so it never appears in a web address, the browser history
    or the server's request log."""
    found = log.case_status(body.case_number, body.check_code)
    if found is None:
        raise HTTPException(status_code=404, detail="No case with this number and code. Check both and try again.")
    return found


class CaseUpdate(BaseModel):
    status: str
    officer_note: str | None = None


@app.put("/cases/{case_number}", dependencies=[Depends(require_officer)])
def update_case(case_number: int, body: CaseUpdate):
    """The officer records progress. Marking a case answered deletes the farmer's phone number."""
    if body.status not in CASE_STATUSES:
        raise HTTPException(status_code=422, detail=f"Status must be one of: {', '.join(CASE_STATUSES)}")
    note = body.officer_note.strip() if body.officer_note and body.officer_note.strip() else None
    problem = officer_note_problem(note)
    if problem:
        raise HTTPException(status_code=422, detail=problem)
    if not log.update_case(case_number, body.status, note):
        raise HTTPException(status_code=404, detail="No referred case with this number")
    return {"case_number": case_number, "status": body.status, "officer_note": note}


app.mount("/static", StaticFiles(directory=config.STATIC_DIRECTORY), name="static")


# One HTML file per screen of the design; all logic is in the API, the pages only call it.
PAGES = {"/": "index.html", "/result": "result.html", "/how-it-works": "how_it_works.html", "/diseases": "diseases.html", "/officer": "officer.html",
         "/my-case": "my_case.html", "/privacy": "privacy.html"}


def page_route(file_name: str):
    # no-cache: the browser asks each time whether the page changed, so an update shows without a hard refresh.
    return lambda: FileResponse(config.STATIC_DIRECTORY / file_name, headers={"Cache-Control": "no-cache"})


for path, file_name in PAGES.items():
    app.get(path, include_in_schema=False)(page_route(file_name))
