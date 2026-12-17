import hashlib
import json

import pytest

from scripts.repair_us_sql_ascii_original_payloads import validate_archive_original


def _hash(data):
    canonical = json.dumps(data, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def test_validate_archive_original_accepts_entity_name_only_loss():
    original = {"entityName": "Moody’s\u00a0Corporation", "facts": {"us-gaap": {"A": 1}}}
    stored = {"entityName": "Moody?s?Corporation", "facts": {"us-gaap": {"A": 1}}}

    assert validate_archive_original("MCO", _hash(original), stored, original) == _hash(original)


def test_validate_archive_original_rejects_facts_difference():
    original = {"entityName": "Moody’s", "facts": {"us-gaap": {"A": 1}}}
    stored = {"entityName": "Moody?s", "facts": {"us-gaap": {"A": 2}}}

    with pytest.raises(ValueError, match="facts 不一致"):
        validate_archive_original("MCO", _hash(original), stored, original)


def test_validate_archive_original_rejects_additional_metadata_difference():
    original = {"entityName": "Moody’s", "cik": 51253, "facts": {}}
    stored = {"entityName": "Moody?s", "cik": 99999, "facts": {}}

    with pytest.raises(ValueError, match="差异不限于 entityName"):
        validate_archive_original("MCO", _hash(original), stored, original)


def test_validate_archive_original_rejects_source_hash_mismatch():
    original = {"entityName": "Moody’s", "facts": {}}
    stored = {"entityName": "Moody?s", "facts": {}}

    with pytest.raises(ValueError, match="归档原文哈希与 snapshot 不匹配"):
        validate_archive_original("MCO", "0" * 64, stored, original)
