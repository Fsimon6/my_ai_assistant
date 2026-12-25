# -*- coding: utf-8 -*-
"""Explicit Provider AsyncStream close lifecycle tests.

Uses fake AsyncStream/client objects only. No real network, Provider, or
credentials are used.
"""
import asyncio
from types import SimpleNamespace

import pytest

from backend.services.llm_service import LLMConfig, OpenAILikeLLM


class _FakeAsyncStream:
    def __init__(self, chunks=(), failure=None, close_error=None):
        self.chunks = tuple(chunks)
        self.failure = failure
        self.close_error = close_error
        self.close_calls = 0

    async def __aiter__(self):
        for content in self.chunks:
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content=content))])
        if self.failure is not None:
            raise self.failure

    async def close(self):
        self.close_calls += 1
        if self.close_error is not None:
            raise self.close_error


class _FakeChatCompletions:
    def __init__(self, stream):
        self.stream = stream

    async def create(self, **kwargs):
        return self.stream


class _NonStreamResponse:
    def __init__(self, content='non-stream-ok'):
        self.choices = [
            SimpleNamespace(message=SimpleNamespace(content=content))]
        self.close_calls = 0

    async def close(self):
        self.close_calls += 1


class _PropertyRaisingStream(_FakeAsyncStream):
    @property
    def close(self):
        raise RuntimeError('close property failed')


def _make_llm(stream):
    llm = object.__new__(OpenAILikeLLM)
    llm.config = LLMConfig(
        provider='openai',
        api_key='unit-test-only-key',
        base_url='http://fake.local/v1',
        model='test-model',
    )
    llm.client = SimpleNamespace(
        chat=SimpleNamespace(completions=_FakeChatCompletions(stream)))
    return llm


async def _collect(agen):
    return [chunk async for chunk in agen]


def test_stream_completion_closes_on_normal_completion():
    stream = _FakeAsyncStream(['a', 'b'])
    llm = _make_llm(stream)

    assert asyncio.run(_collect(llm.chat_completion(
        [{'role': 'user', 'content': 'hi'}], stream=True))) == ['a', 'b']
    assert stream.close_calls == 1


def test_stream_completion_closes_on_outer_aclose():
    stream = _FakeAsyncStream(['a', 'b'])
    llm = _make_llm(stream)
    agen = llm.chat_completion(
        [{'role': 'user', 'content': 'hi'}], stream=True)

    async def scenario():
        first = await agen.__anext__()
        await agen.aclose()
        return first

    assert asyncio.run(scenario()) == 'a'
    assert stream.close_calls == 1


def test_stream_completion_closes_on_provider_exception_and_preserves_it():
    stream = _FakeAsyncStream(['a'], failure=RuntimeError('provider failed'))
    llm = _make_llm(stream)

    with pytest.raises(RuntimeError, match='provider failed'):
        asyncio.run(_collect(llm.chat_completion(
            [{'role': 'user', 'content': 'hi'}], stream=True)))
    assert stream.close_calls == 1


def test_stream_completion_closes_on_cancellation_and_propagates_it():
    stream = _FakeAsyncStream(['a'], failure=asyncio.CancelledError())
    llm = _make_llm(stream)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_collect(llm.chat_completion(
            [{'role': 'user', 'content': 'hi'}], stream=True)))
    assert stream.close_calls == 1


def test_stream_close_error_propagates_on_normal_completion():
    stream = _FakeAsyncStream(
        ['a'], close_error=RuntimeError('close failed'))
    llm = _make_llm(stream)

    with pytest.raises(RuntimeError, match='close failed'):
        asyncio.run(_collect(llm.chat_completion(
            [{'role': 'user', 'content': 'hi'}], stream=True)))
    assert stream.close_calls == 1


def test_stream_close_error_does_not_mask_provider_exception():
    stream = _FakeAsyncStream(
        ['a'],
        failure=RuntimeError('provider failed'),
        close_error=RuntimeError('close failed'),
    )
    llm = _make_llm(stream)

    with pytest.raises(RuntimeError, match='provider failed'):
        asyncio.run(_collect(llm.chat_completion(
            [{'role': 'user', 'content': 'hi'}], stream=True)))
    assert stream.close_calls == 1


def test_stream_close_error_does_not_mask_cancellation():
    stream = _FakeAsyncStream(
        ['a'],
        failure=asyncio.CancelledError(),
        close_error=RuntimeError('close failed'),
    )
    llm = _make_llm(stream)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_collect(llm.chat_completion(
            [{'role': 'user', 'content': 'hi'}], stream=True)))
    assert stream.close_calls == 1


def test_nonstream_completion_does_not_call_stream_close():
    response = _NonStreamResponse('non-stream-ok')

    class _NonStreamCompletions:
        async def create(self, **kwargs):
            return response

    llm = object.__new__(OpenAILikeLLM)
    llm.config = LLMConfig(
        provider='openai',
        api_key='unit-test-only-key',
        base_url='http://fake.local/v1',
        model='test-model',
    )
    llm.client = SimpleNamespace(
        chat=SimpleNamespace(completions=_NonStreamCompletions()))

    assert asyncio.run(_collect(llm.chat_completion(
        [{'role': 'user', 'content': 'hi'}], stream=False))) == ['non-stream-ok']
    assert response.close_calls == 0


def test_close_property_error_propagates_on_normal_completion():
    stream = _PropertyRaisingStream(['a'])
    llm = _make_llm(stream)

    with pytest.raises(RuntimeError, match='close property failed'):
        asyncio.run(_collect(llm.chat_completion(
            [{'role': 'user', 'content': 'hi'}], stream=True)))


def test_close_property_error_does_not_mask_provider_exception():
    stream = _PropertyRaisingStream(
        ['a'], failure=RuntimeError('provider failed'))
    llm = _make_llm(stream)

    with pytest.raises(RuntimeError, match='provider failed'):
        asyncio.run(_collect(llm.chat_completion(
            [{'role': 'user', 'content': 'hi'}], stream=True)))


def test_stream_close_error_propagates_when_caller_is_in_except_block():
    stream = _FakeAsyncStream(['a'], close_error=RuntimeError('close failed'))
    llm = _make_llm(stream)

    async def scenario():
        try:
            raise ValueError('caller boom')
        except ValueError:
            return await _collect(llm.chat_completion(
                [{'role': 'user', 'content': 'hi'}], stream=True))

    with pytest.raises(RuntimeError, match='close failed'):
        asyncio.run(scenario())
    assert stream.close_calls == 1


def test_outer_aclose_close_error_preserves_generator_exit_priority():
    stream = _FakeAsyncStream(
        ['a', 'b'], close_error=RuntimeError('close failed'))
    llm = _make_llm(stream)
    agen = llm.chat_completion(
        [{'role': 'user', 'content': 'hi'}], stream=True)

    async def scenario():
        first = await agen.__anext__()
        # aclose() 注入 GeneratorExit；close 的普通异常只记录，
        # 不覆盖 GeneratorExit，aclose() 正常返回。
        await agen.aclose()
        return first

    assert asyncio.run(scenario()) == 'a'
    assert stream.close_calls == 1


def test_normal_completion_close_generator_exit_propagates():
    stream = _FakeAsyncStream(
        ['a'], close_error=GeneratorExit('close-genexit'))
    llm = _make_llm(stream)

    with pytest.raises(GeneratorExit, match='close-genexit'):
        asyncio.run(_collect(llm.chat_completion(
            [{'role': 'user', 'content': 'hi'}], stream=True)))
    assert stream.close_calls == 1


def test_outer_aclose_close_generator_exit_is_absorbed_by_aclose():
    stream = _FakeAsyncStream(
        ['a', 'b'], close_error=GeneratorExit('close-genexit'))
    llm = _make_llm(stream)
    agen = llm.chat_completion(
        [{'role': 'user', 'content': 'hi'}], stream=True)

    async def scenario():
        first = await agen.__anext__()
        await agen.aclose()
        return first

    assert asyncio.run(scenario()) == 'a'
    assert stream.close_calls == 1


def test_athrow_generator_exit_close_error_preserves_generator_exit():
    stream = _FakeAsyncStream(
        ['a', 'b'], close_error=RuntimeError('close failed'))
    llm = _make_llm(stream)
    agen = llm.chat_completion(
        [{'role': 'user', 'content': 'hi'}], stream=True)

    async def scenario():
        first = await agen.__anext__()
        try:
            await agen.athrow(GeneratorExit('probe-genexit'))
        except BaseException as exc:
            return first, exc
        raise AssertionError('athrow unexpectedly returned normally')

    first, exc = asyncio.run(scenario())
    assert first == 'a'
    assert isinstance(exc, GeneratorExit)
    assert str(exc) == 'probe-genexit'
    assert stream.close_calls == 1


@pytest.mark.parametrize(
    'close_exc',
    [KeyboardInterrupt('ctrl-c'), SystemExit(9)],
    ids=['KeyboardInterrupt', 'SystemExit'],
)
def test_stream_close_process_exception_not_swallowed_by_provider_error(close_exc):
    stream = _FakeAsyncStream(
        ['a'],
        failure=RuntimeError('provider failed'),
        close_error=close_exc,
    )
    llm = _make_llm(stream)

    with pytest.raises(type(close_exc)) as excinfo:
        asyncio.run(_collect(llm.chat_completion(
            [{'role': 'user', 'content': 'hi'}], stream=True)))
    assert stream.close_calls == 1
    context = excinfo.value.__context__
    assert isinstance(context, RuntimeError)
    assert str(context) == 'provider failed'
