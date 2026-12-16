"""Admin delivery reports based on recorded task and assignment history."""
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.models.enums import RoleEnum
from app.models.task import AnnotationTask, TaskAuditLog, TaskStatusHistory
from app.models.upload import UploadFile, UploadJob
from app.models.user import User
from app.schemas.metrics import (
    DeliveryBatch, DeliveryDeadline, DeliveryDay,
    DeliveryGroup, DeliveryMetricsResponse,
)
from app.services.errors import ServiceError
from app.services.metrics_service import (
    PENDING_ANNOTATION_STATUSES, SUBMISSION_STATUSES, _as_aware_utc, _as_date,
    _local_day_end_utc, _local_day_start_utc, _report_date_expression, _report_timezone,
)


def get_delivery_metrics(
    db: Session, organization_id: str, date_from: date | None, date_to: date | None,
) -> DeliveryMetricsResponse:
    report_timezone = _report_timezone()
    now = datetime.now(timezone.utc)
    today = now.astimezone(report_timezone).date()
    end = date_to or today
    start = date_from or (end - timedelta(days=13))
    if start > end or end > today or (end - start).days >= 90:
        raise ServiceError("Select up to 90 calendar days ending today or earlier.", status_code=422)

    task = AnnotationTask
    history = TaskStatusHistory
    audit = TaskAuditLog
    scope = select(task.id, task.assignee_id, task.upload_job_id, task.due_date, task.status).where(
        task.organization_id == organization_id,
    ).cte("delivery_tasks")

    # A start/save is not an assignment. Match the latest real assignment to the
    # current assignee, including returns to the same person after reassignment.
    latest_assignment = (
        select(audit.task_id, func.max(audit.created_at).label("assigned_at"))
        .join(scope, scope.c.id == audit.task_id)
        .where(
            scope.c.status.in_(PENDING_ANNOTATION_STATUSES),
            audit.changed_fields["assignee_id"].as_boolean().is_(True),
            audit.new_values["assignee_id"].as_string() == scope.c.assignee_id,
            audit.previous_values["assignee_id"].as_string().is_distinct_from(scope.c.assignee_id),
        )
        .group_by(audit.task_id)
        .subquery()
    )
    pending_rows = db.execute(
        select(scope.c.assignee_id, scope.c.upload_job_id, scope.c.due_date, latest_assignment.c.assigned_at)
        .outerjoin(latest_assignment, latest_assignment.c.task_id == scope.c.id)
        .where(scope.c.status.in_(PENDING_ANNOTATION_STATUSES))
    )

    # Apply the calendar window after selecting the first submission for each
    # actor and task. Reopening/resubmitting cannot create a second delivery.
    first_submission = (
        select(
            history.changed_by_id.label("user_id"), scope.c.upload_job_id, scope.c.due_date,
            func.min(history.changed_at).label("submitted_at"),
        )
        .join(scope, scope.c.id == history.task_id)
        .join(User, User.id == history.changed_by_id)
        .where(
            User.role.in_([RoleEnum.ANNOTATOR, RoleEnum.REVIEWER]),
            history.old_status.is_not(None),
            history.old_status != history.new_status,
            history.new_status.in_(SUBMISSION_STATUSES),
            history.old_status.notin_(SUBMISSION_STATUSES),
            history.changed_at <= _local_day_end_utc(end, report_timezone),
        )
        .group_by(history.changed_by_id, history.task_id, scope.c.upload_job_id, scope.c.due_date)
        .subquery()
    )
    submission_day = _report_date_expression(
        first_submission.c.submitted_at, db.get_bind().dialect.name, report_timezone, start,
    )
    groups: dict[tuple[str | None, str], DeliveryGroup] = {}

    def group(user_id: str | None, batch_id: str) -> DeliveryGroup:
        key = (user_id, batch_id)
        if key not in groups:
            groups[key] = DeliveryGroup(user_id=user_id, batch_id=batch_id)
        return groups[key]

    pending_by_due: dict[tuple[str | None, str], dict[date, int]] = defaultdict(lambda: defaultdict(int))
    for row in pending_rows:
        item = group(row.assignee_id, row.upload_job_id)
        backlog = item.backlog
        backlog.total += 1
        assigned_at = _as_aware_utc(row.assigned_at)
        if assigned_at is None:
            backlog.age_unknown += 1
        else:
            age = max(0, (today - assigned_at.astimezone(report_timezone).date()).days)
            backlog.oldest_days = max(backlog.oldest_days or 0, age)
            if age >= 30:
                backlog.days_30_plus += 1
            elif age >= 7:
                backlog.days_7_to_29 += 1
            else:
                backlog.days_0_to_6 += 1

        due = row.due_date
        if due is None:
            backlog.without_deadline += 1
        else:
            pending_by_due[(row.assignee_id, row.upload_job_id)][due] += 1
            if due < today:
                backlog.overdue += 1
            elif due == today:
                backlog.due_today += 1

    submissions = db.execute(
        select(
            first_submission.c.user_id, first_submission.c.upload_job_id, submission_day.label("day"),
            func.count().label("submitted"),
            func.sum(case((submission_day <= first_submission.c.due_date, 1), else_=0)).label("on_time"),
            func.sum(case((submission_day > first_submission.c.due_date, 1), else_=0)).label("late"),
        )
        .where(first_submission.c.submitted_at >= _local_day_start_utc(start, report_timezone))
        .group_by(first_submission.c.user_id, first_submission.c.upload_job_id, submission_day)
        .order_by(submission_day)
    )
    for row in submissions:
        item = group(row.user_id, row.upload_job_id)
        item.daily.append(DeliveryDay(
            date=_as_date(row.day), submitted=row.submitted, on_time=row.on_time, late=row.late,
            without_deadline=row.submitted - row.on_time - row.late,
        ))

    # Keep zero-activity and fully completed assignee/batch pairs selectable.
    for user_id, batch_id in db.execute(select(scope.c.assignee_id, scope.c.upload_job_id).distinct()):
        group(user_id, batch_id)

    user_ids = {item.user_id for item in groups.values() if item.user_id is not None}
    names = dict(db.execute(select(User.id, User.full_name).where(User.id.in_(user_ids))).tuples().all()) if user_ids else {}
    batches = [
        DeliveryBatch(id=row.id, name=row.original_filename, imported_at=_as_aware_utc(row.imported_at))
        for row in db.execute(
            select(UploadJob.id, UploadFile.original_filename, UploadJob.imported_at)
            .join(UploadFile, UploadFile.id == UploadJob.upload_file_id)
            .where(UploadJob.organization_id == organization_id, UploadJob.id.in_({item.batch_id for item in groups.values()}))
            .order_by(UploadJob.created_at.desc(), UploadJob.id)
        )
    ] if groups else []
    for key, item in groups.items():
        item.user_name = names.get(item.user_id, "Unassigned")
        item.deadlines = [
            DeliveryDeadline(date=due, pending=count)
            for due, count in sorted(pending_by_due.get(key, {}).items())
        ]
    return DeliveryMetricsResponse(
        date_from=start, date_to=end, as_of=today, timezone=report_timezone.key,
        batches=batches, groups=sorted(groups.values(), key=lambda item: (item.user_name.casefold(), item.batch_id)),
    )
