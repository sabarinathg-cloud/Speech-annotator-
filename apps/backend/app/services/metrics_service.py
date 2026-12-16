import re
import unicodedata
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from rapidfuzz.distance import Levenshtein
from sqlalchemy import Integer, and_, case, cast, extract, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, aliased, load_only

from app.core.config import get_settings
from app.models.activity import UserActivityEntry
from app.models.enums import RoleEnum, TaskStatusEnum
from app.models.organization import Organization, OrganizationMembership
from app.models.security import SecurityAuditEvent
from app.models.task import AnnotationTask, TaskAuditLog, TaskStatusHistory, TaskTranscriptVariant
from app.models.user import User
from app.schemas.metrics import (
    ActivityHeartbeatRequest,
    ActivityHeartbeatResponse,
    AdminMetricsResponse,
    MaskingIntervalMetric,
    MaskingMetrics,
    MaskingTaskMetric,
    MetricsFilters,
    MetricsOverview,
    ModelBenchmarkMetric,
    ModelBenchmarkSummary,
    ModelTranscriptMetric,
    PIIMetrics,
    PeopleActivityDaily,
    PeopleActivityHour,
    PeopleActivityHourlyResponse,
    PeopleActivityHourlyUser,
    PeopleActivityOrganization,
    PeopleActivityResponse,
    PeopleActivitySummary,
    PeopleActivityUser,
    TaggerMetric,
    TaskSourceErrorMetric,
    UserProductivityMetric,
    WorstTaskMetric,
)
from app.services.errors import ServiceError
from app.services.organization_service import DEFAULT_ORGANIZATION_ID

LOW_CONFIDENCE_THRESHOLD = 0.8
MAX_HEARTBEAT_SECONDS = 300
PENDING_ANNOTATION_STATUSES = {
    TaskStatusEnum.NOT_STARTED, TaskStatusEnum.IN_PROGRESS, TaskStatusEnum.REJECTED,
}
SUBMISSION_STATUSES = {TaskStatusEnum.COMPLETED, TaskStatusEnum.NEEDS_REVIEW}
TAGGER_WORK_ACTIONS = {
    "START_TASK", "UPDATE_TASK", "UPDATE_TRANSCRIPT", "UPDATE_METADATA", "UPDATE_NOTES",
    "UPDATE_PII_ANNOTATIONS", "UPDATE_QUESTIONNAIRE_ANSWERS", "MASK_PII_AUDIO",
}


@dataclass(frozen=True, slots=True)
class _MetricsPerson:
    id: str
    full_name: str
    email: str


@dataclass(frozen=True, slots=True)
class _MetricsTask:
    """Read-only projection; reports never need mutable ORM task instances."""
    id: str
    external_id: str
    upload_job_id: str
    final_transcript: str | None
    status: TaskStatusEnum
    language: str | None
    duration_seconds: Any
    pii_annotations: Any
    masked_audio_location: str | None
    masked_audio_intervals: Any
    masked_audio_reference_intervals: Any
    masked_audio_alignment_intervals: Any
    assignee_id: str | None
    last_tagger_id: str | None
    updated_at: datetime
    assignee: _MetricsPerson | None
    last_tagger: _MetricsPerson | None


def _normalize_transcript(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text).casefold()
    # Unicode \w is isalnum plus underscore. Replace underscore too, retaining
    # exactly the original normalization while scanning in the regex engine.
    return re.sub(r"[\W_]+", " ", normalized).strip()


def _word_tokens(text: str) -> list[str]:
    normalized = _normalize_transcript(text)
    return normalized.split() if normalized else []


def _edit_distance(reference: list[Any] | str, hypothesis: list[Any] | str) -> int:
    # Exact unit-cost distance for both word sequences and Unicode characters.
    # No cutoff/approximation: the existing WER/CER definitions stay unchanged.
    return Levenshtein.distance(reference, hypothesis)


def _rounded_rate(errors: int, total: int) -> float | None:
    if total <= 0:
        return None
    return round(errors / total, 4)


def _mean_rate(values: list[float]) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), 4)


def _safe_int(value: Any, fallback: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _safe_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _overlap_pair_count(annotations: list[dict[str, Any]]) -> int:
    count = 0
    sorted_annotations = sorted(
        annotations,
        key=lambda item: (_safe_int(item.get("start")), _safe_int(item.get("end"))),
    )
    for index, current in enumerate(sorted_annotations):
        current_start = _safe_int(current.get("start"))
        current_end = _safe_int(current.get("end"))
        for candidate in sorted_annotations[index + 1 :]:
            candidate_start = _safe_int(candidate.get("start"))
            candidate_end = _safe_int(candidate.get("end"))
            if candidate_start >= current_end:
                break
            if current_start < candidate_end and candidate_start < current_end:
                count += 1
    return count


def _interval_start(interval: dict[str, Any]) -> float:
    return max(0.0, float(interval.get("start_seconds") or 0.0))


def _interval_end(interval: dict[str, Any]) -> float:
    return max(0.0, float(interval.get("end_seconds") or 0.0))


def _interval_id(interval: dict[str, Any]) -> str | None:
    value = interval.get("id")
    return str(value) if value not in {None, ""} else None


def _sorted_intervals(intervals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(intervals, key=lambda item: (_interval_start(item), _interval_end(item), str(item.get("text") or "")))


def _pair_mask_intervals(
    reference_intervals: list[dict[str, Any]],
    actual_intervals: list[dict[str, Any]],
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    reference_by_id = {_interval_id(item): item for item in reference_intervals if _interval_id(item)}
    actual_by_id = {_interval_id(item): item for item in actual_intervals if _interval_id(item)}
    paired_ids = [item_id for item_id in reference_by_id if item_id in actual_by_id]
    pairs = [(reference_by_id[item_id], actual_by_id[item_id]) for item_id in paired_ids]

    paired_id_set = set(paired_ids)
    unpaired_reference = [item for item in reference_intervals if _interval_id(item) not in paired_id_set]
    unpaired_actual = [item for item in actual_intervals if _interval_id(item) not in paired_id_set]
    pairs.extend(zip(_sorted_intervals(unpaired_reference), _sorted_intervals(unpaired_actual), strict=False))
    return pairs


def _merge_time_ranges(intervals: list[dict[str, Any]]) -> list[tuple[float, float]]:
    ranges = [
        (_interval_start(interval), _interval_end(interval))
        for interval in intervals
        if _interval_end(interval) > _interval_start(interval)
    ]
    if not ranges:
        return []
    ranges.sort()
    merged = [ranges[0]]
    for start, end in ranges[1:]:
        previous_start, previous_end = merged[-1]
        if start <= previous_end:
            merged[-1] = (previous_start, max(previous_end, end))
        else:
            merged.append((start, end))
    return merged


def _uncovered_duration_seconds(
    primary_intervals: list[dict[str, Any]],
    covering_intervals: list[dict[str, Any]],
) -> float:
    covering_ranges = _merge_time_ranges(covering_intervals)
    uncovered = 0.0
    for start, end in _merge_time_ranges(primary_intervals):
        cursor = start
        for cover_start, cover_end in covering_ranges:
            if cover_end <= cursor:
                continue
            if cover_start >= end:
                break
            if cover_start > cursor:
                uncovered += cover_start - cursor
            cursor = max(cursor, cover_end)
            if cursor >= end:
                break
        if cursor < end:
            uncovered += end - cursor
    return uncovered


def _interval_label(interval: dict[str, Any]) -> str:
    labels = interval.get("labels")
    if isinstance(labels, list) and labels:
        return ", ".join(str(label) for label in labels if str(label)) or "PII"
    return "PII"


def _duration_bucket(duration_seconds: Any) -> tuple[str, str]:
    if duration_seconds is None:
        return "unknown", "Unknown duration"
    duration = _safe_float(duration_seconds)
    if duration is None:
        return "unknown", "Unknown duration"
    if duration < 30:
        return "lt_30s", "< 30s"
    if duration < 60:
        return "30_60s", "30s-60s"
    if duration < 180:
        return "60_180s", "1m-3m"
    return "gte_180s", ">= 3m"


def _as_aware_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


def _report_timezone() -> ZoneInfo:
    timezone_name = (get_settings().activity_report_timezone or "UTC").strip()
    try:
        return ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise ServiceError(f"Invalid ACTIVITY_REPORT_TIMEZONE: {timezone_name}", status_code=500) from exc


def _local_day_start_utc(day: date, report_timezone: ZoneInfo) -> datetime:
    return datetime.combine(day, datetime.min.time(), tzinfo=report_timezone).astimezone(timezone.utc)


def _local_day_end_utc(day: date, report_timezone: ZoneInfo) -> datetime:
    return datetime.combine(day, datetime.max.time(), tzinfo=report_timezone).astimezone(timezone.utc)


def _sqlite_timezone_modifier(report_timezone: ZoneInfo, reference_date: date) -> str:
    reference_time = datetime.combine(reference_date, datetime.min.time(), tzinfo=report_timezone)
    offset = reference_time.utcoffset() or timedelta(0)
    total_minutes = int(offset.total_seconds() // 60)
    sign = "+" if total_minutes >= 0 else "-"
    total_minutes = abs(total_minutes)
    hours, minutes = divmod(total_minutes, 60)
    return f"{sign}{hours:02d}:{minutes:02d}"


def _report_date_expression(timestamp_column: Any, dialect_name: str, report_timezone: ZoneInfo, reference_date: date):
    if dialect_name.startswith("postgres"):
        return func.date(func.timezone(report_timezone.key, timestamp_column))
    return func.date(timestamp_column, _sqlite_timezone_modifier(report_timezone, reference_date))


def _report_hour_expression(timestamp_column: Any, dialect_name: str, report_timezone: ZoneInfo, reference_date: date):
    if dialect_name.startswith("postgres"):
        return cast(extract("hour", func.timezone(report_timezone.key, timestamp_column)), Integer)
    return cast(func.strftime("%H", timestamp_column, _sqlite_timezone_modifier(report_timezone, reference_date)), Integer)


def _minutes_between(start: datetime | None, end: datetime | None) -> float | None:
    start_utc = _as_aware_utc(start)
    end_utc = _as_aware_utc(end)
    if not start_utc or not end_utc or end_utc < start_utc:
        return None
    return round((end_utc - start_utc).total_seconds() / 60, 1)


def _datetime_in_window(value: datetime, start: datetime | None, end: datetime | None) -> bool:
    if start and value < start:
        return False
    if end and value > end:
        return False
    return True


def _new_model_accumulator(
    *,
    source_key: str,
    source_label: str,
    group_key: str,
    group_label: str,
) -> dict[str, Any]:
    return {
        "source_key": source_key,
        "source_label": source_label,
        "group_key": group_key,
        "group_label": group_label,
        "task_ids": set(),
        "word_errors": 0,
        "reference_words": 0,
        "character_errors": 0,
        "reference_characters": 0,
        "wer_values": [],
        "cer_values": [],
    }


def _add_model_error(
    accumulator: dict[str, Any],
    *,
    task_id: str,
    word_errors: int,
    reference_words: int,
    character_errors: int,
    reference_characters: int,
    wer: float | None,
    cer: float | None,
) -> None:
    accumulator["task_ids"].add(task_id)
    accumulator["word_errors"] += word_errors
    accumulator["reference_words"] += reference_words
    accumulator["character_errors"] += character_errors
    accumulator["reference_characters"] += reference_characters
    if wer is not None:
        accumulator["wer_values"].append(wer)
    if cer is not None:
        accumulator["cer_values"].append(cer)


def _model_benchmark_metric(rank: int, accumulator: dict[str, Any]) -> ModelBenchmarkMetric:
    average_wer = _mean_rate(accumulator["wer_values"])
    average_cer = _mean_rate(accumulator["cer_values"])
    return ModelBenchmarkMetric(
        rank=rank,
        source_key=accumulator["source_key"],
        source_label=accumulator["source_label"],
        group_key=accumulator["group_key"],
        group_label=accumulator["group_label"],
        tasks_scored=len(accumulator["task_ids"]),
        word_errors=accumulator["word_errors"],
        reference_words=accumulator["reference_words"],
        character_errors=accumulator["character_errors"],
        reference_characters=accumulator["reference_characters"],
        average_wer=average_wer,
        average_cer=average_cer,
        word_accuracy=round(1 - average_wer, 4) if average_wer is not None else None,
        character_accuracy=round(1 - average_cer, 4) if average_cer is not None else None,
    )


def _rank_model_accumulators(accumulators: list[dict[str, Any]]) -> list[ModelBenchmarkMetric]:
    def sort_rate(value: float | None) -> float:
        return value if value is not None else float("inf")

    ranked = sorted(
        accumulators,
        key=lambda item: (
            sort_rate(_mean_rate(item["wer_values"])),
            sort_rate(_mean_rate(item["cer_values"])),
            item["source_label"].lower(),
        ),
    )
    return [_model_benchmark_metric(index, item) for index, item in enumerate(ranked, start=1)]


def _rank_grouped_model_accumulators(accumulators: list[dict[str, Any]]) -> list[ModelBenchmarkMetric]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in accumulators:
        grouped[item["group_key"]].append(item)

    ranked: list[ModelBenchmarkMetric] = []
    for group_items in grouped.values():
        ranked.extend(_rank_model_accumulators(group_items))
    return sorted(ranked, key=lambda item: (item.group_label, item.rank, item.source_label.lower()))


class MetricsService:
    def __init__(self, db: Session):
        self.db = db

    def record_activity_heartbeat(
        self,
        *,
        payload: ActivityHeartbeatRequest,
        actor: User,
        organization_id: str,
    ) -> ActivityHeartbeatResponse:
        started_at = _as_aware_utc(payload.started_at)
        ended_at = _as_aware_utc(payload.ended_at)
        if not started_at or not ended_at or ended_at <= started_at:
            raise ServiceError("Heartbeat timestamps are invalid", status_code=422)

        active_seconds = max(0, min(payload.active_seconds, MAX_HEARTBEAT_SECONDS))
        idle_seconds = max(0, min(payload.idle_seconds, MAX_HEARTBEAT_SECONDS))
        reported_seconds = active_seconds + idle_seconds
        if reported_seconds <= 0:
            return ActivityHeartbeatResponse(recorded=False)

        started_at = max(started_at, ended_at - timedelta(seconds=MAX_HEARTBEAT_SECONDS))
        allowed_seconds = round((ended_at - started_at).total_seconds())
        if not allowed_seconds:
            return ActivityHeartbeatResponse(recorded=False)
        if reported_seconds > allowed_seconds:
            active_ratio = active_seconds / reported_seconds if reported_seconds else 0
            active_seconds = int(round(allowed_seconds * active_ratio))
            idle_seconds = allowed_seconds - active_seconds

        task_id = payload.task_id
        if task_id:
            task = self.db.get(AnnotationTask, task_id, options=[
                load_only(AnnotationTask.organization_id, AnnotationTask.assignee_id),
            ])
            if not task or task.organization_id != organization_id:
                raise ServiceError("Task not found in selected organization", status_code=404)
            if actor.role != RoleEnum.ADMIN and task.assignee_id != actor.id:
                raise ServiceError("Cannot track time against a task assigned to another user", status_code=403)

        # Keep each stored interval within one reporting hour, including local midnight.
        # New clients send separate active and idle intervals. For legacy mixed
        # heartbeats we only know totals, so distribute them proportionally.
        local_start = started_at.astimezone(_report_timezone())
        boundary = started_at + timedelta(
            minutes=60 - local_start.minute, seconds=-local_start.second, microseconds=-local_start.microsecond
        )
        intervals = [(started_at, ended_at, active_seconds, idle_seconds)]
        if boundary < ended_at:
            fraction = (boundary - started_at) / (ended_at - started_at)
            first_total = round((active_seconds + idle_seconds) * fraction)
            first_active = round(active_seconds * fraction)
            first_idle = first_total - first_active
            intervals = [
                (started_at, boundary, first_active, first_idle),
                (boundary, ended_at, active_seconds - first_active, idle_seconds - first_idle),
            ]

        # A timeout may happen after commit. Deduplicate concurrent retries atomically
        # using the existing primary key, even when different workers receive them.
        rows = []
        for start, end, active, idle in intervals:
            if not active and not idle:
                continue
            interval_key = f"activity:{actor.id}:{start.isoformat()}:{end.isoformat()}"
            rows.append({
                "id": str(uuid.uuid5(uuid.NAMESPACE_URL, interval_key)),
                "organization_id": organization_id,
                "user_id": actor.id,
                "task_id": task_id,
                "route": payload.route,
                "active_seconds": active,
                "idle_seconds": idle,
                "event_count": 0 if rows else payload.event_count,
                "started_at": start,
                "ended_at": end,
            })
        insert = sqlite_insert if self.db.get_bind().dialect.name == "sqlite" else postgres_insert
        self.db.execute(insert(UserActivityEntry).values(rows).on_conflict_do_nothing(index_elements=["id"]))
        if active_seconds > 0:
            last_active = min(ended_at, datetime.now(timezone.utc))
            self.db.execute(
                update(User)
                .where(User.id == actor.id, User.active_session_id == actor.active_session_id)
                .where(or_(User.last_activity_at.is_(None), User.last_activity_at < last_active))
                .values(last_activity_at=last_active)
                .execution_options(synchronize_session=False)
            )
        self.db.commit()
        return ActivityHeartbeatResponse(recorded=True)

    def get_people_activity(
        self,
        *,
        user_ids: list[str] | None,
        date_from: date | None,
        date_to: date | None,
    ) -> PeopleActivityResponse:
        report_timezone = _report_timezone()
        today = datetime.now(report_timezone).date()
        resolved_date_to = date_to or today
        resolved_date_from = date_from or (resolved_date_to - timedelta(days=6))
        if resolved_date_from > resolved_date_to:
            raise ServiceError("From date must be on or before to date", status_code=422)

        users = self._people_activity_users(user_ids)
        period_start = _local_day_start_utc(resolved_date_from, report_timezone)
        period_end = _local_day_end_utc(resolved_date_to, report_timezone)

        report_dates = [
            resolved_date_from + timedelta(days=offset)
            for offset in range((resolved_date_to - resolved_date_from).days + 1)
        ]

        def daily_summary(activity_date: date, stats_rows: Iterable[dict[str, Any]]) -> PeopleActivityDaily:
            return PeopleActivityDaily(
                date=activity_date,
                **self._people_activity_summary(self._sum_people_activity_stats(stats_rows)).model_dump(),
            )

        dialect_name = self.db.get_bind().dialect.name
        metrics = self._group_people_activity(
            [user.id for user in users],
            period_start,
            period_end,
            lambda timestamp: _report_date_expression(
                timestamp, dialect_name, report_timezone, resolved_date_from,
            ),
        )
        grouped = {
            (user_id, organization_id, _as_date(bucket)): stats
            for (user_id, organization_id, bucket), stats in metrics.items()
        }
        organization_ids = {organization_id for _, organization_id, _ in grouped}
        organizations = {}
        if organization_ids:
            organizations = {
                organization.id: organization
                for organization in self.db.scalars(
                    select(Organization).where(Organization.id.in_(organization_ids))
                )
            }

        team_daily = [
            daily_summary(
                report_date,
                [stats for (*_, row_date), stats in grouped.items() if row_date == report_date],
            )
            for report_date in report_dates
        ]
        team_overall = self._people_activity_summary(self._sum_people_activity_stats(grouped.values()))

        items: list[PeopleActivityUser] = []
        for user in users:
            organization_rows: list[PeopleActivityOrganization] = []
            user_stats = [
                stats for (row_user_id, _, _), stats in grouped.items() if row_user_id == user.id
            ]
            user_daily = [
                daily_summary(
                    report_date,
                    [
                        stats
                        for (row_user_id, _, row_date), stats in grouped.items()
                        if row_user_id == user.id and row_date == report_date
                    ],
                )
                for report_date in report_dates
            ]
            user_organization_ids = {
                organization_id
                for (row_user_id, organization_id, _), stats in grouped.items()
                if row_user_id == user.id
            }
            for organization_id in user_organization_ids:
                organization = organizations.get(organization_id)
                if not organization:
                    continue
                organization_stats = self._sum_people_activity_stats(
                    [
                        stats
                        for (row_user_id, row_organization_id, _), stats in grouped.items()
                        if row_user_id == user.id and row_organization_id == organization_id
                    ]
                )
                organization_rows.append(
                    PeopleActivityOrganization(
                        organization_id=organization.id,
                        organization_name=organization.name,
                        organization_slug=organization.slug,
                        **self._people_activity_summary(organization_stats).model_dump(),
                    )
                )
            organization_rows.sort(key=lambda row: row.organization_name.lower())

            items.append(
                PeopleActivityUser(
                    user_id=user.id,
                    user_name=user.full_name,
                    user_email=user.email,
                    role=user.role.value,
                    is_active=user.is_active,
                    overall=self._people_activity_summary(self._sum_people_activity_stats(user_stats)),
                    daily=user_daily,
                    organizations=organization_rows,
                )
            )

        return PeopleActivityResponse(
            generated_at=datetime.now(timezone.utc),
            timezone=report_timezone.key,
            date_from=resolved_date_from,
            date_to=resolved_date_to,
            overall=team_overall,
            daily=team_daily,
            items=items,
        )

    def get_people_activity_hourly(
        self,
        *,
        user_ids: list[str] | None,
        report_date: date,
    ) -> PeopleActivityHourlyResponse:
        report_timezone = _report_timezone()
        dialect_name = self.db.get_bind().dialect.name
        users = self._people_activity_users(user_ids)
        grouped = self._group_people_activity(
            [user.id for user in users],
            _local_day_start_utc(report_date, report_timezone),
            _local_day_end_utc(report_date, report_timezone),
            lambda timestamp: _report_hour_expression(timestamp, dialect_name, report_timezone, report_date),
        )
        team_hours = defaultdict(list)
        user_hours = defaultdict(list)
        for (user_id, _, hour), stats in grouped.items():
            team_hours[hour].append(stats)
            user_hours[user_id, hour].append(stats)

        def hourly_summary(hour: int, stats_rows: list[dict[str, Any]]) -> PeopleActivityHour:
            return PeopleActivityHour(
                hour=hour,
                **self._people_activity_summary(self._sum_people_activity_stats(stats_rows)).model_dump(),
            )

        return PeopleActivityHourlyResponse(
            date=report_date,
            timezone=report_timezone.key,
            hourly=[hourly_summary(hour, team_hours[hour]) for hour in range(24)],
            items=[
                PeopleActivityHourlyUser(
                    user_id=user.id,
                    hourly=[hourly_summary(hour, user_hours[user.id, hour]) for hour in range(24)],
                )
                for user in users
            ],
        )

    def _people_activity_users(self, user_ids: list[str] | None) -> list[User]:
        requested_user_ids = list(dict.fromkeys(user_ids or []))
        user_query = select(User).order_by(User.full_name.asc(), User.email.asc())
        if requested_user_ids:
            user_query = user_query.where(User.id.in_(requested_user_ids))
        else:
            user_query = user_query.where(User.is_active.is_(True))
        users = list(self.db.execute(user_query).scalars().all())
        found_ids = {user.id for user in users}
        missing_ids = [user_id for user_id in requested_user_ids if user_id not in found_ids]
        if missing_ids:
            raise ServiceError(f"User not found: {missing_ids[0]}", status_code=404)
        return users

    def _group_people_activity(
        self,
        selected_user_ids: list[str],
        period_start: datetime,
        period_end: datetime,
        bucket_expression: Callable[[Any], Any],
    ) -> dict[tuple[str, str, Any], dict[str, Any]]:
        grouped: dict[tuple[str, str, Any], dict[str, Any]] = {}
        if not selected_user_ids:
            return grouped

        # Attribute each heartbeat to its start, as in the daily report.
        activity_bucket = bucket_expression(UserActivityEntry.started_at)
        activity_rows = self.db.execute(
            select(
                UserActivityEntry.user_id,
                UserActivityEntry.organization_id,
                activity_bucket.label("bucket"),
                func.coalesce(func.sum(UserActivityEntry.active_seconds), 0).label("active_seconds"),
                func.coalesce(func.sum(UserActivityEntry.idle_seconds), 0).label("idle_seconds"),
                func.coalesce(
                    func.sum(
                        case(
                            (UserActivityEntry.task_id.is_not(None), UserActivityEntry.active_seconds),
                            else_=0,
                        )
                    ),
                    0,
                ).label("task_active_seconds"),
                func.max(case(
                    (UserActivityEntry.active_seconds > 0, UserActivityEntry.ended_at),
                )).label("last_activity_at"),
            )
            .where(UserActivityEntry.user_id.in_(selected_user_ids))
            .where(UserActivityEntry.started_at >= period_start)
            .where(UserActivityEntry.started_at <= period_end)
            .group_by(UserActivityEntry.user_id, UserActivityEntry.organization_id, activity_bucket)
        ).all()

        terminal_statuses = [
            TaskStatusEnum.COMPLETED,
            TaskStatusEnum.NEEDS_REVIEW,
            TaskStatusEnum.REVIEWED,
            TaskStatusEnum.APPROVED,
        ]
        first_completion = (
            select(
                TaskStatusHistory.changed_by_id.label("user_id"),
                TaskStatusHistory.task_id.label("task_id"),
                func.min(TaskStatusHistory.changed_at).label("first_completed_at"),
            )
            .where(TaskStatusHistory.changed_by_id.in_(selected_user_ids))
            .where(TaskStatusHistory.new_status.in_(terminal_statuses))
            .where(TaskStatusHistory.changed_at >= period_start)
            .where(TaskStatusHistory.changed_at <= period_end)
            .group_by(TaskStatusHistory.changed_by_id, TaskStatusHistory.task_id)
            .subquery()
        )
        # A review or resubmission during this period cannot move an earlier completion into it.
        earlier_completion = aliased(TaskStatusHistory)
        completed_before_period = (
            select(earlier_completion.task_id)
            .where(
                earlier_completion.task_id == first_completion.c.task_id,
                earlier_completion.changed_by_id == first_completion.c.user_id,
                earlier_completion.new_status.in_(terminal_statuses),
                earlier_completion.changed_at < period_start,
            )
            .exists()
        )
        completion_bucket = bucket_expression(first_completion.c.first_completed_at)
        completion_rows = self.db.execute(
            select(
                first_completion.c.user_id,
                AnnotationTask.organization_id,
                completion_bucket.label("bucket"),
                func.count().label("completed_segments"),
            )
            .join(AnnotationTask, AnnotationTask.id == first_completion.c.task_id)
            .where(~completed_before_period)
            .group_by(first_completion.c.user_id, AnnotationTask.organization_id, completion_bucket)
        ).all()

        for row in activity_rows:
            stats = grouped.setdefault(
                (row.user_id, row.organization_id, row.bucket),
                self._new_people_activity_stats(),
            )
            stats["active_seconds"] += int(row.active_seconds or 0)
            stats["task_active_seconds"] += int(row.task_active_seconds or 0)
            stats["idle_seconds"] += int(row.idle_seconds or 0)
            stats["last_activity_at"] = _as_aware_utc(row.last_activity_at)
        for row in completion_rows:
            stats = grouped.setdefault(
                (row.user_id, row.organization_id, row.bucket),
                self._new_people_activity_stats(),
            )
            stats["completed_segments"] += int(row.completed_segments or 0)

        return grouped

    @staticmethod
    def _new_people_activity_stats() -> dict[str, Any]:
        return {
            "active_seconds": 0,
            "task_active_seconds": 0,
            "idle_seconds": 0,
            "completed_segments": 0,
            "last_activity_at": None,
        }

    def _sum_people_activity_stats(self, stats_rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
        total = self._new_people_activity_stats()
        for stats in stats_rows:
            total["active_seconds"] += int(stats.get("active_seconds") or 0)
            total["task_active_seconds"] += int(stats.get("task_active_seconds") or 0)
            total["idle_seconds"] += int(stats.get("idle_seconds") or 0)
            total["completed_segments"] += int(stats.get("completed_segments") or 0)
            last_activity_at = _as_aware_utc(stats.get("last_activity_at"))
            if last_activity_at and (
                not total["last_activity_at"] or last_activity_at > total["last_activity_at"]
            ):
                total["last_activity_at"] = last_activity_at
        return total

    @staticmethod
    def _people_activity_summary(stats: dict[str, Any]) -> PeopleActivitySummary:
        active_seconds = int(stats.get("active_seconds") or 0)
        task_active_seconds = int(stats.get("task_active_seconds") or 0)
        idle_seconds = int(stats.get("idle_seconds") or 0)
        completed_segments = int(stats.get("completed_segments") or 0)
        return PeopleActivitySummary(
            active_seconds=active_seconds,
            task_active_seconds=task_active_seconds,
            idle_seconds=idle_seconds,
            total_tracked_seconds=active_seconds + idle_seconds,
            completed_segments=completed_segments,
            average_active_seconds_per_segment=round(task_active_seconds / completed_segments, 1)
            if task_active_seconds and completed_segments
            else None,
            efficiency_segments_per_active_hour=round(
                completed_segments / (task_active_seconds / 3600), 2
            )
            if task_active_seconds and completed_segments
            else None,
            focus_rate=round(task_active_seconds / active_seconds, 4) if active_seconds else None,
            last_activity_at=_as_aware_utc(stats.get("last_activity_at")),
        )

    def get_admin_metrics(
        self,
        *,
        status: TaskStatusEnum | None,
        assignee_id: str | None,
        upload_job_id: str | None,
        language: str | None,
        date_from: date | None,
        date_to: date | None,
        organization_id: str,
    ) -> AdminMetricsResponse:
        filters = self._build_filters(
            status=status,
            assignee_id=assignee_id,
            upload_job_id=upload_job_id,
            language=language,
            date_from=date_from,
            date_to=date_to,
            organization_id=organization_id,
        )
        tasks = self._load_tasks(filters)
        variants_by_task: dict[str, list[Any]] = defaultdict(list)
        variant_rows = self.db.execute(
            select(
                TaskTranscriptVariant.task_id,
                TaskTranscriptVariant.source_key,
                TaskTranscriptVariant.source_label,
                TaskTranscriptVariant.transcript_text,
            )
            .join(AnnotationTask, AnnotationTask.id == TaskTranscriptVariant.task_id)
            .where(and_(
                *filters,
                AnnotationTask.final_transcript.is_not(None),
                func.length(func.trim(AnnotationTask.final_transcript)) > 0,
            ))
        )
        for variant in variant_rows:
            variants_by_task[variant.task_id].append(variant)
        comparison_tasks = [task for task in tasks if task.id in variants_by_task]
        status_counts = Counter(task.status.value for task in tasks)

        model_accumulators: dict[str, dict[str, Any]] = {}
        language_model_accumulators: dict[tuple[str, str], dict[str, Any]] = {}
        duration_model_accumulators: dict[tuple[str, str], dict[str, Any]] = {}
        task_metrics: list[WorstTaskMetric] = []
        scored_task_ids: set[str] = set()
        scored_pairs = 0
        total_word_errors = 0
        total_reference_words = 0
        total_character_errors = 0
        total_reference_characters = 0
        pair_wer_values: list[float] = []
        pair_cer_values: list[float] = []

        for task in comparison_tasks:
            reference = task.final_transcript or ""
            normalized_reference = _normalize_transcript(reference)
            reference_words = normalized_reference.split()
            if not reference_words and not normalized_reference:
                continue

            source_metrics: list[TaskSourceErrorMetric] = []
            for variant in variants_by_task[task.id]:
                hypothesis = variant.transcript_text or ""
                normalized_hypothesis = _normalize_transcript(hypothesis)
                hypothesis_words = normalized_hypothesis.split()
                word_errors = _edit_distance(reference_words, hypothesis_words)
                character_errors = _edit_distance(normalized_reference, normalized_hypothesis)
                reference_word_count = len(reference_words)
                reference_character_count = len(normalized_reference)
                wer = _rounded_rate(word_errors, reference_word_count)
                cer = _rounded_rate(character_errors, reference_character_count)

                accumulator = model_accumulators.get(variant.source_key)
                if accumulator is None:
                    accumulator = model_accumulators[variant.source_key] = _new_model_accumulator(
                        source_key=variant.source_key,
                        source_label=variant.source_label,
                        group_key="all",
                        group_label="All tasks",
                    )
                _add_model_error(
                    accumulator,
                    task_id=task.id,
                    word_errors=word_errors,
                    reference_words=reference_word_count,
                    character_errors=character_errors,
                    reference_characters=reference_character_count,
                    wer=wer,
                    cer=cer,
                )

                language_key = task.language or "unknown"
                language_accumulator = language_model_accumulators.get((language_key, variant.source_key))
                if language_accumulator is None:
                    language_accumulator = language_model_accumulators[(language_key, variant.source_key)] = _new_model_accumulator(
                        source_key=variant.source_key,
                        source_label=variant.source_label,
                        group_key=language_key,
                        group_label=language_key,
                    )
                _add_model_error(
                    language_accumulator,
                    task_id=task.id,
                    word_errors=word_errors,
                    reference_words=reference_word_count,
                    character_errors=character_errors,
                    reference_characters=reference_character_count,
                    wer=wer,
                    cer=cer,
                )

                bucket_key, bucket_label = _duration_bucket(task.duration_seconds)
                duration_accumulator = duration_model_accumulators.get((bucket_key, variant.source_key))
                if duration_accumulator is None:
                    duration_accumulator = duration_model_accumulators[(bucket_key, variant.source_key)] = _new_model_accumulator(
                        source_key=variant.source_key,
                        source_label=variant.source_label,
                        group_key=bucket_key,
                        group_label=bucket_label,
                    )
                _add_model_error(
                    duration_accumulator,
                    task_id=task.id,
                    word_errors=word_errors,
                    reference_words=reference_word_count,
                    character_errors=character_errors,
                    reference_characters=reference_character_count,
                    wer=wer,
                    cer=cer,
                )

                scored_task_ids.add(task.id)
                scored_pairs += 1
                total_word_errors += word_errors
                total_reference_words += reference_word_count
                total_character_errors += character_errors
                total_reference_characters += reference_character_count
                if wer is not None:
                    pair_wer_values.append(wer)
                if cer is not None:
                    pair_cer_values.append(cer)
                source_metrics.append(
                    TaskSourceErrorMetric(
                        source_key=variant.source_key,
                        source_label=variant.source_label,
                        wer=wer,
                        cer=cer,
                        word_errors=word_errors,
                        reference_words=reference_word_count,
                        character_errors=character_errors,
                        reference_characters=reference_character_count,
                    )
                )

            if source_metrics:
                wers = [metric.wer for metric in source_metrics if metric.wer is not None]
                task_metrics.append(
                    WorstTaskMetric(
                        task_id=task.id,
                        external_id=task.external_id,
                        status=task.status,
                        language=task.language,
                        upload_job_id=task.upload_job_id,
                        assignee_name=task.assignee.full_name if task.assignee else None,
                        last_tagger_name=task.last_tagger.full_name if task.last_tagger else None,
                        max_wer=max(wers) if wers else None,
                        average_wer=round(sum(wers) / len(wers), 4) if wers else None,
                        source_metrics=sorted(source_metrics, key=lambda item: item.source_label),
                    )
                )

        pii_metrics = self._build_pii_metrics(tasks)
        masking_metrics, worst_masking_tasks, masking_interval_drilldowns = self._build_masking_metrics(tasks)
        user_metrics = self._build_user_metrics(
            tasks,
            task_filters=filters,
            restrict_activity_to_tasks=any((status, assignee_id, upload_job_id, language, date_from, date_to)),
            organization_id=organization_id,
            date_from=date_from,
            date_to=date_to,
        )
        model_metrics = [
            ModelTranscriptMetric(
                source_key=item["source_key"],
                source_label=item["source_label"],
                tasks_scored=len(item["task_ids"]),
                word_errors=item["word_errors"],
                reference_words=item["reference_words"],
                character_errors=item["character_errors"],
                reference_characters=item["reference_characters"],
                average_wer=_mean_rate(item["wer_values"]),
                average_cer=_mean_rate(item["cer_values"]),
            )
            for item in model_accumulators.values()
        ]
        model_metrics.sort(key=lambda item: item.source_label.lower())
        model_ranking = _rank_model_accumulators(list(model_accumulators.values()))
        best_model = model_ranking[0] if model_ranking else None
        model_benchmarks = ModelBenchmarkSummary(
            best_model_source_key=best_model.source_key if best_model else None,
            best_model_source_label=best_model.source_label if best_model else None,
            best_model_average_wer=best_model.average_wer if best_model else None,
            ranking=model_ranking,
            by_language=_rank_grouped_model_accumulators(list(language_model_accumulators.values())),
            by_duration_bucket=_rank_grouped_model_accumulators(list(duration_model_accumulators.values())),
        )
        task_metrics.sort(key=lambda item: item.max_wer if item.max_wer is not None else -1, reverse=True)

        return AdminMetricsResponse(
            generated_at=datetime.now(timezone.utc),
            filters=MetricsFilters(
                status=status,
                assignee_id=assignee_id,
                job_id=upload_job_id,
                language=language,
                date_from=date_from,
                date_to=date_to,
            ),
            overview=MetricsOverview(
                total_tasks=len(tasks),
                scored_tasks=len(scored_task_ids),
                scored_pairs=scored_pairs,
                average_wer=_mean_rate(pair_wer_values),
                average_cer=_mean_rate(pair_cer_values),
                total_pii_annotations=pii_metrics.total_annotations,
                low_confidence_annotations=pii_metrics.low_confidence_annotations,
                overlap_warnings=pii_metrics.overlap_warnings,
            ),
            status_counts=dict(status_counts),
            model_metrics=model_metrics,
            model_benchmarks=model_benchmarks,
            pii_metrics=pii_metrics,
            masking_metrics=masking_metrics,
            tagger_metrics=[
                TaggerMetric(
                    user_id=user.user_id, user_name=user.user_name, user_email=user.user_email,
                    tasks_touched=user.tasks_touched, completed_tasks=user.completed_tasks,
                    reviewed_tasks=user.reviewed_tasks, approved_tasks=user.approved_tasks,
                    pii_annotations=user.pii_annotations,
                )
                for user in user_metrics if user.tasks_touched
            ],
            user_metrics=user_metrics,
            worst_tasks=task_metrics[:25],
            worst_masking_tasks=worst_masking_tasks[:25],
            masking_interval_drilldowns=masking_interval_drilldowns[:50],
        )

    def _load_tasks(self, filters: list[Any]) -> list[_MetricsTask]:
        assignee = aliased(User)
        tagger = aliased(User)
        array_columns = [
            AnnotationTask.pii_annotations,
            AnnotationTask.masked_audio_intervals,
            AnnotationTask.masked_audio_reference_intervals,
            AnnotationTask.masked_audio_alignment_intervals,
        ]
        # Empty arrays need no JSON decoding. All consumers already treat NULL
        # and [] alike; populated historical data is always retained.
        arrays = [case((func.json_array_length(column) > 0, column), else_=None).label(column.key)
                  for column in array_columns]
        stmt = (
            select(
                AnnotationTask.id, AnnotationTask.external_id, AnnotationTask.upload_job_id,
                AnnotationTask.final_transcript, AnnotationTask.status, AnnotationTask.language,
                AnnotationTask.duration_seconds, AnnotationTask.masked_audio_location,
                AnnotationTask.assignee_id, AnnotationTask.last_tagger_id, AnnotationTask.updated_at,
                *arrays,
                assignee.full_name.label("assignee_name"), assignee.email.label("assignee_email"),
                tagger.full_name.label("tagger_name"), tagger.email.label("tagger_email"),
            )
            .outerjoin(assignee, assignee.id == AnnotationTask.assignee_id)
            .outerjoin(tagger, tagger.id == AnnotationTask.last_tagger_id)
            .where(and_(*filters))
            .order_by(AnnotationTask.updated_at.desc())
        )
        people: dict[str, _MetricsPerson] = {}
        tasks = []
        for row in self.db.execute(stmt):
            values = dict(row._mapping)
            for prefix, id_field, result_field in [
                ("assignee", "assignee_id", "assignee"), ("tagger", "last_tagger_id", "last_tagger"),
            ]:
                name, email = values.pop(prefix + "_name"), values.pop(prefix + "_email")
                user_id = values[id_field]
                if user_id and name is not None:
                    if user_id not in people:
                        people[user_id] = _MetricsPerson(user_id, name, email)
                    values[result_field] = people[user_id]
                else:
                    values[result_field] = None
            tasks.append(_MetricsTask(**values))
        return tasks

    def _build_filters(
        self,
        *,
        status: TaskStatusEnum | None,
        assignee_id: str | None,
        upload_job_id: str | None,
        language: str | None,
        date_from: date | None,
        date_to: date | None,
        organization_id: str | None,
    ) -> list[Any]:
        filters: list[Any] = []
        if organization_id:
            filters.append(AnnotationTask.organization_id == organization_id)
        if status:
            filters.append(AnnotationTask.status == status)
        if assignee_id:
            if assignee_id == "unassigned":
                filters.append(AnnotationTask.assignee_id.is_(None))
            else:
                filters.append(AnnotationTask.assignee_id == assignee_id)
        if upload_job_id:
            filters.append(AnnotationTask.upload_job_id == upload_job_id)
        if language:
            filters.append(AnnotationTask.language == language)
        if date_from:
            filters.append(AnnotationTask.updated_at >= _local_day_start_utc(date_from, _report_timezone()))
        if date_to:
            filters.append(AnnotationTask.updated_at <= _local_day_end_utc(date_to, _report_timezone()))
        return filters

    def _build_pii_metrics(self, tasks: list[_MetricsTask]) -> PIIMetrics:
        by_label: Counter[str] = Counter()
        by_source: Counter[str] = Counter()
        total = 0
        low_confidence = 0
        overlaps = 0

        for task in tasks:
            annotations = task.pii_annotations or []
            total += len(annotations)
            overlaps += _overlap_pair_count(annotations)
            for annotation in annotations:
                by_label[str(annotation.get("label") or "OTHER")] += 1
                by_source[str(annotation.get("source") or "manual")] += 1
                confidence = _safe_float(annotation.get("confidence"))
                if confidence is not None and confidence < LOW_CONFIDENCE_THRESHOLD:
                    low_confidence += 1

        return PIIMetrics(
            total_annotations=total,
            average_annotations_per_task=round(total / len(tasks), 2) if tasks else 0,
            low_confidence_annotations=low_confidence,
            overlap_warnings=overlaps,
            by_label=dict(sorted(by_label.items())),
            by_source=dict(sorted(by_source.items())),
        )

    def _build_masking_metrics(
        self,
        tasks: list[_MetricsTask],
    ) -> tuple[MaskingMetrics, list[MaskingTaskMetric], list[MaskingIntervalMetric]]:
        masked_tasks = 0
        scored_masked_tasks = 0
        unscored_masked_tasks = 0
        scored_intervals = 0
        onset_error_total_ms = 0.0
        offset_error_total_ms = 0.0
        leaked_total_ms = 0
        over_masked_total_ms = 0
        alignment_adjusted_tasks = 0
        alignment_adjusted_intervals = 0
        alignment_onset_total_ms = 0.0
        alignment_offset_total_ms = 0.0
        alignment_trimmed_total_ms = 0
        alignment_expanded_total_ms = 0
        task_metrics: list[MaskingTaskMetric] = []
        interval_metrics: list[MaskingIntervalMetric] = []

        for task in tasks:
            actual_intervals = task.masked_audio_intervals or []
            reference_intervals = task.masked_audio_reference_intervals or []
            alignment_intervals = task.masked_audio_alignment_intervals or []
            if not task.masked_audio_location and not actual_intervals:
                continue

            masked_tasks += 1
            pairs = _pair_mask_intervals(reference_intervals, actual_intervals) if reference_intervals and actual_intervals else []
            if not pairs:
                unscored_masked_tasks += 1
                continue

            scored_masked_tasks += 1
            scored_intervals += len(pairs)
            task_onset_total_ms = 0.0
            task_offset_total_ms = 0.0
            task_alignment_adjustment_ms = 0
            task_alignment_trimmed_ms = 0
            task_alignment_expanded_ms = 0
            alignment_pairs = (
                _pair_mask_intervals(reference_intervals, alignment_intervals)
                if reference_intervals and alignment_intervals
                else []
            )
            alignment_by_reference_identity = {id(reference): alignment for reference, alignment in alignment_pairs}
            alignment_by_id = {_interval_id(alignment): alignment for _, alignment in alignment_pairs if _interval_id(alignment)}
            alignment_by_reference_id = {
                _interval_id(reference): alignment
                for reference, alignment in alignment_pairs
                if _interval_id(reference)
            }
            for reference, actual in pairs:
                onset_error_ms = abs(_interval_start(actual) - _interval_start(reference)) * 1000
                offset_error_ms = abs(_interval_end(actual) - _interval_end(reference)) * 1000
                onset_error_total_ms += onset_error_ms
                offset_error_total_ms += offset_error_ms
                task_onset_total_ms += onset_error_ms
                task_offset_total_ms += offset_error_ms

                alignment = (
                    alignment_by_reference_id.get(_interval_id(reference))
                    or alignment_by_id.get(_interval_id(actual))
                    or alignment_by_reference_identity.get(id(reference))
                )
                alignment_onset_delta_ms = None
                alignment_offset_delta_ms = None
                interval_alignment_trimmed_ms = 0
                interval_alignment_expanded_ms = 0
                if alignment:
                    alignment_onset_delta_ms = int(round((_interval_start(reference) - _interval_start(alignment)) * 1000))
                    alignment_offset_delta_ms = int(round((_interval_end(reference) - _interval_end(alignment)) * 1000))
                    interval_alignment_trimmed_ms = int(round(_uncovered_duration_seconds([alignment], [reference]) * 1000))
                    interval_alignment_expanded_ms = int(round(_uncovered_duration_seconds([reference], [alignment]) * 1000))
                    interval_adjustment_ms = abs(alignment_onset_delta_ms) + abs(alignment_offset_delta_ms)
                    if interval_adjustment_ms or interval_alignment_trimmed_ms or interval_alignment_expanded_ms:
                        alignment_adjusted_intervals += 1
                        alignment_onset_total_ms += abs(alignment_onset_delta_ms)
                        alignment_offset_total_ms += abs(alignment_offset_delta_ms)
                        task_alignment_adjustment_ms += interval_adjustment_ms
                        task_alignment_trimmed_ms += interval_alignment_trimmed_ms
                        task_alignment_expanded_ms += interval_alignment_expanded_ms

                interval_leaked_ms = int(round(_uncovered_duration_seconds([reference], [actual]) * 1000))
                interval_over_masked_ms = int(round(_uncovered_duration_seconds([actual], [reference]) * 1000))
                interval_metrics.append(
                    MaskingIntervalMetric(
                        task_id=task.id,
                        external_id=task.external_id,
                        status=task.status,
                        language=task.language,
                        upload_job_id=task.upload_job_id,
                        interval_id=_interval_id(reference) or _interval_id(actual),
                        label=_interval_label(reference),
                        text=str(reference.get("text") or actual.get("text") or ""),
                        accepted_start_seconds=round(_interval_start(reference), 3),
                        accepted_end_seconds=round(_interval_end(reference), 3),
                        actual_start_seconds=round(_interval_start(actual), 3),
                        actual_end_seconds=round(_interval_end(actual), 3),
                        alignment_start_seconds=round(_interval_start(alignment), 3) if alignment else None,
                        alignment_end_seconds=round(_interval_end(alignment), 3) if alignment else None,
                        leaked_audio_duration_ms=interval_leaked_ms,
                        over_masked_duration_ms=interval_over_masked_ms,
                        alignment_onset_delta_ms=alignment_onset_delta_ms,
                        alignment_offset_delta_ms=alignment_offset_delta_ms,
                        alignment_trimmed_duration_ms=interval_alignment_trimmed_ms,
                        alignment_expanded_duration_ms=interval_alignment_expanded_ms,
                        risk_duration_ms=interval_leaked_ms + interval_over_masked_ms,
                    )
                )

            leaked_ms = int(round(_uncovered_duration_seconds(reference_intervals, actual_intervals) * 1000))
            over_masked_ms = int(round(_uncovered_duration_seconds(actual_intervals, reference_intervals) * 1000))
            leaked_total_ms += leaked_ms
            over_masked_total_ms += over_masked_ms
            alignment_trimmed_total_ms += task_alignment_trimmed_ms
            alignment_expanded_total_ms += task_alignment_expanded_ms
            if task_alignment_adjustment_ms or task_alignment_trimmed_ms or task_alignment_expanded_ms:
                alignment_adjusted_tasks += 1
            task_metrics.append(
                MaskingTaskMetric(
                    task_id=task.id,
                    external_id=task.external_id,
                    status=task.status,
                    language=task.language,
                    upload_job_id=task.upload_job_id,
                    assignee_name=task.assignee.full_name if task.assignee else None,
                    last_tagger_name=task.last_tagger.full_name if task.last_tagger else None,
                    onset_error_ms=int(round(task_onset_total_ms / len(pairs))) if pairs else None,
                    offset_error_ms=int(round(task_offset_total_ms / len(pairs))) if pairs else None,
                    leaked_audio_duration_ms=leaked_ms,
                    over_masked_duration_ms=over_masked_ms,
                    risk_duration_ms=leaked_ms + over_masked_ms,
                    scored_intervals=len(pairs),
                    alignment_adjustment_ms=task_alignment_adjustment_ms,
                    alignment_trimmed_duration_ms=task_alignment_trimmed_ms,
                    alignment_expanded_duration_ms=task_alignment_expanded_ms,
                )
            )

        task_metrics.sort(
            key=lambda item: (
                item.risk_duration_ms,
                item.alignment_adjustment_ms + item.alignment_trimmed_duration_ms + item.alignment_expanded_duration_ms,
            ),
            reverse=True,
        )
        interval_metrics.sort(
            key=lambda item: (
                item.risk_duration_ms,
                item.alignment_trimmed_duration_ms + item.alignment_expanded_duration_ms,
            ),
            reverse=True,
        )
        return (
            MaskingMetrics(
                masked_tasks=masked_tasks,
                scored_masked_tasks=scored_masked_tasks,
                scored_intervals=scored_intervals,
                average_onset_error_ms=int(round(onset_error_total_ms / scored_intervals))
                if scored_intervals
                else None,
                average_offset_error_ms=int(round(offset_error_total_ms / scored_intervals))
                if scored_intervals
                else None,
                leaked_audio_duration_ms=leaked_total_ms,
                over_masked_duration_ms=over_masked_total_ms,
                unscored_masked_tasks=unscored_masked_tasks,
                alignment_adjusted_tasks=alignment_adjusted_tasks,
                alignment_adjusted_intervals=alignment_adjusted_intervals,
                average_alignment_onset_adjustment_ms=int(round(alignment_onset_total_ms / alignment_adjusted_intervals))
                if alignment_adjusted_intervals
                else None,
                average_alignment_offset_adjustment_ms=int(round(alignment_offset_total_ms / alignment_adjusted_intervals))
                if alignment_adjusted_intervals
                else None,
                alignment_trimmed_duration_ms=alignment_trimmed_total_ms,
                alignment_expanded_duration_ms=alignment_expanded_total_ms,
            ),
            task_metrics,
            interval_metrics,
        )

    def _build_user_metrics(
        self,
        tasks: list[_MetricsTask],
        *,
        task_filters: list[Any],
        restrict_activity_to_tasks: bool,
        organization_id: str,
        date_from: date | None,
        date_to: date | None,
    ) -> list[UserProductivityMetric]:
        # Join the indexed task scope without fetching historical annotation JSON.
        task_scope = select(AnnotationTask.id).where(and_(*task_filters))
        now = datetime.now(timezone.utc)

        assigned_task_counts: Counter[str] = Counter()
        open_assigned_task_counts: Counter[str] = Counter()
        touched_task_ids: dict[str, set[str]] = defaultdict(set)
        completed_task_ids: dict[str, set[str]] = defaultdict(set)
        reviewed_task_ids: dict[str, set[str]] = defaultdict(set)
        approved_task_ids: dict[str, set[str]] = defaultdict(set)
        completed_period_task_ids: dict[str, set[str]] = defaultdict(set)
        completed_today_task_ids: dict[str, set[str]] = defaultdict(set)
        pii_annotation_counts: Counter[str] = Counter()
        report_timezone = _report_timezone()
        period_start = _local_day_start_utc(date_from, report_timezone) if date_from else None
        period_end = _local_day_end_utc(date_to, report_timezone) if date_to else None
        today = now.astimezone(report_timezone).date()
        today_start = _local_day_start_utc(today, report_timezone)
        today_end = _local_day_end_utc(today, report_timezone)

        for task in tasks:
            if task.assignee_id:
                assigned_task_counts[task.assignee_id] += 1
                if task.status in PENDING_ANNOTATION_STATUSES:
                    open_assigned_task_counts[task.assignee_id] += 1
            if task.last_tagger_id:
                # PII is the current inventory on the latest editor's tasks.
                touched_task_ids[task.last_tagger_id].add(task.id)
                pii_annotation_counts[task.last_tagger_id] += len(task.pii_annotations or [])

        audit_logs = []
        status_history = []
        if tasks:
            audit_logs = list(
                self.db.execute(
                    select(TaskAuditLog.actor_user_id, TaskAuditLog.task_id, TaskAuditLog.created_at, TaskAuditLog.action)
                    .where(TaskAuditLog.task_id.in_(task_scope))
                    .order_by(TaskAuditLog.created_at.asc())
                ).all()
            )
            status_history = list(
                self.db.execute(
                    select(
                        TaskStatusHistory.changed_by_id, TaskStatusHistory.task_id,
                        TaskStatusHistory.new_status, TaskStatusHistory.changed_at,
                    )
                    .where(
                        TaskStatusHistory.task_id.in_(task_scope),
                        TaskStatusHistory.old_status.is_not(None),
                        TaskStatusHistory.old_status != TaskStatusHistory.new_status,
                        TaskStatusHistory.new_status != TaskStatusEnum.NOT_STARTED,
                    )
                    .order_by(TaskStatusHistory.changed_at.asc())
                ).all()
            )

        task_audit_counts: Counter[str] = Counter()
        first_activity: dict[tuple[str, str], datetime] = {}
        for log in audit_logs:
            task_audit_counts[log.actor_user_id] += 1
            if log.action in TAGGER_WORK_ACTIONS:
                touched_task_ids[log.actor_user_id].add(log.task_id)
                first_activity.setdefault((log.actor_user_id, log.task_id), _as_aware_utc(log.created_at))

        recorded_stages = {
            # Completed and Needs Review represent the same submission stage.
            TaskStatusEnum.COMPLETED: completed_task_ids,
            TaskStatusEnum.REVIEWED: reviewed_task_ids,
            TaskStatusEnum.APPROVED: approved_task_ids,
        }
        tasks_with_stage: dict[TaskStatusEnum, set[str]] = defaultdict(set)
        turnaround_minutes: dict[str, list[float]] = defaultdict(list)
        for history in status_history:
            actor_id = history.changed_by_id
            task_id = history.task_id
            touched_task_ids[actor_id].add(task_id)
            key = (actor_id, task_id)
            changed_at = _as_aware_utc(history.changed_at)
            start = first_activity.get(key)
            if start is None or changed_at < start:
                first_activity[key] = changed_at
            stage = TaskStatusEnum.COMPLETED if history.new_status in SUBMISSION_STATUSES else history.new_status
            if stage not in recorded_stages:
                continue
            tasks_with_stage[stage].add(task_id)
            actor_stage_tasks = recorded_stages[stage][actor_id]
            if task_id in actor_stage_tasks:
                continue
            actor_stage_tasks.add(task_id)
            if stage != TaskStatusEnum.COMPLETED:
                continue
            # Attribute each person's first submission of this task to its actual day.
            if _datetime_in_window(changed_at, period_start, period_end):
                completed_period_task_ids[actor_id].add(task_id)
            if today_start <= changed_at <= today_end:
                completed_today_task_ids[actor_id].add(task_id)
            if start is not None and start < changed_at:
                turnaround_minutes[actor_id].append(_minutes_between(start, changed_at))

        # Older rows can lack a stage transition. Preserve snapshot counts when
        # only the latest editor is known, without imputing a submission date.
        for task in tasks:
            stage = TaskStatusEnum.COMPLETED if task.status in SUBMISSION_STATUSES else task.status
            if task.last_tagger_id and stage in recorded_stages and task.id not in tasks_with_stage[stage]:
                recorded_stages[stage][task.last_tagger_id].add(task.id)

        # Include historical contributors even if their membership has since ended.
        active_member_ids = select(OrganizationMembership.user_id).where(
            OrganizationMembership.organization_id == organization_id,
            OrganizationMembership.is_active.is_(True),
        )
        users = list(self.db.scalars(
            select(User)
            .options(load_only(
                User.id, User.full_name, User.email, User.role, User.is_active,
                User.last_login_at, User.last_activity_at, User.active_session_started_at,
            ))
            .where(or_(
                User.id.in_(active_member_ids), User.id.in_(tuple(touched_task_ids)),
                User.id.in_(tuple(assigned_task_counts)),
            ))
            .order_by(User.full_name.asc())
        ))
        user_ids = [user.id for user in users]

        security_events = []
        if user_ids:
            organization_filter = SecurityAuditEvent.organization_id == organization_id
            if organization_id == DEFAULT_ORGANIZATION_ID:
                organization_filter = or_(organization_filter, SecurityAuditEvent.organization_id.is_(None))
            security_events = list(
                self.db.execute(
                    select(
                        SecurityAuditEvent.actor_user_id,
                        func.count().label("event_count"),
                        func.sum(case((SecurityAuditEvent.risk_level == "high", 1), else_=0)).label("high_count"),
                    )
                    .where(SecurityAuditEvent.actor_user_id.in_(user_ids))
                    .where(organization_filter)
                    .group_by(SecurityAuditEvent.actor_user_id)
                ).all()
            )
        security_event_counts: Counter[str] = Counter()
        high_risk_security_event_counts: Counter[str] = Counter()
        for event in security_events:
            if not event.actor_user_id:
                continue
            security_event_counts[event.actor_user_id] = event.event_count
            high_risk_security_event_counts[event.actor_user_id] = event.high_count

        activity_stats: dict[str, Counter[str]] = defaultdict(Counter)
        if user_ids:
            activity_filters = [
                UserActivityEntry.organization_id == organization_id,
                UserActivityEntry.user_id.in_(user_ids),
            ]
            if restrict_activity_to_tasks:
                activity_filters.append(UserActivityEntry.task_id.in_(task_scope))
            if period_start:
                activity_filters.append(UserActivityEntry.started_at >= period_start)
            if period_end:
                activity_filters.append(UserActivityEntry.started_at <= period_end)
            activity_rows = self.db.execute(
                select(
                    UserActivityEntry.user_id,
                    UserActivityEntry.task_id,
                    func.sum(UserActivityEntry.active_seconds).label("active_seconds"),
                    func.sum(UserActivityEntry.idle_seconds).label("idle_seconds"),
                )
                .where(and_(*activity_filters))
                .group_by(UserActivityEntry.user_id, UserActivityEntry.task_id)
            )
            for row in activity_rows:
                stats = activity_stats[row.user_id]
                stats["active_seconds"] += row.active_seconds
                stats["idle_seconds"] += row.idle_seconds
                if row.task_id is not None:
                    stats["task_active_seconds"] += row.active_seconds
                if row.active_seconds > 0 and row.task_id in completed_period_task_ids[row.user_id]:
                    stats["tracked_submissions"] += 1
                    stats["submission_active_seconds"] += row.active_seconds

        metrics: list[UserProductivityMetric] = []
        for user in users:
            completion_values = turnaround_minutes[user.id]
            active_session_minutes = _minutes_between(user.active_session_started_at, now)
            idle_minutes = _minutes_between(user.last_activity_at, now)
            stats = activity_stats[user.id]
            active_seconds = stats["active_seconds"]
            task_active_seconds = stats["task_active_seconds"]
            idle_seconds = stats["idle_seconds"]
            total_tracked_seconds = active_seconds + idle_seconds
            completed_in_period = len(completed_period_task_ids[user.id])
            tracked_submissions = stats["tracked_submissions"]
            submission_active_seconds = stats["submission_active_seconds"]
            metrics.append(
                UserProductivityMetric(
                    user_id=user.id,
                    user_name=user.full_name,
                    user_email=user.email,
                    role=user.role.value,
                    is_active=user.is_active,
                    assigned_tasks=assigned_task_counts[user.id],
                    open_assigned_tasks=open_assigned_task_counts[user.id],
                    tasks_touched=len(touched_task_ids[user.id]),
                    completed_tasks=len(completed_task_ids[user.id]),
                    reviewed_tasks=len(reviewed_task_ids[user.id]),
                    approved_tasks=len(approved_task_ids[user.id]),
                    pii_annotations=pii_annotation_counts[user.id],
                    average_completion_minutes=round(sum(completion_values) / len(completion_values), 1)
                    if completion_values
                    else None,
                    completed_turnaround_count=len(completion_values),
                    task_audit_events=task_audit_counts[user.id],
                    security_events=security_event_counts[user.id],
                    high_risk_security_events=high_risk_security_event_counts[user.id],
                    last_login_at=user.last_login_at,
                    last_activity_at=user.last_activity_at,
                    active_session_started_at=user.active_session_started_at,
                    active_session_minutes=int(active_session_minutes) if active_session_minutes is not None else None,
                    idle_minutes=int(idle_minutes) if idle_minutes is not None else None,
                    tracked_active_minutes=int(round(active_seconds / 60)),
                    tracked_task_active_minutes=int(round(task_active_seconds / 60)),
                    tracked_idle_minutes=int(round(idle_seconds / 60)),
                    tracked_total_minutes=int(round(total_tracked_seconds / 60)),
                    completed_tasks_in_period=completed_in_period,
                    completed_tasks_today=len(completed_today_task_ids[user.id]),
                    tracked_submissions=tracked_submissions,
                    submission_active_seconds=submission_active_seconds,
                    average_active_minutes_per_segment=round(submission_active_seconds / 60 / tracked_submissions, 1)
                    if tracked_submissions else None,
                    efficiency_segments_per_active_hour=round(tracked_submissions * 3600 / submission_active_seconds, 2)
                    if tracked_submissions else None,
                    focus_rate=round(active_seconds / total_tracked_seconds, 4) if total_tracked_seconds else None,
                )
            )

        metrics.sort(
            key=lambda item: (
                -item.tasks_touched,
                -item.open_assigned_tasks,
                item.role,
                item.user_name.lower(),
            )
        )
        return metrics
