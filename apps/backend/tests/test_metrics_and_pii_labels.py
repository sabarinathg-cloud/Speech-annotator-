import csv
import io
from collections import Counter
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.dialects import postgresql, sqlite

from app.models.activity import UserActivityEntry
from app.models.enums import TaskStatusEnum, UploadJobStatusEnum
from app.models.organization import Organization, OrganizationMembership
from app.models.security import SecurityAuditEvent
from app.models.task import AnnotationTask, TaskAuditLog, TaskStatusHistory, TaskTranscriptVariant
from app.models.upload import UploadFile, UploadJob
from app.services import metrics_service


def _mapping():
    return {
        "id_column": "id",
        "file_location_column": "file_location",
        "transcript_columns": [
            {"source_key": "whisper", "column_name": "model_1_transcript", "source_label": "Whisper"},
            {"source_key": "qwen", "column_name": "model_2_transcript", "source_label": "Qwen"},
        ],
        "notes_column": "notes",
        "core_metadata_columns": {
            "speaker_gender": "speaker_gender",
            "language": "language",
        },
    }


def _import_sample_tasks(client, auth_headers, sample_excel_bytes):
    upload_response = client.post(
        "/api/v1/uploads",
        headers=auth_headers["admin"],
        files={
            "file": (
                "tasks.xlsx",
                sample_excel_bytes,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
    )
    upload_job_id = upload_response.json()["upload_job_id"]
    client.post(f"/api/v1/uploads/{upload_job_id}/validate", headers=auth_headers["admin"], json=_mapping())
    client.post(f"/api/v1/uploads/{upload_job_id}/import", headers=auth_headers["admin"], json=_mapping())
    tasks = client.get("/api/v1/tasks", headers=auth_headers["admin"]).json()["items"]
    return upload_job_id, tasks


def _create_metrics_upload_job(db_session, admin_user, *, organization_id="00000000-0000-0000-0000-000000000001"):
    upload_file = UploadFile(
        organization_id=organization_id,
        original_filename="metrics.xlsx",
        stored_path="/tmp/metrics.xlsx",
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        uploaded_by_id=admin_user.id,
    )
    db_session.add(upload_file)
    db_session.flush()
    upload_job = UploadJob(
        organization_id=organization_id,
        upload_file_id=upload_file.id,
        created_by_id=admin_user.id,
        status=UploadJobStatusEnum.IMPORTED,
    )
    db_session.add(upload_job)
    db_session.flush()
    return upload_job


def _create_metrics_task(
    db_session,
    *,
    upload_job,
    external_id,
    final_transcript,
    variants,
    pii_annotations=None,
    masked_audio_intervals=None,
    masked_audio_reference_intervals=None,
    masked_audio_alignment_intervals=None,
    masked_audio_mode=None,
    language="en",
    status=TaskStatusEnum.COMPLETED,
    last_tagger_id=None,
):
    task = AnnotationTask(
        organization_id=upload_job.organization_id,
        upload_job_id=upload_job.id,
        external_id=external_id,
        file_location=f"local:///{external_id}.wav",
        final_transcript=final_transcript,
        notes=None,
        status=status,
        language=language,
        custom_metadata={},
        original_row={},
        pii_annotations=pii_annotations or [],
        last_tagger_id=last_tagger_id,
    )
    db_session.add(task)
    db_session.flush()
    if masked_audio_intervals is not None:
        task.masked_audio_location = f"/tmp/{external_id}-masked.wav"
        task.masked_audio_pii_hash = f"{external_id}-hash"
        task.masked_audio_intervals = masked_audio_intervals
        task.masked_audio_reference_intervals = masked_audio_reference_intervals or []
        task.masked_audio_alignment_intervals = masked_audio_alignment_intervals or masked_audio_reference_intervals or []
        task.masked_audio_mode = masked_audio_mode or "silence"
    for source_key, source_label, transcript_text in variants:
        db_session.add(
            TaskTranscriptVariant(
                task_id=task.id,
                source_key=source_key,
                source_label=source_label,
                transcript_text=transcript_text,
            )
        )
    db_session.flush()
    return task


def test_admin_can_manage_pii_labels_and_taggers_get_active_labels(client, auth_headers):
    defaults = client.get("/api/v1/pii-labels", headers=auth_headers["annotator"])
    assert defaults.status_code == 200
    assert "EMAIL" in {item["key"] for item in defaults.json()["items"]}

    denied = client.post(
        "/api/v1/pii-labels",
        headers=auth_headers["annotator"],
        json={"key": "PASSPORT", "display_name": "Passport", "color": "#0f766e"},
    )
    assert denied.status_code == 403

    created = client.post(
        "/api/v1/pii-labels",
        headers=auth_headers["admin"],
        json={"key": "PASSPORT", "display_name": "Passport", "color": "#0f766e"},
    )
    assert created.status_code == 200
    label = created.json()
    assert label["key"] == "PASSPORT"
    assert label["is_active"] is True

    deactivated = client.patch(
        f"/api/v1/pii-labels/{label['id']}",
        headers=auth_headers["admin"],
        json={"is_active": False},
    )
    assert deactivated.status_code == 200
    assert deactivated.json()["is_active"] is False

    active = client.get("/api/v1/pii-labels", headers=auth_headers["reviewer"]).json()["items"]
    assert "PASSPORT" not in {item["key"] for item in active}

    admin_list = client.get("/api/v1/pii-labels/admin", headers=auth_headers["admin"]).json()["items"]
    passport = next(item for item in admin_list if item["key"] == "PASSPORT")
    assert passport["is_active"] is False


def test_admin_metrics_compare_model_transcripts_against_corrected_ground_truth(
    client,
    auth_headers,
    sample_excel_bytes,
    seed_users,
):
    _, tasks = _import_sample_tasks(client, auth_headers, sample_excel_bytes)
    task_id = next(task["id"] for task in tasks if task["external_id"] == "ROW-001")
    assign = client.patch(
        f"/api/v1/tasks/{task_id}/assignee",
        headers=auth_headers["admin"],
        json={"version": next(task["version"] for task in tasks if task["id"] == task_id), "assignee_id": seed_users["annotator"].id},
    )
    assert assign.status_code == 200
    detail = client.get(f"/api/v1/tasks/{task_id}", headers=auth_headers["annotator"]).json()

    save = client.patch(
        f"/api/v1/tasks/{task_id}",
        headers=auth_headers["annotator"],
        json={
            "version": detail["version"],
            "final_transcript": "hello from model one",
            "pii_annotations": [
                {
                    "id": "pii-1",
                    "label": "NAME",
                    "start": 0,
                    "end": 5,
                    "value": "hello",
                    "source": "manual",
                    "confidence": None,
                }
            ],
        },
    )
    assert save.status_code == 200

    response = client.get("/api/v1/metrics/admin?language=en", headers=auth_headers["admin"])
    assert response.status_code == 200
    payload = response.json()
    assert payload["overview"]["total_tasks"] == 1
    assert payload["overview"]["scored_tasks"] == 1
    assert payload["pii_metrics"]["total_annotations"] == 1
    assert payload["pii_metrics"]["by_label"]["NAME"] == 1

    model_metrics = {item["source_key"]: item for item in payload["model_metrics"]}
    assert model_metrics["whisper"]["tasks_scored"] == 1
    assert model_metrics["whisper"]["average_wer"] == 0
    assert model_metrics["whisper"]["average_cer"] == 0
    assert model_metrics["qwen"]["tasks_scored"] == 1
    assert model_metrics["qwen"]["word_errors"] == 1
    assert model_metrics["qwen"]["reference_words"] == 4
    assert model_metrics["qwen"]["average_wer"] == 0.25

    tagger = next(item for item in payload["tagger_metrics"] if item["user_email"] == "annotator@test.com")
    assert tagger["tasks_touched"] == 1
    assert tagger["pii_annotations"] == 1


def test_metrics_endpoint_is_admin_only(client, auth_headers):
    response = client.get("/api/v1/metrics/admin", headers=auth_headers["annotator"])
    assert response.status_code == 403


def test_people_activity_combines_user_time_across_organizations(
    client,
    auth_headers,
    db_session,
    seed_users,
):
    annotator = seed_users["annotator"]
    second_org = Organization(
        name="Second Organization",
        slug="second-organization",
        is_active=True,
    )
    db_session.add(second_org)
    db_session.flush()
    db_session.add(
        OrganizationMembership(
            organization_id=second_org.id,
            user_id=annotator.id,
            is_active=True,
        )
    )

    default_job = _create_metrics_upload_job(db_session, seed_users["admin"])
    second_job = _create_metrics_upload_job(
        db_session,
        seed_users["admin"],
        organization_id=second_org.id,
    )
    default_task = _create_metrics_task(
        db_session,
        upload_job=default_job,
        external_id="CROSS-ORG-DEFAULT",
        final_transcript="default",
        variants=[],
        status=TaskStatusEnum.COMPLETED,
        last_tagger_id=annotator.id,
    )
    second_task = _create_metrics_task(
        db_session,
        upload_job=second_job,
        external_id="CROSS-ORG-SECOND",
        final_transcript="second",
        variants=[],
        status=TaskStatusEnum.COMPLETED,
        last_tagger_id=annotator.id,
    )
    inside_period = datetime(2026, 8, 10, 12, 0, tzinfo=timezone.utc)
    db_session.add_all(
        [
            UserActivityEntry(
                organization_id=default_task.organization_id,
                user_id=annotator.id,
                task_id=default_task.id,
                route=f"/tasks/{default_task.id}",
                active_seconds=300,
                idle_seconds=60,
                event_count=1,
                started_at=inside_period,
                ended_at=inside_period + timedelta(minutes=6),
            ),
            UserActivityEntry(
                organization_id=second_org.id,
                user_id=annotator.id,
                task_id=second_task.id,
                route=f"/tasks/{second_task.id}",
                active_seconds=420,
                idle_seconds=60,
                event_count=1,
                started_at=inside_period + timedelta(hours=1),
                ended_at=inside_period + timedelta(hours=1, minutes=8),
            ),
            UserActivityEntry(
                organization_id=second_org.id,
                user_id=annotator.id,
                task_id=None,
                route="/tasks",
                active_seconds=180,
                idle_seconds=60,
                event_count=1,
                started_at=inside_period + timedelta(hours=2),
                ended_at=inside_period + timedelta(hours=2, minutes=4),
            ),
            UserActivityEntry(
                organization_id=second_org.id,
                user_id=annotator.id,
                task_id=second_task.id,
                route=f"/tasks/{second_task.id}",
                active_seconds=999,
                idle_seconds=999,
                event_count=1,
                started_at=datetime(2026, 8, 4, 18, 0, tzinfo=timezone.utc),
                ended_at=datetime(2026, 8, 4, 18, 2, tzinfo=timezone.utc),
            ),
            TaskStatusHistory(
                task_id=default_task.id,
                old_status=TaskStatusEnum.IN_PROGRESS,
                new_status=TaskStatusEnum.COMPLETED,
                changed_by_id=annotator.id,
                changed_at=inside_period,
            ),
            TaskStatusHistory(
                task_id=second_task.id,
                old_status=TaskStatusEnum.IN_PROGRESS,
                new_status=TaskStatusEnum.COMPLETED,
                changed_by_id=annotator.id,
                changed_at=inside_period + timedelta(hours=1),
            ),
            TaskStatusHistory(
                task_id=second_task.id,
                old_status=TaskStatusEnum.NEEDS_REVIEW,
                new_status=TaskStatusEnum.COMPLETED,
                changed_by_id=annotator.id,
                changed_at=inside_period + timedelta(hours=2),
            ),
            TaskStatusHistory(
                task_id=second_task.id,
                old_status=TaskStatusEnum.NEEDS_REVIEW,
                new_status=TaskStatusEnum.COMPLETED,
                changed_by_id=annotator.id,
                changed_at=inside_period + timedelta(days=1),
            ),
        ]
    )
    db_session.commit()

    response = client.get(
        "/api/v1/metrics/people-activity",
        headers=auth_headers["admin"],
        params={
            "user_id": annotator.id,
            "date_from": "2026-08-05",
            "date_to": "2026-08-11",
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["date_from"] == "2026-08-05"
    assert payload["date_to"] == "2026-08-11"
    assert len(payload["items"]) == 1
    item = payload["items"][0]
    assert item["user_email"] == annotator.email
    assert item["overall"] == {
        "active_seconds": 900,
        "task_active_seconds": 720,
        "idle_seconds": 180,
        "total_tracked_seconds": 1080,
        "completed_segments": 2,
        "average_active_seconds_per_segment": 360.0,
        "efficiency_segments_per_active_hour": 10.0,
        "focus_rate": 0.8,
        "last_activity_at": "2026-08-10T14:04:00Z",
    }
    organizations = {row["organization_name"]: row for row in item["organizations"]}
    assert set(organizations) == {"Default Organization", "Second Organization"}
    assert organizations["Default Organization"]["active_seconds"] == 300
    assert organizations["Default Organization"]["completed_segments"] == 1
    assert organizations["Second Organization"]["active_seconds"] == 600
    assert organizations["Second Organization"]["task_active_seconds"] == 420
    assert organizations["Second Organization"]["completed_segments"] == 1

    hourly_url = "/api/v1/metrics/people-activity/hourly"
    hourly_params = [
        ("report_date", "2026-08-10"),
        ("user_id", annotator.id),
        ("user_id", seed_users["reviewer"].id),
    ]
    hourly_response = client.get(hourly_url, headers=auth_headers["admin"], params=hourly_params)
    assert hourly_response.status_code == 200
    hourly = hourly_response.json()
    assert hourly["timezone"] == "Asia/Kolkata"
    assert [row["hour"] for row in hourly["hourly"]] == list(range(24))
    assert hourly["hourly"][17]["active_seconds"] == 300
    assert hourly["hourly"][18]["active_seconds"] == 420
    assert hourly["hourly"][19]["task_active_seconds"] == 0
    assert hourly["hourly"][19]["completed_segments"] == 0
    day = next(row for row in payload["daily"] if row["date"] == "2026-08-10")
    for metric in ("active_seconds", "task_active_seconds", "idle_seconds", "completed_segments"):
        assert sum(row[metric] for row in hourly["hourly"]) == day[metric]
    by_user = {row["user_id"]: row["hourly"] for row in hourly["items"]}
    assert by_user[annotator.id] == hourly["hourly"]
    assert sum(row["total_tracked_seconds"] for row in by_user[seed_users["reviewer"].id]) == 0

    next_day = client.get(
        hourly_url,
        headers=auth_headers["admin"],
        params={"report_date": "2026-08-11", "user_id": annotator.id},
    )
    assert next_day.status_code == 200
    assert sum(row["completed_segments"] for row in next_day.json()["hourly"]) == 0
    denied = client.get(hourly_url, headers=auth_headers["annotator"], params=hourly_params)
    assert denied.status_code == 403

    export_response = client.get(
        "/api/v1/metrics/people-activity/export",
        headers=auth_headers["admin"],
        params={
            "user_id": annotator.id,
            "date_from": "2026-08-05",
            "date_to": "2026-08-11",
        },
    )
    assert export_response.status_code == 200
    assert export_response.headers["content-disposition"].endswith(
        'filename="people_activity_2026-08-05_to_2026-08-11.csv"'
    )
    rows = list(csv.DictReader(io.StringIO(export_response.text)))
    assert rows[0]["scope"] == "range_total"
    overall_rows = [row for row in rows if row["scope"] == "overall"]
    organization_rows = [row for row in rows if row["scope"] == "organization"]
    assert len(overall_rows) == 1
    assert len(organization_rows) == 2
    assert overall_rows[0]["user_email"] == annotator.email
    assert overall_rows[0]["organization_name"] == "All organizations"
    assert overall_rows[0]["active_seconds"] == "900"
    assert overall_rows[0]["completed_segments"] == "2"
    assert {row["organization_name"] for row in organization_rows} == {
        "Default Organization",
        "Second Organization",
    }


def test_people_activity_returns_zero_user_and_rejects_non_admin(
    client,
    auth_headers,
    seed_users,
):
    params = {
        "user_id": seed_users["reviewer"].id,
        "date_from": "2026-08-05",
        "date_to": "2026-08-11",
    }
    denied = client.get(
        "/api/v1/metrics/people-activity",
        headers=auth_headers["annotator"],
        params=params,
    )
    assert denied.status_code == 403

    response = client.get(
        "/api/v1/metrics/people-activity",
        headers=auth_headers["admin"],
        params=params,
    )
    assert response.status_code == 200
    item = response.json()["items"][0]
    assert item["overall"]["total_tracked_seconds"] == 0
    assert item["overall"]["completed_segments"] == 0
    assert item["organizations"] == []


def test_people_activity_date_grouping_uses_report_timezone_for_postgres():
    assert hasattr(metrics_service, "_report_date_expression")
    report_timezone = metrics_service._report_timezone()

    postgres_sql = str(
        metrics_service._report_date_expression(
            UserActivityEntry.started_at,
            "postgresql",
            report_timezone,
            date(2026, 8, 12),
        ).compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )
    sqlite_sql = str(
        metrics_service._report_date_expression(
            UserActivityEntry.started_at,
            "sqlite",
            report_timezone,
            date(2026, 8, 12),
        ).compile(
            dialect=sqlite.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )

    assert "timezone('Asia/Kolkata'" in postgres_sql
    assert "date(timezone(" in postgres_sql
    assert sqlite_sql == "date(user_activity_entries.started_at, '+05:30')"


def test_people_activity_uses_local_calendar_dates_for_midnight_activity(
    client,
    auth_headers,
    db_session,
    seed_users,
):
    annotator = seed_users["annotator"]
    upload_job = _create_metrics_upload_job(db_session, seed_users["admin"])
    task = _create_metrics_task(
        db_session,
        upload_job=upload_job,
        external_id="LOCAL-MIDNIGHT",
        final_transcript="local midnight",
        variants=[],
        status=TaskStatusEnum.COMPLETED,
        last_tagger_id=annotator.id,
    )
    local_first_hour_as_utc = datetime(2026, 8, 11, 19, 28, tzinfo=timezone.utc)
    db_session.add_all(
        [
            UserActivityEntry(
                organization_id=upload_job.organization_id,
                user_id=annotator.id,
                task_id=task.id,
                route=f"/tasks/{task.id}",
                active_seconds=600,
                idle_seconds=60,
                event_count=4,
                started_at=local_first_hour_as_utc,
                ended_at=local_first_hour_as_utc + timedelta(minutes=11),
            ),
            TaskStatusHistory(
                task_id=task.id,
                old_status=TaskStatusEnum.IN_PROGRESS,
                new_status=TaskStatusEnum.COMPLETED,
                changed_by_id=annotator.id,
                changed_at=local_first_hour_as_utc + timedelta(minutes=5),
            ),
        ]
    )
    db_session.commit()

    response = client.get(
        "/api/v1/metrics/people-activity",
        headers=auth_headers["admin"],
        params=[
            ("user_id", annotator.id),
            ("date_from", "2026-08-12"),
            ("date_to", "2026-08-12"),
        ],
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["daily"][0]["date"] == "2026-08-12"
    assert payload["daily"][0]["active_seconds"] == 600
    assert payload["daily"][0]["completed_segments"] == 1

    hourly_response = client.get(
        "/api/v1/metrics/people-activity/hourly",
        headers=auth_headers["admin"],
        params={"report_date": "2026-08-12", "user_id": annotator.id},
    )
    assert hourly_response.status_code == 200
    hours = hourly_response.json()["hourly"]
    assert hours[0]["active_seconds"] == 600
    assert hours[0]["completed_segments"] == 0
    assert hours[1]["active_seconds"] == 0
    assert hours[1]["completed_segments"] == 1


def test_people_activity_returns_daily_and_overall_range_totals(
    client,
    auth_headers,
    db_session,
    seed_users,
):
    annotator = seed_users["annotator"]
    reviewer = seed_users["reviewer"]
    upload_job = _create_metrics_upload_job(db_session, seed_users["admin"])
    annotator_task = _create_metrics_task(
        db_session,
        upload_job=upload_job,
        external_id="DAILY-ANNOTATOR",
        final_transcript="annotator",
        variants=[],
        status=TaskStatusEnum.COMPLETED,
        last_tagger_id=annotator.id,
    )
    reviewer_task_one = _create_metrics_task(
        db_session,
        upload_job=upload_job,
        external_id="DAILY-REVIEWER-ONE",
        final_transcript="reviewer one",
        variants=[],
        status=TaskStatusEnum.COMPLETED,
        last_tagger_id=reviewer.id,
    )
    reviewer_task_two = _create_metrics_task(
        db_session,
        upload_job=upload_job,
        external_id="DAILY-REVIEWER-TWO",
        final_transcript="reviewer two",
        variants=[],
        status=TaskStatusEnum.COMPLETED,
        last_tagger_id=reviewer.id,
    )
    previously_completed_task = _create_metrics_task(
        db_session,
        upload_job=upload_job,
        external_id="DAILY-PREVIOUSLY-COMPLETED",
        final_transcript="already counted",
        variants=[],
        status=TaskStatusEnum.REVIEWED,
        last_tagger_id=reviewer.id,
    )
    day_one = datetime(2026, 8, 9, 9, 0, tzinfo=timezone.utc)
    day_three = datetime(2026, 8, 11, 10, 0, tzinfo=timezone.utc)
    db_session.add_all(
        [
            UserActivityEntry(
                organization_id=upload_job.organization_id,
                user_id=annotator.id,
                task_id=annotator_task.id,
                route=f"/tasks/{annotator_task.id}",
                active_seconds=3600,
                idle_seconds=0,
                event_count=3,
                started_at=day_one,
                ended_at=day_one + timedelta(hours=1),
            ),
            UserActivityEntry(
                organization_id=upload_job.organization_id,
                user_id=reviewer.id,
                task_id=reviewer_task_one.id,
                route=f"/tasks/{reviewer_task_one.id}",
                active_seconds=900,
                idle_seconds=120,
                event_count=2,
                started_at=day_three,
                ended_at=day_three + timedelta(minutes=17),
            ),
            UserActivityEntry(
                organization_id=upload_job.organization_id,
                user_id=reviewer.id,
                task_id=reviewer_task_two.id,
                route=f"/tasks/{reviewer_task_two.id}",
                active_seconds=900,
                idle_seconds=180,
                event_count=2,
                started_at=day_three + timedelta(hours=1),
                ended_at=day_three + timedelta(hours=1, minutes=18),
            ),
            TaskStatusHistory(
                task_id=annotator_task.id,
                old_status=TaskStatusEnum.IN_PROGRESS,
                new_status=TaskStatusEnum.COMPLETED,
                changed_by_id=annotator.id,
                changed_at=day_one + timedelta(minutes=30),
            ),
            TaskStatusHistory(
                task_id=annotator_task.id,
                old_status=TaskStatusEnum.COMPLETED,
                new_status=TaskStatusEnum.NEEDS_REVIEW,
                changed_by_id=annotator.id,
                changed_at=day_three + timedelta(hours=3),
            ),
            TaskStatusHistory(
                task_id=reviewer_task_one.id,
                old_status=TaskStatusEnum.IN_PROGRESS,
                new_status=TaskStatusEnum.COMPLETED,
                changed_by_id=reviewer.id,
                changed_at=day_three + timedelta(minutes=5),
            ),
            TaskStatusHistory(
                task_id=reviewer_task_two.id,
                old_status=TaskStatusEnum.IN_PROGRESS,
                new_status=TaskStatusEnum.APPROVED,
                changed_by_id=reviewer.id,
                changed_at=day_three + timedelta(hours=1, minutes=5),
            ),
            TaskStatusHistory(
                task_id=previously_completed_task.id,
                old_status=TaskStatusEnum.IN_PROGRESS,
                new_status=TaskStatusEnum.COMPLETED,
                changed_by_id=reviewer.id,
                changed_at=day_one - timedelta(days=1),
            ),
            TaskStatusHistory(
                task_id=previously_completed_task.id,
                old_status=TaskStatusEnum.COMPLETED,
                new_status=TaskStatusEnum.REVIEWED,
                changed_by_id=reviewer.id,
                changed_at=day_three + timedelta(hours=2),
            ),
        ]
    )
    db_session.commit()

    response = client.get(
        "/api/v1/metrics/people-activity",
        headers=auth_headers["admin"],
        params=[
            ("user_id", annotator.id),
            ("user_id", reviewer.id),
            ("date_from", "2026-08-09"),
            ("date_to", "2026-08-11"),
        ],
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["overall"]["completed_segments"] == 3
    assert payload["overall"]["task_active_seconds"] == 5400
    assert payload["overall"]["efficiency_segments_per_active_hour"] == 2.0
    assert [row["date"] for row in payload["daily"]] == [
        "2026-08-09",
        "2026-08-10",
        "2026-08-11",
    ]
    assert payload["daily"][1]["active_seconds"] == 0
    assert payload["daily"][1]["completed_segments"] == 0
    assert sum(row["completed_segments"] for row in payload["daily"]) == payload["overall"]["completed_segments"]

    items_by_email = {item["user_email"]: item for item in payload["items"]}
    assert set(items_by_email) == {annotator.email, reviewer.email}
    for item in items_by_email.values():
        assert [row["date"] for row in item["daily"]] == [
            "2026-08-09",
            "2026-08-10",
            "2026-08-11",
        ]
        assert sum(row["completed_segments"] for row in item["daily"]) == item["overall"]["completed_segments"]

    annotator_item = items_by_email[annotator.email]
    reviewer_item = items_by_email[reviewer.email]
    assert [row["completed_segments"] for row in annotator_item["daily"]] == [1, 0, 0]
    assert [row["completed_segments"] for row in reviewer_item["daily"]] == [0, 0, 2]
    assert annotator_item["overall"]["efficiency_segments_per_active_hour"] == 1.0
    assert reviewer_item["overall"]["efficiency_segments_per_active_hour"] == 4.0


def test_people_activity_filters_to_multiple_requested_users(client, auth_headers, seed_users):
    response = client.get(
        "/api/v1/metrics/people-activity",
        headers=auth_headers["admin"],
        params=[
            ("user_id", seed_users["annotator"].id),
            ("user_id", seed_users["reviewer"].id),
            ("date_from", "2026-08-05"),
            ("date_to", "2026-08-11"),
        ],
    )

    assert response.status_code == 200
    assert {item["user_id"] for item in response.json()["items"]} == {
        seed_users["annotator"].id,
        seed_users["reviewer"].id,
    }


def test_people_activity_deduplicates_requested_users(client, auth_headers, seed_users):
    response = client.get(
        "/api/v1/metrics/people-activity",
        headers=auth_headers["admin"],
        params=[
            ("user_id", seed_users["annotator"].id),
            ("user_id", seed_users["annotator"].id),
            ("date_from", "2026-08-05"),
            ("date_to", "2026-08-11"),
        ],
    )

    assert response.status_code == 200
    items = response.json()["items"]
    assert [item["user_id"] for item in items] == [seed_users["annotator"].id]


def test_people_activity_export_includes_filtered_daily_scope_rows(client, auth_headers, seed_users):
    selected_user_ids = [seed_users["annotator"].id, seed_users["reviewer"].id]
    export_response = client.get(
        "/api/v1/metrics/people-activity/export",
        headers=auth_headers["admin"],
        params=[
            ("user_id", selected_user_ids[0]),
            ("user_id", selected_user_ids[1]),
            ("user_id", selected_user_ids[0]),
            ("user_id", selected_user_ids[1]),
            ("date_from", "2026-08-09"),
            ("date_to", "2026-08-11"),
        ],
    )

    assert export_response.status_code == 200
    rows = list(csv.DictReader(io.StringIO(export_response.text)))
    assert "report_date" in rows[0]

    scope_counts = Counter(row["scope"] for row in rows)
    assert scope_counts["range_total"] == 1
    assert scope_counts["overall"] == 2
    assert scope_counts["daily_team"] == 3
    assert scope_counts["daily_person"] == 6
    assert {row["user_id"] for row in rows if row["scope"] == "overall"} == set(selected_user_ids)
    assert {row["user_id"] for row in rows if row["scope"] == "daily_person"} == set(selected_user_ids)


def test_people_activity_rejects_unknown_requested_user(client, auth_headers, seed_users):
    response = client.get(
        "/api/v1/metrics/people-activity",
        headers=auth_headers["admin"],
        params=[
            ("user_id", seed_users["annotator"].id),
            ("user_id", "missing-user"),
            ("date_from", "2026-08-05"),
            ("date_to", "2026-08-11"),
        ],
    )

    assert response.status_code == 404
    assert "User not found: missing-user" in response.json()["detail"]


def test_admin_metrics_scope_counts_to_selected_organization(client, auth_headers, db_session, seed_users):
    iris2 = Organization(
        name="Iris2",
        slug="iris2",
        is_active=True,
        metadata_enabled=False,
        pii_enabled=False,
        transcript_redaction_enabled=False,
        audio_masking_enabled=False,
        hiring_enabled=False,
    )
    db_session.add(iris2)
    db_session.flush()
    default_job = _create_metrics_upload_job(db_session, seed_users["admin"])
    iris2_job = _create_metrics_upload_job(db_session, seed_users["admin"], organization_id=iris2.id)
    _create_metrics_task(
        db_session,
        upload_job=default_job,
        external_id="DEFAULT-001",
        final_transcript="default transcript",
        variants=[("model_a", "Model A", "default transcript")],
    )
    _create_metrics_task(
        db_session,
        upload_job=iris2_job,
        external_id="IRIS2-001",
        final_transcript="iris transcript",
        variants=[("model_a", "Model A", "iris transcript")],
    )
    _create_metrics_task(
        db_session,
        upload_job=iris2_job,
        external_id="IRIS2-002",
        final_transcript="",
        variants=[("model_a", "Model A", "unused transcript")],
        status=TaskStatusEnum.NOT_STARTED,
    )
    db_session.commit()

    response = client.get(
        "/api/v1/metrics/admin",
        headers={**auth_headers["admin"], "X-Organization-ID": iris2.id},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["overview"]["total_tasks"] == 2
    assert payload["overview"]["scored_tasks"] == 1
    assert payload["status_counts"] == {"Completed": 1, "Not Started": 1}
    assert {item["external_id"] for item in payload["worst_tasks"]} == {"IRIS2-001"}


def test_admin_metrics_use_macro_average_error_rates_and_real_pii_counts(
    client,
    auth_headers,
    db_session,
    seed_users,
):
    upload_job = _create_metrics_upload_job(db_session, seed_users["admin"])
    task_one = _create_metrics_task(
        db_session,
        upload_job=upload_job,
        external_id="MET-001",
        final_transcript="ab cd",
        variants=[
            ("model_a", "Model A", "ab cd"),
            ("model_b", "Model B", "ab"),
        ],
        pii_annotations=[
            {
                "id": "pii-1",
                "label": "NAME",
                "start": 0,
                "end": 2,
                "value": "ab",
                "source": "manual",
                "confidence": 0.95,
            },
            {
                "id": "pii-2",
                "label": "EMAIL",
                "start": 1,
                "end": 4,
                "value": "b c",
                "source": "auto",
                "confidence": 0.5,
            },
            {
                "id": "pii-3",
                "label": "PHONE",
                "start": 4,
                "end": 5,
                "value": "d",
                "source": "manual",
                "confidence": None,
            },
        ],
        status=TaskStatusEnum.COMPLETED,
        last_tagger_id=seed_users["annotator"].id,
    )
    task_two = _create_metrics_task(
        db_session,
        upload_job=upload_job,
        external_id="MET-002",
        final_transcript="ef",
        variants=[
            ("model_a", "Model A", "ef gh"),
            ("model_b", "Model B", "zz"),
        ],
        pii_annotations=[
            {
                "id": "pii-4",
                "label": "NAME",
                "start": 0,
                "end": 1,
                "value": "e",
                "source": None,
                "confidence": None,
            }
        ],
        status=TaskStatusEnum.REVIEWED,
        last_tagger_id=seed_users["annotator"].id,
    )
    _create_metrics_task(
        db_session,
        upload_job=upload_job,
        external_id="MET-003",
        final_transcript="",
        variants=[("model_a", "Model A", "ignored because reference is empty")],
        pii_annotations=[],
        status=TaskStatusEnum.APPROVED,
        last_tagger_id=seed_users["reviewer"].id,
    )
    db_session.commit()

    response = client.get("/api/v1/metrics/admin?language=en", headers=auth_headers["admin"])
    assert response.status_code == 200
    payload = response.json()

    assert payload["overview"]["total_tasks"] == 3
    assert payload["overview"]["scored_tasks"] == 2
    assert payload["overview"]["scored_pairs"] == 4
    assert payload["overview"]["average_wer"] == 0.625
    assert payload["overview"]["average_cer"] == 0.775

    model_metrics = {item["source_key"]: item for item in payload["model_metrics"]}
    assert model_metrics["model_a"]["tasks_scored"] == 2
    assert model_metrics["model_a"]["word_errors"] == 1
    assert model_metrics["model_a"]["reference_words"] == 3
    assert model_metrics["model_a"]["average_wer"] == 0.5
    assert model_metrics["model_a"]["character_errors"] == 3
    assert model_metrics["model_a"]["reference_characters"] == 7
    assert model_metrics["model_a"]["average_cer"] == 0.75
    assert model_metrics["model_b"]["word_errors"] == 2
    assert model_metrics["model_b"]["reference_words"] == 3
    assert model_metrics["model_b"]["average_wer"] == 0.75
    assert model_metrics["model_b"]["character_errors"] == 5
    assert model_metrics["model_b"]["reference_characters"] == 7
    assert model_metrics["model_b"]["average_cer"] == 0.8

    pii_metrics = payload["pii_metrics"]
    assert pii_metrics["total_annotations"] == 4
    assert pii_metrics["average_annotations_per_task"] == 1.33
    assert pii_metrics["low_confidence_annotations"] == 1
    assert pii_metrics["overlap_warnings"] == 1
    assert pii_metrics["by_label"] == {"EMAIL": 1, "NAME": 2, "PHONE": 1}
    assert pii_metrics["by_source"] == {"auto": 1, "manual": 3}

    tagger_metrics = {item["user_email"]: item for item in payload["tagger_metrics"]}
    assert tagger_metrics["annotator@test.com"]["tasks_touched"] == 2
    assert tagger_metrics["annotator@test.com"]["completed_tasks"] == 1
    assert tagger_metrics["annotator@test.com"]["reviewed_tasks"] == 1
    assert tagger_metrics["annotator@test.com"]["pii_annotations"] == 4
    assert tagger_metrics["reviewer@test.com"]["approved_tasks"] == 1

    worst_tasks = payload["worst_tasks"]
    assert worst_tasks[0]["task_id"] == task_two.id
    assert worst_tasks[0]["max_wer"] == 1
    assert worst_tasks[0]["average_wer"] == 1
    assert worst_tasks[1]["task_id"] == task_one.id
    assert worst_tasks[1]["max_wer"] == 0.5
    assert worst_tasks[1]["average_wer"] == 0.25


def test_admin_metrics_include_user_productivity_and_session_metrics(
    client,
    auth_headers,
    db_session,
    seed_users,
):
    now = datetime.now(timezone.utc)
    annotator = seed_users["annotator"]
    annotator.last_login_at = now - timedelta(hours=3)
    annotator.active_session_started_at = now - timedelta(minutes=95)
    annotator.last_activity_at = now - timedelta(minutes=7)
    upload_job = _create_metrics_upload_job(db_session, seed_users["admin"])
    task = _create_metrics_task(
        db_session,
        upload_job=upload_job,
        external_id="USER-MET-001",
        final_transcript="hello customer",
        variants=[("model_a", "Model A", "hello customer")],
        pii_annotations=[
            {
                "id": "pii-1",
                "label": "NAME",
                "start": 0,
                "end": 5,
                "value": "hello",
                "source": "manual",
                "confidence": None,
            }
        ],
        status=TaskStatusEnum.COMPLETED,
        last_tagger_id=annotator.id,
    )
    db_session.add(
        TaskAuditLog(
            task_id=task.id,
            actor_user_id=annotator.id,
            action="UPDATE_TRANSCRIPT",
            changed_fields={"final_transcript": True},
            previous_values={},
            new_values={},
            created_at=now - timedelta(minutes=25),
        )
    )
    db_session.add(
        TaskStatusHistory(
            task_id=task.id,
            old_status=TaskStatusEnum.IN_PROGRESS,
            new_status=TaskStatusEnum.COMPLETED,
            changed_by_id=annotator.id,
            comment="Done",
            changed_at=now - timedelta(minutes=5),
        )
    )
    db_session.add(
        SecurityAuditEvent(
            actor_user_id=annotator.id,
            actor_email=annotator.email,
            actor_role=annotator.role.value,
            action="ATTEMPT_SCREEN_CAPTURE",
            risk_level="high",
            resource_type="client",
            event_metadata={},
            created_at=now - timedelta(minutes=4),
        )
    )
    db_session.add_all(
        [
            UserActivityEntry(
                organization_id=task.organization_id,
                user_id=annotator.id,
                task_id=task.id,
                route=f"/tasks/{task.id}",
                active_seconds=600,
                idle_seconds=120,
                event_count=18,
                started_at=now - timedelta(minutes=20),
                ended_at=now - timedelta(minutes=8),
            ),
            UserActivityEntry(
                organization_id=task.organization_id,
                user_id=annotator.id,
                task_id=None,
                route="/tasks",
                active_seconds=300,
                idle_seconds=60,
                event_count=7,
                started_at=now - timedelta(minutes=7),
                ended_at=now - timedelta(minutes=1),
            ),
        ]
    )
    db_session.commit()

    response = client.get("/api/v1/metrics/admin", headers=auth_headers["admin"])
    assert response.status_code == 200
    user_metrics = {item["user_email"]: item for item in response.json()["user_metrics"]}
    annotator_metrics = user_metrics["annotator@test.com"]

    assert annotator_metrics["assigned_tasks"] == 0
    assert annotator_metrics["tasks_touched"] == 1
    assert annotator_metrics["completed_tasks"] == 1
    assert annotator_metrics["pii_annotations"] == 1
    assert annotator_metrics["average_completion_minutes"] == 20
    assert annotator_metrics["completed_turnaround_count"] == 1
    assert annotator_metrics["task_audit_events"] == 1
    assert annotator_metrics["security_events"] == 2
    assert annotator_metrics["high_risk_security_events"] == 1
    assert annotator_metrics["active_session_minutes"] is not None
    assert annotator_metrics["active_session_minutes"] >= 94
    assert annotator_metrics["idle_minutes"] is not None
    assert annotator_metrics["idle_minutes"] >= 6
    assert annotator_metrics["tracked_active_minutes"] == 15
    assert annotator_metrics["tracked_task_active_minutes"] == 10
    assert annotator_metrics["tracked_idle_minutes"] == 3
    assert annotator_metrics["tracked_total_minutes"] == 18
    assert annotator_metrics["completed_tasks_in_period"] == 1
    assert annotator_metrics["completed_tasks_today"] == 1
    assert annotator_metrics["average_active_minutes_per_segment"] == 10
    assert annotator_metrics["efficiency_segments_per_active_hour"] == 6
    assert annotator_metrics["focus_rate"] == 0.8333
    assert annotator_metrics["tracked_submissions"] == 1
    assert annotator_metrics["submission_active_seconds"] == 600

    filtered = client.get("/api/v1/metrics/admin?language=en", headers=auth_headers["admin"]).json()
    person = next(item for item in filtered["user_metrics"] if item["user_id"] == annotator.id)
    assert person["tracked_active_minutes"] == 10
    assert person["tracked_submissions"] == 1


def test_activity_heartbeat_records_time_against_authorized_task(
    client,
    auth_headers,
    db_session,
    seed_users,
):
    now = datetime(2026, 8, 11, 10, 0, tzinfo=timezone.utc)
    upload_job = _create_metrics_upload_job(db_session, seed_users["admin"])
    task = _create_metrics_task(
        db_session,
        upload_job=upload_job,
        external_id="ACTIVITY-001",
        final_transcript="hello",
        variants=[("model_a", "Model A", "hello")],
        status=TaskStatusEnum.IN_PROGRESS,
        last_tagger_id=seed_users["annotator"].id,
    )
    task.assignee_id = seed_users["annotator"].id
    db_session.commit()

    response = client.post(
        "/api/v1/metrics/activity",
        headers=auth_headers["annotator"],
        json={
            "task_id": task.id,
            "route": f"/tasks/{task.id}",
            "active_seconds": 120,
            "idle_seconds": 30,
            "event_count": 12,
            "started_at": (now - timedelta(seconds=150)).isoformat(),
            "ended_at": now.isoformat(),
        },
    )

    assert response.status_code == 200
    assert response.json() == {"recorded": True}

    entries = db_session.execute(select(UserActivityEntry).where(UserActivityEntry.task_id == task.id)).scalars().all()
    assert len(entries) == 1
    assert entries[0].user_id == seed_users["annotator"].id
    assert entries[0].organization_id == task.organization_id
    assert entries[0].active_seconds == 120
    assert entries[0].idle_seconds == 30


def test_activity_heartbeat_retry_and_local_midnight_split(client, auth_headers, db_session, seed_users):
    actor = seed_users["annotator"]
    headers = auth_headers["annotator"]
    heartbeat = {
        "route": "/tasks",
        "active_seconds": 15,
        "event_count": 3,
        "started_at": "2026-08-11T18:29:55Z",
        "ended_at": "2026-08-11T18:30:10Z",
    }
    for _ in range(2):
        result = client.post("/api/v1/metrics/activity", headers=headers, json=heartbeat)
        assert result.status_code == 200
    entries = db_session.scalars(
        select(UserActivityEntry).where(UserActivityEntry.user_id == actor.id).order_by(UserActivityEntry.started_at)
    ).all()
    assert [row.active_seconds for row in entries] == [5, 10]
    assert sum(row.event_count for row in entries) == 3
    assert entries[0].ended_at == entries[1].started_at

    report = client.get(
        "/api/v1/metrics/people-activity",
        headers=auth_headers["admin"],
        params={"user_id": actor.id, "date_from": "2026-08-11", "date_to": "2026-08-12"},
    ).json()
    assert report["timezone"] == "Asia/Kolkata"
    assert [day["active_seconds"] for day in report["daily"]] == [5, 10]
    for day, hour, seconds in [("2026-08-11", 23, 5), ("2026-08-12", 0, 10)]:
        hourly = client.get(
            "/api/v1/metrics/people-activity/hourly",
            headers=auth_headers["admin"],
            params={"user_id": actor.id, "report_date": day},
        ).json()["hourly"]
        assert hourly[hour]["active_seconds"] == seconds
        assert sum(row["active_seconds"] for row in hourly) == seconds


def test_idle_and_session_checks_do_not_advance_last_activity(client, auth_headers, db_session, seed_users):
    actor = seed_users["annotator"]
    headers = auth_headers["annotator"]
    start = datetime(2025, 8, 11, 10, 0, tzinfo=timezone.utc)
    actor.last_activity_at = start
    db_session.commit()

    def record(offset, active):
        response = client.post("/api/v1/metrics/activity", headers=headers, json={
            "active_seconds": 15 if active else 0,
            "idle_seconds": 0 if active else 15,
            "started_at": (start + timedelta(seconds=offset)).isoformat(),
            "ended_at": (start + timedelta(seconds=offset + 15)).isoformat(),
        })
        assert response.status_code == 200

    record(15, True)
    record(0, True)
    record(30, False)
    assert client.get("/api/v1/auth/me?session_check=true", headers=headers).status_code == 200
    db_session.refresh(actor)
    assert metrics_service._as_aware_utc(actor.last_activity_at) == start + timedelta(seconds=30)
    report = client.get(
        "/api/v1/metrics/people-activity",
        headers=auth_headers["admin"],
        params={"user_id": actor.id, "date_from": "2025-08-11", "date_to": "2025-08-11"},
    ).json()["overall"]
    assert report["active_seconds"] == 30
    assert report["idle_seconds"] == 15
    assert report["last_activity_at"] == "2025-08-11T10:00:30Z"


def test_admin_metrics_normalize_punctuation_and_average_pair_error_rates(
    client,
    auth_headers,
    db_session,
    seed_users,
):
    upload_job = _create_metrics_upload_job(db_session, seed_users["admin"])
    _create_metrics_task(
        db_session,
        upload_job=upload_job,
        external_id="WER-NORM-001",
        final_transcript="Hello, world!",
        variants=[("model_a", "Model A", "hello world")],
    )
    _create_metrics_task(
        db_session,
        upload_job=upload_job,
        external_id="WER-NORM-002",
        final_transcript="one two three four",
        variants=[("model_a", "Model A", "one two three")],
    )
    db_session.commit()

    response = client.get("/api/v1/metrics/admin?language=en", headers=auth_headers["admin"])
    assert response.status_code == 200
    payload = response.json()

    assert payload["overview"]["scored_tasks"] == 2
    assert payload["overview"]["scored_pairs"] == 2
    assert payload["overview"]["average_wer"] == 0.125
    assert payload["overview"]["average_cer"] == 0.1389

    model_metrics = {item["source_key"]: item for item in payload["model_metrics"]}
    assert model_metrics["model_a"]["word_errors"] == 1
    assert model_metrics["model_a"]["reference_words"] == 6
    assert model_metrics["model_a"]["average_wer"] == 0.125
    assert model_metrics["model_a"]["average_cer"] == 0.1389

    worst_tasks = {item["external_id"]: item for item in payload["worst_tasks"]}
    assert worst_tasks["WER-NORM-001"]["source_metrics"][0]["wer"] == 0
    assert worst_tasks["WER-NORM-001"]["source_metrics"][0]["cer"] == 0
    assert worst_tasks["WER-NORM-002"]["source_metrics"][0]["wer"] == 0.25


def test_admin_metrics_rank_models_by_displayed_macro_average_error_rates(
    client,
    auth_headers,
    db_session,
    seed_users,
):
    upload_job = _create_metrics_upload_job(db_session, seed_users["admin"])
    long_reference = " ".join(f"w{index}" for index in range(100))
    model_b_long_hypothesis = " ".join(
        [f"x{index}" for index in range(20)] + [f"w{index}" for index in range(20, 100)]
    )
    _create_metrics_task(
        db_session,
        upload_job=upload_job,
        external_id="RANK-001",
        final_transcript=long_reference,
        variants=[
            ("model_a", "Model A", long_reference),
            ("model_b", "Model B", model_b_long_hypothesis),
        ],
    )
    _create_metrics_task(
        db_session,
        upload_job=upload_job,
        external_id="RANK-002",
        final_transcript="short",
        variants=[
            ("model_a", "Model A", "wrong"),
            ("model_b", "Model B", "short"),
        ],
    )
    db_session.commit()

    response = client.get("/api/v1/metrics/admin?language=en", headers=auth_headers["admin"])
    assert response.status_code == 200
    benchmarks = response.json()["model_benchmarks"]

    assert benchmarks["best_model_source_key"] == "model_b"
    assert benchmarks["best_model_average_wer"] == 0.1
    assert [item["source_key"] for item in benchmarks["ranking"]] == ["model_b", "model_a"]
    assert benchmarks["ranking"][0]["average_wer"] == 0.1
    assert benchmarks["ranking"][1]["average_wer"] == 0.5


def test_admin_metrics_include_audio_masking_quality(
    client,
    auth_headers,
    db_session,
    seed_users,
):
    upload_job = _create_metrics_upload_job(db_session, seed_users["admin"])
    task_one = _create_metrics_task(
        db_session,
        upload_job=upload_job,
        external_id="MASK-001",
        final_transcript="call john",
        variants=[("model_a", "Model A", "call john")],
        masked_audio_reference_intervals=[
            {
                "id": "pii-1",
                "source_annotation_ids": ["pii-1"],
                "start_seconds": 0.2,
                "end_seconds": 0.7,
                "labels": ["NAME"],
                "text": "john",
            }
        ],
        masked_audio_intervals=[
            {
                "id": "pii-1",
                "source_annotation_ids": ["pii-1"],
                "start_seconds": 0.3,
                "end_seconds": 0.8,
                "labels": ["NAME"],
                "text": "john",
            }
        ],
        last_tagger_id=seed_users["annotator"].id,
    )
    task_two = _create_metrics_task(
        db_session,
        upload_job=upload_job,
        external_id="MASK-002",
        final_transcript="call priya",
        variants=[("model_a", "Model A", "call priya")],
        masked_audio_reference_intervals=[
            {
                "id": "pii-2",
                "source_annotation_ids": ["pii-2"],
                "start_seconds": 1.0,
                "end_seconds": 2.0,
                "labels": ["NAME"],
                "text": "priya",
            }
        ],
        masked_audio_intervals=[
            {
                "id": "pii-2",
                "source_annotation_ids": ["pii-2"],
                "start_seconds": 0.7,
                "end_seconds": 1.6,
                "labels": ["NAME"],
                "text": "priya",
            }
        ],
        last_tagger_id=seed_users["annotator"].id,
    )
    _create_metrics_task(
        db_session,
        upload_job=upload_job,
        external_id="MASK-003",
        final_transcript="call support",
        variants=[("model_a", "Model A", "call support")],
        masked_audio_intervals=[
            {
                "id": "legacy-mask",
                "start_seconds": 0.1,
                "end_seconds": 0.4,
                "labels": ["PHONE"],
                "text": "support",
            }
        ],
    )
    db_session.commit()

    response = client.get("/api/v1/metrics/admin?language=en", headers=auth_headers["admin"])
    assert response.status_code == 200
    payload = response.json()

    assert payload["masking_metrics"] == {
        "masked_tasks": 3,
        "scored_masked_tasks": 2,
        "scored_intervals": 2,
        "average_onset_error_ms": 200,
        "average_offset_error_ms": 250,
        "leaked_audio_duration_ms": 500,
        "over_masked_duration_ms": 400,
        "unscored_masked_tasks": 1,
        "alignment_adjusted_tasks": 0,
        "alignment_adjusted_intervals": 0,
        "average_alignment_onset_adjustment_ms": None,
        "average_alignment_offset_adjustment_ms": None,
        "alignment_trimmed_duration_ms": 0,
        "alignment_expanded_duration_ms": 0,
    }
    assert payload["worst_masking_tasks"][0]["task_id"] == task_two.id
    assert payload["worst_masking_tasks"][0]["risk_duration_ms"] == 700
    assert payload["worst_masking_tasks"][1]["task_id"] == task_one.id
    assert payload["worst_masking_tasks"][1]["risk_duration_ms"] == 200
    assert payload["masking_interval_drilldowns"][0]["task_id"] == task_two.id
    assert payload["masking_interval_drilldowns"][0]["leaked_audio_duration_ms"] == 400
    assert payload["model_benchmarks"]["best_model_source_key"] == "model_a"


def test_admin_metrics_separate_human_timing_corrections_from_masking_quality(
    client,
    auth_headers,
    db_session,
    seed_users,
):
    upload_job = _create_metrics_upload_job(db_session, seed_users["admin"])
    _create_metrics_task(
        db_session,
        upload_job=upload_job,
        external_id="MASK-HUMAN-001",
        final_transcript="john",
        variants=[("model_a", "Model A", "john")],
        masked_audio_alignment_intervals=[
            {
                "id": "pii-1",
                "source_annotation_ids": ["pii-1"],
                "start_seconds": 0.16,
                "end_seconds": 0.58,
                "labels": ["NAME"],
                "text": "john",
            }
        ],
        masked_audio_reference_intervals=[
            {
                "id": "pii-1",
                "source_annotation_ids": ["pii-1"],
                "start_seconds": 0.2,
                "end_seconds": 0.4,
                "labels": ["NAME"],
                "text": "john",
            }
        ],
        masked_audio_intervals=[
            {
                "id": "pii-1",
                "source_annotation_ids": ["pii-1"],
                "start_seconds": 0.2,
                "end_seconds": 0.4,
                "labels": ["NAME"],
                "text": "john",
            }
        ],
        last_tagger_id=seed_users["annotator"].id,
    )
    db_session.commit()

    response = client.get("/api/v1/metrics/admin?language=en", headers=auth_headers["admin"])
    assert response.status_code == 200
    payload = response.json()

    assert payload["masking_metrics"]["leaked_audio_duration_ms"] == 0
    assert payload["masking_metrics"]["over_masked_duration_ms"] == 0
    assert payload["masking_metrics"]["alignment_adjusted_tasks"] == 1
    assert payload["masking_metrics"]["average_alignment_onset_adjustment_ms"] == 40
    assert payload["masking_metrics"]["average_alignment_offset_adjustment_ms"] == 180
    assert payload["masking_metrics"]["alignment_trimmed_duration_ms"] == 220
    assert payload["masking_interval_drilldowns"][0]["alignment_onset_delta_ms"] == 40
    assert payload["masking_interval_drilldowns"][0]["alignment_offset_delta_ms"] == -180


def test_admin_metrics_scores_alignment_adjustments_without_interval_ids(
    client,
    auth_headers,
    db_session,
    seed_users,
):
    upload_job = _create_metrics_upload_job(db_session, seed_users["admin"])
    _create_metrics_task(
        db_session,
        upload_job=upload_job,
        external_id="MASK-LEGACY-001",
        final_transcript="john smith",
        variants=[("model_a", "Model A", "john smith")],
        masked_audio_alignment_intervals=[
            {"start_seconds": 0.05, "end_seconds": 0.5, "labels": ["NAME"], "text": "john"},
            {"start_seconds": 0.7, "end_seconds": 1.4, "labels": ["NAME"], "text": "smith"},
        ],
        masked_audio_reference_intervals=[
            {"start_seconds": 0.1, "end_seconds": 0.45, "labels": ["NAME"], "text": "john"},
            {"start_seconds": 0.8, "end_seconds": 1.2, "labels": ["NAME"], "text": "smith"},
        ],
        masked_audio_intervals=[
            {"start_seconds": 0.1, "end_seconds": 0.45, "labels": ["NAME"], "text": "john"},
            {"start_seconds": 0.8, "end_seconds": 1.2, "labels": ["NAME"], "text": "smith"},
        ],
        last_tagger_id=seed_users["annotator"].id,
    )
    db_session.commit()

    response = client.get("/api/v1/metrics/admin?language=en", headers=auth_headers["admin"])
    assert response.status_code == 200
    payload = response.json()

    assert payload["masking_metrics"]["leaked_audio_duration_ms"] == 0
    assert payload["masking_metrics"]["over_masked_duration_ms"] == 0
    assert payload["masking_metrics"]["alignment_adjusted_tasks"] == 1
    assert payload["masking_metrics"]["alignment_adjusted_intervals"] == 2
    assert payload["masking_metrics"]["alignment_trimmed_duration_ms"] == 400
    assert {item["text"] for item in payload["masking_interval_drilldowns"][:2]} == {"john", "smith"}


def test_admin_metrics_reads_tasks_once_and_omits_audit_payloads(db_session, seed_users):
    """A large scope must not duplicate task loads or build an IN list per task."""
    from sqlalchemy import event

    job = _create_metrics_upload_job(db_session, seed_users['admin'])
    actor_id = seed_users['annotator'].id
    now = datetime.now(timezone.utc)
    for index in range(40):
        task = _create_metrics_task(
            db_session, upload_job=job, external_id=f'PERF-{index}',
            final_transcript='the patient is well',
            variants=[('model_a', 'Model A', 'the patient was well')],
            last_tagger_id=actor_id,
        )
        db_session.add(TaskAuditLog(
            task_id=task.id, actor_user_id=actor_id, action='UPDATE_TASK',
            previous_values={'final_transcript': 'large historical text ' * 200},
            new_values={'final_transcript': 'large historical text ' * 200},
            changed_fields={'final_transcript': True}, created_at=now-timedelta(minutes=2),
        ))
        db_session.add(TaskStatusHistory(
            task_id=task.id, changed_by_id=actor_id,
            old_status=TaskStatusEnum.IN_PROGRESS, new_status=TaskStatusEnum.COMPLETED,
            changed_at=now,
        ))
    db_session.commit()
    organization_id = job.organization_id
    db_session.expire_all()
    statements = []
    def capture(conn, cursor, statement, params, context, many):
        statements.append((statement, params))
    event.listen(db_session.bind, 'before_cursor_execute', capture)
    try:
        result = metrics_service.MetricsService(db_session).get_admin_metrics(
            status=None, assignee_id=None, upload_job_id=None, language=None,
            date_from=None, date_to=None, organization_id=organization_id,
        )
        payload = result.model_dump(mode='json')
    finally:
        event.remove(db_session.bind, 'before_cursor_execute', capture)
    assert payload['overview']['total_tasks'] == 40
    assert payload['overview']['scored_pairs'] == 40
    assert len(statements) == 7
    assert sum('annotation_tasks.final_transcript' in sql.split('FROM')[0] for sql, _ in statements) == 1
    for sql, params in statements:
        assert len(params) < 30, 'Task IDs were expanded into a scope-sized IN list'
        assert 'previous_values' not in sql
        assert 'new_values' not in sql
        assert 'task_status_history.comment' not in sql
    person = next(u for u in result.user_metrics if u.user_id == actor_id)
    assert person.task_audit_events == 40
    assert person.completed_tasks_in_period == 40
    assert person.average_completion_minutes == 2.0


def test_cached_metrics_still_checks_current_account_access(client, auth_headers, db_session, seed_users):
    assert client.get('/api/v1/metrics/admin', headers=auth_headers['admin']).status_code == 200
    assert client.get('/api/v1/metrics/admin', headers=auth_headers['annotator']).status_code == 403
    seed_users['admin'].is_active = False
    db_session.commit()
    assert client.get('/api/v1/metrics/admin', headers=auth_headers['admin']).status_code == 401


def test_tagger_and_productivity_reconcile_started_submitted_and_pending_tasks(
    client, auth_headers, db_session, seed_users, monkeypatch,
):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            # Dec 4 in Kolkata, Dec 3 in UTC.
            return cls(2026, 12, 3, 20, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(metrics_service, "datetime", Clock)
    monkeypatch.setattr(metrics_service, "_report_timezone", lambda: metrics_service.ZoneInfo("Asia/Kolkata"))
    admin, tagger, reviewer = (seed_users[key] for key in ("admin", "annotator", "reviewer"))
    job = _create_metrics_upload_job(db_session, admin)
    now = Clock.now(timezone.utc)
    tasks = []
    for external_id, status, last_tagger in (
        ("STARTED-ONLY", TaskStatusEnum.IN_PROGRESS, None),
        ("SUBMITTED", TaskStatusEnum.COMPLETED, tagger.id),
        ("REVIEWED", TaskStatusEnum.REVIEWED, reviewer.id),
        ("RETURNED", TaskStatusEnum.REJECTED, reviewer.id),
    ):
        task = _create_metrics_task(
            db_session, upload_job=job, external_id=external_id,
            final_transcript="", variants=[], status=status, last_tagger_id=last_tagger,
        )
        task.assignee_id = tagger.id
        task.updated_at = now
        tasks.append(task)
        db_session.add(TaskAuditLog(
            task_id=task.id, actor_user_id=admin.id, action="BULK_DURATION_SPLIT_ASSIGNEE",
            created_at=now - timedelta(hours=4),
        ))
    for task in tasks[:3]:
        db_session.add(TaskStatusHistory(
            task_id=task.id, changed_by_id=tagger.id, old_status=TaskStatusEnum.NOT_STARTED,
            new_status=TaskStatusEnum.IN_PROGRESS, changed_at=now - timedelta(minutes=20),
        ))
    for task in tasks[1:3]:
        db_session.add(TaskStatusHistory(
            task_id=task.id, changed_by_id=tagger.id, old_status=TaskStatusEnum.IN_PROGRESS,
            new_status=TaskStatusEnum.COMPLETED, changed_at=now - timedelta(minutes=10),
        ))
    db_session.add(TaskStatusHistory(
        task_id=tasks[2].id, changed_by_id=reviewer.id, old_status=TaskStatusEnum.COMPLETED,
        new_status=TaskStatusEnum.REVIEWED, changed_at=now - timedelta(minutes=5),
    ))
    db_session.add(UserActivityEntry(
        organization_id=job.organization_id, user_id=tagger.id, task_id=tasks[1].id,
        active_seconds=90, idle_seconds=0, started_at=now-timedelta(minutes=12),
        ended_at=now-timedelta(minutes=10),
    ))
    db_session.commit()

    response = client.get(
        "/api/v1/metrics/admin?date_from=2026-12-04&date_to=2026-12-04",
        headers=auth_headers["admin"],
    )
    assert response.status_code == 200
    payload = response.json()
    taggers = {row["user_id"]: row for row in payload["tagger_metrics"]}
    people = {row["user_id"]: row for row in payload["user_metrics"]}
    assert admin.id not in taggers
    assert taggers[tagger.id]["tasks_touched"] == people[tagger.id]["tasks_touched"] == 3
    assert taggers[tagger.id]["completed_tasks"] == people[tagger.id]["completed_tasks"] == 2
    assert people[tagger.id]["open_assigned_tasks"] == 2
    assert people[tagger.id]["completed_tasks_today"] == 2
    assert people[tagger.id]["completed_tasks_in_period"] == 2
    assert people[tagger.id]["tracked_submissions"] == 1
    assert people[tagger.id]["average_active_minutes_per_segment"] == 1.5
    assert people[tagger.id]["efficiency_segments_per_active_hour"] == 40
    assert taggers[reviewer.id]["reviewed_tasks"] == 1
    assert people[reviewer.id]["completed_tasks_today"] == 0


def test_delivery_metrics_group_history_backlog_and_deadlines(client, auth_headers, db_session, seed_users, monkeypatch):
    from app.services import delivery_metrics_service

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 3, 20, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(delivery_metrics_service, "datetime", Clock)
    monkeypatch.setattr(delivery_metrics_service, "_report_timezone", lambda: metrics_service.ZoneInfo("Asia/Kolkata"))
    now = Clock.now(timezone.utc)
    today = date(2026, 12, 4)
    yesterday = today - timedelta(days=1)
    tomorrow = today + timedelta(days=1)
    admin, tagger, reviewer = (seed_users[key] for key in ("admin", "annotator", "reviewer"))
    batch = _create_metrics_upload_job(db_session, admin)
    other_batch = _create_metrics_upload_job(db_session, admin)
    other_org = Organization(name="Isolated organization", slug="delivery-isolated")
    db_session.add(other_org)
    db_session.flush()
    isolated_batch = _create_metrics_upload_job(db_session, admin, organization_id=other_org.id)

    def create_task(name, *, status=TaskStatusEnum.COMPLETED, assignee=tagger, job=batch, due=None):
        task = _create_metrics_task(
            db_session, upload_job=job, external_id=name, final_transcript="", variants=[], status=status,
        )
        task.assignee_id = assignee.id
        task.due_date = due
        return task

    def submit(task, actor=tagger, *, when=now, old=TaskStatusEnum.IN_PROGRESS, new=TaskStatusEnum.COMPLETED):
        db_session.add(TaskStatusHistory(
            task_id=task.id, changed_by_id=actor.id, old_status=old, new_status=new, changed_at=when,
        ))

    def assigned(task, ago, new=tagger, old=None):
        db_session.add(TaskAuditLog(
            task_id=task.id, actor_user_id=admin.id, action="UPDATE_ASSIGNEE",
            changed_fields={"assignee_id": True}, created_at=now - timedelta(days=ago),
            previous_values={"assignee_id": old.id if old else None}, new_values={"assignee_id": new.id},
        ))

    on_time = create_task("ON-TIME", assignee=reviewer, due=today)
    submit(on_time)
    submit(on_time, old=TaskStatusEnum.COMPLETED, new=TaskStatusEnum.NEEDS_REVIEW)
    submit(create_task("LATE", due=yesterday))
    submit(create_task("UNDATED"))
    retried = create_task("RETRIED")
    submit(retried, when=now - timedelta(days=3))
    submit(retried)
    submit(create_task("OTHER-BATCH", assignee=reviewer, job=other_batch, due=tomorrow), reviewer)
    submit(create_task("ADMIN-WRITE"), admin)
    submit(create_task("ISOLATED", job=isolated_batch))

    pending = create_task("REASSIGNED", status=TaskStatusEnum.IN_PROGRESS, due=yesterday)
    assigned(pending, 40)
    assigned(pending, 12, new=reviewer, old=tagger)
    assigned(pending, 8, old=reviewer)
    assigned(pending, 1, old=tagger)
    assigned(create_task("OLD", status=TaskStatusEnum.NOT_STARTED, due=today), 30)
    assigned(create_task("NEW", status=TaskStatusEnum.REJECTED, due=tomorrow), 2)
    create_task("UNKNOWN", status=TaskStatusEnum.IN_PROGRESS)
    db_session.commit()

    url = "/api/v1/metrics/admin/delivery"
    response = client.get(url, params={"date_from": yesterday, "date_to": today}, headers=auth_headers["admin"])
    assert response.status_code == 200, response.text
    report = response.json()
    assert report["as_of"] == today.isoformat()
    assert {item["id"] for item in report["batches"]} == {batch.id, other_batch.id}
    groups = {(item["user_id"], item["batch_id"]): item for item in report["groups"]}
    group = groups[(tagger.id, batch.id)]
    assert group["daily"] == [{
        "date": today.isoformat(), "submitted": 3, "on_time": 1, "late": 1, "without_deadline": 1,
    }]
    assert group["backlog"] == {
        "total": 4, "oldest_days": 30, "days_0_to_6": 1, "days_7_to_29": 1, "days_30_plus": 1,
        "age_unknown": 1, "overdue": 1, "due_today": 1, "without_deadline": 1,
    }
    assert group["deadlines"] == [{"date": day.isoformat(), "pending": 1} for day in (yesterday, today, tomorrow)]
    assert groups[(reviewer.id, batch.id)]["daily"] == []
    assert groups[(reviewer.id, other_batch.id)]["daily"][0]["on_time"] == 1
    assert all(user_id != admin.id for user_id, _ in groups)
    assert client.get(url, headers=auth_headers["annotator"]).status_code == 403
    for start, end in [(tomorrow, today), (today, tomorrow), (today - timedelta(days=90), today)]:
        assert client.get(url, params={"date_from": start, "date_to": end}, headers=auth_headers["admin"]).status_code == 422


def test_task_progress_keeps_annotator_goals_private_and_limits_team_totals(
    client, auth_headers, db_session, seed_users, monkeypatch,
):
    from app.services import task_progress_service

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 5, 20, 30, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(task_progress_service, "datetime", Clock)
    monkeypatch.setattr(task_progress_service, "_report_timezone", lambda: metrics_service.ZoneInfo("Asia/Kolkata"))
    admin, worker, reviewer = (seed_users[key] for key in ("admin", "annotator", "reviewer"))
    batch = _create_metrics_upload_job(db_session, admin)
    other_batch = _create_metrics_upload_job(db_session, admin)
    undated_batch = _create_metrics_upload_job(db_session, admin)
    other_org = Organization(name="Different progress org", slug="different-progress-org")
    db_session.add(other_org)
    db_session.flush()
    isolated_batch = _create_metrics_upload_job(db_session, admin, organization_id=other_org.id)

    def make(identifier, job=batch, assignee=worker, status=TaskStatusEnum.NOT_STARTED, due=date(2026, 12, 10)):
        task = _create_metrics_task(
            db_session, upload_job=job, external_id=identifier, final_transcript="", variants=[], status=status,
        )
        task.assignee_id = assignee.id
        task.due_date = due
        return task

    def submit(task, when):
        db_session.add(TaskStatusHistory(
            task_id=task.id, changed_by_id=worker.id, old_status=TaskStatusEnum.IN_PROGRESS,
            new_status=TaskStatusEnum.NEEDS_REVIEW, changed_at=when,
        ))

    for index in range(4):
        make(f"FUTURE-{index}")
    for index in range(3):
        make(f"EARLY-{index}", due=date(2026, 12, 7), status=TaskStatusEnum.REJECTED)
    make("UNDATED", due=None)
    make("UNDATED-BATCH", job=undated_batch, due=None)
    make("PEER-APPROVED", assignee=reviewer, status=TaskStatusEnum.APPROVED)
    make("PEER-ONLY", job=other_batch, assignee=reviewer)
    make("ISOLATED", job=isolated_batch)
    submitted = make("SUBMITTED", status=TaskStatusEnum.NEEDS_REVIEW)
    retry = make("RETRIED", status=TaskStatusEnum.COMPLETED)
    submit(submitted, Clock.now(timezone.utc))
    submit(submitted, Clock.now(timezone.utc) + timedelta(minutes=1))
    submit(retry, Clock.now(timezone.utc) - timedelta(days=1))
    submit(retry, Clock.now(timezone.utc))
    db_session.commit()

    url = "/api/v1/metrics/task-progress"
    response = client.get(url, headers=auth_headers["annotator"])
    assert response.status_code == 200
    report = response.json()
    assert report["date"] == "2026-12-06"
    assert [row["id"] for row in report["batches"]] == [batch.id, undated_batch.id]
    group = report["batches"][0]
    assert (group["submitted"], group["total"]) == (None, None)
    assert all(row["submitted"] is None and row["total"] is None for row in report["batches"])
    assert group["personal"] == {
        "submitted_today": 1, "pending": 8, "pending_without_deadline": 1,
        "goal": 2, "goal_submitted_today": 1, "next_due_date": "2026-12-07",
        "days_to_next_due": 2, "deadline_pace": 2, "reviewed_tasks": 0, "first_pass_approved": 0,
    }
    assert report["batches"][1]["personal"]["goal"] is None
    assert "user_id" not in group and "user_id" not in group["personal"]

    reviewer_response = client.get(url, headers=auth_headers["reviewer"])
    assert reviewer_response.status_code == 200
    reviewer_batches = {row["id"]: row for row in reviewer_response.json()["batches"]}
    assert set(reviewer_batches) == {batch.id, other_batch.id}
    assert (reviewer_batches[batch.id]["submitted"], reviewer_batches[batch.id]["total"]) == (3, 11)
    assert reviewer_batches[batch.id]["personal"]["submitted_today"] == 0
    assert reviewer_batches[batch.id]["personal"]["pending"] == 0

    admin_response = client.get(url, headers=auth_headers["admin"])
    assert admin_response.status_code == 200
    assert len(admin_response.json()["batches"]) == 3
    assert all(row["personal"] is None for row in admin_response.json()["batches"])
    assert client.get(url, headers=auth_headers["candidate"]).status_code == 403
    assert client.get(url, headers={**auth_headers["annotator"], "X-Organization-ID": other_org.id}).status_code == 403
    scoped = client.get(url, params={"batch_id": batch.id}, headers=auth_headers["annotator"])
    assert scoped.json()["batches"] == [group]
    for hidden in (other_batch.id, isolated_batch.id):
        assert client.get(url, params={"batch_id": hidden}, headers=auth_headers["annotator"]).json()["batches"] == []


def test_task_progress_counts_first_review_decisions_from_recorded_submissions(
    client, auth_headers, db_session, seed_users,
):
    admin, worker, reviewer = (seed_users[key] for key in ("admin", "annotator", "reviewer"))
    batch = _create_metrics_upload_job(db_session, admin)
    start = datetime.now(timezone.utc) - timedelta(days=3)

    def make(identifier):
        task = _create_metrics_task(db_session, upload_job=batch, external_id=identifier, final_transcript="", variants=[])
        task.assignee_id = worker.id
        return task

    def change(task, actor, old, new, minute):
        db_session.add(TaskStatusHistory(
            task_id=task.id, changed_by_id=actor.id, old_status=old, new_status=new,
            changed_at=start + timedelta(minutes=minute),
        ))

    status = TaskStatusEnum
    accepted = make("APPROVED-FIRST")
    change(accepted, worker, status.IN_PROGRESS, status.NEEDS_REVIEW, 1)
    change(accepted, reviewer, status.NEEDS_REVIEW, status.REVIEWED, 2)
    change(accepted, reviewer, status.REVIEWED, status.APPROVED, 3)
    changed = make("RETURNED-FIRST")
    change(changed, worker, status.IN_PROGRESS, status.COMPLETED, 1)
    change(changed, reviewer, status.COMPLETED, status.REJECTED, 2)
    change(changed, worker, status.IN_PROGRESS, status.COMPLETED, 3)
    change(changed, admin, status.COMPLETED, status.APPROVED, 4)
    inherited = make("NO-PERSONAL-SUBMISSION")
    change(inherited, admin, status.COMPLETED, status.APPROVED, 4)
    replaced = make("REPLACED-SUBMISSION")
    change(replaced, worker, status.IN_PROGRESS, status.COMPLETED, 1)
    change(replaced, admin, status.IN_PROGRESS, status.COMPLETED, 2)
    change(replaced, reviewer, status.COMPLETED, status.APPROVED, 3)
    db_session.commit()

    response = client.get("/api/v1/metrics/task-progress", params={"batch_id": batch.id}, headers=auth_headers["annotator"])
    assert response.status_code == 200, response.text
    personal = response.json()["batches"][0]["personal"]
    assert (personal["first_pass_approved"], personal["reviewed_tasks"]) == (1, 2)
