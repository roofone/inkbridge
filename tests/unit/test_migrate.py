from inkbridge.storage.migrate import import_state


def test_imports_state_and_token_once(tmp_path):
    src = tmp_path / "import"
    src.mkdir()
    (src / "inkbridge.db").write_bytes(b"db")
    (src / "inkbridge.db-wal").write_bytes(b"wal")
    (src / "google-oauth-token.json").write_text("{}")
    db = tmp_path / "data" / "inkbridge.db"
    token = tmp_path / "data" / "google-oauth-token.json"

    copied = import_state(db, token, src)

    assert copied == ["inkbridge.db", "inkbridge.db-wal", "google-oauth-token.json"]
    assert db.read_bytes() == b"db"
    assert (tmp_path / "data" / "inkbridge.db-wal").read_bytes() == b"wal"
    assert token.read_text() == "{}"

    # Second start: state exists, the import folder is ignored and nothing is overwritten.
    db.write_bytes(b"newer")
    assert import_state(db, token, src) == []
    assert db.read_bytes() == b"newer"


def test_no_import_folder_or_no_db(tmp_path):
    db = tmp_path / "inkbridge.db"
    token = tmp_path / "t.json"
    assert import_state(db, token, None) == []
    assert import_state(db, token, tmp_path / "missing") == []
    empty = tmp_path / "empty"
    empty.mkdir()
    assert import_state(db, token, empty) == []
    assert not db.exists()
