"""Studio's list in another order: oldest first, or by name, page by page."""
from __future__ import annotations

import pytest

JOBS = "/api/studio/jobs"


def _make(rows) -> list[int]:
    from app.db import SessionLocal
    from app.models import AssetGenerationJob as Job

    with SessionLocal() as db:
        made = []
        for r in rows:
            j = Job(owner_kind="none", owner_id=0, **{"status": "completed", **r})
            db.add(j)
            db.flush()
            made.append(j.id)
        db.commit()
        return made


def _ids(client, **params) -> list[int]:
    r = client.get(JOBS, params=params)
    assert r.status_code == 200, r.text
    return [j["id"] for j in r.json()]


def _pages(client, limit: int, **params) -> list[int]:
    out: list[int] = []
    while True:
        page = _ids(client, limit=limit, **params, **({"after_id": out[-1]} if out else {}))
        out += page
        if len(page) < limit:
            return out


@pytest.mark.parametrize("limit", [1, 2, 3, 50])
def test_every_order_pages_through_everything_once(auth_client, limit):
    lake2, cat, empty, zebra, lake1, named, accents = _make([
        {"prompt": "A lake"}, {"prompt": "cat"}, {"prompt": ""}, {"prompt": "Zebra 100% _ \\ 'x'"},
        {"prompt": " a LAKE"}, {"prompt": "zzz", "name": "Boat"}, {"prompt": "cat\nand dog"}])
    assert _pages(auth_client, limit, sort="oldest") == [lake2, cat, empty, zebra, lake1, named, accents]
    assert _pages(auth_client, limit) == [accents, named, lake1, zebra, empty, cat, lake2]
    # The name before the words, no difference for capitals, the same words together, no words last.
    assert _pages(auth_client, limit, sort="name") == [lake1, lake2, named, cat, accents, zebra, empty]


def test_filters_and_a_deleted_last_one(auth_client):
    a, b, c, d = _make([{"prompt": "b", "favorite": True}, {"prompt": "a"}, {"prompt": "c", "favorite": True},
                        {"prompt": "d", "favorite": True}])
    assert _ids(auth_client, sort="name", favorite=True) == [a, c, d]
    auth_client.delete(f"{JOBS}/{a}")
    # Deleted after the page was loaded: the next page still starts where it was.
    assert _ids(auth_client, sort="name", favorite=True, after_id=a) == [c, d]
    assert _ids(auth_client, sort="oldest", after_id=a) == [b, c, d]
    assert _ids(auth_client, sort="name", after_id=999999) == []


def test_what_was_just_made_comes_first_when_it_belongs_there(auth_client):
    a, b, c, d = _make([{"prompt": "a"}, {"prompt": "b"}, {"prompt": "c"}, {"prompt": "d", "output_kind": "video_clip"}])
    assert _ids(auth_client, sort="oldest", top=f"{b},{c}") == [c, b, a, d]
    assert _ids(auth_client, sort="oldest", top=f"{b},{c}", limit=3) == [c, b, a]
    # Not again on a later page, however short that one is.
    assert _ids(auth_client, sort="oldest", top=f"{b},{c}", after_id=a, limit=1) == [d]
    assert _ids(auth_client, sort="oldest", top=f"{b},{c}", after_id=a) == [d]
    # Only what the filters let through.
    assert _ids(auth_client, sort="oldest", top=str(d), output_kind="image") == [a, b, c]
    auth_client.delete(f"{JOBS}/{c}")
    assert _ids(auth_client, sort="name", top=f"{b},{c}") == [b, a, d]


def test_an_uploaded_video_is_under_its_file_name(auth_client):
    z, up, none = _make([{"prompt": "Zebra"}, {"prompt": "", "operation": "upload_video", "options_json": {"upload": "beach.mov"}},
                         {"prompt": "", "options_json": {"other": 1}}])
    assert _pages(auth_client, 1, sort="name") == [up, z, none]


@pytest.mark.parametrize("bad", [{"sort": "price"}, {"top": "a"}, {"top": ",".join(map(str, range(201)))},
                                 {"top": "1,2", "limit": 2}])
def test_bad_questions_are_refused(auth_client, bad):
    assert auth_client.get(JOBS, params=bad).status_code == 422
