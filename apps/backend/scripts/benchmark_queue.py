"""Synthetic queue benchmark. Run only against a disposable local speech_queue_bench database."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import subprocess
import httpx
from pathlib import Path
from statistics import median
from threading import Lock
from time import perf_counter

from fastapi.testclient import TestClient
from sqlalchemy import event, func, insert, select, text
from sqlalchemy.engine import make_url

from app.core.database import engine, SessionLocal
from app.core.security import create_access_token
from app.main import admit_database_request, app
from app.models.base import Base
from app.models.enums import RoleEnum, TaskStatusEnum, UploadJobStatusEnum
from app.models.organization import Organization, OrganizationMembership
from app.models.task import AnnotationTask
from app.models.upload import UploadFile, UploadJob
from app.models.user import User

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--seed', action='store_true')
parser.add_argument('--baseline', action='store_true', help='Use pre-change queue and authentication code from commit 27434a3')
parser.add_argument('--requests', type=int, default=160)
parser.add_argument('--concurrency', type=int, default=16)
parser.add_argument('--output', type=Path, required=True)
parser.add_argument('--base-url', help='Exercise a separately running local HTTP server instead of TestClient')
args = parser.parse_args()
url = make_url(str(engine.url))
if url.database != 'speech_queue_bench' or url.host not in {'127.0.0.1', 'localhost'}:
    raise SystemExit('Benchmark requires a disposable local speech_queue_bench database')
if args.base_url and not args.base_url.startswith(('http://127.0.0.1:', 'http://localhost:')):
    raise SystemExit('HTTP benchmarks must target a local test server')
if args.base_url and args.baseline:
    raise SystemExit('--baseline patches the in-process application; omit --base-url')

if args.baseline:
    async def no_admission_limit():
        yield
    app.dependency_overrides[admit_database_request] = no_admission_limit
    from app.core import dependencies
    from app.repositories.task_repository import TaskRepository
    for module_path, target in [
        ('apps/backend/app/repositories/task_repository.py', 'repository'),
        ('apps/backend/app/core/dependencies.py', 'authentication'),
    ]:
        old = {}
        source = subprocess.check_output(['git', 'show', f'27434a3:{module_path}'], text=True)
        exec(compile(source, f'<baseline-{target}>', 'exec'), old)
        if target == 'repository':
            TaskRepository.list_tasks = old['TaskRepository'].list_tasks
        else:
            dependencies.get_current_user.__code__ = old['get_current_user'].__code__

ORG = '00000000-0000-0000-0000-000000000001'
USER = '00000000-0000-0000-0000-000000000002'
JOB = '00000000-0000-0000-0000-000000000003'
SESSION = 'benchmark-session'
if args.seed:
    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        if db.scalar(select(func.count()).select_from(AnnotationTask)):
            raise SystemExit('Seed requires an empty benchmark database')
        if db.get(Organization, ORG) is None:
            db.add(Organization(id=ORG, name='Synthetic benchmark', slug='default'))
        db.add(User(id=USER, email='bench@example.test', full_name='Benchmark', password_hash='unused',
                    role=RoleEnum.ANNOTATOR, is_active=True, active_session_id=SESSION,
                    confidentiality_acknowledged_session_id=SESSION,
                    last_activity_at=datetime.now(timezone.utc)))
        db.flush()
        db.add(OrganizationMembership(user_id=USER, organization_id=ORG))
        upload = UploadFile(original_filename='synthetic-12k.xlsx', stored_path='/tmp/synthetic.xlsx',
                            content_type='application/octet-stream', uploaded_by_id=USER)
        db.add(upload)
        db.flush()
        db.add(UploadJob(id=JOB, upload_file_id=upload.id, created_by_id=USER,
                        status=UploadJobStatusEnum.IMPORTED, preview_row_count=12000))
        db.flush()
        words = [{'word': f'example-{i}', 'start': i / 3, 'end': (i + 1) / 3} for i in range(500)]
        base = datetime(2026, 1, 1, tzinfo=timezone.utc)
        for start in range(0, 12000, 250):
            db.execute(insert(AnnotationTask), [{
                'id': f'10000000-0000-0000-0000-{i:012d}', 'organization_id': ORG, 'upload_job_id': JOB,
                'external_id': f'BATCH12K-{i:05d}', 'file_location': f'local:///synthetic/call-{i // 25:04d}/chunk-{i:05d}.wav',
                'assignee_id': USER, 'status': TaskStatusEnum.IN_PROGRESS if i % 2 else TaskStatusEnum.COMPLETED,
                'final_transcript': 'Synthetic transcript. ' * 100, 'original_row': {'source': 'x' * 4000},
                'alignment_words': words, 'created_at': base + timedelta(seconds=i),
                'updated_at': base + timedelta(seconds=i),
            } for i in range(start, start + 250)])
        db.commit()
    with engine.connect().execution_options(isolation_level='AUTOCOMMIT') as conn:
        conn.execute(text('ANALYZE annotation_tasks'))

token = create_access_token(USER, RoleEnum.ANNOTATOR.value, session_id=SESSION)
headers = {
    'Authorization': f'Bearer {token}', 'X-Organization-ID': ORG,
    'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) QueueBenchmark',
}
scenarios = [
    '/api/v1/tasks?page=1&page_size=25',
    '/api/v1/tasks?page=480&page_size=25',
    '/api/v1/tasks?status=In%20Progress&page=200&page_size=25',
    '/api/v1/tasks?search=call-020&page=1&page_size=25',
]
counts = {'statements': 0, 'user_updates': 0}
lock = Lock()

def capture(conn, cursor, statement, params, context, many):
    with lock:
        counts['statements'] += 1
        if statement.lstrip().upper().startswith('UPDATE USERS '):
            counts['user_updates'] += 1

with (httpx.Client(base_url=args.base_url, timeout=35) if args.base_url else TestClient(app)) as client:
    for path in scenarios:
        assert client.get(path, headers=headers).status_code == 200
    event.listen(engine, 'before_cursor_execute', capture)
    def run(index):
        start = perf_counter()
        response = client.get(scenarios[index % len(scenarios)], headers=headers)
        valid = response.status_code == 200 and len(response.json().get('items', [])) == 25
        return (perf_counter() - start) * 1000, valid
    started = perf_counter()
    with ThreadPoolExecutor(max_workers=args.concurrency) as workers:
        samples = list(workers.map(run, range(args.requests)))
    elapsed = perf_counter() - started
    event.remove(engine, 'before_cursor_execute', capture)
latencies = sorted(item[0] for item in samples)
result = {
    'dataset_rows': 12000, 'alignment_words_per_row': 500,
    'transport': 'local HTTP against PostgreSQL' if args.base_url else 'in-process ASGI against local PostgreSQL',
    'requests': args.requests, 'concurrency': args.concurrency,
    'successful_responses': sum(item[1] for item in samples),
    'seconds': round(elapsed, 3), 'requests_per_second': round(args.requests / elapsed, 2),
    'p50_ms': round(median(latencies), 2), 'p95_ms': round(latencies[int(.95 * (len(latencies)-1))], 2),
    'max_ms': round(max(latencies), 2), **(counts if not args.base_url else {}),
}
args.output.write_text(json.dumps(result, indent=2) + '\n')
print(json.dumps(result, indent=2))
