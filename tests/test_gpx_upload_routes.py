"""Admin GPX upload routes: preview, bulk import, per-trail geometry.

Implements SEC-0026 test acceptance 3 ("admin GPX preview + import + geometry still
work") as an automated test per DEC-0027 (champion, 2026-12-03), in place of live
import/geometry writes on staging. EP-0064.

Auth follows tests/test_auth_cookies.py: the conftest `test_user` fixture, promoted
to admin in the DB (is_admin is always read from DB, never the JWT), logs in through
the real POST /auth/login and uses the returned bearer token. Uploads use real
multipart encoding via TestClient (requests `files=` / `data=`), so the installed
starlette / python-multipart parsing is exercised.
"""
import json

import pytest

from app.core.security import hash_password
from app.models import models
from app.models.models import StravaTrail

GPX_NS = "http://www.topografix.com/GPX/1/1"

TRACKS = {
    "Alpha Loop": [(39.5001, -105.1001), (39.5002, -105.1002), (39.5003, -105.1003)],
    "Beta Ridge": [(39.6001, -105.2001), (39.6002, -105.2002)],
    "Gamma Spur": [(39.7001, -105.3001), (39.7002, -105.3002), (39.7003, -105.3003),
                   (39.7004, -105.3004)],
}


def _gpx(tracks=None) -> bytes:
    tracks = TRACKS if tracks is None else tracks
    parts = [f'<?xml version="1.0" encoding="UTF-8"?><gpx version="1.1" creator="test" xmlns="{GPX_NS}">']
    for name, pts in tracks.items():
        parts.append(f"<trk><name>{name}</name><desc>1.5</desc><trkseg>")
        parts.extend(f'<trkpt lat="{la}" lon="{lo}"/>' for la, lo in pts)
        parts.append("</trkseg></trk>")
    parts.append("</gpx>")
    return "".join(parts).encode()


def _file(content: bytes):
    return {"file": ("trails.gpx", content, "application/gpx+xml")}


def _login(client, email, password="password123"):
    res = client.post("/auth/login", json={"email": email, "password": password})
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


@pytest.fixture
def admin_headers(client, db_session, test_user):
    test_user.is_admin = 1
    db_session.commit()
    return _login(client, test_user.email)


@pytest.fixture
def member_headers(client, db_session):
    member = models.User(
        firstname="Plain", lastname="Member", email="member@example.com",
        password_hash=hash_password("password123"), is_active=1,
    )
    db_session.add(member)
    db_session.commit()
    return _login(client, "member@example.com")


def _import(client, headers, names, content=None, extra=None):
    sels = [{"name": n, "sort_order": i, **(extra or {})} for i, n in enumerate(names)]
    return client.post(
        "/strava/trails/gpx-import", headers=headers,
        files=_file(content or _gpx()), data={"selections": json.dumps(sels)},
    )


def _trails(db_session):
    db_session.expire_all()
    return {t.name: t for t in db_session.query(StravaTrail).all()}


class TestPreview:
    def test_returns_tracks_and_point_counts_without_db_writes(self, client, db_session, admin_headers):
        res = client.post("/strava/trails/gpx-preview", headers=admin_headers, files=_file(_gpx()))
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["count"] == 3
        got = {t["name"]: t for t in body["trails"]}
        assert set(got) == set(TRACKS)
        for name, pts in TRACKS.items():
            assert got[name]["point_count"] == len(pts)
            assert got[name]["distance_miles"] == 1.5
        assert db_session.query(StravaTrail).count() == 0

    def test_invalid_xml_is_400(self, client, admin_headers):
        res = client.post("/strava/trails/gpx-preview", headers=admin_headers, files=_file(b"not xml"))
        assert res.status_code == 400


class TestImport:
    def test_creates_rows_with_geometry(self, client, db_session, admin_headers):
        res = _import(client, admin_headers, ["Alpha Loop", "Beta Ridge"])
        assert res.status_code == 201, res.text
        body = res.json()
        assert (body["created"], body["updated"], body["skipped"]) == (2, 0, 0)
        trails = _trails(db_session)
        assert set(trails) == {"Alpha Loop", "Beta Ridge"}  # Gamma not selected
        assert json.loads(trails["Alpha Loop"].geometry) == [list(p) for p in TRACKS["Alpha Loop"]]
        assert json.loads(trails["Beta Ridge"].geometry) == [list(p) for p in TRACKS["Beta Ridge"]]
        assert float(trails["Alpha Loop"].distance_miles) == 1.5  # from GPX <desc>

    def test_reimport_upserts_by_name_without_duplicating(self, client, db_session, admin_headers):
        assert _import(client, admin_headers, ["Alpha Loop", "Beta Ridge"]).status_code == 201
        first_ids = {n: t.trail_id for n, t in _trails(db_session).items()}

        changed = {**TRACKS, "Alpha Loop": [(39.9, -105.9), (39.91, -105.91)]}
        res = _import(client, admin_headers, ["Alpha Loop", "Beta Ridge"], content=_gpx(changed))
        assert res.status_code == 201, res.text
        body = res.json()
        assert (body["created"], body["updated"]) == (0, 2)

        assert db_session.query(StravaTrail).count() == 2
        trails = _trails(db_session)
        assert {n: t.trail_id for n, t in trails.items()} == first_ids
        assert json.loads(trails["Alpha Loop"].geometry) == [[39.9, -105.9], [39.91, -105.91]]

    def test_bad_selections_json_is_400(self, client, admin_headers):
        res = client.post("/strava/trails/gpx-import", headers=admin_headers,
                          files=_file(_gpx()), data={"selections": "{not json"})
        assert res.status_code == 400


class TestTrailGeometry:
    def _make_trail(self, db_session):
        t = StravaTrail(name="Existing", geometry=json.dumps([[0.0, 0.0]]), sort_order=0)
        db_session.add(t)
        db_session.commit()
        return t.trail_id

    def test_named_track_replaces_geometry(self, client, db_session, admin_headers):
        tid = self._make_trail(db_session)
        res = client.post(f"/strava/trails/{tid}/geometry", headers=admin_headers,
                          files=_file(_gpx()), data={"track_name": "Gamma Spur"})
        assert res.status_code == 200, res.text
        assert "4 points" in res.json()["detail"]
        db_session.expire_all()
        assert json.loads(db_session.get(StravaTrail, tid).geometry) == [list(p) for p in TRACKS["Gamma Spur"]]

    def test_no_track_name_merges_all_tracks(self, client, db_session, admin_headers):
        tid = self._make_trail(db_session)
        res = client.post(f"/strava/trails/{tid}/geometry", headers=admin_headers, files=_file(_gpx()))
        assert res.status_code == 200, res.text
        db_session.expire_all()
        geom = json.loads(db_session.get(StravaTrail, tid).geometry)
        assert len(geom) == sum(len(p) for p in TRACKS.values())

    def test_unknown_track_name_400_and_geometry_unchanged(self, client, db_session, admin_headers):
        tid = self._make_trail(db_session)
        res = client.post(f"/strava/trails/{tid}/geometry", headers=admin_headers,
                          files=_file(_gpx()), data={"track_name": "Nope"})
        assert res.status_code == 400
        db_session.expire_all()
        assert json.loads(db_session.get(StravaTrail, tid).geometry) == [[0.0, 0.0]]

    def test_missing_trail_404(self, client, admin_headers):
        res = client.post("/strava/trails/99999/geometry", headers=admin_headers, files=_file(_gpx()))
        assert res.status_code == 404


def _calls(client, headers, tid):
    return [
        client.post("/strava/trails/gpx-preview", headers=headers, files=_file(_gpx())),
        client.post("/strava/trails/gpx-import", headers=headers, files=_file(_gpx()),
                    data={"selections": json.dumps([{"name": "Alpha Loop"}])}),
        client.post(f"/strava/trails/{tid}/geometry", headers=headers, files=_file(_gpx())),
    ]


class TestAuthorization:
    def test_unauthenticated_rejected(self, client, db_session):
        res = _calls(client, {}, 1)
        # HTTPBearer yields 401 or 403 depending on starlette/fastapi version
        assert all(r.status_code in (401, 403) for r in res), [r.status_code for r in res]
        assert db_session.query(StravaTrail).count() == 0

    def test_non_admin_forbidden_and_no_writes(self, client, db_session, member_headers):
        t = StravaTrail(name="Existing", geometry="[]", sort_order=0)
        db_session.add(t)
        db_session.commit()
        res = _calls(client, member_headers, t.trail_id)
        assert [r.status_code for r in res] == [403, 403, 403]
        db_session.expire_all()
        assert db_session.query(StravaTrail).count() == 1
        assert db_session.get(StravaTrail, t.trail_id).geometry == "[]"
