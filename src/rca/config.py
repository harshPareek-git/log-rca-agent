"""Project paths, in one place so no module has to count parent directories itself."""

from pathlib import Path

# src/rca/config.py -> parents[0]=src/rca, [1]=src, [2]=project root
PROJECT_ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = PROJECT_ROOT / ".env"
LOG_FILE = PROJECT_ROOT / "logs" / "app.log"
