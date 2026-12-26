"""Tests for DatabaseService.save_from_transcript_object.

The models use PostgreSQL-only types (UUID, JSONB and a partial unique
index), so these tests need a real PostgreSQL database. They are skipped
unless TEST_DATABASE_URL is set, for example:

    docker compose up -d postgres
    export TEST_DATABASE_URL=postgresql://bitcoin:bitcoin@localhost:5434/transcription_engine
    pytest tests/test_database_service.py

Each test creates its own schema and drops it afterwards, so existing
tables in that database are never touched.
"""

import os
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app import database
from app.models import Base, ContentItem, ContentSource, Transcript
from app.services.database_service import DatabaseService


TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL, reason="set TEST_DATABASE_URL to a PostgreSQL URL"
)


@pytest.fixture
def db(monkeypatch):
    """A DatabaseService bound to a throwaway schema, plus a session factory."""
    schema = f"test_{uuid.uuid4().hex[:12]}"
    admin = create_engine(TEST_DATABASE_URL)
    engine = None
    schema_created = False
    try:
        with admin.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        schema_created = True
        engine = create_engine(
            TEST_DATABASE_URL,
            connect_args={"options": f"-csearch_path={schema}"},
        )
        Base.metadata.create_all(engine)
        session_factory = sessionmaker(bind=engine)
        # app.config can load DATABASE_URL from .env. Setting the engine here
        # means the app never reads it during the test.
        monkeypatch.setattr(database, "_engine", engine)
        monkeypatch.setattr(database, "_SessionLocal", session_factory)
        yield DatabaseService(), session_factory
    finally:
        # Also runs if setup fails, so no schema is left behind.
        if engine is not None:
            engine.dispose()
        if schema_created:
            with admin.begin() as conn:
                conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def make_transcript(url, loc="misc", raw="raw text"):
    """The parts of a pipeline Transcript that the save step reads."""
    source = SimpleNamespace(
        source_file=url, loc=loc, title="A talk", speakers=[]
    )
    return SimpleNamespace(source=source, outputs={"raw": raw}, summary=None)


def test_saving_the_same_url_twice_adds_a_new_version(db):
    service, session_factory = db
    url = "https://example.com/podcast/episode-1.mp3"

    first = service.save_from_transcript_object(make_transcript(url, raw="v1"))
    second = service.save_from_transcript_object(make_transcript(url, raw="v2"))

    assert first is not None
    assert second is not None
    with session_factory() as session:
        item = session.query(ContentItem).filter_by(url=url).one()
        saved = (
            session.query(Transcript)
            .filter_by(content_item_id=item.id)
            .order_by(Transcript.version)
            .all()
        )
        assert [(t.version, t.is_current, t.raw_text) for t in saved] == [
            (1, False, "v1"),
            (2, True, "v2"),
        ]


def test_save_attaches_to_an_item_from_another_source(db):
    service, session_factory = db
    url = "https://www.youtube.com/watch?v=abc123XYZ00"
    with session_factory() as session:
        channel = ContentSource(
            name="A channel", slug="a-channel", source_type="youtube"
        )
        session.add(channel)
        session.flush()
        session.add(
            ContentItem(
                source_id=channel.id,
                external_id="abc123XYZ00",
                title="A talk",
                content_type="video",
                url=url,
                status="in_queue",
            )
        )
        session.commit()

    # Queued by hand, so loc is the default "misc", not the channel's slug.
    saved = service.save_from_transcript_object(make_transcript(url))

    assert saved is not None
    with session_factory() as session:
        item = session.query(ContentItem).filter_by(url=url).one()
        assert item.source.slug == "a-channel"
        assert item.status == "transcribed"
        assert [t.version for t in item.transcripts] == [1]
