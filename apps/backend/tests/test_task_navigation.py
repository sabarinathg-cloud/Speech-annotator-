from datetime import datetime, timedelta, timezone

import pytest

from app.models.enums import TaskStatusEnum
from test_task_access_control import _create_task, _create_upload_job


def test_save_and_next_finishes_only_the_selected_dataset(client, auth_headers, db_session, seed_users):
    dataset = _create_upload_job(db_session, seed_users["admin"])
    other_dataset = _create_upload_job(db_session, seed_users["admin"])
    owner = seed_users["annotator"]
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def add(job, name, offset, status, assignee=owner):
        task = _create_task(db_session, job, name, assignee, status)
        task.created_at = base + timedelta(seconds=offset)
        return task

    earlier = add(dataset, "EARLIER", 0, TaskStatusEnum.IN_PROGRESS)
    current = add(dataset, "CURRENT", 1, TaskStatusEnum.IN_PROGRESS)
    add(other_dataset, "OTHER-COMPLETED", 2, TaskStatusEnum.COMPLETED)
    add(other_dataset, "OTHER-PENDING", 3, TaskStatusEnum.IN_PROGRESS)
    for offset, status in enumerate([
        TaskStatusEnum.COMPLETED, TaskStatusEnum.NEEDS_REVIEW,
        TaskStatusEnum.REVIEWED, TaskStatusEnum.APPROVED, TaskStatusEnum.REJECTED,
    ], start=4):
        add(dataset, status.value, offset, status)
    add(dataset, "OTHER-ASSIGNEE", 8, TaskStatusEnum.IN_PROGRESS, seed_users["reviewer"])
    add(dataset, "UNASSIGNED", 9, TaskStatusEnum.IN_PROGRESS, None)
    later = add(dataset, "LATER", 10, TaskStatusEnum.NOT_STARTED)
    db_session.commit()

    headers = auth_headers["annotator"]
    # Enter in the middle, continue forwards, then wrap to remaining earlier work.
    for task, expected_next in [(current, later.id), (later, earlier.id), (earlier, None)]:
        detail = client.get(f"/api/v1/tasks/{task.id}", headers=headers)
        assert detail.status_code == 200
        assert detail.json()["next_task_id"] == expected_next
        started = client.post(f"/api/v1/tasks/{task.id}/start", headers=headers)
        assert started.status_code == 200
        saved = client.patch(
            f"/api/v1/tasks/{task.id}", headers=headers,
            json={"version": started.json()["task"]["version"], "status": "Completed"},
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["task"]["next_task_id"] == expected_next


def test_next_handles_equal_creation_times(client, auth_headers, db_session, seed_users):
    dataset = _create_upload_job(db_session, seed_users["admin"])
    tasks = [
        _create_task(db_session, dataset, f"ROW-{i}", seed_users["annotator"], TaskStatusEnum.IN_PROGRESS)
        for i in range(3)
    ]
    for task in tasks:
        task.created_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    tasks.sort(key=lambda task: task.id)
    db_session.commit()
    for index, task in enumerate(tasks):
        detail = client.get(f"/api/v1/tasks/{task.id}", headers=auth_headers["annotator"])
        assert detail.status_code == 200
        assert detail.json()["next_task_id"] == tasks[(index + 1) % 3].id
        assert detail.json()["prev_task_id"] == (tasks[index - 1].id if index else None)


@pytest.mark.parametrize("role", ["reviewer", "admin"])
def test_review_navigation_keeps_completed_cases_in_dataset(client, auth_headers, db_session, seed_users, role):
    dataset = _create_upload_job(db_session, seed_users["admin"])
    other_dataset = _create_upload_job(db_session, seed_users["admin"])
    current = _create_task(db_session, dataset, "CURRENT", seed_users[role])
    _create_task(db_session, other_dataset, "OTHER", seed_users[role])
    next_task = _create_task(db_session, dataset, "REVIEW", seed_users[role], TaskStatusEnum.COMPLETED)
    db_session.commit()
    detail = client.get(f"/api/v1/tasks/{current.id}", headers=auth_headers[role])
    assert detail.status_code == 200
    assert detail.json()["next_task_id"] == next_task.id
    last = client.get(f"/api/v1/tasks/{next_task.id}", headers=auth_headers[role])
    assert last.json()["next_task_id"] is None
    assert last.json()["prev_task_id"] == current.id


@pytest.mark.parametrize("status", [
    TaskStatusEnum.COMPLETED, TaskStatusEnum.NEEDS_REVIEW,
    TaskStatusEnum.REVIEWED, TaskStatusEnum.APPROVED, TaskStatusEnum.REJECTED,
])
def test_open_next_assigned_skips_finished_annotations(client, auth_headers, db_session, seed_users, status):
    dataset = _create_upload_job(db_session, seed_users["admin"])
    _create_task(db_session, dataset, "FINISHED", seed_users["annotator"], status)
    remaining = _create_task(db_session, dataset, "REMAINING", seed_users["annotator"], TaskStatusEnum.IN_PROGRESS)
    db_session.commit()
    headers = auth_headers["annotator"]
    assert client.get("/api/v1/tasks/next", headers=headers).json()["task_id"] == remaining.id
    saved = client.patch(
        f"/api/v1/tasks/{remaining.id}", headers=headers,
        json={"version": remaining.version, "status": "Completed"},
    )
    assert saved.status_code == 200, saved.text
    assert client.get("/api/v1/tasks/next", headers=headers).json()["task_id"] is None


def test_200_cases_can_be_completed_without_reopening_the_dashboard(client, auth_headers, db_session, seed_users):
    dataset = _create_upload_job(db_session, seed_users["admin"])
    other_dataset = _create_upload_job(db_session, seed_users["admin"])
    pending = []
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for index in range(200):
        task = _create_task(db_session, dataset, f"PENDING-{index}", seed_users["annotator"], TaskStatusEnum.IN_PROGRESS)
        task.created_at = base + timedelta(seconds=index // 2)
        pending.append(task)
        finished = _create_task(db_session, dataset, f"FINISHED-{index}", seed_users["annotator"], TaskStatusEnum.COMPLETED)
        finished.created_at = task.created_at
    _create_task(db_session, other_dataset, "OTHER-PENDING", seed_users["annotator"])
    _create_task(db_session, dataset, "OTHER-ASSIGNEE", seed_users["reviewer"])
    db_session.commit()
    pending.sort(key=lambda task: (task.created_at, task.id))
    expected_ids = [task.id for task in pending[100:] + pending[:100]]
    next_id = expected_ids[0]
    visited = []
    for expected_id in expected_ids:
        assert next_id == expected_id
        detail = client.get(f"/api/v1/tasks/{next_id}", headers=auth_headers["annotator"])
        assert detail.status_code == 200
        assert detail.json()["status"] == "In Progress"
        saved = client.patch(
            f"/api/v1/tasks/{next_id}", headers=auth_headers["annotator"],
            json={"version": detail.json()["version"], "status": "Completed"},
        )
        assert saved.status_code == 200, saved.text
        visited.append(next_id)
        next_id = saved.json()["task"]["next_task_id"]
    assert len(set(visited)) == 200
    assert next_id is None
