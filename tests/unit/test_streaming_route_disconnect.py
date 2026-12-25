# -*- coding: utf-8 -*-
"""Normal Chat route ASGI disconnect lifecycle evidence (CASE_1).

The test uses an isolated SQLite database and a blocking Fake LLM. It drives
the real route-created _OwnedStreamingResponse through ASGI receive/send and
injects http.disconnect only after the Fake LLM has entered its await.
"""
import asyncio
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend import main as main_mod
from backend.database.base import Base
from backend.models.character import AICharacter, Conversation, Text
from backend.services import character_service as char_mod
from backend.services import conversation_service as conv_mod
from backend.services import llm_service

USER_ID = 993001


def _scope():
    return {
        'type': 'http',
        'asgi': {'version': '3.0'},
        'http_version': '1.1',
        'method': 'POST',
        'scheme': 'http',
        'path': '/api/v1/characters/1/speak/stream',
        'raw_path': b'/api/v1/characters/1/speak/stream',
        'query_string': b'',
        'root_path': '',
        'headers': [],
        'client': ('test', 1),
        'server': ('test', 80),
    }


@pytest.fixture()
def temp_db(tmp_path, monkeypatch):
    engine = create_engine(
        'sqlite:///%s' % (tmp_path / 'route-disconnect.db').as_posix(),
        connect_args={'check_same_thread': False},
    )
    session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    monkeypatch.setattr(conv_mod, 'SessionLocal', session)
    monkeypatch.setattr(char_mod, 'SessionLocal', session)
    Base.metadata.create_all(bind=engine)
    yield engine, session
    engine.dispose()


class _LockProbe:
    def __init__(self, label, order):
        self.label = label
        self.order = order
        self.getter_calls = 0
        self.acquire_attempts = 0
        self.acquired = 0
        self.released = 0
        self.real_lock = None


class _ObservedLock:
    def __init__(self, real_lock, probe):
        self._real_lock = real_lock
        self._probe = probe

    async def acquire(self):
        self._probe.acquire_attempts += 1
        self._probe.order.append('%s_acquire_attempt' % self._probe.label)
        acquired = await self._real_lock.acquire()
        self._probe.acquired += 1
        self._probe.order.append('%s_acquired' % self._probe.label)
        return acquired

    def release(self):
        self._real_lock.release()
        self._probe.released += 1
        self._probe.order.append('%s_released' % self._probe.label)


def _install_lock_probe(monkeypatch, module, attr, probe):
    real_getter = getattr(module, attr)

    def observed_getter(*args):
        real_lock = real_getter(*args)
        probe.getter_calls += 1
        probe.real_lock = real_lock
        probe.order.append('%s_getter' % probe.label)
        return _ObservedLock(real_lock, probe)

    monkeypatch.setattr(module, attr, observed_getter)


class _BlockingChatLLM:
    def __init__(self):
        self.started = asyncio.Event()
        self.continue_event = asyncio.Event()
        self.finally_seen = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.completion_calls = 0
        self.completed = False

    async def chat_completion(self, **kwargs):
        self.completion_calls += 1
        self.started.set()
        try:
            await self.continue_event.wait()
            self.completed = True
            yield 'should-not-be-sent'
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        finally:
            self.finally_seen.set()


def test_normal_chat_route_asgi_disconnect_releases_locks_and_persists_failed_user(
        temp_db, monkeypatch):
    _engine, session = temp_db
    db = session()
    try:
        character = AICharacter(
            name='route-disconnect-character',
            system_prompt='test',
            user_id=USER_ID,
            api_key=None,
            model='test-model',
            is_active=True,
        )
        db.add(character)
        db.commit()
        db.refresh(character)
        conversation = Conversation(
            user_id=USER_ID,
            character_id=character.id,
            title='',
            texts=[],
        )
        db.add(conversation)
        db.commit()
        db.refresh(conversation)
        character_id = character.id
        conversation_id = conversation.id
    finally:
        db.close()

    fake_llm = _BlockingChatLLM()
    monkeypatch.setattr(llm_service, 'get_llm', lambda: fake_llm)

    order = []
    pair_probe = _LockProbe('pair', order)
    conv_probe = _LockProbe('conv', order)
    _install_lock_probe(
        monkeypatch, main_mod, 'get_conversation_pair_lock', pair_probe)
    _install_lock_probe(
        monkeypatch, main_mod, 'get_conversation_lock', conv_probe)

    request_seen = False
    request_delivered = asyncio.Event()
    start_sent = asyncio.Event()
    disconnect_delivered = asyncio.Event()
    response_messages = []

    async def receive():
        nonlocal request_seen
        if not request_seen:
            request_seen = True
            request_delivered.set()
            return {
                'type': 'http.request',
                'body': b'',
                'more_body': False,
            }
        await fake_llm.started.wait()
        disconnect_delivered.set()
        return {'type': 'http.disconnect'}

    async def send(message):
        response_messages.append(message)
        if message['type'] == 'http.response.start':
            start_sent.set()

    async def scenario():
        response = await main_mod.speak_to_character_stream(
            str(character_id),
            main_mod.SpeakRequest(
                message='disconnect during provider await',
                stream=True,
            ),
            current_user=SimpleNamespace(id=USER_ID),
        )
        assert isinstance(response, main_mod._OwnedStreamingResponse)

        task = asyncio.create_task(response(_scope(), receive, send))
        try:
            await asyncio.wait_for(request_delivered.wait(), timeout=5.0)
            await asyncio.wait_for(start_sent.wait(), timeout=5.0)
            await asyncio.wait_for(fake_llm.started.wait(), timeout=5.0)
            await asyncio.wait_for(disconnect_delivered.wait(), timeout=5.0)
            await asyncio.wait_for(task, timeout=5.0)
        finally:
            fake_llm.continue_event.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return response, task

    response, task = asyncio.run(scenario())

    assert disconnect_delivered.is_set()
    assert task.done()
    assert task.cancelled() is False
    assert task.exception() is None

    assert response._close_state == 'SUCCEEDED'
    assert response._owned_iterator.ag_frame is None

    assert fake_llm.completion_calls == 1
    assert fake_llm.completed is False
    assert fake_llm.finally_seen.is_set() is True

    assert pair_probe.getter_calls == 1
    assert pair_probe.acquire_attempts == 1
    assert pair_probe.acquired == 1
    assert pair_probe.released == 1
    assert pair_probe.real_lock is not None
    assert pair_probe.real_lock.locked() is False

    assert conv_probe.getter_calls == 1
    assert conv_probe.acquire_attempts == 1
    assert conv_probe.acquired == 1
    assert conv_probe.released == 1
    assert conv_probe.real_lock is not None
    assert conv_probe.real_lock.locked() is False

    assert order.index('pair_acquire_attempt') < order.index('conv_acquire_attempt')
    assert order.index('conv_released') < order.index('pair_released')

    check = session()
    try:
        texts = check.query(Text).filter(
            Text.conversation_id == conversation_id,
        ).order_by(Text.id.asc()).all()
        assert [row.role for row in texts] == ['user']
        assert texts[0].content == 'disconnect during provider await'
        assert texts[0].meta_info == {
            'source': 'chat',
            'status': 'failed',
        }
        assert check.query(Text).filter(
            Text.conversation_id == conversation_id,
            Text.role == 'assistant',
        ).count() == 0
        conversations = check.query(Conversation).filter(
            Conversation.user_id == USER_ID,
            Conversation.character_id == character_id,
        ).all()
        assert [row.id for row in conversations] == [conversation_id]
    finally:
        check.close()


class _BlockingRagQuery:
    def __init__(self):
        self.started = asyncio.Event()
        self.continue_event = asyncio.Event()
        self.finally_seen = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.generator_exit = asyncio.Event()
        self.query_calls = 0
        self.completed = False

    async def query_with_history(self, **kwargs):
        self.query_calls += 1
        self.started.set()
        try:
            await self.continue_event.wait()
            self.completed = True
            yield 'should-not-be-sent'
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        except GeneratorExit:
            self.generator_exit.set()
            raise
        finally:
            self.finally_seen.set()


def test_rag_query_with_history_route_asgi_disconnect_releases_locks_and_persists_failed_user(
        temp_db, monkeypatch):
    from backend.api.v1 import rag as rag_api

    rag_user_id = 993002
    _engine, session = temp_db
    db = session()
    try:
        character = AICharacter(
            name='rag-route-disconnect-character',
            system_prompt='test',
            user_id=rag_user_id,
            api_key=None,
            model='test-model',
            is_active=True,
        )
        db.add(character)
        db.commit()
        db.refresh(character)
        conversation = Conversation(
            user_id=rag_user_id,
            character_id=character.id,
            title='',
            texts=[],
        )
        db.add(conversation)
        db.commit()
        db.refresh(conversation)
        character_id = character.id
        conversation_id = conversation.id
    finally:
        db.close()

    fake_rag = _BlockingRagQuery()
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: fake_rag)

    order = []
    pair_probe = _LockProbe('pair', order)
    conv_probe = _LockProbe('conv', order)
    _install_lock_probe(
        monkeypatch, rag_api, 'get_conversation_pair_lock', pair_probe)
    _install_lock_probe(
        monkeypatch, rag_api, 'get_conversation_lock', conv_probe)

    request_seen = False
    request_delivered = asyncio.Event()
    start_sent = asyncio.Event()
    disconnect_delivered = asyncio.Event()
    response_messages = []

    async def receive():
        nonlocal request_seen
        if not request_seen:
            request_seen = True
            request_delivered.set()
            return {
                'type': 'http.request',
                'body': b'',
                'more_body': False,
            }
        await fake_rag.started.wait()
        disconnect_delivered.set()
        return {'type': 'http.disconnect'}

    async def send(message):
        response_messages.append(message)
        if message['type'] == 'http.response.start':
            start_sent.set()

    async def scenario():
        response = await rag_api.query_with_history(
            rag_api.QueryWithHistoryRequest(
                query='disconnect during rag provider await',
                stream=True,
                character_id=str(character_id),
            ),
            current_user=SimpleNamespace(id=rag_user_id),
        )
        assert isinstance(response, main_mod._OwnedStreamingResponse)

        task = asyncio.create_task(response(_scope(), receive, send))
        try:
            await asyncio.wait_for(request_delivered.wait(), timeout=5.0)
            await asyncio.wait_for(start_sent.wait(), timeout=5.0)
            await asyncio.wait_for(fake_rag.started.wait(), timeout=5.0)
            await asyncio.wait_for(disconnect_delivered.wait(), timeout=5.0)
            await asyncio.wait_for(task, timeout=5.0)
        finally:
            fake_rag.continue_event.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return response, task

    response, task = asyncio.run(scenario())

    assert disconnect_delivered.is_set()
    assert task.done()
    assert task.cancelled() is False
    assert task.exception() is None

    assert response._close_state == 'SUCCEEDED'
    assert response._owned_iterator.ag_frame is None

    assert fake_rag.query_calls == 1
    assert fake_rag.completed is False
    assert fake_rag.finally_seen.is_set() is True
    assert (
        fake_rag.cancelled.is_set()
        or fake_rag.generator_exit.is_set()
    )

    assert pair_probe.getter_calls == 1
    assert pair_probe.acquire_attempts == 1
    assert pair_probe.acquired == 1
    assert pair_probe.released == 1
    assert pair_probe.real_lock is not None
    assert pair_probe.real_lock.locked() is False

    assert conv_probe.getter_calls == 1
    assert conv_probe.acquire_attempts == 1
    assert conv_probe.acquired == 1
    assert conv_probe.released == 1
    assert conv_probe.real_lock is not None
    assert conv_probe.real_lock.locked() is False

    assert order.index('pair_acquire_attempt') < order.index('conv_acquire_attempt')
    assert order.index('conv_released') < order.index('pair_released')

    check = session()
    try:
        texts = check.query(Text).filter(
            Text.conversation_id == conversation_id,
        ).order_by(Text.id.asc()).all()
        assert [row.role for row in texts] == ['user']
        assert texts[0].content == 'disconnect during rag provider await'
        assert texts[0].meta_info == {
            'source': 'rag',
            'status': 'failed',
        }
        assert check.query(Text).filter(
            Text.conversation_id == conversation_id,
            Text.role == 'assistant',
        ).count() == 0
        conversations = check.query(Conversation).filter(
            Conversation.user_id == rag_user_id,
            Conversation.character_id == character_id,
        ).all()
        assert [row.id for row in conversations] == [conversation_id]
    finally:
        check.close()


class _BlockingRagQueryStream:
    def __init__(self):
        self.started = asyncio.Event()
        self.continue_event = asyncio.Event()
        self.finally_seen = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.generator_exit = asyncio.Event()
        self.query_calls = 0
        self.completed = False

    async def rag_query(self, **kwargs):
        self.query_calls += 1
        self.started.set()
        try:
            await self.continue_event.wait()
            self.completed = True
            yield 'should-not-be-sent'
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        except GeneratorExit:
            self.generator_exit.set()
            raise
        finally:
            self.finally_seen.set()


class _ClearLockProbe:
    def __init__(self, label, order):
        self.label = label
        self.order = order
        self.getter_calls = 0
        self.acquire_attempts = 0
        self.acquired = 0
        self.released = 0
        self.real_lock = None
        self.attempted_event = asyncio.Event()


class _ObservedClearLock:
    def __init__(self, real_lock, probe):
        self._real_lock = real_lock
        self._probe = probe

    async def __aenter__(self):
        self._probe.acquire_attempts += 1
        self._probe.order.append('%s_acquire_attempt' % self._probe.label)
        self._probe.attempted_event.set()
        await self._real_lock.acquire()
        self._probe.acquired += 1
        self._probe.order.append('%s_acquired' % self._probe.label)
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self._real_lock.release()
        self._probe.released += 1
        self._probe.order.append('%s_released' % self._probe.label)


def _install_clear_lock_probe(monkeypatch, module, attr, probe):
    real_getter = getattr(module, attr)

    def observed_getter(*args):
        real_lock = real_getter(*args)
        probe.getter_calls += 1
        probe.real_lock = real_lock
        probe.order.append('%s_getter' % probe.label)
        return _ObservedClearLock(real_lock, probe)

    monkeypatch.setattr(module, attr, observed_getter)


def test_normal_chat_clear_during_asgi_disconnect(temp_db, monkeypatch):
    import json
    from backend.api.v1 import characters as characters_api

    clear_user_id = 993004
    _engine, session = temp_db
    db = session()
    try:
        character = AICharacter(
            name='clear-during-disconnect-character',
            system_prompt='test',
            user_id=clear_user_id,
            api_key=None,
            model='test-model',
            is_active=True,
        )
        db.add(character)
        db.commit()
        db.refresh(character)
        conversation = Conversation(
            user_id=clear_user_id,
            character_id=character.id,
            title='',
            texts=[],
        )
        db.add(conversation)
        db.commit()
        db.refresh(conversation)
        character_id = character.id
        old_conversation_id = conversation.id
    finally:
        db.close()

    fake_llm = _BlockingChatLLM()
    monkeypatch.setattr(llm_service, 'get_llm', lambda: fake_llm)

    order = []
    stream_pair = _LockProbe('stream_pair', order)
    stream_conv = _LockProbe('stream_conv', order)
    clear_pair = _ClearLockProbe('clear_pair', order)
    clear_conv = _ClearLockProbe('clear_conv', order)
    _install_lock_probe(
        monkeypatch, main_mod, 'get_conversation_pair_lock', stream_pair)
    _install_lock_probe(
        monkeypatch, main_mod, 'get_conversation_lock', stream_conv)
    _install_clear_lock_probe(
        monkeypatch, characters_api, 'get_conversation_pair_lock', clear_pair)
    _install_clear_lock_probe(
        monkeypatch, characters_api, 'get_conversation_lock', clear_conv)

    allow_disconnect = asyncio.Event()
    request_seen = False
    request_delivered = asyncio.Event()
    start_sent = asyncio.Event()
    disconnect_delivered = asyncio.Event()

    async def receive():
        nonlocal request_seen
        if not request_seen:
            request_seen = True
            request_delivered.set()
            return {
                'type': 'http.request',
                'body': b'',
                'more_body': False,
            }
        await fake_llm.started.wait()
        await allow_disconnect.wait()
        disconnect_delivered.set()
        return {'type': 'http.disconnect'}

    async def send(message):
        if message['type'] == 'http.response.start':
            start_sent.set()

    async def scenario():
        before_generation = conv_mod.get_conversation_pair_generation(
            clear_user_id, character_id)
        response = await main_mod.speak_to_character_stream(
            str(character_id),
            main_mod.SpeakRequest(
                message='clear during disconnect',
                stream=True,
            ),
            current_user=SimpleNamespace(id=clear_user_id),
        )
        assert isinstance(response, main_mod._OwnedStreamingResponse)

        response_task = asyncio.create_task(
            response(_scope(), receive, send))
        clear_task = None
        try:
            await asyncio.wait_for(request_delivered.wait(), timeout=5.0)
            await asyncio.wait_for(start_sent.wait(), timeout=5.0)
            await asyncio.wait_for(fake_llm.started.wait(), timeout=5.0)

            assert stream_pair.acquired == 1
            assert stream_conv.acquired == 1
            assert stream_pair.real_lock.locked() is True
            assert stream_conv.real_lock.locked() is True

            check = session()
            try:
                old_texts = check.query(Text).filter(
                    Text.conversation_id == old_conversation_id,
                ).order_by(Text.id.asc()).all()
                assert [row.role for row in old_texts] == ['user']
                assert old_texts[0].content == 'clear during disconnect'
                old_text_ids = [row.id for row in old_texts]
            finally:
                check.close()

            clear_task = asyncio.create_task(
                characters_api.clear_character_conversation(
                    str(character_id),
                    current_user=SimpleNamespace(id=clear_user_id),
                    db=None,
                )
            )

            await asyncio.wait_for(
                clear_pair.attempted_event.wait(), timeout=5.0)
            assert clear_task.done() is False
            assert clear_pair.acquired == 0
            assert clear_pair.real_lock is stream_pair.real_lock
            assert stream_pair.real_lock.locked() is True

            allow_disconnect.set()
            await asyncio.wait_for(disconnect_delivered.wait(), timeout=5.0)
            await asyncio.wait_for(response_task, timeout=5.0)
            clear_response = await asyncio.wait_for(clear_task, timeout=5.0)
        finally:
            fake_llm.continue_event.set()
            allow_disconnect.set()
            if not response_task.done():
                response_task.cancel()
            if clear_task is not None and not clear_task.done():
                clear_task.cancel()
            await asyncio.gather(
                *[task for task in (response_task, clear_task)
                  if task is not None],
                return_exceptions=True,
            )
        return (
            response,
            response_task,
            clear_response,
            before_generation,
            old_conversation_id,
            old_text_ids,
        )

    (
        response,
        response_task,
        clear_response,
        before_generation,
        old_conversation_id,
        old_text_ids,
    ) = asyncio.run(scenario())

    assert clear_response.status_code == 200
    assert json.loads(clear_response.body)['success'] is True
    assert conv_mod.get_conversation_pair_generation(
        clear_user_id, character_id) == before_generation + 1

    assert response_task.done()
    assert response_task.cancelled() is False
    assert response_task.exception() is None
    assert response._close_state == 'SUCCEEDED'
    assert response._owned_iterator.ag_frame is None

    assert fake_llm.completed is False
    assert fake_llm.finally_seen.is_set() is True
    assert (
        fake_llm.cancelled.is_set()
        or fake_llm.generator_exit.is_set()
    )

    assert stream_pair.released == 1
    assert stream_conv.released == 1
    assert stream_pair.real_lock.locked() is False
    assert stream_conv.real_lock.locked() is False

    assert clear_pair.getter_calls == 1
    assert clear_pair.acquired == 1
    assert clear_pair.released == 1
    assert clear_conv.getter_calls == 1
    assert clear_conv.acquired == 1
    assert clear_conv.released == 1
    assert clear_pair.real_lock.locked() is False
    assert clear_conv.real_lock.locked() is False

    assert order.index('stream_pair_acquire_attempt') < order.index(
        'stream_conv_acquire_attempt')
    assert order.index('stream_conv_released') < order.index(
        'stream_pair_released')
    assert order.index('clear_pair_acquired') < order.index(
        'clear_conv_acquired')
    assert order.index('clear_conv_released') < order.index(
        'clear_pair_released')

    check = session()
    try:
        assert check.query(Conversation).filter(
            Conversation.id == old_conversation_id).count() == 0
        assert check.query(Text).filter(
            Text.id.in_(old_text_ids)).count() == 0
    finally:
        check.close()

    new_conversation_id = conv_mod.conversation_service.get_or_create_conversation_id(
        clear_user_id, character_id)

    check = session()
    try:
        conversations = check.query(Conversation).filter(
            Conversation.user_id == clear_user_id,
            Conversation.character_id == character_id,
        ).all()
        assert [row.id for row in conversations] == [new_conversation_id]
        assert check.query(Text).filter(
            Text.conversation_id == new_conversation_id).count() == 0
        assert check.query(Text).count() == 0
    finally:
        check.close()


class _FailingLockProbe:
    def __init__(self, label):
        self.label = label
        self.getter_calls = 0
        self.acquire_attempts = 0
        self.acquired = 0
        self.release_calls = 0
        self.real_lock_released = False
        self.injected_exception = False
        self.real_lock = None


class _FailingObservedLock:
    def __init__(self, real_lock, probe):
        self._real_lock = real_lock
        self._probe = probe

    async def acquire(self):
        self._probe.acquire_attempts += 1
        acquired = await self._real_lock.acquire()
        self._probe.acquired += 1
        return acquired

    def release(self):
        self._probe.release_calls += 1
        self._real_lock.release()
        self._probe.real_lock_released = not self._real_lock.locked()
        self._probe.injected_exception = True
        raise RuntimeError(
            'synthetic %s lock release failure' % self._probe.label)


def _install_failing_lock_probe(monkeypatch, module, attr, probe):
    real_getter = getattr(module, attr)

    def observed_getter(*args):
        real_lock = real_getter(*args)
        probe.getter_calls += 1
        probe.real_lock = real_lock
        return _FailingObservedLock(real_lock, probe)

    monkeypatch.setattr(module, attr, observed_getter)


def _prepare_normal_chat_db(session, user_id, character_name):
    db = session()
    try:
        character = AICharacter(
            name=character_name,
            system_prompt='test',
            user_id=user_id,
            api_key=None,
            model='test-model',
            is_active=True,
        )
        db.add(character)
        db.commit()
        db.refresh(character)
        conversation = Conversation(
            user_id=user_id,
            character_id=character.id,
            title='',
            texts=[],
        )
        db.add(conversation)
        db.commit()
        db.refresh(conversation)
        return character.id, conversation.id
    finally:
        db.close()


async def _run_normal_chat_disconnect(response, fake_llm):
    request_seen = False
    request_delivered = asyncio.Event()
    start_sent = asyncio.Event()
    disconnect_delivered = asyncio.Event()

    async def receive():
        nonlocal request_seen
        if not request_seen:
            request_seen = True
            request_delivered.set()
            return {
                'type': 'http.request',
                'body': b'',
                'more_body': False,
            }
        await fake_llm.started.wait()
        disconnect_delivered.set()
        return {'type': 'http.disconnect'}

    async def send(message):
        if message['type'] == 'http.response.start':
            start_sent.set()

    task = asyncio.create_task(response(_scope(), receive, send))
    try:
        await asyncio.wait_for(request_delivered.wait(), timeout=5.0)
        await asyncio.wait_for(start_sent.wait(), timeout=5.0)
        await asyncio.wait_for(fake_llm.started.wait(), timeout=5.0)
        await asyncio.wait_for(disconnect_delivered.wait(), timeout=5.0)
        await asyncio.wait_for(task, timeout=5.0)
    finally:
        fake_llm.continue_event.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    return task, disconnect_delivered


def test_normal_chat_route_conversation_lock_release_exception_still_releases_pair_lock(
        temp_db, monkeypatch):
    _engine, session = temp_db
    user_id = 993005
    character_id, conversation_id = _prepare_normal_chat_db(
        session, user_id, 'case5a-character')

    fake_llm = _BlockingChatLLM()
    monkeypatch.setattr(llm_service, 'get_llm', lambda: fake_llm)

    pair_probe = _LockProbe('pair', [])
    conv_probe = _FailingLockProbe('conversation')
    _install_lock_probe(
        monkeypatch, main_mod, 'get_conversation_pair_lock', pair_probe)
    _install_failing_lock_probe(
        monkeypatch, main_mod, 'get_conversation_lock', conv_probe)

    async def scenario():
        response = await main_mod.speak_to_character_stream(
            str(character_id),
            main_mod.SpeakRequest(message='case5a', stream=True),
            current_user=SimpleNamespace(id=user_id),
        )
        assert isinstance(response, main_mod._OwnedStreamingResponse)
        task, disconnect_delivered = await _run_normal_chat_disconnect(
            response, fake_llm)
        return response, task, disconnect_delivered

    response, task, disconnect_delivered = asyncio.run(scenario())

    assert disconnect_delivered.is_set()
    assert task.done()
    assert task.cancelled() is False
    assert task.exception() is None

    assert response._close_state == 'SUCCEEDED'
    assert response._owned_iterator.ag_frame is None

    assert conv_probe.release_calls == 1
    assert conv_probe.injected_exception is True
    assert conv_probe.real_lock_released is True
    assert conv_probe.real_lock is not None
    assert conv_probe.real_lock.locked() is False

    assert pair_probe.released == 1
    assert pair_probe.real_lock is not None
    assert pair_probe.real_lock.locked() is False

    check = session()
    try:
        texts = check.query(Text).filter(
            Text.conversation_id == conversation_id,
        ).order_by(Text.id.asc()).all()
        assert [row.role for row in texts] == ['user']
        assert texts[0].meta_info == {
            'source': 'chat',
            'status': 'failed',
        }
        assert check.query(Text).filter(
            Text.conversation_id == conversation_id,
            Text.role == 'assistant',
        ).count() == 0
    finally:
        check.close()


def test_normal_chat_route_pair_lock_release_exception_is_swallowed(
        temp_db, monkeypatch):
    _engine, session = temp_db
    user_id = 993006
    character_id, conversation_id = _prepare_normal_chat_db(
        session, user_id, 'case5b-character')

    fake_llm = _BlockingChatLLM()
    monkeypatch.setattr(llm_service, 'get_llm', lambda: fake_llm)

    pair_probe = _FailingLockProbe('pair')
    conv_probe = _LockProbe('conversation', [])
    _install_failing_lock_probe(
        monkeypatch, main_mod, 'get_conversation_pair_lock', pair_probe)
    _install_lock_probe(
        monkeypatch, main_mod, 'get_conversation_lock', conv_probe)

    async def scenario():
        response = await main_mod.speak_to_character_stream(
            str(character_id),
            main_mod.SpeakRequest(message='case5b', stream=True),
            current_user=SimpleNamespace(id=user_id),
        )
        assert isinstance(response, main_mod._OwnedStreamingResponse)
        task, disconnect_delivered = await _run_normal_chat_disconnect(
            response, fake_llm)
        return response, task, disconnect_delivered

    response, task, disconnect_delivered = asyncio.run(scenario())

    assert disconnect_delivered.is_set()
    assert task.done()
    assert task.cancelled() is False
    assert task.exception() is None

    assert response._close_state == 'SUCCEEDED'
    assert response._owned_iterator.ag_frame is None

    assert conv_probe.released == 1
    assert conv_probe.real_lock is not None
    assert conv_probe.real_lock.locked() is False

    assert pair_probe.release_calls == 1
    assert pair_probe.injected_exception is True
    assert pair_probe.real_lock_released is True
    assert pair_probe.real_lock is not None
    assert pair_probe.real_lock.locked() is False

    check = session()
    try:
        texts = check.query(Text).filter(
            Text.conversation_id == conversation_id,
        ).order_by(Text.id.asc()).all()
        assert [row.role for row in texts] == ['user']
        assert texts[0].meta_info == {
            'source': 'chat',
            'status': 'failed',
        }
        assert check.query(Text).filter(
            Text.conversation_id == conversation_id,
            Text.role == 'assistant',
        ).count() == 0
    finally:
        check.close()


def test_rag_query_route_asgi_disconnect_closes_owned_stream(monkeypatch):
    from backend.api.v1 import rag as rag_api

    fake_rag = _BlockingRagQueryStream()
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: fake_rag)

    request_seen = False
    request_delivered = asyncio.Event()
    start_sent = asyncio.Event()
    disconnect_delivered = asyncio.Event()
    response_messages = []

    async def receive():
        nonlocal request_seen
        if not request_seen:
            request_seen = True
            request_delivered.set()
            return {
                'type': 'http.request',
                'body': b'',
                'more_body': False,
            }
        await fake_rag.started.wait()
        disconnect_delivered.set()
        return {'type': 'http.disconnect'}

    async def send(message):
        response_messages.append(message)
        if message['type'] == 'http.response.start':
            start_sent.set()

    async def scenario():
        response = await rag_api.query_document(
            rag_api.QueryRequest(
                query='disconnect during rag query provider await',
                stream=True,
            ),
            current_user=SimpleNamespace(id=993003),
        )
        assert isinstance(response, main_mod._OwnedStreamingResponse)

        task = asyncio.create_task(response(_scope(), receive, send))
        try:
            await asyncio.wait_for(request_delivered.wait(), timeout=5.0)
            await asyncio.wait_for(start_sent.wait(), timeout=5.0)
            await asyncio.wait_for(fake_rag.started.wait(), timeout=5.0)
            await asyncio.wait_for(disconnect_delivered.wait(), timeout=5.0)
            await asyncio.wait_for(task, timeout=5.0)
        finally:
            fake_rag.continue_event.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return response, task

    response, task = asyncio.run(scenario())

    assert disconnect_delivered.is_set()
    assert task.done()
    assert task.cancelled() is False
    assert task.exception() is None

    assert response._close_state == 'SUCCEEDED'
    assert response._owned_iterator.ag_frame is None

    assert fake_rag.query_calls == 1
    assert fake_rag.completed is False
    assert fake_rag.finally_seen.is_set() is True
    assert (
        fake_rag.cancelled.is_set()
        or fake_rag.generator_exit.is_set()
    )


class _UnexpectedRagQueryService:
    def __init__(self):
        self.query_calls = 0

    async def query_with_history(self, **kwargs):
        self.query_calls += 1
        yield 'unexpected-provider-output'


class _CompatibleRagQueryService:
    def __init__(self):
        self.query_calls = 0

    async def query_with_history(self, **kwargs):
        self.query_calls += 1
        yield 'compat-ok'


def _parse_ndjson_events(chunks):
    events = []
    for chunk in chunks:
        if isinstance(chunk, bytes):
            chunk = chunk.decode('utf-8')
        for line in chunk.splitlines():
            if line.strip():
                events.append(json.loads(line))
    return events


def _install_rag_conversation_init_failure(monkeypatch):
    def fail_get_or_create(*args, **kwargs):
        raise RuntimeError('simulated conversation init failure')

    monkeypatch.setattr(
        conv_mod.conversation_service,
        'get_or_create_conversation_id',
        fail_get_or_create,
    )
    monkeypatch.setattr(
        char_mod.character_service,
        'get_character',
        lambda *args, **kwargs: SimpleNamespace(model=None, api_key=None),
    )


def test_rag_query_with_history_conversation_init_failure_emits_error_not_complete(
        temp_db, monkeypatch):
    from backend.api.v1 import rag as rag_api

    _engine, session = temp_db
    fake_rag = _UnexpectedRagQueryService()
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: fake_rag)
    _install_rag_conversation_init_failure(monkeypatch)

    pair_probe = _LockProbe('pair', [])
    _install_lock_probe(
        monkeypatch, rag_api, 'get_conversation_pair_lock', pair_probe)

    async def scenario():
        response = await rag_api.query_with_history(
            rag_api.QueryWithHistoryRequest(
                query='conversation init failure',
                stream=True,
                character_id='777',
            ),
            current_user=SimpleNamespace(id=USER_ID),
        )
        assert isinstance(response, main_mod._OwnedStreamingResponse)
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk)
        return response, chunks

    response, chunks = asyncio.run(scenario())
    events = _parse_ndjson_events(chunks)

    assert any(event.get('type') == 'error' for event in events)
    assert not any(event.get('type') == 'complete' for event in events)
    error_events = [event for event in events if event.get('type') == 'error']
    assert error_events
    assert '保存对话记录初始化失败' in error_events[0].get('error', '')
    assert 'simulated conversation init failure' not in error_events[0].get('error', '')
    assert fake_rag.query_calls == 0
    assert pair_probe.real_lock is not None
    assert pair_probe.real_lock.locked() is False

    check = session()
    try:
        assert check.query(Text).count() == 0
    finally:
        check.close()


def test_rag_query_with_history_nonstream_conversation_init_failure_returns_error(
        temp_db, monkeypatch):
    from backend.api.v1 import rag as rag_api

    _engine, session = temp_db
    fake_rag = _UnexpectedRagQueryService()
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: fake_rag)
    _install_rag_conversation_init_failure(monkeypatch)

    async def scenario():
        return await rag_api.query_with_history(
            rag_api.QueryWithHistoryRequest(
                query='conversation init failure nonstream',
                stream=False,
                character_id='777',
            ),
            current_user=SimpleNamespace(id=USER_ID),
        )

    result = asyncio.run(scenario())

    assert isinstance(result, dict)
    assert result.get('success') is False
    assert '保存对话记录初始化失败' in result.get('error', '')
    assert 'simulated conversation init failure' not in result.get('error', '')
    assert fake_rag.query_calls == 0

    check = session()
    try:
        assert check.query(Text).count() == 0
    finally:
        check.close()


def test_rag_query_with_history_without_character_id_remains_not_required(
        temp_db, monkeypatch):
    from backend.api.v1 import rag as rag_api

    _engine, session = temp_db
    fake_rag = _CompatibleRagQueryService()
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: fake_rag)

    async def scenario():
        response = await rag_api.query_with_history(
            rag_api.QueryWithHistoryRequest(
                query='no character compatibility',
                stream=True,
                character_id=None,
            ),
            current_user=SimpleNamespace(id=USER_ID),
        )
        assert isinstance(response, main_mod._OwnedStreamingResponse)
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk)
        return response, chunks

    response, chunks = asyncio.run(scenario())
    events = _parse_ndjson_events(chunks)

    assert any(event.get('type') == 'complete' for event in events)
    assert not any(event.get('type') == 'error' for event in events)
    assert fake_rag.query_calls == 1

    check = session()
    try:
        assert check.query(Text).count() == 0
    finally:
        check.close()


class _SimpleChatLLM:
    def __init__(self, chunks=('reply',)):
        self.chunks = chunks
        self.completion_calls = 0

    async def chat_completion(self, messages=None, stream=True, **kwargs):
        self.completion_calls += 1
        for chunk in self.chunks:
            yield chunk


def _patch_append_message(monkeypatch, role_actions):
    real_append = conv_mod.conversation_service.append_message
    calls = []

    def fake_append(conversation_id, role, content, model=None, meta_info=None):
        calls.append(role)
        action = role_actions.get(role)
        if action == 'none':
            return None
        if action == 'raise':
            raise RuntimeError('simulated append failure')
        return real_append(
            conversation_id, role, content, model=model, meta_info=meta_info)

    monkeypatch.setattr(
        conv_mod.conversation_service, 'append_message', fake_append)
    return calls


def _run_normal_chat_stream(temp_db, monkeypatch, role_actions,
                            llm_chunks=('reply',)):
    _engine, session = temp_db
    user_id = 993101
    character_id, conversation_id = _prepare_normal_chat_db(
        session, user_id, 'd02-append-test')

    fake_llm = _SimpleChatLLM(llm_chunks)
    monkeypatch.setattr(llm_service, 'get_llm', lambda: fake_llm)
    append_calls = _patch_append_message(monkeypatch, role_actions)

    pair_probe = _LockProbe('pair', [])
    conv_probe = _LockProbe('conv', [])
    _install_lock_probe(
        monkeypatch, main_mod, 'get_conversation_pair_lock', pair_probe)
    _install_lock_probe(
        monkeypatch, main_mod, 'get_conversation_lock', conv_probe)

    async def scenario():
        response = await main_mod.speak_to_character_stream(
            str(character_id),
            main_mod.SpeakRequest(message='d02 append test', stream=True),
            current_user=SimpleNamespace(id=user_id),
        )
        assert isinstance(response, main_mod._OwnedStreamingResponse)
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk)
        return response, chunks

    response, chunks = asyncio.run(scenario())
    return {
        'response': response,
        'events': _parse_ndjson_events(chunks),
        'fake_llm': fake_llm,
        'append_calls': append_calls,
        'pair_probe': pair_probe,
        'conv_probe': conv_probe,
        'session': session,
        'conversation_id': conversation_id,
    }


def test_normal_chat_stream_user_append_none_emits_error_not_complete(
        temp_db, monkeypatch):
    result = _run_normal_chat_stream(
        temp_db, monkeypatch, {'user': 'none'})

    events = result['events']
    assert any(event.get('type') == 'error' for event in events)
    assert not any(event.get('type') == 'complete' for event in events)
    assert result['fake_llm'].completion_calls == 0
    assert result['append_calls'] == ['user']
    assert result['pair_probe'].real_lock is not None
    assert result['pair_probe'].real_lock.locked() is False
    assert result['conv_probe'].real_lock is not None
    assert result['conv_probe'].real_lock.locked() is False

    check = result['session']()
    try:
        assert check.query(Text).filter(
            Text.conversation_id == result['conversation_id']).count() == 0
    finally:
        check.close()


def test_normal_chat_stream_assistant_append_none_emits_error_and_marks_user_failed(
        temp_db, monkeypatch):
    result = _run_normal_chat_stream(
        temp_db, monkeypatch, {'assistant': 'none'})

    events = result['events']
    assert any(event.get('type') == 'error' for event in events)
    assert not any(event.get('type') == 'complete' for event in events)
    assert result['fake_llm'].completion_calls == 1
    assert result['append_calls'] == ['user', 'assistant']
    assert result['pair_probe'].real_lock is not None
    assert result['pair_probe'].real_lock.locked() is False
    assert result['conv_probe'].real_lock is not None
    assert result['conv_probe'].real_lock.locked() is False

    check = result['session']()
    try:
        rows = check.query(Text).filter(
            Text.conversation_id == result['conversation_id'],
        ).order_by(Text.id.asc()).all()
        assert [row.role for row in rows] == ['user']
        assert rows[0].meta_info == {
            'source': 'chat',
            'status': 'failed',
        }
        assert check.query(Text).filter(
            Text.conversation_id == result['conversation_id'],
            Text.role == 'assistant',
        ).count() == 0
    finally:
        check.close()


def test_normal_chat_stream_user_append_exception_emits_error_not_complete(
        temp_db, monkeypatch):
    result = _run_normal_chat_stream(
        temp_db, monkeypatch, {'user': 'raise'})

    events = result['events']
    assert any(event.get('type') == 'error' for event in events)
    assert not any(event.get('type') == 'complete' for event in events)
    assert result['fake_llm'].completion_calls == 0
    assert result['append_calls'] == ['user']
    assert result['pair_probe'].real_lock is not None
    assert result['pair_probe'].real_lock.locked() is False
    assert result['conv_probe'].real_lock is not None
    assert result['conv_probe'].real_lock.locked() is False


def test_normal_chat_stream_assistant_append_exception_emits_error_not_complete(
        temp_db, monkeypatch):
    result = _run_normal_chat_stream(
        temp_db, monkeypatch, {'assistant': 'raise'})

    events = result['events']
    assert any(event.get('type') == 'error' for event in events)
    assert not any(event.get('type') == 'complete' for event in events)
    assert result['fake_llm'].completion_calls == 1
    assert result['append_calls'] == ['user', 'assistant']
    assert result['pair_probe'].real_lock is not None
    assert result['pair_probe'].real_lock.locked() is False
    assert result['conv_probe'].real_lock is not None
    assert result['conv_probe'].real_lock.locked() is False

    check = result['session']()
    try:
        rows = check.query(Text).filter(
            Text.conversation_id == result['conversation_id'],
        ).order_by(Text.id.asc()).all()
        assert [row.role for row in rows] == ['user']
        assert rows[0].meta_info == {
            'source': 'chat',
            'status': 'failed',
        }
        assert check.query(Text).filter(
            Text.conversation_id == result['conversation_id'],
            Text.role == 'assistant',
        ).count() == 0
    finally:
        check.close()


def test_normal_chat_stream_normal_append_success_still_completes(
        temp_db, monkeypatch):
    result = _run_normal_chat_stream(temp_db, monkeypatch, {})

    events = result['events']
    assert any(event.get('type') == 'complete' for event in events)
    assert not any(event.get('type') == 'error' for event in events)
    assert result['fake_llm'].completion_calls == 1
    assert result['append_calls'] == ['user', 'assistant']
    assert result['pair_probe'].real_lock is not None
    assert result['pair_probe'].real_lock.locked() is False
    assert result['conv_probe'].real_lock is not None
    assert result['conv_probe'].real_lock.locked() is False

    check = result['session']()
    try:
        rows = check.query(Text).filter(
            Text.conversation_id == result['conversation_id'],
        ).order_by(Text.id.asc()).all()
        assert [row.role for row in rows] == ['user', 'assistant']
        assert rows[1].content == 'reply'
    finally:
        check.close()