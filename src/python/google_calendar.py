"""
google_calendar.py — the Google Calendar API calls server.py makes for
calendar export (stdlib only). OAuth token storage, settings and the HTTP
endpoints live in server.py; the event shaping and replace diff live in
calendar_export.py.

Setup (once): in Google Cloud Console create a project, enable the Google
Calendar API, configure the OAuth consent screen (External, add yourself as
a test user), and create an OAuth client ID of type "Web application" with
the authorized redirect URI  http://localhost:<port>/gcal/callback . Put its
client ID and secret into config.json as google_client_id /
google_client_secret and restart. Like Strava, the one-time Connect step has
to happen on the machine running the server: Google only allows plain-http
redirect URIs on localhost.
"""

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import calendar_export as ce

AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
API = "https://www.googleapis.com/calendar/v3"
# Full calendar scope: needed to list calendars, create the dedicated
# training calendar, and write events to whichever calendar is picked.
SCOPES = "https://www.googleapis.com/auth/calendar openid email"
DEFAULT_CALENDAR_NAME = "Training (Fourth Discipline)"


class GoogleApiError(Exception):
    def __init__(self, status, message):
        super().__init__(f"Google Calendar API error {status}: {message}")
        self.status = status
        self.message = message


def _error_message(e):
    try:
        body = json.loads(e.read().decode())
        err = body.get("error")
        if isinstance(err, dict):
            return err.get("message") or json.dumps(err)
        return body.get("error_description") or str(err)
    except Exception:
        return e.reason if hasattr(e, "reason") else str(e)


def _post_form(url, fields, headers):
    req = urllib.request.Request(url, data=urllib.parse.urlencode(fields).encode(), method="POST",
                                 headers={**headers, "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raise GoogleApiError(e.code, _error_message(e))


def authorize_url(client_id, redirect_uri, state):
    return AUTHORIZE_URL + "?" + urllib.parse.urlencode({
        "client_id": client_id, "redirect_uri": redirect_uri, "response_type": "code",
        "scope": SCOPES, "access_type": "offline", "prompt": "consent",
        "include_granted_scopes": "true", "state": state,
    })


def exchange_code(client_id, client_secret, code, redirect_uri, headers):
    return _post_form(TOKEN_URL, {
        "client_id": client_id, "client_secret": client_secret, "code": code,
        "grant_type": "authorization_code", "redirect_uri": redirect_uri,
    }, headers)


def refresh(client_id, client_secret, refresh_token, headers):
    return _post_form(TOKEN_URL, {
        "client_id": client_id, "client_secret": client_secret,
        "refresh_token": refresh_token, "grant_type": "refresh_token",
    }, headers)


def revoke(token, headers):
    try:
        _post_form(REVOKE_URL, {"token": token}, headers)
    except GoogleApiError:
        pass  # already revoked/expired: disconnecting locally is what matters


def email_from_id_token(id_token):
    """The signed-in account's email, for display only (the token came
    straight from Google's token endpoint over TLS, so no signature check)."""
    import base64
    try:
        payload = id_token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload)).get("email")
    except Exception:
        return None


class Client:
    def __init__(self, access_token, headers):
        self.token = access_token
        self.headers = headers

    def request(self, method, path, params=None, body=None, retries=4):
        url = API + path + ("?" + urllib.parse.urlencode(params, doseq=True) if params else "")
        data = json.dumps(body).encode() if body is not None else None
        hdrs = {**self.headers, "Authorization": f"Bearer {self.token}", "Accept": "application/json"}
        if data is not None:
            hdrs["Content-Type"] = "application/json"
        delay = 1.0
        for attempt in range(retries + 1):
            req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    raw = resp.read().decode()
                    return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as e:
                msg = _error_message(e)
                rate_limited = e.code == 429 or (e.code == 403 and "rate" in msg.lower())
                if (rate_limited or e.code >= 500) and attempt < retries:
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise GoogleApiError(e.code, msg)

    def list_calendars(self):
        items, page = [], None
        while True:
            params = {"minAccessRole": "writer", "maxResults": 250}
            if page:
                params["pageToken"] = page
            res = self.request("GET", "/users/me/calendarList", params)
            items += res.get("items", [])
            page = res.get("nextPageToken")
            if not page:
                return items

    def create_calendar(self, summary, time_zone):
        body = {"summary": summary, "description": "Planned workouts exported from Fourth Discipline."}
        if time_zone:
            body["timeZone"] = time_zone
        return self.request("POST", "/calendars", body=body)

    def list_app_events(self, calendar_id, from_date, to_date):
        time_min, time_max = ce.google_list_window(from_date, to_date)
        items, page = [], None
        cid = urllib.parse.quote(calendar_id, safe="")
        while True:
            params = {"timeMin": time_min, "timeMax": time_max, "singleEvents": "true", "maxResults": 2500,
                      "privateExtendedProperty": f"ebApp={ce.APP_TAG}", "showDeleted": "false"}
            if page:
                params["pageToken"] = page
            res = self.request("GET", f"/calendars/{cid}/events", params)
            items += res.get("items", [])
            page = res.get("nextPageToken")
            if not page:
                return items

    def insert_event(self, calendar_id, body):
        cid = urllib.parse.quote(calendar_id, safe="")
        return self.request("POST", f"/calendars/{cid}/events", body=body)

    def update_event(self, calendar_id, event_id, body):
        cid = urllib.parse.quote(calendar_id, safe="")
        return self.request("PUT", f"/calendars/{cid}/events/{urllib.parse.quote(event_id, safe='')}", body=body)

    def delete_event(self, calendar_id, event_id):
        cid = urllib.parse.quote(calendar_id, safe="")
        try:
            self.request("DELETE", f"/calendars/{cid}/events/{urllib.parse.quote(event_id, safe='')}")
        except GoogleApiError as e:
            if e.status not in (404, 410):  # already gone is fine
                raise


def sync_range(client, calendar_id, schedule, from_date, to_date, time_zone):
    """Makes the app's events in calendar_id between from_date and to_date
    match the schedule exactly. Returns counts."""
    desired = [ce.google_event_body(ev, time_zone) for ev in ce.build_events(schedule, from_date, to_date)]
    existing = client.list_app_events(calendar_id, from_date, to_date)
    plan = ce.plan_google_sync(desired, existing, from_date, to_date)
    jobs = ([lambda b=b: client.insert_event(calendar_id, b) for b in plan["insert"]]
            + [lambda i=i, b=b: client.update_event(calendar_id, i, b) for i, b in plan["update"]]
            + [lambda i=i: client.delete_event(calendar_id, i) for i in plan["delete"]])
    errors = []
    # A few requests in parallel; the client backs off on rate limits.
    with ThreadPoolExecutor(max_workers=4) as pool:
        for fut in [pool.submit(j) for j in jobs]:
            try:
                fut.result()
            except GoogleApiError as e:
                errors.append(str(e))
    result = {"inserted": len(plan["insert"]), "updated": len(plan["update"]),
              "deleted": len(plan["delete"]), "unchanged": plan["unchanged"],
              "total": len(desired), "failed": len(errors)}
    if errors:
        result["error"] = errors[0] + (f" (and {len(errors) - 1} more)" if len(errors) > 1 else "")
    return result


def remove_all(client, calendar_id, from_date="1970-01-01", to_date="2100-12-31"):
    existing = client.list_app_events(calendar_id, from_date, to_date)
    ids = [e["id"] for e in existing
           if ((e.get("extendedProperties") or {}).get("private") or {}).get("ebApp") == ce.APP_TAG]
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda i: client.delete_event(calendar_id, i), ids))
    return len(ids)
