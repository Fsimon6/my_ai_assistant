# -*- coding: utf-8 -*-
"""Real-route stale-generation tests for Normal Chat and RAG streaming."""
import asyncio
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.api.v1 import characters as characters_api
from backend.api.v1 import rag as rag_api
from backend.database.base import Base
from backend.models.character import AICharacter, Conversation, Text
from backend.services import character_service as char_mod
from backend.services import conversation_service as conv_mod
from backend.services import llm_service
from backend.services.conversation_service import (
    conversation_service as conv,
    get_conversation_pair_generation,
    get_conversation_pair_lock,
)

NORMAL_USER = 992001
RAG_USER = 992002


@pytest.fixture()
def temp_db(tmp_path, monkeypatch):
    engine = create_engine(
        'sqlite:///%s' % (tmp_path / 'clear-real-routes.db').as_posix(),
        connect_args={'check_same_thread': False},
    )
    session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    monkeypatch.setattr(conv_mod, 'SessionLocal', session)
    monkeypatch.setattr(char_mod, 'SessionLocal', session)
    Base.metadata.create_all(bind=engine)
    yield engine, session
    engine.dispose()


def _character(db, user_id):
    row = AICharacter(
        name='real-route-character',
        system_prompt='test',
        user_id=user_id,
        api_key=None,
        model='test-model',
        is_active=True,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _conversation(db, user_id, character_id):
    row = Conversation(user_id=user_id, character_id=character_id, title='', texts=[])
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _text(db, conversation_id):
    row = Text(
        conversation_id=conversation_id,
        role='user',
        content='old message',
        model='test-model',
        meta_info={'source': 'chat'},
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _parse_events(chunks):
    events = []
    for chunk in chunks:
        if isinstance(chunk, bytes):
            chunk = chunk.decode('utf-8')
        for line in chunk.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return events


def _assert_stale_error(events):
    assert any(
        event.get('type') == 'error'
        and '对话已被清空' in event.get('error', '')
        for event in events
    ), events
    assert not any(event.get('type') == 'complete' for event in events), events


def _assert_clear_success(response):
    assert response.status_code == 200
    assert json.loads(response.body)['success'] is True


class _PairLockProbe:
    def __init__(self):
        self.getter_calls = 0
        self.acquire_attempts = 0
        self.acquired = 0
        self.released = 0
        self.guard_calls = 0
        self.guard_user_id = None
        self.guard_character_id = None
        self.guard_returned = None
        self.stale_event_count = 0
        self.locked_at_stale_event_yield = None
        self.real_lock = None
        self.order = []


class _ObservedPairLock:
    def __init__(self, real_lock, probe):
        self._real_lock = real_lock
        self._probe = probe

    async def acquire(self):
        self._probe.acquire_attempts += 1
        self._probe.order.append('acquire_attempt')
        acquired = await self._real_lock.acquire()
        self._probe.acquired += 1
        self._probe.order.append('acquired')
        return acquired

    def release(self):
        self._real_lock.release()
        self._probe.released += 1
        self._probe.order.append('released')


def _install_pair_lock_probe(monkeypatch, module, probe):
    real_getter = module.get_conversation_pair_lock

    def observed_getter(user_id, character_id):
        real_lock = real_getter(user_id, character_id)
        probe.getter_calls += 1
        probe.real_lock = real_lock
        probe.order.append('getter')
        return _ObservedPairLock(real_lock, probe)

    monkeypatch.setattr(module, 'get_conversation_pair_lock', observed_getter)


def _install_generation_probe(monkeypatch, module, probe):
    real_getter = module.get_conversation_pair_generation

    def observed_getter(user_id, character_id):
        generation = real_getter(user_id, character_id)
        probe.guard_calls += 1
        probe.guard_user_id = user_id
        probe.guard_character_id = character_id
        probe.guard_returned = generation
        probe.order.append('generation_guard')
        return generation

    monkeypatch.setattr(module, 'get_conversation_pair_generation', observed_getter)


async def _consume_with_stale_lock_observation(body_iterator, expected_lock, probe):
    chunks = []
    async for chunk in body_iterator:
        chunks.append(chunk)
        for event in _parse_events([chunk]):
            if (
                event.get('type') == 'error'
                and '对话已被清空' in event.get('error', '')
            ):
                probe.stale_event_count += 1
                probe.locked_at_stale_event_yield = expected_lock.locked()
                probe.order.append('stale_event_yield')
    return chunks


class _UnexpectedCompletionLLM:
    def __init__(self):
        self.completion_calls = 0

    async def chat_completion(self, **kwargs):
        self.completion_calls += 1
        raise AssertionError('stale Normal Chat request reached provider completion')


class _UnexpectedQueryRag:
    def __init__(self):
        self.query_calls = 0

    async def query_with_history(self, **kwargs):
        self.query_calls += 1
        raise AssertionError('stale RAG request reached retrieval')
        yield ''


def test_normal_chat_stale_stream_rejected_after_clear(temp_db, monkeypatch):
    _engine, session = temp_db
    db = session()
    try:
        character = _character(db, NORMAL_USER)
        conversation = _conversation(db, NORMAL_USER, character.id)
        text_row = _text(db, conversation.id)
        character_id = character.id
        conversation_id = conversation.id
        text_id = text_row.id
    finally:
        db.close()

    fake_llm = _UnexpectedCompletionLLM()
    monkeypatch.setattr(llm_service, 'get_llm', lambda: fake_llm)

    async def scenario():
        before = get_conversation_pair_generation(NORMAL_USER, character_id)
        main_mod = __import__('backend.main', fromlist=['speak_to_character_stream'])
        response = await main_mod.speak_to_character_stream(
            str(character_id),
            main_mod.SpeakRequest(
                message='stale normal chat', stream=True),
            current_user=__import__('types').SimpleNamespace(id=NORMAL_USER),
        )
        assert response.__class__.__name__ == 'StreamingResponse'

        clear_response = await characters_api.clear_character_conversation(
            str(character_id),
            current_user=__import__('types').SimpleNamespace(id=NORMAL_USER),
            db=None,
        )
        _assert_clear_success(clear_response)
        assert get_conversation_pair_generation(NORMAL_USER, character_id) == before + 1

        expected_lock = get_conversation_pair_lock(NORMAL_USER, character_id)
        lock_probe = _PairLockProbe()
        _install_pair_lock_probe(monkeypatch, main_mod, lock_probe)
        _install_generation_probe(monkeypatch, main_mod, lock_probe)

        chunks = await _consume_with_stale_lock_observation(
            response.body_iterator, expected_lock, lock_probe)
        _assert_stale_error(_parse_events(chunks))

        assert fake_llm.completion_calls == 0
        check = session()
        try:
            assert check.query(Conversation).filter(Conversation.id == conversation_id).count() == 0
            assert check.query(Text).filter(Text.id == text_id).count() == 0
            assert check.query(Conversation).filter(
                Conversation.user_id == NORMAL_USER,
                Conversation.character_id == character_id,
            ).count() == 0
            assert check.query(Text).count() == 0
        finally:
            check.close()

        assert lock_probe.getter_calls == 1
        assert lock_probe.acquire_attempts == 1
        assert lock_probe.acquired == 1
        assert lock_probe.guard_calls == 1
        assert lock_probe.guard_user_id == NORMAL_USER
        assert lock_probe.guard_character_id == character_id
        assert lock_probe.guard_returned == before + 1

        assert lock_probe.stale_event_count == 1
        assert lock_probe.locked_at_stale_event_yield is True

        assert lock_probe.released == 1
        assert lock_probe.real_lock is expected_lock
        assert expected_lock.locked() is False
        assert lock_probe.order == [
            'getter',
            'acquire_attempt',
            'acquired',
            'generation_guard',
            'stale_event_yield',
            'released',
        ]

    asyncio.run(scenario())


def test_rag_stream_stale_generator_rejected_after_clear(temp_db, monkeypatch):
    _engine, session = temp_db
    db = session()
    try:
        character = _character(db, RAG_USER)
        conversation = _conversation(db, RAG_USER, character.id)
        text_row = _text(db, conversation.id)
        character_id = character.id
        conversation_id = conversation.id
        text_id = text_row.id
    finally:
        db.close()

    fake_rag = _UnexpectedQueryRag()
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: fake_rag)

    async def scenario():
        before = get_conversation_pair_generation(RAG_USER, character_id)
        response = await rag_api.query_with_history(
            rag_api.QueryWithHistoryRequest(
                query='stale rag', stream=True, character_id=str(character_id)),
            current_user=__import__('types').SimpleNamespace(id=RAG_USER),
        )
        assert response.__class__.__name__ == 'StreamingResponse'

        clear_response = await characters_api.clear_character_conversation(
            str(character_id),
            current_user=__import__('types').SimpleNamespace(id=RAG_USER),
            db=None,
        )
        _assert_clear_success(clear_response)
        assert get_conversation_pair_generation(RAG_USER, character_id) == before + 1

        expected_lock = get_conversation_pair_lock(RAG_USER, character_id)
        lock_probe = _PairLockProbe()
        _install_pair_lock_probe(monkeypatch, rag_api, lock_probe)
        _install_generation_probe(monkeypatch, rag_api, lock_probe)

        chunks = await _consume_with_stale_lock_observation(
            response.body_iterator, expected_lock, lock_probe)
        _assert_stale_error(_parse_events(chunks))

        assert fake_rag.query_calls == 0
        check = session()
        try:
            assert check.query(Conversation).filter(Conversation.id == conversation_id).count() == 0
            assert check.query(Text).filter(Text.id == text_id).count() == 0
            assert check.query(Conversation).filter(
                Conversation.user_id == RAG_USER,
                Conversation.character_id == character_id,
            ).count() == 0
            assert check.query(Text).count() == 0
        finally:
            check.close()

        assert lock_probe.getter_calls == 1
        assert lock_probe.acquire_attempts == 1
        assert lock_probe.acquired == 1
        assert lock_probe.guard_calls == 1
        assert lock_probe.guard_user_id == RAG_USER
        assert lock_probe.guard_character_id == character_id
        assert lock_probe.guard_returned == before + 1

        assert lock_probe.stale_event_count == 1
        assert lock_probe.locked_at_stale_event_yield is True

        assert lock_probe.released == 1
        assert lock_probe.real_lock is expected_lock
        assert expected_lock.locked() is False
        assert lock_probe.order == [
            'getter',
            'acquire_attempt',
            'acquired',
            'generation_guard',
            'stale_event_yield',
            'released',
        ]

    asyncio.run(scenario())


class _BlockingCompletionLLM:
    def __init__(self, started, continue_event):
        self.started = started
        self.continue_event = continue_event
        self.completion_calls = 0

    async def chat_completion(self, **kwargs):
        self.completion_calls += 1
        self.started.set()
        await self.continue_event.wait()
        yield 'contention-response'


class _BlockingQueryRag:
    def __init__(self, started, continue_event):
        self.started = started
        self.continue_event = continue_event
        self.query_calls = 0

    async def query_with_history(self, **kwargs):
        self.query_calls += 1
        self.started.set()
        await self.continue_event.wait()
        yield 'rag-contention-response'


class _ClearLockProbe:
    def __init__(self, allow_clear_body):
        self.getter_calls = 0
        self.acquire_attempts = 0
        self.acquired = 0
        self.released = 0
        self.real_lock = None
        self.attempted_event = asyncio.Event()
        self.acquired_event = asyncio.Event()
        self.allow_clear_body = allow_clear_body
        self.order = []


class _ObservedClearLock:
    def __init__(self, real_lock, probe):
        self._real_lock = real_lock
        self._probe = probe

    async def __aenter__(self):
        self._probe.acquire_attempts += 1
        self._probe.order.append('clear_acquire_attempt')
        self._probe.attempted_event.set()
        await self._real_lock.acquire()
        self._probe.acquired += 1
        self._probe.order.append('clear_acquired')
        self._probe.acquired_event.set()
        try:
            await self._probe.allow_clear_body.wait()
        except BaseException:
            self._real_lock.release()
            self._probe.released += 1
            self._probe.order.append('clear_cancelled_released')
            raise
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self._real_lock.release()
        self._probe.released += 1
        self._probe.order.append('clear_released')
        return False


def _install_clear_lock_probe(monkeypatch, probe):
    real_getter = characters_api.get_conversation_pair_lock

    def observed_getter(user_id, character_id):
        real_lock = real_getter(user_id, character_id)
        probe.getter_calls += 1
        probe.real_lock = real_lock
        probe.order.append('clear_getter')
        return _ObservedClearLock(real_lock, probe)

    monkeypatch.setattr(
        characters_api, 'get_conversation_pair_lock', observed_getter)


async def _consume_body(body_iterator):
    return [chunk async for chunk in body_iterator]


def test_normal_chat_active_request_blocks_clear_until_completion(temp_db, monkeypatch):
    _engine, session = temp_db
    db = session()
    try:
        character = _character(db, NORMAL_USER)
        conversation = _conversation(db, NORMAL_USER, character.id)
        _text(db, conversation.id)
        character_id = character.id
        conversation_id = conversation.id
    finally:
        db.close()

    provider_started = asyncio.Event()
    provider_continue = asyncio.Event()
    allow_clear_body = asyncio.Event()
    fake_llm = _BlockingCompletionLLM(provider_started, provider_continue)
    monkeypatch.setattr(llm_service, 'get_llm', lambda: fake_llm)

    async def scenario():
        before = get_conversation_pair_generation(NORMAL_USER, character_id)
        main_mod = __import__('backend.main', fromlist=['speak_to_character_stream'])
        response = await main_mod.speak_to_character_stream(
            str(character_id),
            main_mod.SpeakRequest(message='active contention', stream=True),
            current_user=__import__('types').SimpleNamespace(id=NORMAL_USER),
        )
        assert response.__class__.__name__ == 'StreamingResponse'

        expected_lock = get_conversation_pair_lock(NORMAL_USER, character_id)
        generator_probe = _PairLockProbe()
        _install_pair_lock_probe(monkeypatch, main_mod, generator_probe)
        clear_probe = _ClearLockProbe(allow_clear_body)
        old_task = asyncio.create_task(_consume_body(response.body_iterator))
        clear_task = None
        try:
            await asyncio.wait_for(provider_started.wait(), timeout=5.0)
            assert generator_probe.getter_calls == 1
            assert generator_probe.acquire_attempts == 1
            assert generator_probe.acquired == 1
            assert generator_probe.real_lock is expected_lock
            assert expected_lock.locked() is True

            check = session()
            try:
                assert check.query(Conversation).filter(
                    Conversation.id == conversation_id).count() == 1
                assert check.query(Text).count() == 1
            finally:
                check.close()

            _install_clear_lock_probe(monkeypatch, clear_probe)
            clear_task = asyncio.create_task(
                characters_api.clear_character_conversation(
                    str(character_id),
                    current_user=__import__('types').SimpleNamespace(id=NORMAL_USER),
                    db=None,
                )
            )

            await asyncio.wait_for(clear_probe.attempted_event.wait(), timeout=5.0)
            assert clear_probe.getter_calls == 1
            assert clear_probe.acquire_attempts == 1
            assert clear_probe.acquired == 0
            assert clear_probe.real_lock is expected_lock
            assert not clear_probe.acquired_event.is_set()
            assert not clear_task.done()
            assert expected_lock.locked() is True

            provider_continue.set()
            old_chunks = await asyncio.wait_for(old_task, timeout=5.0)
            old_events = _parse_events(old_chunks)
            assert any(event.get('type') == 'complete' for event in old_events)
            assert not any(event.get('type') == 'error' for event in old_events)
            assert fake_llm.completion_calls == 1

            await asyncio.wait_for(clear_probe.acquired_event.wait(), timeout=5.0)
            assert clear_probe.acquired == 1
            assert clear_probe.real_lock is expected_lock
            assert generator_probe.real_lock is expected_lock
            assert expected_lock.locked() is True

            check = session()
            try:
                assert check.query(Conversation).filter(
                    Conversation.id == conversation_id).count() == 1
                assert check.query(Text).filter(
                    Text.conversation_id == conversation_id).count() == 2
            finally:
                check.close()

            allow_clear_body.set()
            clear_response = await asyncio.wait_for(clear_task, timeout=5.0)
            _assert_clear_success(clear_response)

            assert get_conversation_pair_generation(
                NORMAL_USER, character_id) == before + 1
            check = session()
            try:
                assert check.query(Conversation).filter(
                    Conversation.id == conversation_id).count() == 0
                assert check.query(Text).count() == 0
            finally:
                check.close()

            assert generator_probe.released == 1
            assert clear_probe.released == 1
            assert expected_lock.locked() is False
            assert generator_probe.order == [
                'getter', 'acquire_attempt', 'acquired', 'released',
            ]
            assert clear_probe.order == [
                'clear_getter',
                'clear_acquire_attempt',
                'clear_acquired',
                'clear_released',
            ]
        finally:
            provider_continue.set()
            allow_clear_body.set()
            for task in (old_task, clear_task):
                if task is not None and not task.done():
                    task.cancel()
            tasks = [task for task in (old_task, clear_task) if task is not None]
            await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(scenario())


def test_rag_active_query_blocks_clear_until_completion(temp_db, monkeypatch):
    _engine, session = temp_db
    db = session()
    try:
        character = _character(db, RAG_USER)
        conversation = _conversation(db, RAG_USER, character.id)
        _text(db, conversation.id)
        character_id = character.id
        conversation_id = conversation.id
    finally:
        db.close()

    query_started = asyncio.Event()
    query_continue = asyncio.Event()
    allow_clear_body = asyncio.Event()
    fake_rag = _BlockingQueryRag(query_started, query_continue)
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: fake_rag)

    async def scenario():
        before = get_conversation_pair_generation(RAG_USER, character_id)
        response = await rag_api.query_with_history(
            rag_api.QueryWithHistoryRequest(
                query='active rag contention', stream=True,
                character_id=str(character_id)),
            current_user=__import__('types').SimpleNamespace(id=RAG_USER),
        )
        assert response.__class__.__name__ == 'StreamingResponse'

        expected_lock = get_conversation_pair_lock(RAG_USER, character_id)
        generator_probe = _PairLockProbe()
        _install_pair_lock_probe(monkeypatch, rag_api, generator_probe)
        clear_probe = _ClearLockProbe(allow_clear_body)
        old_task = asyncio.create_task(_consume_body(response.body_iterator))
        clear_task = None
        try:
            await asyncio.wait_for(query_started.wait(), timeout=5.0)
            assert generator_probe.getter_calls == 1
            assert generator_probe.acquire_attempts == 1
            assert generator_probe.acquired == 1
            assert generator_probe.real_lock is expected_lock
            assert expected_lock.locked() is True

            check = session()
            try:
                assert check.query(Conversation).filter(
                    Conversation.id == conversation_id).count() == 1
                assert check.query(Text).count() == 1
            finally:
                check.close()

            _install_clear_lock_probe(monkeypatch, clear_probe)
            clear_task = asyncio.create_task(
                characters_api.clear_character_conversation(
                    str(character_id),
                    current_user=__import__('types').SimpleNamespace(id=RAG_USER),
                    db=None,
                )
            )

            await asyncio.wait_for(clear_probe.attempted_event.wait(), timeout=5.0)
            assert clear_probe.getter_calls == 1
            assert clear_probe.acquire_attempts == 1
            assert clear_probe.acquired == 0
            assert clear_probe.real_lock is expected_lock
            assert not clear_probe.acquired_event.is_set()
            assert not clear_task.done()
            assert expected_lock.locked() is True

            query_continue.set()
            old_chunks = await asyncio.wait_for(old_task, timeout=5.0)
            old_events = _parse_events(old_chunks)
            assert any(event.get('type') == 'complete' for event in old_events)
            assert not any(event.get('type') == 'error' for event in old_events)
            assert fake_rag.query_calls == 1

            await asyncio.wait_for(clear_probe.acquired_event.wait(), timeout=5.0)
            assert clear_probe.acquired == 1
            assert clear_probe.real_lock is expected_lock
            assert generator_probe.real_lock is expected_lock
            assert expected_lock.locked() is True

            check = session()
            try:
                assert check.query(Conversation).filter(
                    Conversation.id == conversation_id).count() == 1
                assert check.query(Text).filter(
                    Text.conversation_id == conversation_id).count() == 2
            finally:
                check.close()

            allow_clear_body.set()
            clear_response = await asyncio.wait_for(clear_task, timeout=5.0)
            _assert_clear_success(clear_response)

            assert get_conversation_pair_generation(RAG_USER, character_id) == before + 1
            check = session()
            try:
                assert check.query(Conversation).filter(
                    Conversation.id == conversation_id).count() == 0
                assert check.query(Text).count() == 0
            finally:
                check.close()

            assert generator_probe.released == 1
            assert clear_probe.released == 1
            assert expected_lock.locked() is False
            assert generator_probe.order == [
                'getter', 'acquire_attempt', 'acquired', 'released',
            ]
            assert clear_probe.order == [
                'clear_getter',
                'clear_acquire_attempt',
                'clear_acquired',
                'clear_released',
            ]
        finally:
            query_continue.set()
            allow_clear_body.set()
            for task in (old_task, clear_task):
                if task is not None and not task.done():
                    task.cancel()
            tasks = [task for task in (old_task, clear_task) if task is not None]
            await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(scenario())