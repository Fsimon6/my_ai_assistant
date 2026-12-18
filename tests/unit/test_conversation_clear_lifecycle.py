# -*- coding: utf-8 -*-
"""Conversation Clear lifecycle coverage (service + helper + actual route wait)."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.database.base import Base
from backend.models.character import AICharacter, Conversation, Text
from backend.services import character_service as char_mod
from backend.services import conversation_service as conv_mod
from backend.services.conversation_service import (
    SOURCE_CHAT,
    bump_conversation_pair_generation,
    conversation_service as conv,
    get_conversation_pair_generation,
    get_conversation_pair_lock,
)
from backend.api.v1 import characters as characters_api

TEST_USER = 991001
OTHER_USER = 991002
TEST_CHAR = 8101
OTHER_CHAR = 8102


@pytest.fixture()
def temp_db(tmp_path, monkeypatch):
    engine = create_engine(
        'sqlite:///%s' % (tmp_path / 'clear-lifecycle.db').as_posix(),
        connect_args={'check_same_thread': False},
    )
    session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    monkeypatch.setattr(conv_mod, 'SessionLocal', session)
    monkeypatch.setattr(char_mod, 'SessionLocal', session)
    Base.metadata.create_all(bind=engine)
    yield engine, session
    engine.dispose()


def _conversation(db, user_id=TEST_USER, character_id=TEST_CHAR):
    row = Conversation(user_id=user_id, character_id=character_id, title='', texts=[])
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _text(db, conversation_id, content='message'):
    row = Text(
        conversation_id=conversation_id,
        role='user',
        content=content,
        model='test-model',
        meta_info={'source': SOURCE_CHAT},
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def test_clear_deletes_all_matching_texts_and_conversations(temp_db):
    _engine, session = temp_db
    db = session()
    try:
        first = _conversation(db)
        second = _conversation(db)
        decoy_user = _conversation(db, OTHER_USER, TEST_CHAR)
        decoy_char = _conversation(db, TEST_USER, OTHER_CHAR)
        _text(db, first.id)
        _text(db, second.id)
        _text(db, decoy_user.id)
        _text(db, decoy_char.id)

        assert conv.clear_conversation(
            TEST_USER, TEST_CHAR, conversation_ids=[first.id, second.id]) is True

        assert db.query(Text).filter(
            Text.conversation_id.in_([first.id, second.id])).count() == 0
        assert db.query(Conversation).filter(
            Conversation.id.in_([first.id, second.id])).count() == 0
        assert db.query(Text).filter(
            Text.conversation_id.in_([decoy_user.id, decoy_char.id])).count() == 2
        assert db.query(Conversation).filter(
            Conversation.id.in_([decoy_user.id, decoy_char.id])).count() == 2
    finally:
        db.close()


def test_clear_empty_conversation_ids_is_noop(temp_db):
    _engine, session = temp_db
    db = session()
    try:
        conv_row = _conversation(db)
        text_row = _text(db, conv_row.id)

        assert conv.clear_conversation(TEST_USER, TEST_CHAR, conversation_ids=[]) is True

        assert db.query(Conversation).filter(
            Conversation.id == conv_row.id).count() == 1
        assert db.query(Text).filter(Text.id == text_row.id).count() == 1
    finally:
        db.close()


def test_clear_does_not_delete_rows_outside_user_character_scope(temp_db):
    _engine, session = temp_db
    db = session()
    try:
        other_user = _conversation(db, OTHER_USER, TEST_CHAR)
        other_char = _conversation(db, TEST_USER, OTHER_CHAR)
        other_text = _text(db, other_user.id)
        other_char_text = _text(db, other_char.id)

        assert conv.clear_conversation(
            TEST_USER, TEST_CHAR,
            conversation_ids=[other_user.id, other_char.id]) is True

        assert db.query(Conversation).filter(
            Conversation.id.in_([other_user.id, other_char.id])).count() == 2
        assert db.query(Text).filter(
            Text.id.in_([other_text.id, other_char_text.id])).count() == 2
    finally:
        db.close()


def test_clear_then_get_or_create_creates_next_conversation(temp_db):
    _engine, session = temp_db
    db = session()
    try:
        old = _conversation(db)
        old_id = old.id
        _text(db, old_id)

        assert conv.clear_conversation(
            TEST_USER, TEST_CHAR, conversation_ids=[old_id]) is True
        assert db.query(Conversation).filter(
            Conversation.id == old_id).count() == 0

        new_id = conv.get_or_create_conversation_id(TEST_USER, TEST_CHAR)
        new_row = db.query(Conversation).filter(
            Conversation.id == new_id,
            Conversation.user_id == TEST_USER,
            Conversation.character_id == TEST_CHAR,
        ).one()
        assert new_row is not None
    finally:
        db.close()


def test_pair_generation_defaults_to_zero_and_increments():
    user_id = 991101
    character_id = 8201
    assert get_conversation_pair_generation(user_id, character_id) == 0
    first = bump_conversation_pair_generation(user_id, character_id)
    second = bump_conversation_pair_generation(user_id, character_id)
    assert first == 1
    assert second == 2
    assert get_conversation_pair_generation(user_id, character_id) > 0


def test_pair_lock_is_stable_for_same_key():
    lock_a = get_conversation_pair_lock(991102, 8202)
    lock_b = get_conversation_pair_lock(991102, 8202)
    lock_other = get_conversation_pair_lock(991103, 8202)
    assert lock_a is lock_b
    assert lock_a is not lock_other


def test_clear_route_waits_for_pair_lock_and_bumps_generation(temp_db, monkeypatch):
    _engine, session = temp_db
    db = session()
    try:
        character = AICharacter(
            name='clear-route-character',
            system_prompt='test',
            user_id=TEST_USER,
            is_active=True,
        )
        db.add(character)
        db.commit()
        db.refresh(character)
        conversation = _conversation(db, TEST_USER, character.id)
        text_row = _text(db, conversation.id)
        character_id = character.id
        conversation_id = conversation.id
        text_id = text_row.id
    finally:
        db.close()

    entered = asyncio.Event()
    original_getter = characters_api.get_conversation_pair_lock

    def observing_getter(user_id, char_id):
        lock = original_getter(user_id, char_id)
        entered.set()
        return lock

    monkeypatch.setattr(
        characters_api, 'get_conversation_pair_lock', observing_getter)

    async def scenario():
        lock = get_conversation_pair_lock(TEST_USER, character_id)
        await lock.acquire()
        before = get_conversation_pair_generation(TEST_USER, character_id)
        user = SimpleNamespace(id=TEST_USER)
        task = asyncio.create_task(characters_api.clear_character_conversation(
            str(character_id), current_user=user, db=None))
        try:
            await entered.wait()
            assert not task.done()
        finally:
            lock.release()

        result = await asyncio.wait_for(task, timeout=2)
        assert result.status_code == 200
        assert json.loads(result.body)['success'] is True
        after = get_conversation_pair_generation(TEST_USER, character_id)
        assert after == before + 1

        check = session()
        try:
            assert check.query(Conversation).filter(
                Conversation.id == conversation_id).count() == 0
            assert check.query(Text).filter(Text.id == text_id).count() == 0
        finally:
            check.close()

        # old-request protocol harness: the production guard is inline in routes.
        await lock.acquire()
        try:
            assert get_conversation_pair_generation(
                TEST_USER, character_id) != before
        finally:
            lock.release()

    asyncio.run(scenario())