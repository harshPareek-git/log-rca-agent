"""Neo4j connection."""

from neo4j import AsyncDriver, AsyncGraphDatabase

from rca.config import Settings

DATABASE = "neo4j"  # Community edition has a single database


def make_driver(settings: Settings) -> AsyncDriver:
    """Lazy: no connection is opened until the first query."""
    return AsyncGraphDatabase.driver(
        settings.neo4j_url, auth=(settings.neo4j_user, settings.neo4j_password.get_secret_value())
    )
