from datetime import date, datetime, time, timezone

from app.errors import bad_request


def parse_bound(value: str | None, name: str, end_of_day: bool):
    """ISO date -> start/end (inclusive) of that UTC day; ISO datetime as given."""

    if value is None or value == "":
        return None
    try:
        if len(value) == 10:
            d = date.fromisoformat(value)
            return datetime.combine(d, time.max if end_of_day else time.min,
                                    tzinfo=timezone.utc)
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise bad_request(f"{name} must be an ISO-8601 date or datetime.",
                          {name: value[:40]})
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
