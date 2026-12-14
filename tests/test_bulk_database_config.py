"""Bulk import must not reuse repository credentials or accept a shared database."""

import pytest

from scripts.simulate_mass_import import _bulk_database_url, _show_database

_DB = "hr_ai_robot_bulk"
_DSN = f"postgresql+asyncpg://fixture:demo%40secret@127.0.0.1:5432/{_DB}"


def test_accepts_local_dsn_without_printing_credentials(monkeypatch, capsys):
    monkeypatch.setenv("BULK_IMPORT_DATABASE_URL", _DSN)
    assert _bulk_database_url(_DB) == _DSN
    _show_database(_DB)
    assert capsys.readouterr().out == " 库：hr_ai_robot_bulk（本机压测库）\n"


@pytest.mark.parametrize(
    ("dsn", "db"),
    [
        ("", _DB),
        ("not-a-url", _DB),
        (_DSN.replace("127.0.0.1", "db.example.invalid"), _DB),
        (_DSN + "?host=db.example.invalid", _DB),
        (_DSN, "different_bulk"),
        (_DSN.replace(_DB, "production"), "production"),
        (_DSN.replace(":5432/", ":65536/"), _DB),
        (_DSN.replace("+asyncpg", "+psycopg"), _DB),
    ],
)
def test_rejects_nonisolated_or_invalid_dsn(monkeypatch, dsn, db):
    monkeypatch.setenv("BULK_IMPORT_DATABASE_URL", dsn)
    with pytest.raises(ValueError) as caught:
        _bulk_database_url(db)
    assert "demo" not in str(caught.value)
