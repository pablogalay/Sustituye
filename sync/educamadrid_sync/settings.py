import os
from pathlib import Path
from dotenv import load_dotenv

SYNC_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = SYNC_DIR.parent
DATA_DIR = SYNC_DIR / "data"
CONFIG_DIR = SYNC_DIR / "config"

load_dotenv(REPO_ROOT / ".env")


def _require(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


class Files:
    """Where the service keeps its files. Needs no credential."""
    def __init__(self) -> None:
        self.data_dir = DATA_DIR
        self.pending_responses_path = DATA_DIR / "pending_responses.json"
        self.pending_reasons_path = DATA_DIR / "pending_reasons.json"
        self.imported_ids_path = DATA_DIR / "imported_ids.json"
        self.log_path = DATA_DIR / "sync.log"
        self.field_mapping_path = CONFIG_DIR / "field_mapping.json"


class Settings(Files):
    def __init__(self) -> None:
        super().__init__()
        self.educamadrid_username = _require("EDUCAMADRID_USERNAME")
        self.educamadrid_password = _require("EDUCAMADRID_PASSWORD")
        self.survey_url = _require("EDUCAMADRID_SURVEY_URL")
        self.survey_id = _require("EDUCAMADRID_SURVEY_ID")
        self.app_api_url = os.getenv("APP_API_URL", "http://localhost:8000").rstrip("/")
        self.sync_api_token = _require("SYNC_API_TOKEN")
        self.headless = os.getenv("EDUCAMADRID_HEADLESS", "true").strip().lower() not in {"0", "false", "no"}

        if not self.field_mapping_path.exists():
            raise RuntimeError(
                f"Missing {self.field_mapping_path}. Copy config/field_mapping.example.json to "
                "config/field_mapping.json and fill in the real question codes first."
            )

    def ensure_data_dir(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)


def get_files() -> Files:
    return Files()


def get_settings() -> Settings:
    return Settings()
