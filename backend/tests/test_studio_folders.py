"""Studio folders: one per result, only for finding things. New work and
whatever is made from a result go in a folder; sorting never changes who a
result is for, what the content filter sees, or its `updated_at`."""
from __future__ import annotations

from datetime import datetime

from .test_clip_cast_link import FORCED, _uploaded
from .test_clip_cast_link import _continued as _continue
from .test_frame_to_picture import _animated_from, _clip_row, _frame_of, _source


def _folder(client, name: str) -> int:
    r = client.post("/api/studio/folders", json={"name": name})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _made(client, kind="image", **body) -> int:
    r = client.post(f"/api/studio/generate-{kind}", json={"owner_kind": "none", "prompt": "a quiet beach", **body})
    assert r.status_code == 202, r.text
    return r.json()["id"]


def _in(client, job_id: int):
    return client.get(f"/api/studio/jobs/{job_id}").json()["folder_id"]


def _move(client, ids: list[int], folder_id) -> dict:
    r = client.post("/api/studio/jobs/bulk-move", json={"ids": ids, "folder_id": folder_id})
    assert r.status_code == 200, r.text
    return r.json()


def _ids(client, **params) -> list[int]:
    return [j["id"] for j in client.get("/api/studio/jobs", params=params).json()]


def test_folders_are_named_counted_renamed_and_deleted(auth_client):
    beach, art = _folder(auth_client, "  Beach   ideas "), _folder(auth_client, "art")
    bob = auth_client.post("/api/avatars", json={"name": "Bob"}).json()["id"]
    a, b = _made(auth_client, folder_id=beach), _made(auth_client, folder_id=beach)
    loose, his = _made(auth_client), _made(auth_client, owner_kind="avatar", owner_id=bob)
    out = auth_client.get("/api/studio/folders").json()
    assert out == {"folders": [{"id": art, "name": "art", "count": 0}, {"id": beach, "name": "Beach ideas", "count": 2}],
                   "everything": 4, "unsorted": 1, "binned": 0, "bin_days": 30}
    assert _ids(auth_client, folder_id=beach) == [b, a]
    assert _ids(auth_client, unsorted=True) == [loose]
    # Names: not blank, not twice (whatever the capitals), but a folder may keep its own.
    assert auth_client.post("/api/studio/folders", json={"name": "   "}).status_code == 422
    assert auth_client.post("/api/studio/folders", json={"name": "BEACH IDEAS"}).status_code == 409
    assert auth_client.patch(f"/api/studio/folders/{art}", json={"name": "beach ideas"}).status_code == 409
    r = auth_client.patch(f"/api/studio/folders/{beach}", json={"name": "BEACH ideas"})
    assert r.json() == {"id": beach, "name": "BEACH ideas", "count": 2}
    # A deleted result isn't counted; a deleted folder leaves its results.
    assert auth_client.delete(f"/api/studio/jobs/{a}").status_code == 204
    assert auth_client.delete(f"/api/studio/folders/{beach}").status_code == 204
    assert _in(auth_client, b) is None
    out = auth_client.get("/api/studio/folders").json()
    assert (out["everything"], out["unsorted"]) == (3, 2) and [f["id"] for f in out["folders"]] == [art]
    assert _ids(auth_client) == [his, loose, b]


def test_moving_results_can_be_undone(auth_client):
    from app import models
    from app.db import SessionLocal

    one, two = _folder(auth_client, "One"), _folder(auth_client, "Two")
    a, b, c = _made(auth_client, folder_id=one), _made(auth_client), _made(auth_client)
    auth_client.delete(f"/api/studio/jobs/{c}")
    then = datetime(2026, 1, 2, 3, 4, 5)
    with SessionLocal() as db:
        db.query(models.AssetGenerationJob).update({models.AssetGenerationJob.updated_at: then})
        db.commit()
    out = _move(auth_client, [a, b, c, 999], two)
    assert out == {"moved": [{"id": a, "from_folder_id": one}, {"id": b, "from_folder_id": None}], "missing": [c, 999]}
    assert (_in(auth_client, a), _in(auth_client, b)) == (two, two)
    for m in out["moved"]:
        _move(auth_client, [m["id"]], m["from_folder_id"])
    assert (_in(auth_client, a), _in(auth_client, b)) == (one, None)
    auth_client.delete(f"/api/studio/folders/{one}")
    with SessionLocal() as db:
        rows = db.query(models.AssetGenerationJob).all()
        assert {r.updated_at for r in rows if r.id in (a, b)} == {then}


def test_a_folder_that_was_deleted_is_refused(auth_client):
    a = _made(auth_client)
    for r in (auth_client.post("/api/studio/generate-image",
                               json={"owner_kind": "none", "prompt": "x", "folder_id": 9}),
              auth_client.post("/api/studio/jobs/bulk-move", json={"ids": [a], "folder_id": 9}),
              auth_client.patch("/api/studio/folders/9", json={"name": "x"}),
              auth_client.delete("/api/studio/folders/9")):
        assert r.status_code == 404 and r.json()["detail"] == "That folder was deleted"
    # Left out, a move would take results out of their folder by accident.
    assert auth_client.post("/api/studio/jobs/bulk-move", json={"ids": [a]}).status_code == 422


def test_what_is_made_from_a_result_goes_in_its_folder(auth_client, tmp_path):
    box = _folder(auth_client, "Box")
    picture = _made(auth_client, folder_id=box)
    again = auth_client.post(f"/api/studio/jobs/{picture}/retry", json={}).json()["id"]
    bigger = auth_client.post(f"/api/studio/jobs/{picture}/upscale", json={"factor": 2})
    assert bigger.status_code == 202, bigger.text
    clip = _clip_row(tmp_path, 0, owner_kind="none", folder_id=box)
    frame = _frame_of(auth_client, clip)
    joined = auth_client.post("/api/studio/join-clips", json={"job_ids": [clip, _clip_row(tmp_path, 0, owner_kind="none")]})
    assert joined.status_code == 202, joined.text
    _ref, cont = _continue(auth_client, clip)
    made = [again, bigger.json()["id"], frame, joined.json()["id"], cont["id"], cont["first_frame_job_id"],
            cont["options"]["join_job_id"]]
    assert {i: _in(auth_client, i) for i in made} == dict.fromkeys(made, box)


def test_a_retry_stays_beside_the_result_it_runs_again(auth_client, tmp_path):
    box, other = _folder(auth_client, "Box"), _folder(auth_client, "Other")
    picture = _made(auth_client, folder_id=box)
    clips = [_clip_row(tmp_path, 0, owner_kind="none", folder_id=box) for _ in range(2)]
    bigger = auth_client.post(f"/api/studio/jobs/{picture}/upscale", json={"factor": 2}).json()["id"]
    joined = auth_client.post("/api/studio/join-clips", json={"job_ids": clips}).json()["id"]
    made = [bigger, joined, _frame_of(auth_client, clips[0])]
    for folder in (other, None):
        _move(auth_client, made, folder)
        for job_id in made:
            r = auth_client.post(f"/api/studio/jobs/{job_id}/retry", json={})
            assert r.status_code in (201, 202), r.text
            assert r.json()["folder_id"] == _in(auth_client, r.json()["id"]) == folder


def test_an_upload_goes_in_the_open_folder(auth_client, tmp_path):
    from .test_upload_video import _video

    box = _folder(auth_client, "Box")
    video = _video(tmp_path / "v.mp4")
    for path in ("upload-video", "frame-from-video"):
        for folder, status in ((box, 201), (99, 404)):
            with open(video, "rb") as f:
                r = auth_client.post(f"/api/studio/{path}", files={"file": ("v.mp4", f, "video/mp4")},
                                     data={"owner_kind": "none", "folder_id": str(folder)})
            assert r.status_code == status, r.text
            if status == 201:
                assert r.json()["folder_id"] == box


def test_sorting_never_changes_the_content_filter(auth_client, tmp_path):
    bob = auth_client.post("/api/avatars", json={"name": "Bob"}).json()["id"]
    up = _uploaded(auth_client, tmp_path, bob)
    frame = _frame_of(auth_client, up["id"])
    before = _source(frame)
    for folder in (_folder(auth_client, "Box"), None):
        _move(auth_client, [up["id"], frame], folder)
        assert _source(frame) == before == (bob, None)
        assert _animated_from(auth_client, frame, bob).role == FORCED[0]
        job = auth_client.get(f"/api/studio/jobs/{frame}").json()
        assert (job["owner_kind"], job["owner_id"]) == ("avatar", bob)


def test_migration_0013_keeps_the_results(tmp_path, monkeypatch):
    from alembic import command
    from sqlalchemy import inspect, text

    from app import config
    from app import db as dbmod

    url = f"sqlite:///{tmp_path / 'm.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    config.get_settings.cache_clear()
    dbmod.reset_engine(url)
    command.upgrade(dbmod._alembic_config(), "0012")
    add = ("INSERT INTO asset_generation_jobs (owner_kind, owner_id, output_kind, duration_seconds, prompt, "
           "negative_prompt, provider, provider_model, provider_job_id, status, result_path, error{0}, "
           "created_at, updated_at) VALUES ('avatar', 77, 'image', 5, 'old', '', '', '', '', 'completed', '', ''{1}, "
           "'2026-01-01', '2026-01-01')")
    with dbmod.engine.begin() as conn:
        conn.execute(text(add.format("", "")))  # its character is long gone
    command.upgrade(dbmod._alembic_config(), "0013")
    fks = [fk for fk in inspect(dbmod.engine).get_foreign_keys("asset_generation_jobs")
           if fk["constrained_columns"] == ["folder_id"]]
    assert fks[0]["referred_table"] == "studio_folders" and fks[0]["options"].get("ondelete") == "SET NULL"
    with dbmod.engine.begin() as conn:
        assert conn.execute(text("SELECT owner_id, prompt, folder_id FROM asset_generation_jobs")).all() == [(77, "old", None)]
        conn.execute(text("INSERT INTO studio_folders (id, name, created_at) VALUES (1, 'Box', '2026-01-01')"))
        conn.execute(text(add.format(", folder_id", ", 1")))
    command.downgrade(dbmod._alembic_config(), "0012")
    insp = inspect(dbmod.engine)
    assert "studio_folders" not in insp.get_table_names()
    assert "folder_id" not in {c["name"] for c in insp.get_columns("asset_generation_jobs")}
    with dbmod.engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM asset_generation_jobs")).scalar() == 2
        assert conn.execute(text("PRAGMA foreign_key_check")).all() == []
    command.upgrade(dbmod._alembic_config(), "head")
