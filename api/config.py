"""Paths and constants shared by the API. Nothing here is tuned; tuned values live in models/calibration.json."""
import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
MODELS_DIRECTORY = PROJECT_ROOT / "models"
WEIGHTS_PATH = MODELS_DIRECTORY / "mobilenetv3_baseline.pt"
CALIBRATION_PATH = MODELS_DIRECTORY / "calibration.json"
LEAF_CHECK_PATH = MODELS_DIRECTORY / "leaf_check.json"
DISTRICT_TABLE_PATH = PROJECT_ROOT / "data" / "district_prevalence.csv"
# Overridable so the test suite writes to a temporary log instead of the officer's real one.
LOG_DATABASE_PATH = Path(os.environ.get("CASSACHECK_LOG_PATH", PROJECT_ROOT / "data" / "diagnosis_log.sqlite"))
# A hosted PostgreSQL address, set on the server only. When present the log lives there and survives a restart;
# when absent (a laptop, the test suite) the SQLite file above is used.
DATABASE_URL = os.environ.get("DATABASE_URL") or None
STATIC_DIRECTORY = PROJECT_ROOT / "api" / "static"
# Access code for the officer view. Set on the server (Render environment variable), never written in the repository.
# When it is not set, the officer log is closed to everyone.
OFFICER_CODE_VARIABLE = "CASSACHECK_OFFICER_CODE"

# Same order as the Kaggle label ids 0 to 4; the model's output index is this list's index.
CLASS_NAMES = ["CBB", "CBSD", "CGM", "CMD", "healthy"]
CLASS_LONG_NAMES = {
    "CBB": "Cassava bacterial blight",
    "CBSD": "Cassava brown streak disease",
    "CGM": "Cassava green mite",
    "CMD": "Cassava mosaic disease",
    "healthy": "Healthy",
}
# CPU threads for the model. The free Render plan gives a fraction of one CPU; several threads then compete for it
# and one diagnosis took 4 to 9 s. One thread: about 0.5 s under a 10% CPU cap (docs/testing/README.md).
TORCH_THREADS = int(os.environ.get("CASSACHECK_TORCH_THREADS", "1"))
ACCEPTED_IMAGE_TYPES = {"image/jpeg", "image/png"}
SEASONS = {"A", "B", "C"}  # crop seasons offered on the diagnose page (api/static/app.js); anything else is refused
MAX_IMAGE_BYTES = 10 * 1024 * 1024
