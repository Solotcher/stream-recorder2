"""
channel_db Repository 패턴 단위 테스트 (Priority B6 — transactional 검증)
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.db.models import Channel
from app.db.session import SessionLocal, init_db
from app.utils.channel_db import (
    ChannelRepository,
    add_channel,
    delete_channel,
    get_all_channels,
    get_channel,
    update_channel,
)


def setup_module():
    """모듈 실행 전 DB 테이블 생성"""
    init_db()
    # 테스트 데이터 정리
    db = SessionLocal()
    try:
        db.query(Channel).delete()
        db.commit()
    finally:
        db.close()


def teardown_module():
    """모듈 실행 후 테스트 데이터 정리"""
    db = SessionLocal()
    try:
        db.query(Channel).delete()
        db.commit()
    finally:
        db.close()


def test_repository_get_all_empty():
    """빈 DB에서 get_all()이 빈 리스트 반환"""
    repo = ChannelRepository()
    assert repo.get_all() == []


def test_repository_add_and_get():
    """채널 추가 후 get_by_id()로 조회 가능"""
    repo = ChannelRepository()
    channel_data = {
        "id": "test_ch_add_1",
        "platform": "twitch",
        "name": "Test Streamer",
        "resolution": "best",
        "is_active": True,
    }
    assert repo.add(channel_data) is True
    fetched = repo.get_by_id("test_ch_add_1")
    assert fetched is not None
    assert fetched["name"] == "Test Streamer"
    assert fetched["platform"] == "twitch"


def test_repository_add_duplicate():
    """동일 ID 중복 추가 시 False 반환 (IntegrityError)"""
    repo = ChannelRepository()
    data = {"id": "dup_ch", "platform": "youtube", "name": "Dup"}
    repo.add(data)  # 첫 번째 추가
    assert repo.add(data) is False  # 중복 → False


def test_repository_update():
    """채널 정보 업데이트 검증"""
    repo = ChannelRepository()
    data = {"id": "update_ch", "platform": "twitch", "name": "Old Name", "resolution": "720p"}
    repo.add(data)
    assert repo.update("update_ch", {"name": "New Name", "resolution": "1080p"}) is True
    updated = repo.get_by_id("update_ch")
    assert updated["name"] == "New Name"
    assert updated["resolution"] == "1080p"


def test_repository_update_nonexistent():
    """존재하지 않는 채널 업데이트 시 False 반환"""
    repo = ChannelRepository()
    assert repo.update("nonexistent_ch", {"name": "Nope"}) is False


def test_repository_delete():
    """채널 삭제 검증"""
    repo = ChannelRepository()
    data = {"id": "delete_ch", "platform": "kick", "name": "Del Me"}
    repo.add(data)
    assert repo.get_by_id("delete_ch") is not None
    assert repo.delete("delete_ch") is True
    assert repo.get_by_id("delete_ch") is None


def test_repository_delete_nonexistent():
    """존재하지 않는 채널 삭제 시 False 반환"""
    repo = ChannelRepository()
    assert repo.delete("nonexistent_del") is False


def test_legacy_wrappers():
    """하위 호환 legacy 함수형 wrapper 검증"""
    add_channel({"id": "legacy_ch", "platform": "twitch", "name": "Legacy"})
    assert get_channel("legacy_ch") is not None
    assert update_channel("legacy_ch", {"name": "Legacy Updated"}) is True
    assert get_channel("legacy_ch")["name"] == "Legacy Updated"
    channels = get_all_channels()
    assert any(c["id"] == "legacy_ch" for c in channels)
    assert delete_channel("legacy_ch") is True
    assert get_channel("legacy_ch") is None


def test_concurrent_safety():
    """여러 CRUD 작업이 순차적으로 안전하게 동작"""
    repo = ChannelRepository()
    for i in range(10):
        ch_id = f"concurrent_test_{i}"
        assert repo.add({"id": ch_id, "platform": "test", "name": f"Test {i}"}) is True
    all_ch = repo.get_all()
    concurrent = [c for c in all_ch if c["id"].startswith("concurrent_test_")]
    assert len(concurrent) == 10
    # 정리
    for c in concurrent:
        repo.delete(c["id"])
