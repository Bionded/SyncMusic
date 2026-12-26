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
    stamp = os.stat(local / "library.db").st_mtime_ns
    s = await _commit(dev, m)
    assert not s.data.get("commit_warnings")
    assert os.stat(local / "library.db").st_mtime_ns == stamp
    (local / "library.db-journal").write_bytes(b"x" * 512)  # an unfinished write still forces one
    await _commit(dev, m)
    assert os.stat(local / "library.db").st_mtime_ns != stamp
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
    # the likely cause, linked to the recommendation in the UI
    assert "Detect changes" in warnings[0]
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
    stamp = os.stat(dev.mount / LOCAL / "library.db").st_mtime_ns
    m2, _ = await _music(dev, tmp_path, ["Зозуля"])
    assert os.stat(dev.mount / LOCAL / "library.db").st_mtime_ns != stamp  # library.db was written
    assert cache.read_bytes() == b"cover cache"


def _bigger(stage, name: str, rows: int) -> None:
    con = sqlite3.connect(stage / name)
    con.execute("CREATE TABLE IF NOT EXISTS EXTRA(x BLOB)")
    con.executemany("INSERT INTO EXTRA VALUES (?)", [(os.urandom(3000),) for _ in range(rows)])
    con.commit()
    con.close()


def test_a_database_that_fits_is_overwritten_in_place_at_the_card_size(tmp_path, monkeypatch):
    """A player with a stale view of the card writes its old entry back after unplugging: written in place at the
    same size, the entry it writes back is the same one."""
    dev = _dev(tmp_path)
    monkeypatch.setattr(sonixos, "syncfs", lambda p: None)
    card = dev.mount / LOCAL / "library.db"
    stage = sonixos.stage_databases(dev.mount, tmp_path / "stage")
    _bigger(stage, "library.db", 50)
    assert publish_databases(dev.mount, stage) == ["library.db"]
    size, ino = card.stat().st_size, card.stat().st_ino
    assert size % (1 << 20) == 0 and size > (stage / "library.db").stat().st_size
    assert damage_of(card) is None

    stage = sonixos.stage_databases(dev.mount, tmp_path / "stage")
    _bigger(stage, "library.db", 20)  # grows, still fits
    assert publish_databases(dev.mount, stage) == ["library.db"]
    assert (card.stat().st_size, card.stat().st_ino) == (size, ino)
    assert damage_of(card) is None
    assert len(_q(dev, "library.db", "SELECT x FROM EXTRA")) == 70

    stage = sonixos.stage_databases(dev.mount, tmp_path / "stage")
    con = sqlite3.connect(stage / "library.db")
    con.execute("DROP TABLE EXTRA")
    con.execute("VACUUM")  # smaller: never shrunk on the card
    con.close()
    assert publish_databases(dev.mount, stage) == ["library.db"]
    assert (card.stat().st_size, card.stat().st_ino) == (size, ino)
    assert damage_of(card) is None


def test_a_growing_database_moves_the_old_one_aside(tmp_path, monkeypatch):
    """Bigger than the card file: the old file is renamed aside (the player's stale entry lands on it), the new
    one comes from a file the player never knew."""
    dev = _dev(tmp_path)
    monkeypatch.setattr(sonixos, "syncfs", lambda p: None)
    local = dev.mount / LOCAL
    old_ino = (local / "podcast.db").stat().st_ino
    old = (local / "podcast.db").read_bytes()
    stage = sonixos.stage_databases(dev.mount, tmp_path / "stage")
    _bigger(stage, "podcast.db", 50)
    assert publish_databases(dev.mount, stage) == ["podcast.db"]
    assert (local / "podcast.db.old").stat().st_ino == old_ino
    assert (local / "podcast.db.old").read_bytes() == old
    assert not (local / "podcast.db.tmp").exists()
    assert len(_q(dev, "podcast.db", "SELECT x FROM EXTRA")) == 50


def test_pad_database_adds_free_pages_sqlite_accepts(tmp_path):
    db = tmp_path / "x.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE t(x BLOB)")
    con.executemany("INSERT INTO t VALUES (?)", [(os.urandom(3000),) for _ in range(30)])
    # an existing freelist stays linked behind the new pages
    con.execute("DELETE FROM t WHERE rowid % 3 = 0")
    con.commit()
    free = con.execute("PRAGMA freelist_count").fetchone()[0]
    pages = con.execute("PRAGMA page_count").fetchone()[0]
    con.close()
    assert free
    sonixos.pad_database(db, 4096 * 3000)  # more than one freelist trunk
    assert db.stat().st_size == 4096 * 3000
    con = sqlite3.connect(db)
    assert con.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert con.execute("PRAGMA page_count").fetchone()[0] == 3000
    assert con.execute("PRAGMA freelist_count").fetchone()[0] == free + 3000 - pages
    con.executemany("INSERT INTO t VALUES (?)", [(os.urandom(3000),) for _ in range(200)])
    con.commit()  # the player writing into it reuses the free pages: the file does not change size
    assert con.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    con.close()
    assert db.stat().st_size == 4096 * 3000


async def test_emptied_library_db_is_reported_damaged_and_rebuilt(tmp_path):
    """A library.db that is a valid database but lost our songs and playlists (its hearts still there) is damage,
    not a player reset: reported, nothing read from it, rebuilt with the library's hearts and playlists."""
    dev = _dev(tmp_path)
    m, _ = await _music(dev, tmp_path, ["Зірка", "Зозуля", "Зима"])
    a, b = (next(e for e in m.items.values() if e.meta["title"] == t) for t in ("Зірка", "Зозуля"))
    starred = {a.ref.key(): True, b.ref.key(): True}
    mix = [DevicePlaylist(name="Вечір", refs=[b.ref, a.ref])]
    await _commit(dev, m, starred=starred, playlists=mix)
    db = dev.mount / LOCAL / "library.db"
    hearts = _q(dev, "library.db", "SELECT * FROM FAVOURITES")
    assert len(hearts) == 2
    db.unlink()
    sonixos._create(db)
    con = sqlite3.connect(db)
    con.executemany(f"INSERT INTO FAVOURITES VALUES ({','.join('?' * len(hearts[0]))})", hearts)
    con.commit()
    con.close()
    assert damage_of(db) is None  # structurally fine
    (dev.mount / LOCAL / "library.db-journal").write_bytes(b"")

    warnings = await dev.feedback_warnings()
    assert len(warnings) == 1 and "damaged (emptied: 0 of the 3 songs" in warnings[0]
    assert "Detect changes" in warnings[0]
    fb = await dev.read_feedback(m)
    assert not fb.stars and not fb.plays

    s = await _commit(dev, m, starred=starred, playlists=mix)
    assert not s.data.get("commit_warnings")
    assert _q(dev, "library.db", "SELECT COUNT(*) FROM MEDIA_TABLE") == [(3,)]
    assert len(_q(dev, "library.db", "SELECT path FROM FAVOURITES")) == 2
    assert [r[0] for r in _q(dev, "library.db", 'SELECT path FROM "M3U_Вечір" ORDER BY idx')] == [
        f"/mnt/sd_0/{b.path}",
        f"/mnt/sd_0/{a.path}",
    ]
    assert await dev.feedback_warnings() == []


def test_damage_of_finds_our_playlists_missing(tmp_path):
    dev = _dev(tmp_path)
    db = dev.mount / LOCAL / "library.db"
    assert damage_of(db, (0, frozenset({"M3U_Вечір"}))) == "emptied: none of its 1 playlists"
    sonixos.write_playlist_tables(dev.mount, {"Вечір": []}, set(), tmp_path / "backup")
    assert damage_of(db, (0, frozenset({"M3U_Вечір"}))) is None


async def test_a_reset_player_database_names_detect_changes(tmp_path):
    """a player reset clears library.db and turns Detect changes back on: the warning says to turn it off again
    (the shared reset warning of Compás does not, Compás has no such setting)."""
    dev = _dev(tmp_path)
    m, _ = await _music(dev, tmp_path, ["Зірка"])
    await _commit(dev, m)
    (dev.mount / LOCAL / "library.db").unlink()
    warnings = await dev.feedback_warnings()
    assert warnings == [sonixos.SONIXOS_DB_RESET_WARNING]
    assert (
        warnings[0].startswith(sonixos.PLAYER_DB_RESET_WARNING) and "Detect changes" in warnings[0]
    )
    assert "Detect changes" not in sonixos.PLAYER_DB_RESET_WARNING
