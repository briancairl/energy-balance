"""
macrosfirst_targets.py — turns this app's per-date macro targets into the
weekly Nutritional Plan the MacrosFirst Personal API accepts (stdlib only,
no network: server.py does the HTTP and calls these pure helpers).

MacrosFirst has no "targets for 2026-12-05" endpoint. Its Nutritional Plan
(POST /v1/nutritional-plan/) is a Mon..Sun template, every day and every
field required. So a push writes a rolling window: today's weekday and the
six after it get the app's targets for those exact dates. Pushing at least
once a day (Sync, or the nightly auto-sync) means each date reads the right
targets when it arrives. A weekday this app has no target for yet (beyond
the dashboard's forward projection) keeps whatever MacrosFirst already had.

Writing a plan switches an Autopilot/Copilot plan to Manual on MacrosFirst's
side (its weekly recalculation stops), which is why pushing is opt-in
(config.json: macrosfirst_push_targets).
"""

from datetime import date, timedelta

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
FIELDS = ("protein", "carbs", "fat", "calories")
PLAN_MODES = {0: "Autopilot", 1: "Copilot", 2: "Manual"}
PUSH_WINDOW_DAYS = 7


def clean_targets(raw):
    """Validates one day's {calories, protein, carbs, fat}: all four present,
    finite and >= 0. Returns a rounded copy, or None if anything's off."""
    if not isinstance(raw, dict):
        return None
    out = {}
    for f in FIELDS:
        v = raw.get(f)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        if v != v or v in (float("inf"), float("-inf")) or v < 0:
            return None
        out[f] = round(float(v)) if f == "calories" else round(float(v), 1)
    return out


def clean_target_plan(raw):
    """{date: targets} from the client, invalid entries dropped."""
    if not isinstance(raw, dict):
        return {}
    plan = {}
    for k, v in raw.items():
        try:
            date.fromisoformat(k)
        except (TypeError, ValueError):
            continue
        t = clean_targets(v)
        if t:
            plan[k] = t
    return plan


def build_week_schedule(current_schedule, target_plan, today):
    """Overlays target_plan's dates in [today, today+6] onto MacrosFirst's
    current week schedule. Returns (schedule, pushed) where pushed maps each
    date written to its weekday. Raises ValueError if a weekday has no
    target from either side (the API requires all seven)."""
    current_schedule = current_schedule or {}
    schedule = {}
    for wd in WEEKDAYS:
        cur = current_schedule.get(wd) or {}
        schedule[wd] = {f: cur.get(f) for f in FIELDS}
    pushed = {}
    for i in range(PUSH_WINDOW_DAYS):
        d = today + timedelta(days=i)
        t = target_plan.get(d.isoformat())
        if t:
            wd = WEEKDAYS[d.weekday()]
            schedule[wd] = dict(t)
            pushed[d.isoformat()] = wd
    missing = [wd for wd in WEEKDAYS if any(schedule[wd][f] is None for f in FIELDS)]
    if missing:
        raise ValueError(
            "MacrosFirst's plan has no targets for " + ", ".join(missing) +
            " and this app has none for those days either; set them once in MacrosFirst or sync again later.")
    return schedule, pushed


def schedules_equal(a, b, tol=0.5):
    for wd in WEEKDAYS:
        for f in FIELDS:
            x = ((a or {}).get(wd) or {}).get(f)
            y = ((b or {}).get(wd) or {}).get(f)
            if x is None or y is None:
                if x is not y:
                    return False
            elif abs(float(x) - float(y)) > tol:
                return False
    return True
