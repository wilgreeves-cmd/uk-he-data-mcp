"""Where the local database and downloads live."""

from pathlib import Path

from platformdirs import user_data_dir

DATA_DIR = Path(user_data_dir("uk-he-data-mcp"))
DB_PATH = DATA_DIR / "uk_he.duckdb"


def ensure_data_dir() -> Path:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    return DATA_DIR
