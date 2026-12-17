import hashlib
import json

from db import _serialize_original_payload


def test_original_payload_preserves_unicode_and_canonical_hash():
    raw_data = {
        "entityName": "Moody’s\u00a0Corporation",
        "facts": {"us-gaap": {"Example": {"label": "研发"}}},
    }
    canonical = json.dumps(raw_data, sort_keys=True, ensure_ascii=False, default=str)
    expected_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    payload = _serialize_original_payload(raw_data)

    assert payload.isascii()
    restored = json.loads(payload)
    assert restored == raw_data
    restored_canonical = json.dumps(restored, sort_keys=True, ensure_ascii=False, default=str)
    assert hashlib.sha256(restored_canonical.encode("utf-8")).hexdigest() == expected_hash


class _Cursor:
    def __init__(self):
        self.payload_params = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def execute(self, sql, params):
        if "INSERT INTO raw_snapshot_original_payload" in sql:
            self.payload_params = params

    def fetchall(self):
        return [(17,)]

    def fetchone(self):
        return self.payload_params[1], self.payload_params[2]


class _Connection:
    def __init__(self):
        self.cursor_instance = _Cursor()
        self.committed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def cursor(self):
        return self.cursor_instance

    def commit(self):
        self.committed = True


def test_snapshot_write_stores_original_payload_in_same_transaction(monkeypatch):
    import db

    connection = _Connection()
    monkeypatch.setattr(db, "Connection", lambda: connection)
    monkeypatch.setattr(db, "_check_db_encoding", lambda: "SQL_ASCII")
    raw_data = {"entityName": "ASSURED GUARANTY\u00a0LTD.", "facts": {}}
    content_hash = hashlib.sha256(
        json.dumps(raw_data, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()

    snapshot_id = db.get_or_create_raw_snapshot_version(
        stock_code="AGO",
        data_type="company_facts",
        source="sec_edgar",
        api_params={},
        content_hash=content_hash,
        raw_data=raw_data,
    )

    assert snapshot_id == 17
    assert connection.committed
    payload_params = connection.cursor_instance.payload_params
    assert payload_params[0] == 17
    assert payload_params[2] == content_hash
    assert payload_params[1].isascii()
    assert json.loads(payload_params[1]) == raw_data
