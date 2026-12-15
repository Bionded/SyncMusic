# SPDX-License-Identifier: GPL-3.0-or-later
"""HiBy R1 library.db damaged on the card (cut short, another file's data in its place, malformed): detected,
nothing read from it, rebuilt with the library's hearts and playlists; a written database is read back from the
card and checked; the player's empty journal does not make every update rewrite library.db."""

from __future__ import annotations

import os
import shutil
import sqlite3

import pytest

from syncmusic.core.models import DevicePlaylist
from syncmusic.devices.HibyR1 import sonixos
from syncmusic.devices.HibyR1.sonixos import damage_of, publish_databases, verify_on_card
from tests.unit.test_hiby_full_sync import _commit, _dev, _music, _q

LOCAL = ".local"


def _cut_short(db) -> None:
    """What the card held: the first pages of the right file, the rest gone (a short size in its entry)."""
    data = db.read_bytes()
    db.write_bytes(data[: len(data) // 2 // 4096 * 4096])


def _foreign(db) -> None:
    """Another database's data where library.db was (a cross-linked entry)."""
    db.unlink()
    con = sqlite3.connect(db)
    con.executescript("CREATE TABLE thumbs(id INTEGER, img BLOB); CREATE TABLE books(id INTEGER);")
    con.close()


def _grow(dev, n: int = 400) -> None:
    """Enough pages that half of the file loses tables."""
    sonixos_db = dev.mount / LOCAL / "library.db"
    con = sqlite3.connect(sonixos_db)
    con.execute("CREATE TABLE IF NOT EXISTS FILLER(x BLOB)")
    con.executemany("INSERT INTO FILLER VALUES (?)", [(os.urandom(2000),) for _ in range(n)])
    con.commit()
    con.close()


def test_damage_of_names_each_kind(tmp_path):
    dev = _dev(tmp_path)
    db = dev.mount / LOCAL / "library.db"
    assert damage_of(db) is None
    assert damage_of(tmp_path / "missing.db") is None
    _grow(dev)
    good = db.read_bytes()
    _cut_short(db)
    assert "cut short" in (damage_of(db) or "")
    _foreign(db)
    assert "another database (books, thumbs)" in (damage_of(db) or "")
    db.write_bytes(b"\0" * 8192)
    assert damage_of(db) == "it is not a SQLite database"
    db.write_bytes(good[:100] + b"\xff" * (len(good) - 100))
    assert damage_of(db) is not None


async def test_empty_player_journal_does_not_rewrite_library_db(tmp_path):
    """The player leaves an empty library.db-journal after every use (journal_mode=TRUNCATE): an update with
    nothing new still writes nothing."""
    dev = _dev(tmp_path)
    m, _ = await _music(dev, tmp_path, ["Зірка"])
    await _commit(dev, m)
    local = dev.mount / LOCAL
    (local / "library.db-journal").write_bytes(b"")
    ino = os.stat(local / "library.db").st_ino
    s = await _commit(dev, m)
    assert not s.data.get("commit_warnings")
    assert os.stat(local / "library.db").st_ino == ino
    (local / "library.db-journal").write_bytes(b"x" * 512)  # an unfinished write still forces one
    await _commit(dev, m)
    assert os.stat(local / "library.db").st_ino != ino
    assert not (local / "library.db-journal").exists()


def _stage_change(dev, tmp_path):
    stage = sonixos.stage_databases(dev.mount, tmp_path / "stage")
    con = sqlite3.connect(stage / "library.db")
    con.execute(
        "INSERT INTO FAVOURITES(path, name, artist, added_at) VALUES ('/mnt/sd_0/Music/x.flac','x','y',1)"
    )
    con.commit()
    con.close()
    return stage


@pytest.mark.parametrize("bad_writes", [1, 2])
def test_written_db_is_read_back_and_checked(tmp_path, monkeypatch, bad_writes):
    """A database that does not arrive whole on the card is written once more; twice wrong: an error, never
    reported as written."""
    dev = _dev(tmp_path)
    stage = _stage_change(dev, tmp_path)
    real_put = sonixos._put
    calls: list[str] = []

    def flaky_put(staged, d, name):
        real_put(staged, d, name)
        if name == "library.db" and len([c for c in calls if c == name]) < bad_writes:
            _cut_short(d / name)
        calls.append(name)

    monkeypatch.setattr(sonixos, "_put", flaky_put)
    monkeypatch.setattr(sonixos, "syncfs", lambda p: None)
    card = dev.mount / LOCAL / "library.db"
    if bad_writes == 1:
        assert "library.db" in publish_databases(dev.mount, stage)
        assert calls.count("library.db") == 2
        assert verify_on_card(card, stage / "library.db") is None
    else:
        with pytest.raises(OSError, match="failed its check"):
            publish_databases(dev.mount, stage)


def test_verify_on_card_finds_short_and_other_bytes(tmp_path):
    dev = _dev(tmp_path)
    _grow(dev)
    card = dev.mount / LOCAL / "library.db"
    staged = tmp_path / "library.db"
    shutil.copyfile(card, staged)
    assert verify_on_card(card, staged) is None
    _cut_short(card)
    assert "bytes" in (verify_on_card(card, staged) or "")
    _foreign(card)
    assert verify_on_card(card, staged) is not None


@pytest.mark.parametrize("damage", [_cut_short, _foreign])
async def test_damaged_library_db_is_reported_rebuilt_and_gets_hearts_and_playlists_back(
    tmp_path, damage
):
    dev = _dev(tmp_path)
    m, _ = await _music(dev, tmp_path, ["Зірка", "Зозуля"])
    a, b = (next(e for e in m.items.values() if e.meta["title"] == t) for t in ("Зірка", "Зозуля"))
    starred = {a.ref.key(): True, b.ref.key(): True}
    mix = [DevicePlaylist(name="Вечір", refs=[b.ref, a.ref])]
    await _commit(dev, m, starred=starred, playlists=mix)
    _grow(dev)
    assert len(_q(dev, "library.db", "SELECT path FROM FAVOURITES")) == 2
    damage(dev.mount / LOCAL / "library.db")
    (dev.mount / LOCAL / "library.db-journal").write_bytes(b"")  # the player opened it

    warnings = await dev.feedback_warnings()
    assert len(warnings) == 1 and "damaged" in warnings[0]
    fb = await dev.read_feedback(m)
    assert not fb.stars and not fb.plays  # nothing read from it: no "every heart removed"

    s = await _commit(dev, m, starred=starred, playlists=mix)
    assert not s.data.get("commit_warnings")
    assert damage_of(dev.mount / LOCAL / "library.db") is None
    assert {p for (p,) in _q(dev, "library.db", "SELECT path FROM FAVOURITES")} == {
        f"/mnt/sd_0/{a.path}",
        f"/mnt/sd_0/{b.path}",
    }
    assert [r[0] for r in _q(dev, "library.db", 'SELECT path FROM "M3U_Вечір" ORDER BY idx')] == [
        f"/mnt/sd_0/{b.path}",
        f"/mnt/sd_0/{a.path}",
    ]
    assert await dev.feedback_warnings() == []
    assert not (await dev.read_feedback(m)).stars


async def test_player_cover_cache_stays_when_library_db_changes(tmp_path):
    """The player holds its cover cache open while the card is exported: a library.db change leaves it alone."""
    dev = _dev(tmp_path)
    m, _ = await _music(dev, tmp_path, ["Зірка"])
    cache = dev.mount / LOCAL / "thumbnails"
    cache.write_bytes(b"cover cache")
    ino = os.stat(dev.mount / LOCAL / "library.db").st_ino
    m2, _ = await _music(dev, tmp_path, ["Зозуля"])
    assert os.stat(dev.mount / LOCAL / "library.db").st_ino != ino  # library.db was written
    assert cache.read_bytes() == b"cover cache"


def test_podcast_db_the_player_holds_open_is_overwritten_in_place(tmp_path, monkeypatch):
    dev = _dev(tmp_path)
    monkeypatch.setattr(sonixos, "syncfs", lambda p: None)
    stage = sonixos.stage_databases(dev.mount, tmp_path / "stage")
    con = sqlite3.connect(stage / "podcast.db")
    con.execute("CREATE TABLE IF NOT EXISTS EXTRA(x BLOB)")
    con.executemany("INSERT INTO EXTRA VALUES (?)", [(os.urandom(3000),) for _ in range(50)])
    con.commit()
    con.close()
    card = dev.mount / LOCAL / "podcast.db"
    ino = os.stat(card).st_ino
    assert publish_databases(dev.mount, stage) == ["podcast.db"]
    assert os.stat(card).st_ino == ino
    assert card.read_bytes() == (stage / "podcast.db").read_bytes()
