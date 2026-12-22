# -*- coding: utf-8 -*-
"""Minimal C2 tokenized diagnostics contract tests."""
import asyncio

import pytest

from backend import main as main_mod


class _TupleSubclass(tuple):
    pass


class _NoDiagnosticsMethods:
    """Custom iterable-like object that must never be consulted as diagnostics."""

    def __init__(self):
        self.calls = []

    def __bool__(self):
        self.calls.append('__bool__')
        raise AssertionError('diagnostics.__bool__ must not be called')

    def __iter__(self):
        self.calls.append('__iter__')
        raise AssertionError('diagnostics.__iter__ must not be called')

    def __len__(self):
        self.calls.append('__len__')
        raise AssertionError('diagnostics.__len__ must not be called')


class _CustomBaseException(BaseException):
    pass


def _raiser(error):
    def _raise(*args, **kwargs):
        raise error

    return _raise


def test_empty_diagnostics_is_module_level_exact_tuple():
    assert type(main_mod._EMPTY_DIAGNOSTICS) is tuple
    assert main_mod._EMPTY_DIAGNOSTICS == ()


def test_sentinel_fallback_when_token_builder_returns_none(monkeypatch):
    monkeypatch.setattr(
        main_mod, '_build_diagnostic_token', lambda *args, **kwargs: None)

    first = main_mod._build_cleanup_diagnostics(RuntimeError('winner'))
    second = main_mod._build_cleanup_diagnostics(RuntimeError('winner'))

    assert first is main_mod._EMPTY_DIAGNOSTICS
    assert second is main_mod._EMPTY_DIAGNOSTICS
    assert type(first) is tuple


def test_normal_singleton_token_tuple(monkeypatch):
    token = main_mod._DiagnosticToken(
        category='E', phase='cleanup-winner')
    monkeypatch.setattr(
        main_mod, '_build_diagnostic_token',
        lambda *args, **kwargs: token)

    result = main_mod._build_cleanup_diagnostics(RuntimeError('winner'))

    assert type(result) is tuple
    assert len(result) == 1
    assert result[0] is token


def test_build_diagnostic_token_returns_safe_token():
    token = main_mod._build_diagnostic_token(
        RuntimeError('winner'), 'cleanup-winner')

    assert type(token) is main_mod._DiagnosticToken
    assert token.category == 'E'
    assert token.phase == 'cleanup-winner'


def test_ordinary_exception_is_isolated(monkeypatch):
    monkeypatch.setattr(
        main_mod, '_build_diagnostic_token',
        _raiser(RuntimeError('diagnostic failure')))

    result = main_mod._build_cleanup_diagnostics(RuntimeError('winner'))

    assert result is main_mod._EMPTY_DIAGNOSTICS
    assert type(result) is tuple


@pytest.mark.parametrize(
    'error',
    [
        KeyboardInterrupt('keyboard interrupt'),
        SystemExit('system exit'),
        asyncio.CancelledError('cancelled'),
        GeneratorExit('generator exit'),
        _CustomBaseException('custom base exception'),
    ],
    ids=[
        'keyboard-interrupt',
        'system-exit',
        'cancelled-error',
        'generator-exit',
        'custom-base-exception',
    ],
)
def test_base_exception_is_not_swallowed(monkeypatch, error):
    monkeypatch.setattr(
        main_mod, '_build_diagnostic_token', _raiser(error))

    with pytest.raises(type(error)):
        main_mod._build_cleanup_diagnostics(RuntimeError('winner'))


def test_cleanup_errors_retains_exact_tuple_identity():
    token = main_mod._DiagnosticToken(
        category='E', phase='cleanup-winner')
    diagnostics = (token,)
    winner = RuntimeError('winner')

    error = main_mod._CleanupErrors([winner], diagnostics=diagnostics)

    assert type(error.diagnostics) is tuple
    assert error.diagnostics is diagnostics


def test_cleanup_errors_default_uses_shared_sentinel():
    error = main_mod._CleanupErrors([RuntimeError('winner')])

    assert error.diagnostics is main_mod._EMPTY_DIAGNOSTICS
    assert type(error.diagnostics) is tuple


def test_cleanup_errors_non_tuple_inputs_fall_back_without_user_methods():
    token = main_mod._DiagnosticToken(
        category='E', phase='cleanup-winner')
    probe = _NoDiagnosticsMethods()
    inputs = [
        None,
        [token],
        _TupleSubclass((token,)),
        probe,
    ]

    for diagnostics in inputs:
        error = main_mod._CleanupErrors(
            [RuntimeError('winner')], diagnostics=diagnostics)
        assert error.diagnostics is main_mod._EMPTY_DIAGNOSTICS
        assert type(error.diagnostics) is tuple

    assert probe.calls == []


def test_cleanup_errors_preserves_existing_errors_behavior():
    winner = RuntimeError('winner')
    error = main_mod._CleanupErrors([winner])

    assert type(error.errors) is list
    assert error.errors[0] is winner
    assert 'cleanup failed with 1 error(s)' in str(error)

    with pytest.raises(TypeError):
        main_mod._CleanupErrors([object()])


def test_cleanup_errors_preserves_cause_identity():
    winner = RuntimeError('winner')

    with pytest.raises(main_mod._CleanupErrors) as exc_info:
        raise main_mod._CleanupErrors(
            [winner], diagnostics=()) from winner

    assert exc_info.value.__cause__ is winner
