import asyncio
from io import BytesIO
from pathlib import Path

import pytest
from fastapi import Request
from fastapi.responses import Response, StreamingResponse
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import QueuePool

from app.models.base import Base
from app.models.enums import RoleEnum
from app.models.security import SecurityAuditEvent
from app.models.user import User
from app.routers.media import stream_audio
from app.services.media_service import MediaService
from app.services.task_service import TaskService


@pytest.mark.parametrize("group_audio", [False, True])
def test_audio_releases_database_before_preparing_response(tmp_path, monkeypatch, group_audio):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'media.db'}", poolclass=QueuePool, pool_size=1, max_overflow=0, pool_timeout=0.1
    )
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        actor = User(email="media@test.com", full_name="Media", password_hash="unused", role=RoleEnum.ANNOTATOR)
        db.add(actor)
        db.commit()
        actor_id = actor.id
        db.close()
        monkeypatch.setattr(MediaService, "decode_audio_token", lambda *_: {
            "actor_user_id": actor_id, "group_audio": group_audio, "file_location": "audio.wav",
            "task_id": None, "organization_id": None,
        })

        def group_locations(_service, **kwargs):
            assert kwargs["actor"].email == "media@test.com"
            assert db.in_transaction()
            return ["audio.wav", "audio2.wav"]

        monkeypatch.setattr(TaskService, "audio_group_file_locations_for_media", group_locations)

        def build_response(_service, locations, _range):
            assert locations == (["audio.wav", "audio2.wav"] if group_audio else "audio.wav")
            assert not db.in_transaction(), "Audio preparation must not retain a database transaction"
            assert engine.pool.checkedout() == 0
            # Even a one-connection pool can serve another request while audio is prepared.
            with engine.connect() as other:
                assert other.execute(text("SELECT 1")).scalar_one() == 1
            return Response(b"audio")

        monkeypatch.setattr(MediaService, "build_combined_wav_response" if group_audio else "build_audio_response", build_response)
        request = Request({
            "type": "http", "client": ("127.0.0.1", 1234),
            "headers": [(b"user-agent", b"Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/130.0.0.0 Safari/537.36")],
        })
        response = stream_audio("signed-token", request, None, db)
        assert response.body == b"audio"
        event = db.execute(select(SecurityAuditEvent)).scalar_one()
        assert event.actor_user_id == actor_id
        assert event.action == ("STREAM_FULL_AUDIO" if group_audio else "STREAM_AUDIO")
    engine.dispose()


@pytest.mark.parametrize("range_header,start,end", [
    ("bytes=123-", 123, 199999),
    ("bytes=42-140000", 42, 140000),
    ("bytes=-100", 199900, 199999),
])
def test_audio_ranges_stream_bounded_chunks(tmp_path, monkeypatch, range_header, start, end):
    payload = bytes(range(256)) * 781 + bytes(range(64))
    assert len(payload) == 200000
    path = tmp_path / "large.wav"
    path.write_bytes(payload)
    reads = []

    class TrackedAudio(BytesIO):
        def read(self, size=-1):
            reads.append(size)
            return super().read(size)

    source = TrackedAudio(payload)
    monkeypatch.setattr(Path, "open", lambda *_args, **_kwargs: source)
    response = MediaService()._build_local_audio_response(path, range_header)
    assert reads == [], "Response construction must not buffer the entire requested range"
    assert isinstance(response, StreamingResponse)

    async def consume():
        return [chunk async for chunk in response.body_iterator]

    chunks = asyncio.run(consume())
    assert b"".join(chunks) == payload[start:end + 1]
    assert all(0 < size <= 65536 for size in reads)
    assert source.closed
    assert response.status_code == 206
    assert response.headers["content-range"] == f"bytes {start}-{end}/{len(payload)}"
    assert int(response.headers["content-length"]) == end - start + 1
