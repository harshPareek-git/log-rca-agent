"""The app instance served by: uv run fastapi dev src/rca/api/app.py

Importing this builds the app from env / .env and fails fast on bad settings.
Tests import create_app from rca.api.factory instead, so they never need a real .env.
"""

from rca.api.factory import create_app

app = create_app()
