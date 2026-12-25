# -*- coding: utf-8 -*-
"""Deterministic nested async-generator close propagation tests.

The fakes are real async iterator objects (not bare mocks), so an outer
``aclose()`` must traverse the production route/service ``finally`` blocks and
reach the fake provider close counter without relying on ``gc.collect()``.
"""
import asyncio
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend import main as main_mod
from backend.api.v1 import rag as rag_api
from backend.database.base import Base
from backend.models.character import AICharacter, Conversation, Text
from backend.services import character_service as char_mod
from backend.services import conversation_service as conv_mod
from backend.services import llm_service
from backend.services.rag_service import RAGStreamCloseError, RagService

USER_ID = 993101


@pytest.fixture()
def temp_db(tmp_path, monkeypatch):
    engine = create_engine(
        'sqlite:///%s' % (tmp_path / 'nested-close.db').as_posix(),
        connect_args={'check_same_thread': False},
    )
    session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    monkeypatch.setattr(conv_mod, 'SessionLocal', session)
    monkeypatch.setattr(char_mod, 'SessionLocal', session)
    Base.metadata.create_all(bind=engine)
    yield engine, session
    engine.dispose()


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


class _TrackedStream:
    """Async iterator with observable close/finally events."""

    def __init__(self, chunks=('a', 'b'), failure=None, close_error=None,
                 block_after_first=False, block_before_first=False):
        self.chunks = tuple(chunks)
        self.failure = failure
        self.close_error = close_error
        self.block_after_first = block_after_first
        self.block_before_first = block_before_first
        self.close_calls = 0
        self.started = asyncio.Event()
        self.finally_seen = asyncio.Event()
        self.block_event = asyncio.Event()
        self._iterator = self._iterate()

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self._iterator.__anext__()

    async def aclose(self):
        self.close_calls += 1
        await self._iterator.aclose()
        if self.close_error is not None:
            raise self.close_error

    async def _iterate(self):
        self.started.set()
        try:
            if self.block_before_first:
                await self.block_event.wait()
            for index, chunk in enumerate(self.chunks):
                yield chunk
                if self.block_after_first and index == 0:
                    await self.block_event.wait()
            if self.failure is not None:
                raise self.failure
        finally:
            self.finally_seen.set()


class _TrackedLLM:
    def __init__(self, stream):
        self.stream = stream
        self.chat_calls = 0

    def chat_completion(self, messages, stream=True, temperature=None):
        self.chat_calls += 1
        return self.stream


class _FakeVectorStore:
    async def search(self, **kwargs):
        return []


class _FakeRagRouteService:
    def __init__(self, stream):
        self.stream = stream
        self.rag_calls = 0
        self.history_calls = 0

    def rag_query(self, **kwargs):
        self.rag_calls += 1
        return self.stream

    def query_with_history(self, **kwargs):
        self.history_calls += 1
        return self.stream


def _make_rag_service(stream):
    service = RagService()
    service._llm = _TrackedLLM(stream)
    service._vector_store = _FakeVectorStore()
    return service


def _parse_ndjson_events(chunks):
    events = []
    for chunk in chunks:
        for line in chunk.splitlines():
            if line.strip():
                events.append(json.loads(line))
    return events


def _asgi_scope(path):
    return {
        'type': 'http',
        'asgi': {'version': '3.0'},
        'http_version': '1.1',
        'method': 'POST',
        'scheme': 'http',
        'path': path,
        'raw_path': path.encode(),
        'query_string': b'',
        'root_path': '',
        'headers': [],
        'client': ('test', 1),
        'server': ('test', 80),
    }


def _receive_after(event):
    request_seen = False

    async def receive():
        nonlocal request_seen
        if not request_seen:
            request_seen = True
            return {
                'type': 'http.request',
                'body': b'',
                'more_body': False,
            }
        await event.wait()
        return {'type': 'http.disconnect'}

    return receive


async def _drive_asgi(response, receive, path='/api/v1/rag/query'):
    body_parts = []

    async def send(message):
        if message['type'] == 'http.response.body':
            body_parts.append(message.get('body', b''))

    task = asyncio.create_task(response(_asgi_scope(path), receive, send))
    await asyncio.wait_for(task, timeout=5.0)
    return b''.join(body_parts).decode('utf-8')


async def _drive_asgi_disconnect(response, wait_event,
                                 path='/api/v1/rag/query',
                                 body_event=None,
                                 disconnect_event=None):
    body_parts = []
    request_seen = False

    async def receive():
        nonlocal request_seen
        if not request_seen:
            request_seen = True
            return {
                'type': 'http.request',
                'body': b'',
                'more_body': False,
            }
        await wait_event.wait()
        if disconnect_event is not None:
            disconnect_event.set()
        return {'type': 'http.disconnect'}

    async def send(message):
        if message['type'] == 'http.response.body':
            chunk = message.get('body', b'')
            body_parts.append(chunk)
            if body_event is not None and chunk:
                body_event.set()

    task = asyncio.create_task(response(_asgi_scope(path), receive, send))
    await asyncio.wait_for(wait_event.wait(), timeout=5.0)
    await asyncio.wait_for(task, timeout=5.0)
    return b''.join(body_parts).decode('utf-8')


def _normal_chat_response(character_id, stream, monkeypatch, user_id=USER_ID):
    fake_llm = _TrackedLLM(stream)
    monkeypatch.setattr(llm_service, 'get_llm', lambda: fake_llm)

    async def scenario():
        return await main_mod.speak_to_character_stream(
            str(character_id),
            main_mod.SpeakRequest(message='nested-close', stream=True),
            current_user=SimpleNamespace(id=user_id),
        )

    return asyncio.run(scenario()), fake_llm


def test_normal_chat_outer_aclose_closes_llm_and_provider(
        temp_db, monkeypatch):
    _engine, session = temp_db
    character_id, _conversation_id = _prepare_normal_chat_db(
        session, USER_ID, 'nested-normal-chat')
    stream = _TrackedStream(block_after_first=True)
    response, fake_llm = _normal_chat_response(
        character_id, stream, monkeypatch)
    owned = response._owned_iterator

    async def scenario():
        first = await owned.__anext__()
        assert 'chunk' in first
        await owned.aclose()
        await owned.aclose()

    asyncio.run(scenario())
    assert fake_llm.chat_calls == 1
    assert stream.finally_seen.is_set() is True
    assert stream.close_calls == 1


def test_normal_chat_normal_completion_closes_llm_and_provider(
        temp_db, monkeypatch):
    _engine, session = temp_db
    character_id, _conversation_id = _prepare_normal_chat_db(
        session, USER_ID, 'nested-normal-complete')
    stream = _TrackedStream(('a', 'b'))
    response, _fake_llm = _normal_chat_response(
        character_id, stream, monkeypatch)
    owned = response._owned_iterator

    async def scenario():
        return [chunk async for chunk in owned]

    chunks = asyncio.run(scenario())
    assert any('complete' in chunk for chunk in chunks)
    assert stream.close_calls == 1


def test_rag_query_service_aclose_closes_llm_and_provider():
    stream = _TrackedStream(block_after_first=True)
    service = _make_rag_service(stream)

    async def scenario():
        generator = service.rag_query('q', sources_out=[])
        first = await generator.__anext__()
        assert first == 'a'
        await generator.aclose()
        await generator.aclose()

    asyncio.run(scenario())
    assert stream.finally_seen.is_set() is True
    assert stream.close_calls == 1


def test_rag_query_with_history_service_aclose_closes_llm_and_provider():
    stream = _TrackedStream(block_after_first=True)
    service = _make_rag_service(stream)

    async def scenario():
        generator = service.query_with_history('q', [], sources_out=[])
        first = await generator.__anext__()
        assert first == 'a'
        await generator.aclose()

    asyncio.run(scenario())
    assert stream.finally_seen.is_set() is True
    assert stream.close_calls == 1


def test_rag_query_route_aclose_closes_service_stream(monkeypatch):
    stream = _TrackedStream(block_after_first=True)
    fake_rag = _FakeRagRouteService(stream)
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: fake_rag)

    async def scenario():
        response = await rag_api.query_document(
            rag_api.QueryRequest(query='q', stream=True),
            current_user=SimpleNamespace(id=USER_ID),
        )
        owned = response._owned_iterator
        first = await owned.__anext__()
        assert 'chunk' in first
        await owned.aclose()

    asyncio.run(scenario())
    assert fake_rag.rag_calls == 1
    assert stream.finally_seen.is_set() is True
    assert stream.close_calls == 1


def test_rag_query_with_history_route_aclose_closes_service_stream(monkeypatch):
    stream = _TrackedStream(block_after_first=True)
    fake_rag = _FakeRagRouteService(stream)
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: fake_rag)

    async def scenario():
        response = await rag_api.query_with_history(
            rag_api.QueryWithHistoryRequest(
                query='q', history=[], stream=True),
            current_user=SimpleNamespace(id=USER_ID),
        )
        owned = response._owned_iterator
        first = await owned.__anext__()
        assert 'chunk' in first
        await owned.aclose()

    asyncio.run(scenario())
    assert fake_rag.history_calls == 1
    assert stream.finally_seen.is_set() is True
    assert stream.close_calls == 1


def test_nested_rag_provider_error_closes_once_and_preserves_error():
    stream = _TrackedStream(
        chunks=('a',),
        failure=RuntimeError('provider failed'),
        close_error=RuntimeError('close failed'),
    )
    service = _make_rag_service(stream)

    async def scenario():
        generator = service.rag_query('q', sources_out=[])
        chunks = [chunk async for chunk in generator]
        return chunks

    chunks = asyncio.run(scenario())
    assert chunks[0] == 'a'
    assert 'provider failed' in chunks[-1]
    assert 'close failed' not in chunks[-1]
    assert stream.close_calls == 1


def test_rag_query_service_normal_close_error_raises_distinct_error():
    stream = _TrackedStream(
        chunks=('a',), close_error=RuntimeError('close failed'))
    service = _make_rag_service(stream)

    async def scenario():
        generator = service.rag_query('q', sources_out=[])
        return [chunk async for chunk in generator]

    with pytest.raises(RAGStreamCloseError) as excinfo:
        asyncio.run(scenario())
    assert isinstance(excinfo.value.__cause__, RuntimeError)
    assert 'close failed' in str(excinfo.value.__cause__)
    assert stream.close_calls == 1


def test_normal_chat_task_cancellation_closes_llm_and_provider(
        temp_db, monkeypatch):
    _engine, session = temp_db
    character_id, _conversation_id = _prepare_normal_chat_db(
        session, USER_ID, 'nested-normal-cancel')
    stream = _TrackedStream(block_after_first=True)
    response, _fake_llm = _normal_chat_response(
        character_id, stream, monkeypatch)
    owned = response._owned_iterator

    async def scenario():
        first = await owned.__anext__()
        task = asyncio.create_task(owned.__anext__())
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return first

    asyncio.run(scenario())
    assert stream.finally_seen.is_set() is True
    assert stream.close_calls == 1


def test_rag_query_service_task_cancellation_closes_llm_and_provider():
    stream = _TrackedStream(block_after_first=True)
    service = _make_rag_service(stream)

    async def scenario():
        generator = service.rag_query('q', sources_out=[])
        first = await generator.__anext__()
        task = asyncio.create_task(generator.__anext__())
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return first

    asyncio.run(scenario())
    assert stream.finally_seen.is_set() is True
    assert stream.close_calls == 1


def test_rag_query_route_task_cancellation_closes_service_stream(monkeypatch):
    stream = _TrackedStream(block_after_first=True)
    fake_rag = _FakeRagRouteService(stream)
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: fake_rag)

    async def scenario():
        response = await rag_api.query_document(
            rag_api.QueryRequest(query='q', stream=True),
            current_user=SimpleNamespace(id=USER_ID),
        )
        owned = response._owned_iterator
        first = await owned.__anext__()
        task = asyncio.create_task(owned.__anext__())
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return first

    asyncio.run(scenario())
    assert fake_rag.rag_calls == 1
    assert stream.finally_seen.is_set() is True
    assert stream.close_calls == 1


def test_rag_query_with_history_route_task_cancellation_closes_service_stream(
        monkeypatch):
    stream = _TrackedStream(block_after_first=True)
    fake_rag = _FakeRagRouteService(stream)
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: fake_rag)

    async def scenario():
        response = await rag_api.query_with_history(
            rag_api.QueryWithHistoryRequest(
                query='q', history=[], stream=True),
            current_user=SimpleNamespace(id=USER_ID),
        )
        owned = response._owned_iterator
        first = await owned.__anext__()
        task = asyncio.create_task(owned.__anext__())
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return first

    asyncio.run(scenario())
    assert fake_rag.history_calls == 1
    assert stream.finally_seen.is_set() is True
    assert stream.close_calls == 1


def test_rag_query_route_normal_completion_closes_service_stream(monkeypatch):
    stream = _TrackedStream(('a', 'b'))
    fake_rag = _FakeRagRouteService(stream)
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: fake_rag)

    async def scenario():
        response = await rag_api.query_document(
            rag_api.QueryRequest(query='q', stream=True),
            current_user=SimpleNamespace(id=USER_ID),
        )
        return [chunk async for chunk in response._owned_iterator]

    chunks = asyncio.run(scenario())
    assert any('complete' in chunk for chunk in chunks)
    assert fake_rag.rag_calls == 1
    assert stream.close_calls == 1


def test_rag_query_with_history_route_normal_completion_closes_service_stream(
        monkeypatch):
    stream = _TrackedStream(('a', 'b'))
    fake_rag = _FakeRagRouteService(stream)
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: fake_rag)

    async def scenario():
        response = await rag_api.query_with_history(
            rag_api.QueryWithHistoryRequest(
                query='q', history=[], stream=True),
            current_user=SimpleNamespace(id=USER_ID),
        )
        return [chunk async for chunk in response._owned_iterator]

    chunks = asyncio.run(scenario())
    assert any('complete' in chunk for chunk in chunks)
    assert fake_rag.history_calls == 1
    assert stream.close_calls == 1


def test_normal_chat_provider_error_closes_llm_and_provider(
        temp_db, monkeypatch):
    _engine, session = temp_db
    character_id, _conversation_id = _prepare_normal_chat_db(
        session, USER_ID, 'nested-normal-provider-error')
    stream = _TrackedStream(
        chunks=('a',),
        failure=RuntimeError('provider failed'),
        close_error=RuntimeError('close failed'),
    )
    response, _fake_llm = _normal_chat_response(
        character_id, stream, monkeypatch)
    owned = response._owned_iterator

    async def scenario():
        return [chunk async for chunk in owned]

    chunks = asyncio.run(scenario())
    assert any('"type": "error"' in chunk for chunk in chunks)
    assert any('provider failed' in chunk for chunk in chunks)
    assert not any('"type": "complete"' in chunk for chunk in chunks)
    assert stream.close_calls == 1


def test_rag_query_service_normal_completion_closes_llm_and_provider():
    stream = _TrackedStream(('a', 'b'))
    service = _make_rag_service(stream)

    async def scenario():
        return [chunk async for chunk in service.rag_query('q', sources_out=[])]

    chunks = asyncio.run(scenario())
    assert chunks == ['a', 'b']
    assert stream.close_calls == 1


def test_rag_query_with_history_service_normal_completion_closes_llm_and_provider():
    stream = _TrackedStream(('a', 'b'))
    service = _make_rag_service(stream)

    async def scenario():
        return [chunk async for chunk in service.query_with_history(
            'q', [], sources_out=[])]

    chunks = asyncio.run(scenario())
    assert chunks == ['a', 'b']
    assert stream.close_calls == 1


def test_rag_query_service_cancellation_with_close_error_preserves_cancel():
    stream = _TrackedStream(
        block_after_first=True, close_error=RuntimeError('close failed'))
    service = _make_rag_service(stream)

    async def scenario():
        generator = service.rag_query('q', sources_out=[])
        first = await generator.__anext__()
        task = asyncio.create_task(generator.__anext__())
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return first

    asyncio.run(scenario())
    assert stream.close_calls == 1


def test_rag_query_route_close_failure_emits_error_not_chunk_complete(
        monkeypatch):
    stream = _TrackedStream(
        ('a', 'b'), close_error=RuntimeError('close failed'))
    service = _make_rag_service(stream)
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: service)

    async def scenario():
        response = await rag_api.query_document(
            rag_api.QueryRequest(query='q', stream=True),
            current_user=SimpleNamespace(id=USER_ID),
        )
        return [chunk async for chunk in response._owned_iterator]

    events = _parse_ndjson_events(asyncio.run(scenario()))
    assert [event['type'] for event in events] == ['chunk', 'chunk', 'error']
    assert events[0]['content'] == 'a'
    assert events[1]['content'] == 'b'
    assert 'close failed' in events[2]['error']
    assert not any(
        event['type'] == 'chunk' and 'close failed' in event.get('content', '')
        for event in events)
    assert not any(event['type'] == 'complete' for event in events)
    assert stream.close_calls == 1


def test_rag_query_with_history_route_close_failure_emits_error_not_chunk_complete(
        monkeypatch):
    stream = _TrackedStream(
        ('a', 'b'), close_error=RuntimeError('close failed'))
    service = _make_rag_service(stream)
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: service)

    async def scenario():
        response = await rag_api.query_with_history(
            rag_api.QueryWithHistoryRequest(
                query='q', history=[], stream=True),
            current_user=SimpleNamespace(id=USER_ID),
        )
        return [chunk async for chunk in response._owned_iterator]

    events = _parse_ndjson_events(asyncio.run(scenario()))
    assert [event['type'] for event in events] == ['chunk', 'chunk', 'error']
    assert events[0]['content'] == 'a'
    assert events[1]['content'] == 'b'
    assert 'close failed' in events[2]['error']
    assert not any(
        event['type'] == 'chunk' and 'close failed' in event.get('content', '')
        for event in events)
    assert not any(event['type'] == 'complete' for event in events)
    assert stream.close_calls == 1


def test_rag_query_route_provider_error_compatibility(monkeypatch):
    stream = _TrackedStream(
        ('a',), failure=RuntimeError('provider failed'))
    service = _make_rag_service(stream)
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: service)

    async def scenario():
        response = await rag_api.query_document(
            rag_api.QueryRequest(query='q', stream=True),
            current_user=SimpleNamespace(id=USER_ID),
        )
        return [chunk async for chunk in response._owned_iterator]

    events = _parse_ndjson_events(asyncio.run(scenario()))
    assert any(event['type'] == 'error' for event in events)
    assert any('provider failed' in event['error'] for event in events
               if event['type'] == 'error')
    assert not any(event['type'] == 'complete' for event in events)
    assert stream.close_calls == 1


def test_rag_query_with_history_route_provider_error_compatibility(monkeypatch):
    stream = _TrackedStream(
        ('a',), failure=RuntimeError('provider failed'))
    service = _make_rag_service(stream)
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: service)

    async def scenario():
        response = await rag_api.query_with_history(
            rag_api.QueryWithHistoryRequest(
                query='q', history=[], stream=True),
            current_user=SimpleNamespace(id=USER_ID),
        )
        return [chunk async for chunk in response._owned_iterator]

    events = _parse_ndjson_events(asyncio.run(scenario()))
    assert any(event['type'] == 'error' for event in events)
    assert any('provider failed' in event['error'] for event in events
               if event['type'] == 'error')
    assert not any(event['type'] == 'complete' for event in events)
    assert stream.close_calls == 1


def test_rag_query_with_history_close_failure_does_not_persist_assistant(
        temp_db, monkeypatch):
    _engine, session = temp_db
    character_id, conversation_id = _prepare_normal_chat_db(
        session, USER_ID, 'nested-rag-persistence')
    stream = _TrackedStream(
        ('a',), close_error=RuntimeError('close failed'))
    service = _make_rag_service(stream)
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: service)

    async def scenario():
        response = await rag_api.query_with_history(
            rag_api.QueryWithHistoryRequest(
                query='q', history=[], stream=True,
                character_id=str(character_id)),
            current_user=SimpleNamespace(id=USER_ID),
        )
        return [chunk async for chunk in response._owned_iterator]

    events = _parse_ndjson_events(asyncio.run(scenario()))
    assert any(event['type'] == 'error' for event in events)
    assert not any(event['type'] == 'complete' for event in events)
    assert stream.close_calls == 1

    check = session()
    try:
        texts = check.query(Text).filter(
            Text.conversation_id == conversation_id,
        ).order_by(Text.id.asc()).all()
        assert [row.role for row in texts] == ['user']
        assert texts[0].meta_info.get('status') == 'failed'
        assert check.query(Text).filter(
            Text.conversation_id == conversation_id,
            Text.role == 'assistant',
        ).count() == 0
    finally:
        check.close()


def test_asgi_rag_query_disconnect_before_first_chunk(monkeypatch):
    stream = _TrackedStream(block_before_first=True)
    service = _make_rag_service(stream)
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: service)

    async def scenario():
        response = await rag_api.query_document(
            rag_api.QueryRequest(query='q', stream=True),
            current_user=SimpleNamespace(id=USER_ID),
        )
        disconnect_delivered = asyncio.Event()
        body = await _drive_asgi_disconnect(
            response, stream.started,
            disconnect_event=disconnect_delivered)
        assert disconnect_delivered.is_set() is True
        return response, body

    response, body = asyncio.run(scenario())
    events = _parse_ndjson_events([body]) if body else []
    assert not any(event['type'] == 'complete' for event in events)
    assert response._close_state == 'SUCCEEDED'
    assert stream.close_calls == 1


def test_asgi_rag_query_disconnect_after_partial_chunk(monkeypatch):
    stream = _TrackedStream(block_after_first=True)
    service = _make_rag_service(stream)
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: service)

    async def scenario():
        response = await rag_api.query_document(
            rag_api.QueryRequest(query='q', stream=True),
            current_user=SimpleNamespace(id=USER_ID),
        )
        first_body = asyncio.Event()
        disconnect_delivered = asyncio.Event()
        body = await _drive_asgi_disconnect(
            response, first_body, body_event=first_body,
            disconnect_event=disconnect_delivered)
        assert disconnect_delivered.is_set() is True
        return response, body

    response, body = asyncio.run(scenario())
    events = _parse_ndjson_events([body]) if body else []
    assert any(event['type'] == 'chunk' for event in events)
    assert not any(event['type'] == 'complete' for event in events)
    assert response._close_state == 'SUCCEEDED'
    assert stream.close_calls == 1


def test_asgi_rag_query_task_cancellation(monkeypatch):
    stream = _TrackedStream(block_after_first=True)
    service = _make_rag_service(stream)
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: service)

    async def scenario():
        response = await rag_api.query_document(
            rag_api.QueryRequest(query='q', stream=True),
            current_user=SimpleNamespace(id=USER_ID),
        )
        first_body = asyncio.Event()
        body_parts = []

        async def receive():
            await asyncio.Event().wait()

        async def send(message):
            if message['type'] == 'http.response.body':
                chunk = message.get('body', b'')
                body_parts.append(chunk)
                if chunk:
                    first_body.set()

        task = asyncio.create_task(
            response(_asgi_scope('/api/v1/rag/query'), receive, send))
        await asyncio.wait_for(first_body.wait(), timeout=5.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return response, b''.join(body_parts).decode('utf-8')

    response, body = asyncio.run(scenario())
    events = _parse_ndjson_events([body]) if body else []
    assert not any(event['type'] == 'complete' for event in events)
    assert stream.close_calls == 1
    assert response._close_state in ('SUCCEEDED', 'INTERRUPTED_CANCELLED')


def test_asgi_rag_query_with_history_disconnect_before_first_chunk(
        temp_db, monkeypatch):
    _engine, session = temp_db
    character_id, conversation_id = _prepare_normal_chat_db(
        session, USER_ID, 'asgi-rag-history-disconnect-before')
    stream = _TrackedStream(block_before_first=True)
    service = _make_rag_service(stream)
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: service)

    async def scenario():
        response = await rag_api.query_with_history(
            rag_api.QueryWithHistoryRequest(
                query='q', history=[], stream=True,
                character_id=str(character_id)),
            current_user=SimpleNamespace(id=USER_ID),
        )
        disconnect_delivered = asyncio.Event()
        body = await _drive_asgi_disconnect(
            response, stream.started,
            path='/api/v1/rag/query-with-history',
            disconnect_event=disconnect_delivered)
        assert disconnect_delivered.is_set() is True
        return response, body

    response, body = asyncio.run(scenario())
    events = _parse_ndjson_events([body]) if body else []
    assert not any(event['type'] == 'complete' for event in events)
    assert not any(event['type'] == 'error' for event in events)
    assert response._close_state == 'SUCCEEDED'
    assert stream.close_calls == 1
    assert not conv_mod.get_conversation_lock(conversation_id).locked()
    assert not conv_mod.get_conversation_pair_lock(
        USER_ID, character_id).locked()

    check = session()
    try:
        texts = check.query(Text).filter(
            Text.conversation_id == conversation_id,
        ).order_by(Text.id.asc()).all()
        assert [row.role for row in texts] == ['user']
        assert texts[0].meta_info.get('status') == 'failed'
        assert check.query(Text).filter(
            Text.conversation_id == conversation_id,
            Text.role == 'assistant',
        ).count() == 0
    finally:
        check.close()


def test_asgi_rag_query_with_history_disconnect_after_partial_chunk(
        temp_db, monkeypatch):
    _engine, session = temp_db
    character_id, conversation_id = _prepare_normal_chat_db(
        session, USER_ID, 'asgi-rag-history-disconnect-after')
    stream = _TrackedStream(block_after_first=True)
    service = _make_rag_service(stream)
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: service)

    async def scenario():
        response = await rag_api.query_with_history(
            rag_api.QueryWithHistoryRequest(
                query='q', history=[], stream=True,
                character_id=str(character_id)),
            current_user=SimpleNamespace(id=USER_ID),
        )
        first_body = asyncio.Event()
        disconnect_delivered = asyncio.Event()
        body = await _drive_asgi_disconnect(
            response, first_body,
            path='/api/v1/rag/query-with-history',
            body_event=first_body,
            disconnect_event=disconnect_delivered)
        assert disconnect_delivered.is_set() is True
        return response, body

    response, body = asyncio.run(scenario())
    events = _parse_ndjson_events([body]) if body else []
    assert any(event['type'] == 'chunk' for event in events)
    assert not any(event['type'] == 'complete' for event in events)
    assert not any(event['type'] == 'error' for event in events)
    assert response._close_state == 'SUCCEEDED'
    assert stream.close_calls == 1
    assert not conv_mod.get_conversation_lock(conversation_id).locked()
    assert not conv_mod.get_conversation_pair_lock(
        USER_ID, character_id).locked()

    check = session()
    try:
        texts = check.query(Text).filter(
            Text.conversation_id == conversation_id,
        ).order_by(Text.id.asc()).all()
        assert [row.role for row in texts] == ['user']
        assert texts[0].meta_info.get('status') == 'failed'
        assert check.query(Text).filter(
            Text.conversation_id == conversation_id,
            Text.role == 'assistant',
        ).count() == 0
    finally:
        check.close()


def test_asgi_rag_query_normal_completion(monkeypatch):
    stream = _TrackedStream(('a', 'b'))
    service = _make_rag_service(stream)
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: service)

    async def scenario():
        response = await rag_api.query_document(
            rag_api.QueryRequest(query='q', stream=True),
            current_user=SimpleNamespace(id=USER_ID),
        )
        body = await _drive_asgi(response, _receive_after(asyncio.Event()))
        return response, body

    response, body = asyncio.run(scenario())
    events = _parse_ndjson_events([body])
    assert [event['type'] for event in events] == [
        'chunk', 'chunk', 'complete']
    assert response._close_state == 'SUCCEEDED'
    assert stream.close_calls == 1


def test_asgi_rag_query_close_failure(monkeypatch):
    stream = _TrackedStream(
        ('a', 'b'), close_error=RuntimeError('close failed'))
    service = _make_rag_service(stream)
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: service)

    async def scenario():
        response = await rag_api.query_document(
            rag_api.QueryRequest(query='q', stream=True),
            current_user=SimpleNamespace(id=USER_ID),
        )
        body = await _drive_asgi(response, _receive_after(asyncio.Event()))
        return response, body

    response, body = asyncio.run(scenario())
    events = _parse_ndjson_events([body])
    assert [event['type'] for event in events] == [
        'chunk', 'chunk', 'error']
    assert not any(event['type'] == 'complete' for event in events)
    assert not any(
        event['type'] == 'chunk' and 'close failed' in event.get('content', '')
        for event in events)
    assert response._close_state == 'SUCCEEDED'
    assert stream.close_calls == 1


def test_asgi_rag_query_with_history_normal_completion(
        temp_db, monkeypatch):
    _engine, session = temp_db
    character_id, conversation_id = _prepare_normal_chat_db(
        session, USER_ID, 'asgi-rag-history-normal')
    stream = _TrackedStream(('a', 'b'))
    service = _make_rag_service(stream)
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: service)

    async def scenario():
        response = await rag_api.query_with_history(
            rag_api.QueryWithHistoryRequest(
                query='q', history=[], stream=True,
                character_id=str(character_id)),
            current_user=SimpleNamespace(id=USER_ID),
        )
        body = await _drive_asgi(
            response, _receive_after(asyncio.Event()),
            path='/api/v1/rag/query-with-history')
        return response, body

    response, body = asyncio.run(scenario())
    events = _parse_ndjson_events([body])
    assert [event['type'] for event in events] == [
        'chunk', 'chunk', 'complete']
    assert response._close_state == 'SUCCEEDED'
    assert stream.close_calls == 1
    assert not conv_mod.get_conversation_lock(conversation_id).locked()
    assert not conv_mod.get_conversation_pair_lock(
        USER_ID, character_id).locked()

    check = session()
    try:
        texts = check.query(Text).filter(
            Text.conversation_id == conversation_id,
        ).order_by(Text.id.asc()).all()
        assert [row.role for row in texts] == ['user', 'assistant']
    finally:
        check.close()


def test_asgi_rag_query_with_history_close_failure(
        temp_db, monkeypatch):
    _engine, session = temp_db
    character_id, conversation_id = _prepare_normal_chat_db(
        session, USER_ID, 'asgi-rag-history-close-failure')
    stream = _TrackedStream(
        ('a',), close_error=RuntimeError('close failed'))
    service = _make_rag_service(stream)
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: service)

    async def scenario():
        response = await rag_api.query_with_history(
            rag_api.QueryWithHistoryRequest(
                query='q', history=[], stream=True,
                character_id=str(character_id)),
            current_user=SimpleNamespace(id=USER_ID),
        )
        body = await _drive_asgi(
            response, _receive_after(asyncio.Event()),
            path='/api/v1/rag/query-with-history')
        return response, body

    response, body = asyncio.run(scenario())
    events = _parse_ndjson_events([body])
    assert [event['type'] for event in events] == ['chunk', 'error']
    assert not any(event['type'] == 'complete' for event in events)
    assert response._close_state == 'SUCCEEDED'
    assert stream.close_calls == 1
    assert not conv_mod.get_conversation_lock(conversation_id).locked()
    assert not conv_mod.get_conversation_pair_lock(
        USER_ID, character_id).locked()

    check = session()
    try:
        texts = check.query(Text).filter(
            Text.conversation_id == conversation_id,
        ).order_by(Text.id.asc()).all()
        assert [row.role for row in texts] == ['user']
        assert texts[0].meta_info.get('status') == 'failed'
        assert check.query(Text).filter(
            Text.conversation_id == conversation_id,
            Text.role == 'assistant',
        ).count() == 0
    finally:
        check.close()


def test_asgi_rag_query_with_history_task_cancellation(
        temp_db, monkeypatch):
    _engine, session = temp_db
    character_id, conversation_id = _prepare_normal_chat_db(
        session, USER_ID, 'asgi-rag-history-cancel')
    stream = _TrackedStream(block_after_first=True)
    service = _make_rag_service(stream)
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: service)

    async def scenario():
        response = await rag_api.query_with_history(
            rag_api.QueryWithHistoryRequest(
                query='q', history=[], stream=True,
                character_id=str(character_id)),
            current_user=SimpleNamespace(id=USER_ID),
        )
        first_body = asyncio.Event()
        body_parts = []

        async def receive():
            await asyncio.Event().wait()

        async def send(message):
            if message['type'] == 'http.response.body':
                chunk = message.get('body', b'')
                body_parts.append(chunk)
                if chunk:
                    first_body.set()

        task = asyncio.create_task(
            response(_asgi_scope('/api/v1/rag/query-with-history'),
                     receive, send))
        await asyncio.wait_for(first_body.wait(), timeout=5.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return response, b''.join(body_parts).decode('utf-8')

    response, body = asyncio.run(scenario())
    events = _parse_ndjson_events([body]) if body else []
    assert not any(event['type'] == 'complete' for event in events)
    assert stream.close_calls == 1
    assert response._close_state in ('SUCCEEDED', 'INTERRUPTED_CANCELLED')
    assert not conv_mod.get_conversation_lock(conversation_id).locked()
    assert not conv_mod.get_conversation_pair_lock(
        USER_ID, character_id).locked()

    check = session()
    try:
        texts = check.query(Text).filter(
            Text.conversation_id == conversation_id,
        ).order_by(Text.id.asc()).all()
        assert [row.role for row in texts] == ['user']
        assert texts[0].meta_info.get('status') == 'failed'
        assert check.query(Text).filter(
            Text.conversation_id == conversation_id,
            Text.role == 'assistant',
        ).count() == 0
    finally:
        check.close()


def test_asgi_rag_query_send_exception(monkeypatch):
    stream = _TrackedStream(('a',))
    service = _make_rag_service(stream)
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: service)

    async def scenario():
        response = await rag_api.query_document(
            rag_api.QueryRequest(query='q', stream=True),
            current_user=SimpleNamespace(id=USER_ID),
        )
        sent_types = []
        sent_bodies = []

        async def receive():
            await asyncio.Event().wait()

        async def send(message):
            sent_types.append(message['type'])
            if message['type'] == 'http.response.body':
                body = message.get('body', b'')
                sent_bodies.append(body)
                if body:
                    raise RuntimeError('send failed')

        task = asyncio.create_task(
            response(_asgi_scope('/api/v1/rag/query'), receive, send))
        with pytest.raises(RuntimeError, match='send failed'):
            await task
        return response, sent_types, sent_bodies

    response, sent_types, sent_bodies = asyncio.run(scenario())
    assert 'http.response.start' in sent_types
    assert 'http.response.body' in sent_types
    assert not any('complete' in body.decode('utf-8')
                   for body in sent_bodies)
    assert stream.close_calls == 1
    assert response._close_state == 'SUCCEEDED'


def test_asgi_rag_query_disconnect_with_close_failure(monkeypatch):
    stream = _TrackedStream(
        block_before_first=True, close_error=RuntimeError('close failed'))
    service = _make_rag_service(stream)
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: service)

    async def scenario():
        response = await rag_api.query_document(
            rag_api.QueryRequest(query='q', stream=True),
            current_user=SimpleNamespace(id=USER_ID),
        )
        disconnect_delivered = asyncio.Event()
        body = await _drive_asgi_disconnect(
            response, stream.started,
            disconnect_event=disconnect_delivered)
        assert disconnect_delivered.is_set() is True
        return response, body

    response, body = asyncio.run(scenario())
    events = _parse_ndjson_events([body]) if body else []
    assert not any(event['type'] == 'complete' for event in events)
    assert not any(event['type'] == 'error' for event in events)
    assert stream.close_calls == 1
    assert response._close_state == 'SUCCEEDED'


def test_asgi_rag_query_send_start_exception(monkeypatch):
    stream = _TrackedStream(('a',))
    service = _make_rag_service(stream)
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: service)

    async def scenario():
        response = await rag_api.query_document(
            rag_api.QueryRequest(query='q', stream=True),
            current_user=SimpleNamespace(id=USER_ID),
        )
        sent_types = []

        async def receive():
            await asyncio.Event().wait()

        async def send(message):
            sent_types.append(message['type'])
            if message['type'] == 'http.response.start':
                raise RuntimeError('send start failed')

        task = asyncio.create_task(
            response(_asgi_scope('/api/v1/rag/query'), receive, send))
        with pytest.raises(RuntimeError, match='send start failed'):
            await task
        return response, sent_types

    response, sent_types = asyncio.run(scenario())
    assert 'http.response.start' in sent_types
    assert 'http.response.body' not in sent_types
    assert stream.close_calls == 0
    assert response._close_state == 'SUCCEEDED'
    assert response._owned_iterator.ag_frame is None


def test_asgi_rag_query_provider_error_with_close_failure(monkeypatch):
    stream = _TrackedStream(
        ('a',),
        failure=RuntimeError('provider failed'),
        close_error=RuntimeError('close failed'),
    )
    service = _make_rag_service(stream)
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: service)

    async def scenario():
        response = await rag_api.query_document(
            rag_api.QueryRequest(query='q', stream=True),
            current_user=SimpleNamespace(id=USER_ID),
        )
        body = await _drive_asgi(response, _receive_after(asyncio.Event()))
        return response, body

    response, body = asyncio.run(scenario())
    events = _parse_ndjson_events([body])
    assert any(event['type'] == 'error' for event in events)
    assert any('provider failed' in event['error'] for event in events
               if event['type'] == 'error')
    assert not any(
        event['type'] == 'chunk' and 'close failed' in event.get('content', '')
        for event in events)
    assert not any(event['type'] == 'complete' for event in events)
    assert stream.close_calls == 1
    assert response._close_state == 'SUCCEEDED'


def test_asgi_owned_response_repeated_call(monkeypatch):
    stream = _TrackedStream(('a', 'b'))
    service = _make_rag_service(stream)
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: service)

    async def scenario():
        response = await rag_api.query_document(
            rag_api.QueryRequest(query='q', stream=True),
            current_user=SimpleNamespace(id=USER_ID),
        )
        body = await _drive_asgi(response, _receive_after(asyncio.Event()))
        second_sent = []

        async def receive():
            return {'type': 'http.request', 'body': b'', 'more_body': False}

        async def send(message):
            second_sent.append(message)

        with pytest.raises(main_mod._RepeatedCallError):
            await response(_asgi_scope('/api/v1/rag/query'), receive, send)
        return response, body, second_sent

    response, body, second_sent = asyncio.run(scenario())
    events = _parse_ndjson_events([body])
    assert events[-1]['type'] == 'complete'
    assert second_sent == []
    assert stream.close_calls == 1
    assert response._close_state == 'SUCCEEDED'


def test_asgi_owned_response_repeated_call_after_failure(monkeypatch):
    stream = _TrackedStream(('a',))
    service = _make_rag_service(stream)
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: service)

    async def scenario():
        response = await rag_api.query_document(
            rag_api.QueryRequest(query='q', stream=True),
            current_user=SimpleNamespace(id=USER_ID),
        )
        first_sent = []

        async def first_receive():
            await asyncio.Event().wait()

        async def first_send(message):
            first_sent.append(message['type'])
            if (message['type'] == 'http.response.body'
                    and message.get('body')):
                raise RuntimeError('first send failed')

        first_task = asyncio.create_task(
            response(_asgi_scope('/api/v1/rag/query'),
                     first_receive, first_send))
        with pytest.raises(RuntimeError, match='first send failed'):
            await first_task

        first_state = response._close_state
        second_sent = []

        async def second_receive():
            return {'type': 'http.request', 'body': b'', 'more_body': False}

        async def second_send(message):
            second_sent.append(message)

        with pytest.raises(main_mod._RepeatedCallError):
            await response(_asgi_scope('/api/v1/rag/query'),
                           second_receive, second_send)
        return response, first_state, first_sent, second_sent

    response, first_state, first_sent, second_sent = asyncio.run(scenario())
    assert 'http.response.start' in first_sent
    assert 'http.response.body' in first_sent
    assert first_state == 'SUCCEEDED'
    assert second_sent == []
    assert stream.close_calls == 1


def test_asgi_rag_query_receive_cancellation(monkeypatch):
    stream = _TrackedStream(block_before_first=True)
    service = _make_rag_service(stream)
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: service)

    async def scenario():
        response = await rag_api.query_document(
            rag_api.QueryRequest(query='q', stream=True),
            current_user=SimpleNamespace(id=USER_ID),
        )
        receive_started = asyncio.Event()
        receive_cancelled = asyncio.Event()
        body_parts = []

        async def receive():
            receive_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                receive_cancelled.set()
                raise

        async def send(message):
            if message['type'] == 'http.response.body':
                body_parts.append(message.get('body', b''))

        task = asyncio.create_task(
            response(_asgi_scope('/api/v1/rag/query'), receive, send))
        await asyncio.wait_for(receive_started.wait(), timeout=5.0)
        await asyncio.wait_for(stream.started.wait(), timeout=5.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert receive_started.is_set() is True
        assert receive_cancelled.is_set() is True
        return response, b''.join(body_parts).decode('utf-8')

    response, body = asyncio.run(scenario())
    events = _parse_ndjson_events([body]) if body else []
    assert not any(event['type'] == 'complete' for event in events)
    assert stream.close_calls == 1
    assert response._close_state == 'SUCCEEDED'
    assert response._owned_iterator.ag_frame is None


def test_asgi_rag_query_with_history_disconnect_with_close_failure(
        temp_db, monkeypatch):
    _engine, session = temp_db
    character_id, conversation_id = _prepare_normal_chat_db(
        session, USER_ID, 'asgi-rag-history-disconnect-close-failure')
    stream = _TrackedStream(
        block_before_first=True, close_error=RuntimeError('close failed'))
    service = _make_rag_service(stream)
    monkeypatch.setattr(rag_api, 'get_rag_service', lambda: service)

    async def scenario():
        response = await rag_api.query_with_history(
            rag_api.QueryWithHistoryRequest(
                query='q', history=[], stream=True,
                character_id=str(character_id)),
            current_user=SimpleNamespace(id=USER_ID),
        )
        disconnect_delivered = asyncio.Event()
        body = await _drive_asgi_disconnect(
            response, stream.started,
            path='/api/v1/rag/query-with-history',
            disconnect_event=disconnect_delivered)
        assert disconnect_delivered.is_set() is True
        return response, body

    response, body = asyncio.run(scenario())
    events = _parse_ndjson_events([body]) if body else []
    assert not any(event['type'] == 'complete' for event in events)
    assert not any(event['type'] == 'error' for event in events)
    assert stream.close_calls == 1
    assert response._close_state == 'SUCCEEDED'
    assert not conv_mod.get_conversation_lock(conversation_id).locked()
    assert not conv_mod.get_conversation_pair_lock(
        USER_ID, character_id).locked()

    check = session()
    try:
        texts = check.query(Text).filter(
            Text.conversation_id == conversation_id,
        ).order_by(Text.id.asc()).all()
        assert [row.role for row in texts] == ['user']
        assert texts[0].meta_info.get('status') == 'failed'
        assert check.query(Text).filter(
            Text.conversation_id == conversation_id,
            Text.role == 'assistant',
        ).count() == 0
    finally:
        check.close()
