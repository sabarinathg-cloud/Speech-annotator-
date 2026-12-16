from datetime import datetime, timedelta, timezone
import asyncio
from types import SimpleNamespace

from fastapi import HTTPException, Request
from sqlalchemy import event
from sqlalchemy.exc import TimeoutError as DatabasePoolTimeout

from app.core.dependencies import get_db_session
from app.main import admit_database_request, app, settings
from app.models.organization import Organization
from app.services.task_service import TaskService
from test_task_access_control import _create_task, _create_upload_job


def test_queue_serialization_uses_three_queries_without_annotation_payloads(db_session, seed_users):
    job = _create_upload_job(db_session, seed_users['admin'])
    for index in range(30):
        task = _create_task(db_session, job, f'QUEUE-{index}', seed_users['annotator'])
        task.alignment_words = [{'word': 'large payload'}] * 1000
    db_session.commit()
    actor = seed_users['annotator']
    organization = db_session.get(Organization, job.organization_id)
    # Resolve expired fixture attributes before counting actual queue queries.
    actor.id, actor.role, organization.id
    db_session.expire_all()
    actor.id, actor.role, organization.id
    statements = []
    def capture(conn, cursor, statement, params, context, many):
        statements.append(statement)
    event.listen(db_session.bind, 'before_cursor_execute', capture)
    try:
        response = TaskService(db_session).list_tasks(
            status=None, search=None, assignee_id=None, page=1, page_size=25,
            current_user=actor, organization=organization,
        )
        payload = response.model_dump(mode='json')
    finally:
        event.remove(db_session.bind, 'before_cursor_execute', capture)
    assert payload['total'] == 30
    assert len(payload['items']) == 25
    assert all(item['assignee_name'] == 'Annotator' for item in payload['items'])
    assert len(statements) == 3
    for unused in ['alignment_words', 'original_row', 'final_transcript', 'password_hash', 'active_session_id']:
        assert not any(unused in statement for statement in statements)


def test_authenticated_burst_coalesces_presence_writes_without_caching_auth(client, auth_headers, db_session, seed_users):
    user = seed_users['annotator']
    user.last_activity_at = datetime.now(timezone.utc) - timedelta(minutes=2)
    db_session.commit()
    updates = []
    def capture(conn, cursor, statement, params, context, many):
        if statement.lstrip().upper().startswith('UPDATE USERS '):
            updates.append(statement)
    event.listen(db_session.bind, 'before_cursor_execute', capture)
    try:
        for _ in range(10):
            assert client.get('/api/v1/tasks', headers=auth_headers['annotator']).status_code == 200
        assert len(updates) == 1
        # Invalidation still takes effect immediately inside the presence interval.
        user.active_session_id = 'replaced-session'
        db_session.commit()
        assert client.get('/api/v1/tasks', headers=auth_headers['annotator']).status_code == 401
    finally:
        event.remove(db_session.bind, 'before_cursor_execute', capture)


def test_pool_exhaustion_returns_retryable_response(client, auth_headers):
    original = app.dependency_overrides[get_db_session]
    def unavailable_db():
        raise DatabasePoolTimeout('connection details must not leak')
        yield
    app.dependency_overrides[get_db_session] = unavailable_db
    try:
        response = client.get('/api/v1/tasks', headers=auth_headers['annotator'])
    finally:
        app.dependency_overrides[get_db_session] = original
    assert response.status_code == 503
    assert response.headers['Retry-After'] == '1'
    assert response.json() == {'detail': 'The database is busy. Please retry shortly.'}


def test_admission_waits_asynchronously_and_releases_capacity(monkeypatch):
    monkeypatch.setattr(settings, 'database_pool_timeout', 0.02)
    async def scenario():
        request = Request({'type': 'http', 'path': '/api/v1/tasks', 'headers': [],
                           'app': SimpleNamespace(state=SimpleNamespace(database_request_slots=asyncio.Semaphore(1)))})
        first = admit_database_request(request)
        await anext(first)
        blocked = admit_database_request(request)
        try:
            await anext(blocked)
        except HTTPException as exc:
            assert exc.status_code == 503
            assert exc.headers == {'Retry-After': '1'}
        else:
            raise AssertionError('Excess request bypassed the admission limit')
        await first.aclose()
        next_request = admit_database_request(request)
        await anext(next_request)
        await next_request.aclose()
    asyncio.run(scenario())


def test_metrics_admission_reserves_capacity_for_annotation_and_releases_on_cancel(monkeypatch):
    monkeypatch.setattr(settings, 'database_pool_timeout', 1)
    async def scenario():
        state = SimpleNamespace(database_request_slots=asyncio.Semaphore(2), metrics_request_slots=asyncio.Semaphore(1))
        def request(path):
            return Request({'type': 'http', 'path': path, 'headers': [], 'app': SimpleNamespace(state=state)})
        first = admit_database_request(request('/api/v1/metrics/admin'))
        await anext(first)
        waiting = admit_database_request(request('/api/v1/metrics/admin'))
        pending = asyncio.create_task(anext(waiting))
        await asyncio.sleep(0)
        annotation = admit_database_request(request('/api/v1/tasks'))
        await anext(annotation)
        await annotation.aclose()
        pending.cancel()
        try:
            await pending
        except asyncio.CancelledError:
            pass
        await first.aclose()
        # Both slots survive cancelled requests and can be acquired again.
        assert state.database_request_slots._value == 2
        assert state.metrics_request_slots._value == 1
    asyncio.run(scenario())
